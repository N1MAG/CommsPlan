"""CI-only disposable native upgrade/backup/rollback qualification for CommsPlan.

Never targets an operator profile. Linux/Windows system package changes require
GitHub Actions; macOS uses an isolated Applications directory in a new workspace.
"""
from __future__ import annotations
import argparse
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT/"packaging") not in sys.path: sys.path.insert(0,str(ROOT/"packaging"))
from verify_release_inputs import validated_version
HISTORICAL_COMMIT = "3943d234d972496633c208900a361b52ff7a0f49"
PINS = {
    "windows": ("FreqInOut-2.0.4-windows-x86_64-setup-unsigned.exe", "5444fbbc65ee7a96cb1be7e7013ad9069b94c02975c6d5ad1202c7d75c7ee060", 599820856),
    "linux": ("FreqInOut-2.0.4-linux-amd64.deb", "96bafc48b96b8cf167c36b95342087775621b1a1ba811517d43f3b76b2ab112a", 599820861),
    "macos-arm64": ("FreqInOut-2.0.4-macos-arm64-unsigned.dmg", "db8323674ac5bc6f5dd03aa1a520d7f996656fce1991052fce850bb15dfe98ef", 599820862),
    "macos-x86_64": ("FreqInOut-2.0.4-macos-x86_64-unsigned.dmg", "0bec5c05c58588d4ca55745fba16b9b99f4d87fd0946bdec06c862d1918ff955", 599820863),
}
SIZES = {599820856: 127357124, 599820861: 289942566, 599820862: 221432335, 599820863: 231295017}
RELEASE_ID = 399666322
REPOSITORY_ID = 1117899300
# Keep the original pre-brand baseline and the exact current public release.
BASELINES = {
    "2.0.4": {"commit": HISTORICAL_COMMIT, "release_id": RELEASE_ID,
              "pins": PINS, "sizes": SIZES, "product": "FreqInOut"},
    "2.1.0": {
        "commit": "b7f1705f52e8b66cb10c2f458919abb04ff3afe9",
        "release_id": 472427186, "product": "CommsPlan",
        "pins": {
            "windows": ('CommsPlan-2.1.0-windows-x86_64-setup-unsigned.exe', '91d72261b4e54d1a4c6948a9d6e27d45daa788f26c062eb878aa481a04ba6546', 845954706),
            "linux": ('CommsPlan-2.1.0-linux-amd64.deb', '1784760e16a1c8da92834cfef80b15c269f00546c96190a0e4919c4bad07a764', 845954714),
            "macos-arm64": ('CommsPlan-2.1.0-macos-arm64-unsigned.dmg', '0da4f595fe978ed0bb12b49b742ebbf12f9f72aca92a056acee5fad9a93febdd', 845954708),
            "macos-x86_64": ('CommsPlan-2.1.0-macos-x86_64-unsigned.dmg', 'ffef08c0e10094743ec2a81bdbe3678c8dafc1d3fec4f9a830b6a3ed213e9da6', 845954707),
        },
        "sizes": {
            845954706: 139460709,
            845954714: 305060240,
            845954708: 125305060,
            845954707: 115961630,
        },
    },
}
PROTECTED = {"freqinout.db": ("device_profiles", "js8_instances", "fast_light_configs"),
 "freqinout_nets.db": ("sop_profiles", "daily_schedule_tab", "net_schedule", "fldigi_checkins", "message_viewer_paths")}
