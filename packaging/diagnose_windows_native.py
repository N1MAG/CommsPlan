"""Bounded Windows CI native-stack replay; never an installation/acceptance test."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

import psutil

ROOT = Path(__file__).resolve().parents[1]
STACK_MARKER = "CP_NATIVE_STACK_BEGIN"
COMMANDS = 'sxe -c ".echo CP_NATIVE_STACK_BEGIN; .lastevent; k 0n80; lm; q" sov\ng\n'


def _reject_reparse_ancestors(path):
    for node in (Path(path), *Path(path).parents):
        try:
            details = node.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(details.st_mode)
                or getattr(details, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise RuntimeError("Links/reparse points are not permitted in diagnostic paths")


def _ci_paths(app, workspace):
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Native debugger replay requires an isolated Windows CI runner")
    runner = Path(os.environ.get("RUNNER_TEMP", ""))
    if not runner.is_absolute() or not runner.is_dir():
        raise RuntimeError("An absolute existing RUNNER_TEMP is required")
    _reject_reparse_ancestors(runner)
    runner = runner.resolve()
    _reject_reparse_ancestors(workspace)
    workspace = Path(workspace).resolve()
    if workspace == runner or not workspace.is_relative_to(runner):
        raise RuntimeError("Diagnostic workspace must be a child of RUNNER_TEMP")
    _reject_reparse_ancestors(app)
    app = Path(app).resolve(strict=True)
    allowed = ROOT / "dist" / "CommsPlan"
    if app != allowed / "CommsPlan.exe" or not app.is_file():
        raise RuntimeError("Replay may launch only the just-built CI CommsPlan executable")
    return app, workspace, runner


def _installed_target(built_app, runner):
    """Bind a canonical overflow log to its exact disposable runtime/profile."""
    candidates = [(runner / "FreqInOutInstalled/CommsPlan.exe", runner / "fio-installed-smoke"),
                  (built_app, runner / "fio-unpacked-smoke")]
    for workspace in ("commsplan-native-upgrade", "commsplan-native-desktop-upgrade"):
        for baseline in ("2.0.4", "2.0.11"):
            base = runner / workspace / baseline
            for name in ("synthetic-station", "lock-old-first", "lock-new-first", "corrupt", "partial", "restored-station"):
                candidates.append((base / "Installed/CommsPlan.exe", base / name))
    failures = []
    for app, profile in candidates:
        trace = profile / "packaged-smoke-faults.log"
        _reject_reparse_ancestors(trace)
        if trace.is_file() and "Windows fatal exception: stack overflow" in trace.read_text(errors="replace"):
            failures.append((trace.stat().st_mtime_ns, app, profile))
    if not failures:
        raise RuntimeError("No canonical overflow evidence identifies a replay target")
    _, app, profile = max(failures, key=lambda item: item[0])
    _reject_reparse_ancestors(app)
    _reject_reparse_ancestors(profile)
    if not app.is_file() or not (profile / "config").is_dir():
        raise RuntimeError("The runtime/profile that produced the overflow is no longer available")
    if hashlib.sha256(app.read_bytes()).hexdigest() != hashlib.sha256(built_app.read_bytes()).hexdigest():
        raise RuntimeError("Installed diagnostic target does not match the just-built executable")
    return app.resolve(strict=True), profile.resolve(strict=True)


def _payload_comparison(built_app, installed_app):
    def inventory(root):
        result = {}
        for node in root.rglob("*"):
            _reject_reparse_ancestors(node)
            if node.is_file():
                result[node.relative_to(root).as_posix()] = hashlib.sha256(node.read_bytes()).hexdigest()
        return result
    built = inventory(built_app.parent)
    installed = built if installed_app == built_app else inventory(installed_app.parent)
    return {"built_files": len(built), "installed_files": len(installed),
            "missing": sorted(set(built) - set(installed)),
            "different": sorted(name for name in built.keys() & installed.keys() if built[name] != installed[name]),
            "extra": sorted(set(installed) - set(built))}


def _copy_fixture(source, destination):
    destination = Path(destination)
    if source is None:
        destination.mkdir(parents=True, exist_ok=False)
        return destination
    _reject_reparse_ancestors(source)
    source = Path(source).resolve(strict=True)

    def check(path):
        details = path.lstat()
        if (stat.S_ISLNK(details.st_mode)
                or getattr(details, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                or not path.resolve(strict=True).is_relative_to(source)):
            raise RuntimeError("Fixture links/reparse points and escapes are not permitted")
        if stat.S_ISDIR(details.st_mode):
            for child in path.iterdir(): check(child)
        elif not stat.S_ISREG(details.st_mode):
            raise RuntimeError("Fixture contains a non-regular file")

    # Copy only cold station data. Path-bound receipts, locks, prior traces and
    # readiness markers stay in the original; normal startup creates new backup evidence.
    selected_trees = []
    for name in ("config", "messages"):
        selected = source / name
        try:
            selected.lstat()
        except FileNotFoundError:
            continue
        check(selected)
        if not selected.is_dir():
            raise RuntimeError("Fixture config/messages must be directories")
        selected_trees.append((selected, destination / name))
    destination.mkdir(parents=True, exist_ok=False)
    for source_tree, destination_tree in selected_trees:
        shutil.copytree(source_tree, destination_tree)
    return destination


def _child_environment(profile, root, *, qpa_platform="offscreen"):
    root = Path(root)
    allowed = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    windows = Path(env.get("SystemRoot", env.get("SYSTEMROOT", "C:/Windows")))
    env["PATH"] = str(windows / "System32") + os.pathsep + str(windows)
    for name, folder in (("USERPROFILE", "user"), ("APPDATA", "appdata"),
                         ("LOCALAPPDATA", "localappdata"), ("TEMP", "temp"), ("TMP", "temp")):
        path = root / folder
        path.mkdir(parents=True, exist_ok=True)
        env[name] = str(path)
    env.update(FREQINOUT_CONFIG_DIR=str(profile), FREQINOUT_ALLOW_EXTERNAL_RUNTIME_ENV="1",
               FREQINOUT_HARD_EXIT="0", QT_QPA_PLATFORM=qpa_platform, GITHUB_ACTIONS="true",
               COMMSPLAN_CI_FAULT_TRACE="1", COMMSPLAN_CI_ACTIVE_FAULT_TRACE="1")
    return env


def _captured_stack(text):
    lines = text.splitlines()
    marker = next((i for i, line in enumerate(lines) if line.strip() == STACK_MARKER), None)
    if marker is None:
        return False
    frame = re.compile(r"^\s*(?:[0-9a-fA-F]{2,3}\s+)?[0-9a-fA-F]{8}(?:`?[0-9a-fA-F]{8})?\s+"
                       r"[0-9a-fA-F]{8}(?:`?[0-9a-fA-F]{8})?\s+\S+(?:!|\+0x)\S+")
    return any(frame.match(line) for line in lines[marker + 1:])


def _owned_identity(process):
    return (process.pid, process.create_time(), process.exe().casefold())


def _stop_owned(proc, owned):
    # CDB owns only the launched CP target (no child-process debugging), without
    # detach/-pd; Windows kills its debuggee when it
    # exits. The independently recorded PID/time/image fence also reaps any
    # observed target still alive; never kill by executable name alone.
    if proc.poll() is None:
        proc.terminate()
        try: proc.wait(timeout=15)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=15)
    for pid, created, image in owned:
        try:
            child = psutil.Process(pid)
            if child.create_time() != created or child.exe().casefold() != image:
                continue
            child.kill()
            child.wait(timeout=15)
        except psutil.NoSuchProcess:
            pass


def _attempt(debugger, app, source, work, number, *, debugger_sha256):
    root = work / f"attempt-{number}"
    root.mkdir()
    profile = _copy_fixture(source, root / "profile")
    commands = root / "commands.txt"
    commands.write_text(COMMANDS, encoding="ascii")
    symbols = root / "symbols"
    symbols.mkdir()
    native_log = root / "native-stack.log"
    qpa_platform = "offscreen" if number == 1 else "windows"
    argv = [str(debugger), "-hd", "-G", "-y", str(symbols), "-logo", str(native_log),
            "-cf", str(commands), str(app), "--no-startup-launch"]
    owned = set()
    reason = "deadline"
    ready_at = None
    started = time.monotonic()
    with (root / "debugger-console.log").open("wb") as output:
        if hashlib.sha256(debugger.read_bytes()).hexdigest() != debugger_sha256:
            raise RuntimeError("Debugger bytes changed after Microsoft signature verification")
        proc = subprocess.Popen(argv, env=_child_environment(profile, root, qpa_platform=qpa_platform), cwd=root,
                                stdout=output, stderr=subprocess.STDOUT)
        try:
            while proc.poll() is None and time.monotonic() - started < 120:
                try:
                    for child in psutil.Process(proc.pid).children(recursive=True):
                        if child.exe().casefold() == str(app).casefold(): owned.add(_owned_identity(child))
                except psutil.NoSuchProcess:
                    pass
                ready = any(path.is_file() and b"CommsPlan started." in path.read_bytes()
                            for path in (profile / "commsplan.log", profile / "freqinout.log"))
                if ready and ready_at is None:
                    ready_at = time.monotonic()
                # Earlier faults occurred after the first usable shell. Keep the
                # owned debuggee alive briefly in both platform-driver comparisons.
                if ready_at is not None and time.monotonic() - ready_at >= 15:
                    reason = "ready-without-observed-fault"
                    break
                time.sleep(0.1)
            if proc.poll() is not None: reason = "debugger-exited"
        finally:
            debugger_exit_before_cleanup = proc.poll()
            _stop_owned(proc, owned)
    text = native_log.read_text(errors="replace") if native_log.exists() else ""
    captured = _captured_stack(text)
    if not captured and debugger_exit_before_cleanup not in (None, 0):
        reason = "diagnostic-unavailable"
    result = {"attempt": number, "normal_launch": True, "qpa_platform": qpa_platform, "elapsed_seconds": round(time.monotonic() - started, 3),
              "reason": reason, "captured_stack": captured, "debugger_returncode": proc.returncode,
              "debugger_exit_before_cleanup": debugger_exit_before_cleanup,
              "profile": str(profile), "source_fixture": str(source) if source else None,
              "commands": COMMANDS, "argv": argv,
              "owned_target_pids": sorted(pid for pid, _, _ in owned), "log": str(native_log)}
    (root / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--debugger", type=Path, required=True)
    parser.add_argument("--debugger-sha256", required=True)
    args = parser.parse_args()
    app, work, runner = _ci_paths(args.app, args.workspace)
    _reject_reparse_ancestors(args.debugger)
    debugger = args.debugger.resolve(strict=True)
    sdk = Path(os.environ.get("ProgramFiles(x86)", "")) / "Windows Kits/10/Debuggers/x64/cdb.exe"
    if not sdk.is_absolute() or debugger != sdk.resolve() or not debugger.is_file():
        raise RuntimeError("Only the workflow-verified Microsoft SDK debugger is permitted")
    if (not re.fullmatch(r"[0-9a-f]{64}", args.debugger_sha256)
            or hashlib.sha256(debugger.read_bytes()).hexdigest() != args.debugger_sha256):
        raise RuntimeError("Debugger must match the workflow-verified Microsoft signature receipt")
    work.mkdir(parents=True, exist_ok=False)
    built_app = app
    try:
        app, source = _installed_target(built_app, runner)
        payload = _payload_comparison(built_app, app)
        if not source.resolve().is_relative_to(runner):
            raise RuntimeError("Fixture must remain under RUNNER_TEMP")
    except (OSError, RuntimeError) as error:
        result = {"kind": "diagnostic-only-not-qualification", "state": "unavailable",
                  "built_app": str(built_app), "error": str(error), "attempts": []}
        (work / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result, indent=2))
        return
    result = {"kind": "diagnostic-only-not-qualification", "app": str(app),
              "built_app": str(built_app), "payload_comparison": payload,
              "overflow_evidence": {"path": str(source / "packaged-smoke-faults.log"),
                                    "sha256": hashlib.sha256((source / "packaged-smoke-faults.log").read_bytes()).hexdigest(),
                                    "mtime_ns": (source / "packaged-smoke-faults.log").stat().st_mtime_ns},
              "fixture_kind": "cold-post-failure-config-and-messages-copy",
              "app_sha256": hashlib.sha256(app.read_bytes()).hexdigest(),
              "debugger_sha256": hashlib.sha256(debugger.read_bytes()).hexdigest(), "attempts": []}
    for number in (1, 2):
        try:
            attempt = _attempt(debugger, app, source, work, number, debugger_sha256=args.debugger_sha256)
        except (OSError, RuntimeError, subprocess.SubprocessError, psutil.Error) as error:
            attempt = {"attempt": number, "qpa_platform": "offscreen" if number == 1 else "windows",
                       "captured_stack": False, "reason": "diagnostic-unavailable",
                       "error": str(error)}
        result["attempts"].append(attempt)
        if attempt["reason"] == "diagnostic-unavailable": break
    result["state"] = ("captured-stack" if any(a["captured_stack"] for a in result["attempts"]) else
                       "unavailable" if any(a["reason"] == "diagnostic-unavailable" for a in result["attempts"]) else
                       "not-reproduced")
    (work / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
