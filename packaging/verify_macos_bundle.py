"""Verify the macOS build can target the supported deployment floor."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import plistlib
import re
import stat
import subprocess
import sys


MINIMUM_SYSTEM_VERSION = "15.0"
ARCHITECTURES = {(16777228, 0): "arm64", (16777223, 3): "x86_64"}
MACH_MAGICS = {bytes.fromhex(magic) for magic in ("feedface", "feedfacf", "cefaedfe", "cffaedfe")}
FAT_MAGICS = {
    bytes.fromhex("cafebabe"): "big",
    bytes.fromhex("cafebabf"): "big",
    bytes.fromhex("bebafeca"): "little",
    bytes.fromhex("bfbafeca"): "little",
}


def _version_tuple(version: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)(?:\.([0-9]+))?", version)
    if not match:
        raise ValueError(f"Invalid macOS deployment version {version!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def _deployment_targets(output: str, slices: int) -> list[tuple[str, str]]:
    """Read each architecture's deployment command from otool -arch all -h -l."""
    headers = re.split(r"(?m)^Mach header[ \t]*$", output)[1:]
    if len(headers) != slices:
        raise ValueError(f"Expected {slices} Mach-O slice(s), found {len(headers)} in otool output")

    targets = []
    for header in headers:
        cpu = re.search(r"(?m)^[ \t]*0x[0-9a-fA-F]+[ \t]+(-?\d+)[ \t]+(-?\d+)", header)
        if not cpu:
            raise ValueError("Mach-O architecture is missing from otool output")
        cpu_type, cpu_subtype = map(int, cpu.groups())
        architecture = ARCHITECTURES.get((cpu_type, cpu_subtype), f"CPU {cpu_type}/{cpu_subtype}")

        commands = re.split(r"(?m)^Load command \d+[ \t]*$", header)[1:]
        deployment = []
        for command in commands:
            name = re.search(r"(?m)^[ \t]*cmd[ \t]+(\S+)", command)
            if not name:
                continue
            if name[1] == "LC_BUILD_VERSION":
                system = re.search(r"(?m)^[ \t]*platform[ \t]+(\S+)", command)
                if not system or system[1].upper() not in {"1", "MACOS"}:
                    raise ValueError(f"{architecture} has a deployment target for a different platform")
                minimum = re.search(r"(?m)^[ \t]*minos[ \t]+(\S+)", command)
            elif name[1] == "LC_VERSION_MIN_MACOSX":
                minimum = re.search(r"(?m)^[ \t]*version[ \t]+(\S+)", command)
            else:
                continue
            if not minimum:
                raise ValueError(f"{architecture} has an incomplete macOS deployment record")
            deployment.append(minimum[1])
        if len(deployment) != 1:
            raise ValueError(f"{architecture} must have exactly one macOS deployment record")
        targets.append((architecture, deployment[0]))
    return targets


def _macho_slices(path: Path) -> int:
    with path.open("rb") as stream:
        header = stream.read(8)
    magic = header[:4]
    if magic in MACH_MAGICS:
        return 1
    if magic in FAT_MAGICS:
        count = int.from_bytes(header[4:], FAT_MAGICS[magic])
        if len(header) != 8 or count < 1:
            raise ValueError(f"Invalid fat Mach-O header in {path}")
        return count
    return 0


def _walk_error(error: OSError) -> None:
    raise error


def _bundle_files(bundle: Path):
    for directory, subdirs, names in os.walk(bundle, followlinks=False, onerror=_walk_error):
        for name in sorted(subdirs + names):
            path = Path(directory) / name
            if path.is_symlink():
                if not path.resolve(strict=True).is_relative_to(bundle):
                    raise ValueError(f"Bundle symlink points outside the app: {path.relative_to(bundle)}")
            else:
                metadata = path.stat()
                if stat.S_ISREG(metadata.st_mode):
                    yield path, (metadata.st_dev, metadata.st_ino)


def verify_bundle(bundle: Path, *, version: str, architecture: str) -> int:
    bundle = bundle.resolve(strict=True)
    metadata = bundle / "Contents" / "Info.plist"
    with metadata.open("rb") as stream:
        recorded = plistlib.load(stream)
    expected = {
        "CFBundleIdentifier": "org.n1mag.freqinout",
        "CFBundleExecutable": "CommsPlan",
        "CFBundleName": "CommsPlan",
        "CFBundleDisplayName": "CommsPlan",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "LSMinimumSystemVersion": MINIMUM_SYSTEM_VERSION,
    }
    if not isinstance(recorded, dict):
        raise ValueError("Info.plist must contain a dictionary")
    for key, value in expected.items():
        if recorded.get(key) != value:
            raise ValueError(f"Info.plist {key} must be {value!r}, found {recorded.get(key)!r}")
    if "LSMinimumSystemVersionByArchitecture" in recorded:
        raise ValueError("Info.plist must use one minimum macOS version for both architectures")

    if sys.platform != "darwin" or platform.machine() != architecture:
        raise ValueError(f"Verifying the {architecture} bundle requires a macOS {architecture} runner")

    executable = (bundle / "Contents" / "MacOS" / "CommsPlan").resolve(strict=True)
    if not executable.is_relative_to(bundle) or not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("Bundle main executable is missing or invalid")
    executable_stat = executable.stat()
    executable_identity = (executable_stat.st_dev, executable_stat.st_ino)
    inspected = set()
    maximum = _version_tuple(MINIMUM_SYSTEM_VERSION)
    for path, identity in _bundle_files(bundle):
        if identity in inspected:
            continue
        slices = _macho_slices(path)
        if not slices:
            continue
        relative = path.relative_to(bundle)
        output = subprocess.run(
            ["/usr/bin/otool", "-arch", "all", "-h", "-l", str(path)],
            capture_output=True, text=True, check=True, timeout=30,
        )
        try:
            targets = _deployment_targets(output.stdout, slices)
            for target_arch, minimum in targets:
                if _version_tuple(minimum) > maximum:
                    raise ValueError(f"{target_arch} requires macOS {minimum}; expected {MINIMUM_SYSTEM_VERSION} or earlier")
            if architecture not in {target_arch for target_arch, _ in targets}:
                raise ValueError(f"no {architecture} Mach-O slice")
        except ValueError as error:
            raise ValueError(f"{relative}: {error}") from error
        inspected.add(identity)
    if executable_identity not in inspected:
        raise ValueError("Bundle main executable is not Mach-O")
    return len(inspected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--arch", choices=sorted(ARCHITECTURES.values()), required=True)
    args = parser.parse_args()
    try:
        count = verify_bundle(args.bundle, version=args.version, architecture=args.arch)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"macOS bundle verification failed: {error}\n")
    print(f"Verified {count} unique Mach-O files for {args.arch} and macOS {MINIMUM_SYSTEM_VERSION}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
