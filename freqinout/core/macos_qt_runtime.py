"""Select the qualified macOS 15 runtime without falling back to PyPI wheels.

This module deliberately imports no Qt until distribution and file identity have
been checked. Stock wheels for this version require macOS 26. Packaged apps
already contain the qualified runtime and have architecture-specific signatures.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import importlib.metadata as metadata
import importlib.util
import json
import os
import platform
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile


MANIFEST = Path(__file__).resolve().parents[1] / "data" / "macos_qt_runtime.json"
REMEDY = (
    "CommsPlan needs its qualified macOS 15 Qt runtime. Extract the matching "
    "CommsPlan Qt runtime archive into .qt-runtime/macos15 beside this checkout, "
    "or set COMMSPLAN_QT_WHEELHOUSE to its extracted folder, then rerun setup."
)


class QtRuntimeError(RuntimeError):
    """A missing or inconsistent macOS runtime; never a reason for fallback."""


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        if urllib.parse.urlsplit(new_url).scheme != "https":
            raise QtRuntimeError("The Qt runtime archive redirected outside HTTPS.")
        return super().redirect_request(request, response, code, message, headers, new_url)


def _open_archive(url: str):
    return urllib.request.build_opener(_HttpsRedirects()).open(url, timeout=60)


def contract() -> dict:
    value = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if (value.get("schema") != 1 or value.get("version") != "6.12.1"
            or value.get("architecture") != "universal2"):
        raise QtRuntimeError("The macOS Qt runtime manifest is invalid.")
    return value


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def ensure_macos_host() -> None:
    try:
        version = tuple(int(part) for part in platform.mac_ver()[0].split(".")[:2])
    except ValueError:
        version = ()
    minimum = tuple(int(part) for part in contract()["minimum_macos"].split("."))
    if version < minimum or platform.machine() not in {"arm64", "x86_64"}:
        raise QtRuntimeError("CommsPlan requires macOS 15 or later on Intel or Apple Silicon.")


def checked_wheels(directory: Path, *, python_version: tuple[int, int] | None = None) -> list[Path]:
    version = python_version or sys.version_info[:2]
    selected = []
    for artifact in contract()["artifacts"]:
        if version >= tuple(artifact.get("python_before", (999, 0))):
            continue
        name = artifact["filename"]
        if Path(name).name != name:
            raise QtRuntimeError("Invalid Qt runtime artifact name.")
        path = directory / name
        if (not path.is_file() or path.stat().st_size != artifact["size"]
                or _digest(path) != artifact["sha256"]):
            raise QtRuntimeError(f"{REMEDY}\nMissing or changed runtime file: {name}")
        selected.append(path.resolve())
    return selected


def prepare_wheelhouse(directory: Path, *, url: str = "") -> list[Path]:
    """Accept local approved wheels, or fetch an explicitly configured archive.

    Download and extraction stay in a disposable sibling. Hash verification
    precedes extraction. A failed download never replaces an existing folder.
    No URL is guessed, and no station profile or virtual environment is touched.
    """
    try:
        return checked_wheels(directory)
    except QtRuntimeError:
        if not url:
            raise
    if urllib.parse.urlsplit(url).scheme != "https":
        raise QtRuntimeError("The Qt runtime archive URL must use HTTPS.")
    if directory.exists() or directory.is_symlink():
        raise QtRuntimeError(f"{REMEDY}\nRetain or rename the existing runtime folder before downloading again.")
    directory.parent.mkdir(parents=True, exist_ok=True)
    archive = contract()["archive"]
    with tempfile.TemporaryDirectory(prefix=".qt-runtime-", dir=directory.parent) as temp:
        staging = Path(temp)
        downloaded = staging / "runtime.zip"
        with _open_archive(url) as response, downloaded.open("wb") as output:
            if urllib.parse.urlsplit(response.geturl()).scheme != "https":
                raise QtRuntimeError("The Qt runtime archive redirected outside HTTPS.")
            remaining = archive["size"]
            while remaining:
                block = response.read(min(1024 * 1024, remaining))
                if not block:
                    break
                output.write(block)
                remaining -= len(block)
            if remaining or response.read(1):
                raise QtRuntimeError("The Qt runtime archive has an unexpected size.")
        if _digest(downloaded) != archive["sha256"]:
            raise QtRuntimeError("The Qt runtime archive checksum does not match this release.")
        extracted = staging / "files"
        extracted.mkdir()
        with zipfile.ZipFile(downloaded) as bundle:
            for item in bundle.infolist():
                relative = Path(item.filename)
                if relative.is_absolute() or ".." in relative.parts or "\\" in item.filename:
                    raise QtRuntimeError("The Qt runtime archive contains an unsafe path.")
            bundle.extractall(extracted)
        checked_wheels(extracted)
        # Claim the destination exclusively. Never replace a folder another
        # setup process (or the operator) created while the download ran.
        directory.mkdir()
        for source in sorted(extracted.rglob("*")):
            destination = directory / source.relative_to(extracted)
            if source.is_dir():
                destination.mkdir(exist_ok=True)
            else:
                os.link(source, destination)  # Exclusive publication, no overwrite.
    return checked_wheels(directory)


def validate_macos_runtime() -> None:
    if sys.platform != "darwin":
        return
    expected = contract()
    frozen = bool(getattr(sys, "frozen", False))
    pyside_root = shiboken_root = None
    if not frozen:
        try:
            pyside = metadata.distribution("PySide6")
            shiboken = metadata.distribution("shiboken6")
            if pyside.version != expected["version"] or shiboken.version != expected["version"]:
                raise QtRuntimeError(REMEDY)
            pyside_root = Path(pyside.locate_file("PySide6")).resolve()
            shiboken_root = Path(shiboken.locate_file("shiboken6")).resolve()
            for split in ("PySide6-Essentials", "PySide6-Addons", "PySide6-WebEngine", "PySide6-PDF"):
                try:
                    metadata.distribution(split)
                except metadata.PackageNotFoundError:
                    continue
                raise QtRuntimeError(f"{REMEDY}\nA prior split Qt installation is still present.")
            for relative, digest in expected["runtime_files"].items():
                distribution = shiboken if relative.startswith("shiboken6/") else pyside
                if _digest(Path(distribution.locate_file(relative))) != digest:
                    raise QtRuntimeError(f"{REMEDY}\nThe installed runtime does not match the tested build.")
        except (metadata.PackageNotFoundError, OSError) as error:
            raise QtRuntimeError(REMEDY) from error
        for name, root in (("PySide6", pyside_root), ("shiboken6", shiboken_root)):
            spec = importlib.util.find_spec(name)
            if spec is None or not spec.origin or Path(spec.origin).resolve() != root / "__init__.py":
                raise QtRuntimeError("A Qt module is shadowed by another installation.")
    import PySide6
    import shiboken6
    from PySide6 import QtCore

    if not frozen:
        for module, root in ((PySide6, pyside_root), (shiboken6, shiboken_root), (QtCore, pyside_root)):
            if not Path(module.__file__).resolve().is_relative_to(root):
                raise QtRuntimeError("A Qt module is shadowed by another installation.")

    if {PySide6.__version__, shiboken6.__version__, QtCore.qVersion()} != {expected["version"]}:
        raise QtRuntimeError("The loaded Qt libraries do not match CommsPlan's qualified runtime.")
    qt_root = (Path(PySide6.__file__).resolve().parent / "Qt").resolve()
    plugins = Path(QtCore.QLibraryInfo.path(QtCore.QLibraryInfo.PluginsPath)).resolve()
    roots = ((Path(sys.executable).resolve().parent.parent,) if frozen else (pyside_root, shiboken_root))
    if not plugins.is_relative_to(roots[0] if frozen else qt_root):
        raise QtRuntimeError("Qt plugins are being loaded from another installation.")
    _validate_loaded_images(roots)


def _validate_loaded_images(roots: tuple[Path, ...]) -> None:
    library = ctypes.CDLL(None)
    count = library._dyld_image_count
    count.restype = ctypes.c_uint32
    name = library._dyld_get_image_name
    name.argtypes = [ctypes.c_uint32]
    name.restype = ctypes.c_char_p
    for index in range(count()):
        raw = name(index)
        if not raw:
            continue
        path = Path(os.fsdecode(raw)).resolve()
        qt_image = (any(part.startswith("Qt") and part.endswith(".framework") for part in path.parts)
                    or path.name.startswith(("libpyside6", "libshiboken6")))
        if qt_image and not any(path.is_relative_to(root) for root in roots):
            raise QtRuntimeError("Qt libraries are being loaded from another installation.")


def check_map_components(app) -> dict:
    """Exercise packaged Map imports/provider without a second visible window."""
    from PySide6.QtCore import QEventLoop, QLibraryInfo, QTimer, QUrl, qVersion
    from PySide6.QtLocation import QGeoServiceProvider
    from PySide6.QtQml import QQmlComponent, QQmlEngine

    if "itemsoverlay" not in QGeoServiceProvider.availableServiceProviders():
        raise QtRuntimeError("The bundled coordinate-overlay map provider is missing.")
    engine = QQmlEngine()
    # Explicit parenting transfers Shiboken ownership; the constructor overload
    # alone leaves this engine Python-owned in the qualified runtime.
    engine.setParent(app)
    engine.setObjectName("commsplanPackagedMapCheck")
    component = QQmlComponent(engine)
    component.setData(b'''import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Controls.Basic as Basic
import QtLocation 6.8
import QtPositioning 6.8
Item {
    width: 64; height: 64
    Map { anchors.fill: parent; plugin: Plugin { name: "itemsoverlay" } }
    Basic.Button { text: "Map component check" }
}''', QUrl("commsplan:packaged-map-check"))
    # Qt may resolve its first QML imports asynchronously, even for inline data.
    # This bounded loop is exclusive to the hidden packaging smoke check.
    if component.isLoading():
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        component.statusChanged.connect(loop.quit)
        timer.start(10000)
        if component.isLoading():
            loop.exec()
        timer.stop()
        component.statusChanged.disconnect(loop.quit)
    if component.isLoading():
        engine.deleteLater()
        raise QtRuntimeError("Bundled Map component loading timed out.")
    root = component.create()
    if root is None or component.isError():
        errors = "; ".join(error.toString() for error in component.errors())
        engine.deleteLater()
        raise QtRuntimeError(f"Bundled Map components could not load: {errors}")
    root.setParent(engine)
    component.setParent(engine)
    # This short-lived check is owned by the application through normal shutdown.
    # No radio, network tile provider, settings editor or additional window.
    return {"ready": True, "qt": qVersion(), "provider": "itemsoverlay",
            "qml": QLibraryInfo.path(QLibraryInfo.QmlImportsPath)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheelhouse", type=Path)
    parser.add_argument("--url", default=os.environ.get("COMMSPLAN_QT_RUNTIME_URL", ""))
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    try:
        wheels = prepare_wheelhouse(args.wheelhouse, url=args.url) if args.wheelhouse else []
        if args.install:
            ensure_macos_host()
            if not wheels or sys.prefix == sys.base_prefix:
                raise QtRuntimeError("Install the qualified Qt runtime into a virtual environment with --wheelhouse.")
            subprocess.check_call([sys.executable, "-m", "pip", "install", "--no-index", *(str(p) for p in wheels)])
        if not args.wheelhouse or args.install:
            validate_macos_runtime()
    except (QtRuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
