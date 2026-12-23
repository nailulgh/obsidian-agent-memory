"""Hardware-bound local device identity and Hybrid Logical Clock (HLC, Kulkarni et al. 2014)."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import socket
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any


CONFIG_DIR = Path.home() / ".config" / "obsidian-agent-memory"
CONFIG_FILE = CONFIG_DIR / "config.json"

_HLC_RE = re.compile(r"^(\d{13})-([0-9a-fA-F]+)-(.+)$")


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return slug or "device"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def get_hardware_fingerprint() -> str:
    """Return a stable 12-char SHA-256 fingerprint bound to the local OS installation."""
    raw = ""
    for candidate in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        p = Path(candidate)
        if p.is_file():
            try:
                text = p.read_text(encoding="utf-8").strip()
                if text:
                    raw = text
                    break
            except OSError:
                continue
    if not raw:
        raw = f"{uuid.getnode()}:{socket.gethostname()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def ensure_device_identity(
    config_path: Path | None = None,
    *,
    set_id: str | None = None,
    set_role: str | None = None,
    hardware_fp_override: str | None = None,
    persist: bool = True,
) -> dict[str, str]:
    """Load/persist local device identity with cloned-config hardware guard."""
    cfg_path = config_path or CONFIG_FILE
    cfg = _load_json(cfg_path)
    hw_fp = hardware_fp_override or get_hardware_fingerprint()
    env_id = os.environ.get("OBSIDIAN_DEVICE_ID")
    env_role = os.environ.get("OBSIDIAN_DEVICE_ROLE")

    stored_id = str(cfg.get("device_id") or "").strip()
    stored_role = str(cfg.get("device_role") or "").strip()
    stored_fp = str(cfg.get("hardware_fingerprint") or "").strip()

    changed = False
    forked = False

    if set_id is not None:
        device_id = _slugify(set_id)
        changed = True
    elif env_id and config_path is None:
        device_id = _slugify(env_id)
    elif stored_fp and stored_fp != hw_fp:
        # Cloned config guard: refuse to reuse another machine's single-writer stream.
        host_slug = _slugify(socket.gethostname())
        device_id = f"{host_slug}-{hw_fp[:6]}"
        changed = True
        forked = True
    elif stored_id:
        device_id = _slugify(stored_id)
        if not stored_fp:
            changed = True
    else:
        device_id = _slugify(socket.gethostname())
        changed = True

    if set_role is not None:
        device_role = set_role.strip() or "workstation"
        changed = True
    elif env_role and config_path is None:
        device_role = env_role.strip() or "workstation"
    elif stored_role:
        device_role = stored_role
    else:
        device_role = "workstation"
        changed = True

    if persist and (changed or stored_fp != hw_fp):
        if not (env_id and config_path is None and set_id is None):
            cfg["device_id"] = device_id
            cfg["device_role"] = device_role
            cfg["hardware_fingerprint"] = hw_fp
            _atomic_write(cfg_path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")

    result = {
        "device_id": device_id,
        "device_role": device_role,
        "hardware_fingerprint": hw_fp,
    }
    if forked:
        result["cloned_config_forked"] = "true"
        result["previous_device_id"] = stored_id
    return result


def parse_hlc(hlc: str | None) -> tuple[int, int, str]:
    if not hlc:
        return (0, 0, "")
    match = _HLC_RE.match(hlc.strip())
    if not match:
        return (0, 0, "")
    return (int(match.group(1)), int(match.group(2), 16), match.group(3))


def format_hlc(wall_ms: int, logical: int, device_id: str) -> str:
    safe_ms = max(0, int(wall_ms))
    safe_logical = max(0, int(logical))
    return f"{safe_ms:013d}-{safe_logical:04x}-{_slugify(device_id)}"


def hlc_tick(last_hlc: str | None, device_id: str, now_ms: int | None = None) -> str:
    """Advance Hybrid Logical Clock monotonically even under backward wall-clock skew."""
    phys = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    last_ms, last_cnt, _ = parse_hlc(last_hlc)
    if phys > last_ms:
        return format_hlc(phys, 0, device_id)
    return format_hlc(last_ms, last_cnt + 1, device_id)


def hlc_max(hlcs: list[str]) -> str:
    best = ""
    best_key = (-1, -1, "")
    for item in hlcs:
        if not item:
            continue
        key = parse_hlc(item)
        if key > best_key:
            best_key = key
            best = item
    return best


def hlc_to_iso_utc(hlc: str | None) -> str:
    wall_ms, _, _ = parse_hlc(hlc)
    if wall_ms <= 0:
        return ""
    dt = _dt.datetime.fromtimestamp(wall_ms / 1000.0, tz=_dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def hlc_to_date(hlc: str | None) -> str:
    wall_ms, _, _ = parse_hlc(hlc)
    if wall_ms <= 0:
        return ""
    dt = _dt.datetime.fromtimestamp(wall_ms / 1000.0, tz=_dt.timezone.utc)
    return dt.strftime("%Y-%m-%d")


def hlc_month(hlc: str | None) -> str:
    wall_ms, _, _ = parse_hlc(hlc)
    if wall_ms <= 0:
        return _dt.datetime.now(tz=_dt.timezone.utc).strftime("%Y-%m")
    dt = _dt.datetime.fromtimestamp(wall_ms / 1000.0, tz=_dt.timezone.utc)
    return dt.strftime("%Y-%m")