SEED = '\nimport sqlite3\nfrom pathlib import Path\nfrom freqinout.version import __version__\nfrom freqinout.core.db_initializer import ensure_all_tables\nfrom freqinout.core.settings_manager import SettingsManager\nfrom freqinout.core.config_paths import get_config_dir\nfrom freqinout.core import multi_radio_store as m\nassert __version__ == "2.0.4"\nensure_all_tables()\ns = SettingsManager()\ns.set_many({\'callsign\': \'N0TEST\', \'grid\': \'DM79\', \'launch_control_enabled\': False, \'use_scheduler\': False, \'main_window_geometry\': \'synthetic-retained-geometry\'})\nassert m.get_multi_rig_migration_version(s._conn) == 3\nnow = "2026-10-12T00:00:00Z"\nfor index, name in enumerate(("FT-710", "FTDX-10")):\n    root = "C:/Radio Profiles/" + name\n    js8 = s._conn.execute("INSERT INTO js8_instances(system_key,name,port,profile_path,install_path,created_utc,updated_utc) VALUES(?,?,?,?,?,?,?)",\n        ("test-js8-"+name, name+" JS8", 2442+index, root+"/JS8Call", "C:/Program Files/JS8Call/JS8Call.exe", now, now)).lastrowid\n    fast = s._conn.execute("INSERT INTO fast_light_configs(system_key,name,flrig_port,fldigi_port,flrig_path,fldigi_path,fldigi_log_path,created_utc,updated_utc) VALUES(?,?,?,?,?,?,?,?,?)",\n        ("test-fast-"+name, name+" Fast Light", 12345+index, 7362+index, "C:/Radio Apps/flrig.exe", "C:/Radio Apps/fldigi.exe", root+"/fldigi/logs", now, now)).lastrowid\n    s._conn.execute("INSERT INTO device_profiles(system_key,name,radio_manufacturer,radio_model,js8_instance_id,fast_light_config_id,js8_port,flrig_port,fldigi_port,launch_enabled,scheduler_enabled,created_utc,updated_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",\n        ("test-radio-"+name, name, "Yaesu", name, js8, fast, 2442+index, 12345+index, 7362+index, 0, 0, now, now))\ns._conn.commit()\ns.close()\np = get_config_dir()\nwith sqlite3.connect(p / "config/freqinout_nets.db") as db:\n    db.execute("INSERT INTO sop_profiles(name,operating_group,frequency,sop_start_utc) VALUES(\'Retained SOP\',\'TEST\',\'7.110\',\'2026-10-12T01:00:00Z\')")\n    db.execute("INSERT INTO daily_schedule_tab(day_utc,band,mode,frequency,start_utc,end_utc,group_name) VALUES(\'Monday\',\'40m\',\'USB\',\'7.110\',\'01:00\',\'02:00\',\'TEST NET\')")\n    db.execute("INSERT INTO net_schedule(day_utc,band,mode,frequency,start_utc,end_utc,early_checkin,comment) VALUES(\'Tuesday\',\'80m\',\'USB\',\'3.580\',\'03:00\',\'04:00\',15,\'retained net\')")\n    db.executemany("INSERT INTO fldigi_checkins(callsign,last_seen_ts) VALUES(?,?)", [(f"N0T{n:03d}",1700000000+n) for n in range(100)])\n    db.execute("INSERT INTO message_viewer_paths(origin,path) VALUES(\'FLMSG\',\'C:/Radio Profiles/FT-710/NBEMS/messages\')")\n(p / "messages").mkdir()\n(p / "messages/retained-message.txt").write_text("Synthetic retained message\\n", encoding="utf-8")\nfor filename in ("freqinout.db", "freqinout_nets.db"):\n    with sqlite3.connect(p / "config" / filename) as db:\n        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")\n'


def checked(arguments, **kwargs):
    return subprocess.run([str(a) for a in arguments], check=True, timeout=300, **kwargs)


def digest(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024*1024), b""): value.update(chunk)
    return value.hexdigest()


def hashes(root):
    return {p.relative_to(root).as_posix(): digest(p) for p in sorted(root.rglob("*")) if p.is_file()}


