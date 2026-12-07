"""
Shared helpers for locating user-writable config/data directories.
"""
from __future__ import annotations

import os
import json
import sys
import tempfile
from pathlib import Path

from freqinout.core.product_identity import STORAGE_NAME


APP_NAME = STORAGE_NAME


def _check_profile_copy(root: Path) -> None:
    if (root / ".commsplan-copy-incomplete").exists():
        raise RuntimeError("CommsPlan profile copy is incomplete. Use the original profile; do not activate this copy.")


def get_legacy_station_state_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or Path.home()) / APP_NAME
    return Path.home() / f".{APP_NAME.lower()}"


def get_station_state_dir() -> Path:
    """Return the station-wide state directory independent of profile overrides."""
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or Path.home()) / "CommsPlan"
    return Path.home() / ".commsplan"


def prepare_station_state_dir() -> Path:
    """Transfer safety state before worker-owned station services start."""
    from freqinout.core.station_state_migration import prepare_station_safety_state

    target = get_station_state_dir()
    prepare_station_safety_state(get_legacy_station_state_dir(), target)
    return target


def get_config_dir() -> Path:
    """
    Return a user-writable config directory.
    Priority:
      1) FREQINOUT_CONFIG_DIR env var (user override)
      2) Source checkout's verified install receipt, when present
      3) Windows: LOCALAPPDATA/APPDATA/FreqInOut
         Others: ~/.freqinout
      4) CWD/freqinout_config (fallback if creation fails)
    """
    env_cfg = os.environ.get("FREQINOUT_CONFIG_DIR")
    if env_cfg:
        selected = Path(env_cfg)
        _check_profile_copy(selected)
        return selected

    # Match the source installer/launchers. A maintenance process may not inherit
    # the desktop launcher's environment; it must not silently reopen the old
    # profile and put backups there after an explicit profile move.
    if not getattr(sys, "frozen", False):
        receipt = Path(__file__).resolve().parents[2] / ".freqinout-install-verified.json"
        if receipt.exists() or receipt.is_symlink():
            try:
                root = json.loads(receipt.read_text(encoding="utf-8")).get("profile_root")
                if not isinstance(root, str) or not Path(root).is_absolute():
                    raise ValueError("profile_root must be an absolute path")
                selected = Path(root)
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                raise RuntimeError(
                    "Cannot read the remembered CommsPlan profile; set FREQINOUT_CONFIG_DIR explicitly."
                ) from exc
            _check_profile_copy(selected)
            return selected

    # Existing installations without an explicit profile keep their legacy root.
    base = get_legacy_station_state_dir()

    _check_profile_copy(base)
    try:
        base.mkdir(parents=True, exist_ok=True)
        return base
    except Exception:
        fallback = Path.cwd() / "freqinout_config"
        _check_profile_copy(fallback)
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def get_fldigi_checkin_dir() -> Path:
    """
    Return the default FLDigi check-in directory under the OS temp folder.
    """
    return Path(tempfile.gettempdir()) / APP_NAME / "fldigi"