def snapshot(profile, columns=None):
    result = {}
    for filename, tables in PROTECTED.items():
        with closing(sqlite3.connect(profile/"config"/filename)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Station SQLite verification failed")
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("Station relationship verification failed")
            for table in tables:
                key = filename+":"+table
                selected = columns[key][0] if columns else [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]
                names = ",".join('"'+c+'"' for c in selected)
                rows = sorted(db.execute(f'SELECT {names} FROM "{table}"').fetchall(),key=repr)
                if not rows: raise RuntimeError("Synthetic station table is unexpectedly empty: "+table)
                result[key] = (selected, rows)
    return result


def seed_profile(work, *, baseline="2.0.4"):
    selected = BASELINES[baseline]
    commit = selected["commit"]
    source = work/("exact-"+baseline+"-source")
    source.mkdir()
    exists = subprocess.run(["git","cat-file","-e",commit+"^{commit}"],cwd=ROOT,capture_output=True)
    if exists.returncode:
        checked(["git","fetch","--no-tags","--depth=1","origin",commit],cwd=ROOT)
    archive = subprocess.check_output(["git","archive",commit],cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                raise RuntimeError("Unsafe historical source archive member")
        tar.extractall(source)
    profile = work/"synthetic-station"
    env = dict(os.environ,FREQINOUT_CONFIG_DIR=str(profile),QT_QPA_PLATFORM="offscreen",PYTHONPATH=str(source),PYTHONDONTWRITEBYTECODE="1")
    fence = "import socket\ndef refuse(*a, **k): raise RuntimeError('Network forbidden during synthetic fixture creation')\nsocket.socket.connect=refuse\nsocket.socket.connect_ex=refuse\nsocket.socket.sendto=refuse\nsocket.create_connection=refuse\n"
    checked([sys.executable,"-c",fence+SEED.replace('assert __version__ == "2.0.4"', f'assert __version__ == "{baseline}"')],cwd=source,env=env)
    return profile


def _windows_crash_events(executable, started):
    """Read bounded matching Windows CI events; never query an operator machine."""
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        return {"available": False, "reason": "not-windows-ci"}
    environment = dict(os.environ,
        COMMSPLAN_QUALIFY_EXECUTABLE_NAME=Path(executable).name,
        COMMSPLAN_QUALIFY_EVENT_SECONDS=str(min(600, int(time.monotonic() - started) + 5)))
    script = r"""
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$start = (Get-Date).AddSeconds(-[int]$env:COMMSPLAN_QUALIFY_EVENT_SECONDS)
$pattern = [regex]::Escape($env:COMMSPLAN_QUALIFY_EXECUTABLE_NAME)
try {
  $events = @(Get-WinEvent -FilterHashtable @{LogName='Application'; StartTime=$start; Id=1000,1001,1002} -MaxEvents 50 -ErrorAction Stop)
} catch {
  if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') { $events = @() } else { throw }
}
$events |
  Where-Object { $_.Message -match $pattern } | Select-Object -First 20 Id,ProviderName,Message,
    @{Name='time_created_utc';Expression={$_.TimeCreated.ToUniversalTime().ToString('o')}} |
  ConvertTo-Json -Depth 4
"""
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        if result.returncode != 0:
            return {"available": False, "query_returncode": result.returncode,
                    "events": [], "stderr": result.stderr[-6000:], "error": "event-query-failed"}
        events = json.loads(result.stdout) if result.stdout.strip() else []
        if isinstance(events, dict): events = [events]
        if not isinstance(events, list) or not all(isinstance(event, dict) for event in events):
            raise ValueError("Windows event query did not return event objects")
        return {"available": True, "query_returncode": result.returncode,
                "match_scope": "executable-name-candidates-not-causal-attribution",
                "events": events, "stderr": result.stderr[-6000:]}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return {"available": False, "error": str(error)}


def _macos_process_sample(proc, work, label):
    """Sample only this still-running isolated CI child, after its failure fence."""
    if sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true" or proc.poll() is not None:
        return {"available": False, "reason": "not-live-macos-ci-child"}
    path = work / (label + "-sample.log")
    try:
        result = subprocess.run(["/usr/bin/sample", str(proc.pid), "1", "10", "-file", str(path)],
                                capture_output=True, text=True, timeout=10)
        return {"available": result.returncode == 0 and path.is_file(), "returncode": result.returncode,
                "path": str(path), "stderr": result.stderr[-4000:]}
    except (OSError, subprocess.SubprocessError) as error:
        return {"available": False, "error": str(error)}


def _record_launch_failure(proc, executable, profile, work, label, *, reason, started):
    """Preserve the actual pre-cleanup exit state instead of calling it a timeout."""
    code = proc.poll()
    value = {"reason": reason, "pid": proc.pid, "returncode": code,
             "returncode_hex": None if code is None else f"0x{code & 0xffffffff:08x}",
             "elapsed_seconds": round(time.monotonic() - started, 3),
             "executable": str(executable), "profile": str(profile),
             "windows_crash_events": (_windows_crash_events(executable, started) if code is not None
                                      else {"available": False, "reason": "process-still-running"})}
    if code is None and sys.platform == "darwin" and os.environ.get("GITHUB_ACTIONS") == "true":
        value["macos_process_sample"] = _macos_process_sample(proc, work, label)
    path = work / (label + "-failure.json")
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return path


def _qualification_qpa_platform():
    if (sys.platform == "win32" and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("COMMSPLAN_CI_NATIVE_WINDOWS_QPA") == "1"):
        return "windows"
    return "offscreen"


def _verify_candidate_qt_runtime(proc, executable, profile, work, label):
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        return
    receipt = profile / "packaged-qt-runtime.json"
    try:
        value = json.loads(receipt.read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or type(value.get("pid")) is not int
                or any(not isinstance(value.get(key), str) or not value[key].strip()
                       for key in ("platform", "qt", "pyside", "qt_core"))):
            raise ValueError("Qt runtime receipt has an invalid schema")
        if value["pid"] != proc.pid or value["platform"] != _qualification_qpa_platform():
            raise ValueError("Qt runtime receipt does not match this process/backend")
        if not Path(value["qt_core"]).resolve().is_relative_to(Path(executable).parent.resolve()):
            raise ValueError("Qt binding loaded outside the installed candidate")
        constraints = (ROOT / "packaging/constraints/windows-x86_64.txt").read_text(encoding="utf-8")
        binding = re.search(r"(?m)^PySide6==([0-9.]+)$", constraints)
        if (binding is None or value["pyside"] != binding.group(1)
                or value["qt"] != ".".join(binding.group(1).split(".")[:3])):
            raise ValueError("Loaded Qt/bindings do not match the Windows runtime pin")
    except (OSError, ValueError) as error:
        raise RuntimeError("Candidate Qt runtime could not be verified: " + str(error)) from error
    (work / (label + "-qt-runtime.json")).write_text(json.dumps(value, indent=2), encoding="utf-8")


def _normal_close_windows_process(proc, profile, *, owner=None):
    """Close this native test process normally; never turn a forced stop into a pass."""
    import ctypes as C
    from ctypes import wintypes as W

    profile = Path(profile)
    lock = profile / "freqinout.lock"
    label = getattr(proc, "_qualification_label", f"process-{proc.pid}")
    receipt = profile.parent / (label + "-normal-close.json")
    facts = {"pid": proc.pid, "method": "WM_CLOSE to exact Popen PID windows",
             "forced": False, "normal_close_requested": False, "normal_startup_owner": owner is None,
             "expected_non_owner_probe": owner is not None, "passed": False}
    lock_before = lock.read_bytes() if lock.exists() else None
    try:
        if owner is not None:
            if owner.poll() is not None or lock_before is None or int(lock_before.splitlines()[0]) != owner.pid:
                raise RuntimeError("Expected lock contender has no live verified Popen owner")
            facts["lock_owner_pid"] = owner.pid
        else:
            if proc.poll() is not None:
                if proc.returncode != 0:
                    raise RuntimeError(f"Native process did not close normally: {proc.returncode}")
                raise RuntimeError("Native owner exited before a normal close request")
            if lock_before is None or int(lock_before.splitlines()[0]) != proc.pid:
                raise RuntimeError("Cannot verify this native process owns the profile lock")
        if proc.poll() is None:
            u = C.WinDLL("user32")
            u.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
            u.IsWindowVisible.argtypes = [W.HWND]
            u.GetWindowTextLengthW.argtypes = [W.HWND]
            u.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
            callback_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
            u.EnumWindows.argtypes = [callback_type, W.LPARAM]
            handles = []
            @callback_type
            def visit(hwnd, _):
                pid = W.DWORD()
                u.GetWindowThreadProcessId(hwnd, C.byref(pid))
                if pid.value == proc.pid and u.IsWindowVisible(hwnd) and u.GetWindowTextLengthW(hwnd):
                    handles.append(int(hwnd))
                return True
            deadline = time.monotonic() + 5
            while proc.poll() is None and not handles and time.monotonic() < deadline:
                u.EnumWindows(visit, 0)
                if not handles:
                    time.sleep(.05)
            if proc.poll() is None:
                if not handles:
                    raise RuntimeError("No native window for the owned process's normal close")
                facts["windows"] = handles
                for hwnd in handles:
                    if not u.PostMessageW(hwnd, 0x10, 0, 0):
                        raise RuntimeError("WM_CLOSE request failed")
                facts["normal_close_requested"] = True
                proc.wait(timeout=45)
        if owner is None and not facts["normal_close_requested"]:
            raise RuntimeError("Native owner exited before a normal close request")
        if not facts["normal_close_requested"]:
            facts["method"] = "Already-exited expected non-owner probe; no close request"
        facts["exit_code"] = proc.returncode
        if proc.returncode != 0:
            raise RuntimeError(f"Native process did not close normally: {proc.returncode}")
        if owner is None:
            if lock.exists():
                raise RuntimeError("Normally closed owner left its profile lock")
        elif owner.poll() is not None or not lock.exists() or lock.read_bytes() != lock_before:
            raise RuntimeError("Closing the refused contender disturbed its live owner's lock")
        facts["passed"] = True
    except BaseException as error:
        facts["error"] = str(error)
        facts["exit_code"] = proc.poll()
        raise
    finally:
        receipt.write_text(json.dumps(facts, indent=2) + "\n", encoding="utf-8")


def launch(executable, profile, work, label, *, expected=0, candidate=False):
    marker = profile/"packaged-smoke-test.ok"
    marker.unlink(missing_ok=True)
    runtime_receipt = profile / "packaged-qt-runtime.json"
    runtime_receipt.unlink(missing_ok=True)
    env = dict(os.environ,FREQINOUT_CONFIG_DIR=str(profile),FREQINOUT_ALLOW_EXTERNAL_RUNTIME_ENV="1",QT_QPA_PLATFORM=_qualification_qpa_platform(),FREQINOUT_HARD_EXIT="0")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        env["COMMSPLAN_CI_FAULT_TRACE"] = "1"
    output = work/(label+".log")
    with output.open("wb") as handle:
        proc = subprocess.Popen([str(executable),"--smoke-test"],env=env,stdout=handle,stderr=subprocess.STDOUT)
        proc._qualification_label = label
        started = time.monotonic()
        deadline = started+120
        def fail(reason, detail):
            receipt = _record_launch_failure(proc, executable, profile, work, label, reason=reason, started=started)
            raise RuntimeError(f"{label}: {detail}; exit={proc.poll()}; see {output} and {receipt}")
        try:
            while proc.poll() is None and not marker.exists() and time.monotonic()<deadline:
                time.sleep(.1)
            if expected:
                try:
                    proc.wait(timeout=max(1,deadline-time.monotonic()))
                except subprocess.TimeoutExpired:
                    fail("readiness-timeout", f"expected refusal {expected} did not finish")
                if proc.returncode != expected or marker.exists():
                    fail("unexpected-exit", f"expected refusal {expected}, got {proc.returncode}")
            elif not marker.exists():
                if proc.poll() is None:
                    fail("readiness-timeout", "application did not report readiness within 120 seconds")
                fail("exited-before-ready", "application exited before reporting readiness")
            elif sys.platform != "win32":
                try:
                    code = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    fail("shutdown-failure", "application did not shut down after readiness")
                if code != 0: fail("shutdown-failure", "application failed shutdown after readiness")
            if candidate:
                try:
                    _verify_candidate_qt_runtime(proc, executable, profile, work, label)
                except RuntimeError as error:
                    fail("qt-runtime-unverified", str(error))
        finally:
            if _qualification_qpa_platform() == "windows":
                if not expected and marker.exists():
                    _normal_close_windows_process(proc, profile)
                elif proc.poll() is None:
                    # A readiness/refusal failure stays failed, even if its owner closes normally.
                    stop_test_process(proc, profile)
                elif (profile/"freqinout.lock").exists() and int((profile/"freqinout.lock").read_text().splitlines()[0]) == proc.pid:
                    raise RuntimeError("Refused native process left its own profile lock")
            elif proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=15)
                except subprocess.TimeoutExpired: proc.kill();proc.wait(timeout=15)
    if _qualification_qpa_platform() == "windows":
        return  # Native close/refusal checks own their locks; no manual unlock.
    # Legacy offscreen Windows startup checks stop the process; this is not shutdown evidence.
    lock = profile/"freqinout.lock"
    if lock.exists():
        try: pid=int(lock.read_text().splitlines()[0])
        except (ValueError,IndexError): raise RuntimeError("Malformed test lock")
        if pid != proc.pid: raise RuntimeError("Unexpected test lock owner")
        lock.unlink()


def verify_historical_asset(filename, expected, asset_id, *, baseline="2.0.4"):
    selected = BASELINES[baseline]
    def api(url):
        request = urllib.request.Request(url, headers={"Accept":"application/vnd.github+json", "User-Agent":"CommsPlan-native-qualification"})
        token = os.environ.get("GH_TOKEN")
        if token: request.add_header("Authorization", "Bearer "+token)
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    repo = api("https://api.github.com/repos/N1MAG/CommsPlan")
    if repo.get("id") != REPOSITORY_ID: raise RuntimeError("Historical repository identity changed")
    release = api(f"https://api.github.com/repos/N1MAG/CommsPlan/releases/{selected['release_id']}")
    if release.get("id") != selected["release_id"] or release.get("tag_name") != "v"+baseline:
        raise RuntimeError("Historical release identity changed")
    asset = next((a for a in release.get("assets", []) if a.get("id") == asset_id), None)
    if not asset or asset.get("name") != filename or asset.get("size") != selected["sizes"][asset_id] or asset.get("digest") != "sha256:"+expected:
        raise RuntimeError("Historical release asset identity/digest changed")
    return asset["browser_download_url"]


def download_historical(url, target, expected_size):
    with urllib.request.urlopen(url, timeout=60) as source, target.open("wb") as destination:
        remaining = expected_size
        while remaining:
            chunk = source.read(min(1024*1024, remaining))
            if not chunk: raise RuntimeError("Historical package download was truncated")
            destination.write(chunk)
            remaining -= len(chunk)
        if source.read(1): raise RuntimeError("Historical package exceeds pinned size")


def stop_test_process(proc, profile, *, owner=None):
    if _qualification_qpa_platform() == "windows":
        _normal_close_windows_process(proc, profile, owner=owner)
        return
    if proc.poll() is None:
        proc.terminate()
        try: proc.wait(timeout=15)
        except subprocess.TimeoutExpired: proc.kill();proc.wait(timeout=15)
    lock = profile/"freqinout.lock"
    if lock.exists() and int(lock.read_text().splitlines()[0]) == proc.pid:
        lock.unlink()


def active_application(executable, profile, work, label, *, candidate=False):
    started = time.monotonic()
    (profile / "packaged-qt-runtime.json").unlink(missing_ok=True)
    offsets = {
        path: path.stat().st_size if path.exists() else 0
        for path in (profile/"commsplan.log", profile/"freqinout.log")
    }
    env = dict(os.environ,FREQINOUT_CONFIG_DIR=str(profile),FREQINOUT_ALLOW_EXTERNAL_RUNTIME_ENV="1",QT_QPA_PLATFORM=_qualification_qpa_platform(),FREQINOUT_HARD_EXIT="0",FREQINOUT_PERF_METRICS="1")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        env["COMMSPLAN_CI_FAULT_TRACE"] = "1"
        env["COMMSPLAN_CI_ACTIVE_FAULT_TRACE"] = "1"
    output = (work/(label+".log")).open("wb")
    try:
        proc = subprocess.Popen([str(executable)],env=env,stdout=output,stderr=subprocess.STDOUT)
        proc._qualification_label = label
    except BaseException:
        output.close()
        raise
    try:
        output.close()
        deadline = time.monotonic()+120
        while proc.poll() is None and time.monotonic()<deadline:
            if any(path.exists() and b" started." in path.read_bytes()[offset:] for path, offset in offsets.items()):
                if int((profile/"freqinout.lock").read_text().splitlines()[0]) != proc.pid:
                    raise RuntimeError("Active test application did not own its profile lock")
                if candidate:
                    _verify_candidate_qt_runtime(proc, executable, profile, work, label)
                return proc, env
            time.sleep(.1)
        raise RuntimeError("Active application readiness failed: "+label)
    except BaseException:
        try:
            _record_launch_failure(proc, executable, profile, work, label,
                                   reason="active-application-not-ready", started=started)
        except Exception as diagnostic_error:
            print(f"Active qualification diagnostic unavailable: {diagnostic_error}", file=sys.stderr)
        finally:
            stop_test_process(proc,profile)
        raise


def check_running_refusal(executable, package, profile, work, baseline, *, uninstall=False, candidate=False):
    if sys.platform == "darwin": return  # Manual DMG procedure is separately governed.
    started = time.monotonic()
    label = "active-"+("uninstall" if uninstall else executable.name)
    installed_root = executable.parent if sys.platform == "win32" else Path("/opt/freqinout/FreqInOut")
    # Disk verification must not consume the live-process probe's lifetime.
    # A historical app can exit while its large runtime tree is being hashed.
    installed = hashes(installed_root)
    if sys.platform == "win32":
        native_log = work/("running-"+("uninstaller" if uninstall else "installer")+"-refusal.log")
        # Keep the earlier probe, but never accept its log as this invocation's proof.
        for path in (native_log, work/(label+"-refusal-result.json")):
            if path.exists():
                index = 1
                while path.with_name(path.stem+f"-previous-{index}"+path.suffix).exists():
                    index += 1
                path.rename(path.with_name(path.stem+f"-previous-{index}"+path.suffix))
        arguments = [executable.parent/"unins000.exe" if uninstall else package,
                     "/VERYSILENT","/SUPPRESSMSGBOXES","/NORESTART",
                     *([] if uninstall else [f"/DIR={executable.parent}"]),f"/LOG={native_log}"]
    else:
        arguments = ["sudo","apt-get","remove","--yes","freqinout"] if uninstall else ["sudo","apt-get","install","--reinstall","--yes",package]
    proc, _ = active_application(executable,profile,work,label,candidate=candidate)
    try:
        before_code = proc.poll()  # The original Popen handle identifies this process instance.
        if before_code is not None:
            (work/(label+"-refusal-result.json")).write_text(json.dumps({
                "operation": "uninstall" if uninstall else "install", "package_invoked": False,
                "package_returncode": None, "application_pid": proc.pid,
                "application_returncode": before_code,
                "application_returncode_hex": f"0x{before_code & 0xffffffff:08x}",
            }, indent=2), encoding="utf-8")
            _record_launch_failure(proc, executable, profile, work, label,
                                   reason="running-station-precondition-failed", started=started)
            raise RuntimeError("Running station exited before package operation; package was not invoked")
        operation_started = time.time()
        result = subprocess.run([str(a) for a in arguments],timeout=180)
        app_code = proc.poll()
        (work/(label+"-refusal-result.json")).write_text(json.dumps({
            "operation": "uninstall" if uninstall else "install", "package_invoked": True,
            "operation_started_epoch": operation_started, "operation_finished_epoch": time.time(),
            "package_returncode": result.returncode,
            "application_pid": proc.pid, "application_returncode": app_code,
            "application_returncode_hex": None if app_code is None else f"0x{app_code & 0xffffffff:08x}",
        }, indent=2), encoding="utf-8")
        if result.returncode == 0 or app_code is not None:
            _record_launch_failure(proc, executable, profile, work, label,
                                   reason="running-station-refusal-failed", started=started)
            raise RuntimeError("Package operation did not refuse the running station")
    finally: stop_test_process(proc,profile)
    # No unrelated idle lifetime is imposed while checking the refused operation.
    if sys.platform == "win32":
        text = native_log.read_text(errors="replace")
        reason = "Close FreqInOut and CommsPlan before changing this installation"
        phase = "InitializeUninstall returned False; aborting" if uninstall else "PrepareToInstall failed: "+reason
        if reason not in text or phase not in text or result.returncode != (1 if uninstall else 7):
            raise RuntimeError("Package failure did not prove the running-station guard")
    if hashes(installed_root) != installed or snapshot(profile,baseline) != baseline:
        raise RuntimeError("Refused package operation changed binaries or station rows")


def check_shared_lock(first, second, pristine, work, label, *, first_is_candidate=False, second_is_candidate=False):
    profile = work/label
    shutil.copytree(pristine,profile,ignore=shutil.ignore_patterns("backups","freqinout.lock","packaged-smoke-test.ok",".commsplan-packaged-startup.json"))
    before = snapshot(profile)
    owner, env = active_application(first,profile,work,label+"-owner",candidate=first_is_candidate)
    contender = None
    try:
        perf = profile/"perf_metrics.log"
        offset = perf.stat().st_size if perf.exists() else 0
        with (work/(label+"-contender.log")).open("wb") as handle:
            contender = subprocess.Popen([str(second),"--smoke-test"],env=env,stdout=handle,stderr=subprocess.STDOUT)
            contender._qualification_label = label+"-contender"
        deadline=time.monotonic()+120
        while time.monotonic()<deadline:
            if perf.exists() and b"startup.single_instance_lock" in perf.read_bytes()[offset:]: break
            if contender.poll() is not None: raise RuntimeError("Lock contender exited before lock-check evidence")
            time.sleep(.1)
        else: raise RuntimeError("Lock contender did not reach the lock check")
        if int((profile/"freqinout.lock").read_text().splitlines()[0]) != owner.pid or (profile/"packaged-smoke-test.ok").exists():
            raise RuntimeError("Concurrent old/new applications gained profile control")
        if snapshot(profile,before) != before: raise RuntimeError("Concurrent launch changed protected station rows")
        if second_is_candidate:
            _verify_candidate_qt_runtime(contender, second, profile, work, label+"-contender")
    finally:
        try:
            if contender is not None: stop_test_process(contender,profile,owner=owner)
        finally:
            stop_test_process(owner,profile)


def _record_windows_runtime_identity(executable, work, label, *, reference_root=None):
    """Require every installed payload byte to match the just-built frozen tree."""
    reference = Path(reference_root) if reference_root is not None else ROOT / "dist/CommsPlan"
    expected = hashes(reference)
    if "CommsPlan.exe" not in expected:
        raise RuntimeError("Built Windows reference payload is missing")
    expected["FreqInOut.exe"] = expected["CommsPlan.exe"]
    installed = hashes(Path(executable).parent)
    missing = sorted(set(expected) - set(installed))
    different = sorted(name for name in expected.keys() & installed.keys() if expected[name] != installed[name])
    extra = sorted(set(installed) - set(expected))
    unexpected_extra = [name for name in extra if name not in {"CommsPlan.ico", "FreqInOut.ico"}
                        and not re.fullmatch(r"unins[0-9]{3}\.(exe|dat|msg)", name, re.IGNORECASE)]
    value = {name: installed.get(name) for name in expected}
    report = {"expected": expected, "installed": value, "missing": missing, "different": different,
              "extra": extra, "unexpected_extra": unexpected_extra}
    (work / (label + "-runtime-identity.json")).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if missing or different or unexpected_extra:
        raise RuntimeError("Installed Windows payload differs from the built reference: " + ", ".join(missing + different + unexpected_extra))
    return value


def install_package(package, work, *, old=False, baseline="2.0.4"):
    product = BASELINES[baseline]["product"] if old else "CommsPlan"
    if sys.platform == "win32":
        appdir = work/"Installed"
        index = 1
        install_log = work / f"install-{index}-{product}.log"
        while install_log.exists():
            index += 1
            install_log = work / f"install-{index}-{product}.log"
        checked([package,"/VERYSILENT","/SUPPRESSMSGBOXES","/NORESTART",f"/DIR={appdir}",f"/LOG={install_log}"])
        return appdir/(product+".exe")
    if sys.platform.startswith("linux"):
        checked(["sudo","apt-get","install","--yes","--allow-downgrades",package])
        return Path("/usr/bin/freqinout" if product == "FreqInOut" else "/usr/bin/commsplan")
    mount = work/("old-volume" if old else "new-volume")
    mount.mkdir(exist_ok=True)
    appname = product+".app"
    applications = work/"Applications"
    applications.mkdir(exist_ok=True)
    other = applications/("CommsPlan.app" if product == "FreqInOut" else "FreqInOut.app")
    if other.exists():
        index = 1
        retained = work/("retained-"+other.name)
        while retained.exists():
            index += 1
            retained = work/(f"retained-{index}-"+other.name)
        other.rename(retained)
    app = applications/appname
    checked(["hdiutil","attach","-quiet","-nobrowse","-readonly","-mountpoint",mount,package])
    try:
        if app.exists(): shutil.rmtree(app)
        checked(["ditto",mount/appname,app])
    finally: checked(["hdiutil","detach","-quiet",mount])
    return app/"Contents/MacOS"/app.stem


def qualify(package, workspace, *, allow_local_macos=False, baseline="2.0.4"):
    if os.environ.get("GITHUB_ACTIONS") != "true" and not (sys.platform == "darwin" and allow_local_macos):
        raise RuntimeError("Native package qualification is CI-only; it must never change an operator installation")
    package = Path(package).resolve(strict=True)
    work = Path(workspace).resolve()
    work.mkdir(parents=True,exist_ok=False)
    key = "windows" if sys.platform == "win32" else ("linux" if sys.platform.startswith("linux") else "macos-"+platform.machine().lower())
    selected = BASELINES[baseline]
    filename,expected,asset_id = selected["pins"][key]
    historical = work/filename
    url = verify_historical_asset(filename,expected,asset_id,baseline=baseline)
    download_historical(url,historical,selected["sizes"][asset_id])
    if digest(historical) != expected: raise RuntimeError("Historical package SHA-256 mismatch")
    profile = seed_profile(work,baseline=baseline)
    before_rows = snapshot(profile)
    old = install_package(historical,work,old=True,baseline=baseline)
    launch(old,profile,work,"old-"+baseline+"-baseline")
    if snapshot(profile,before_rows) != before_rows: raise RuntimeError("Historical baseline changed synthetic station data")
    pristine = work/"pre-upgrade-profile"
    shutil.copytree(profile,pristine,ignore=shutil.ignore_patterns("backups","freqinout.lock","packaged-smoke-test.ok",".commsplan-packaged-startup.json"))
    if sys.platform != "darwin":
        old_root = old.parent if sys.platform == "win32" else Path("/opt/freqinout/FreqInOut")
        retained = work/"retained-old-runtime"
        shutil.copytree(old_root,retained,symlinks=True)
        old_copy = retained/(selected["product"]+(".exe" if sys.platform == "win32" else ""))
        retained_identity = hashes(retained) if sys.platform == "win32" else None
    else:
        retained = work/"retained-old-runtime.app"
        shutil.copytree(old.parents[2],retained,symlinks=True)
        old_copy = retained/"Contents/MacOS"/selected["product"]
    check_running_refusal(old,package,profile,work,before_rows)
    before = hashes(profile/"config")
    message = (profile/"messages/retained-message.txt").read_bytes()
    candidate = install_package(package,work)
    candidate_identity = (_record_windows_runtime_identity(candidate, work, "candidate-initial")
                          if sys.platform == "win32" else None)
    launch(candidate,profile,work,"candidate-upgrade",candidate=True)
    receipt = json.loads((profile/".commsplan-packaged-startup.json").read_text())
    backup = Path(receipt["backup"])
    if receipt["state"] != "verified-backup" or receipt["version"] != validated_version(ROOT) or hashes(backup/"config") != before:
        raise RuntimeError("Packaged backup did not capture exact pre-schema config bytes")
    if snapshot(profile,before_rows) != before_rows: raise RuntimeError("Upgrade changed protected station rows")
    check_shared_lock(old_copy,candidate,pristine,work,"lock-old-first",second_is_candidate=True)
    check_shared_lock(candidate,old_copy,pristine,work,"lock-new-first",first_is_candidate=True)
    check_running_refusal(candidate,package,profile,work,before_rows,candidate=True)
    launch(candidate,profile,work,"candidate-repeat",candidate=True)
    if json.loads((profile/".commsplan-packaged-startup.json").read_text()) != receipt:
        raise RuntimeError("Repeat startup did not reuse the verified backup")
    if (profile/"messages/retained-message.txt").read_bytes() != message: raise RuntimeError("Upgrade changed retained message")
    for scenario in ("corrupt", "partial"):
        damaged = work/scenario
        shutil.copytree(profile,damaged,ignore=shutil.ignore_patterns("backups","freqinout.lock","packaged-smoke-test.ok",".commsplan-packaged-startup.json"))
        if scenario == "corrupt": (damaged/"config/freqinout.db").write_bytes(b"invalid database")
        else: (damaged/"config/freqinout_nets.db").unlink()
        unchanged = hashes(damaged/"config")
        launch(candidate,damaged,work,scenario+"-refusal",expected=2,candidate=True)
        if hashes(damaged/"config") != unchanged: raise RuntimeError("Refused profile was changed")
    restored = work/"restored-station"
    shutil.copytree(profile,restored,ignore=shutil.ignore_patterns("config","backups","freqinout.lock","packaged-smoke-test.ok",".commsplan-packaged-startup.json"))
    shutil.copytree(backup/"config",restored/"config")
    if hashes(restored/"config") != before: raise RuntimeError("Cold restore did not retain backup bytes")
    # Windows rollback follows the documented retained-folder route. Overlaying
    # an old installer can retain newer DLLs and is not an exact old runtime.
    if sys.platform == "win32":
        if hashes(retained) != retained_identity:
            raise RuntimeError("Retained historical Windows runtime changed before rollback")
        (work/"rollback-retained-runtime.json").write_text(json.dumps(retained_identity, indent=2), encoding="utf-8")
        rollback = old_copy
    else:
        rollback = install_package(historical,work,old=True,baseline=baseline)
    launch(rollback,restored,work,"old-"+baseline+"-rollback")
    if snapshot(restored,before_rows) != before_rows: raise RuntimeError("Old executable rollback changed station rows")
    # Reinstall the candidate to exercise a real package uninstall after rollback.
    candidate = install_package(package,work)
    if candidate_identity is not None:
        reinstalled_identity = _record_windows_runtime_identity(candidate, work, "candidate-reinstalled")
        if reinstalled_identity != candidate_identity:
            raise RuntimeError("Windows reinstall changed candidate runtime payload; inspect runtime-identity and install logs")
    launch(candidate,profile,work,"candidate-after-rollback",candidate=True)
    check_running_refusal(candidate,package,profile,work,before_rows,uninstall=True,candidate=True)
    if sys.platform == "win32":
        checked([candidate.parent/"unins000.exe","/VERYSILENT","/SUPPRESSMSGBOXES","/NORESTART"])
    elif sys.platform.startswith("linux"):
        checked(["sudo","apt-get","remove","--yes","freqinout"])
    else:
        shutil.rmtree(work/"Applications/CommsPlan.app")
    if (profile/"messages/retained-message.txt").read_bytes() != message: raise RuntimeError("Uninstall changed profile message")
    if snapshot(profile,before_rows) != before_rows: raise RuntimeError("Uninstall changed station databases")
    result = {"status":"passed","qt_platform_request":_qualification_qpa_platform(),"baseline_version":baseline,"historical_commit":selected["commit"],"historical_asset_id":asset_id,"historical_sha256":expected,"candidate_sha256":digest(package),"platform":key,"protected_rows":{k:len(v[1]) for k,v in before_rows.items()},"backup":str(backup),"scope":"disposable synthetic native install, populated upgrade/reopen, corrupt/partial refusal, backup restore/old executable rollback, uninstall preservation; no hardware or live credentials"}
    shutil.copy2(backup/"manifest.json",work/"backup-manifest.json")
    (work/"protected-snapshot.json").write_text(json.dumps(before_rows,indent=2)+"\n")
    (work/"result.json").write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result,indent=2))
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package",type=Path,required=True)
    parser.add_argument("--workspace",type=Path,required=True)
    parser.add_argument("--allow-local-macos",action="store_true")
    parser.add_argument("--baseline", choices=tuple(BASELINES), action="append",
                        help="Repeat to select baselines; default qualifies both releases.")
    args=parser.parse_args()
    for baseline in args.baseline or BASELINES:
        qualify(args.package,args.workspace/baseline,
                allow_local_macos=args.allow_local_macos,baseline=baseline)

if __name__ == "__main__": main()
