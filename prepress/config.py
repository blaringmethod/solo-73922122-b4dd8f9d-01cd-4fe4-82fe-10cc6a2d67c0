"""Configuration loaded from environment variables.

The same settings object is used by the API process, the standalone
reproduction sample and the strace target so that all three exercise the exact
same watcher/publisher code paths.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_REPORT_REL = Path("data") / "reports" / "current.json"

# Watcher strategies:
#   legacy    - the original buggy monitor: inotify watch pinned to the inode
#               of the formal file at startup; never re-added after atomic
#               replacement (reproduces 替换后停印漏报).
#   dir-watch - fixed monitor: watch the parent directory for MOVED_TO/CREATE
#               of the target name plus an immediate reconcile on start.
#   poll      - replacement-safe polling of (st_dev, st_ino, mtime, size);
#               used as a fallback when inotify is unavailable.
VALID_MODES = ("legacy", "dir-watch", "poll")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    report_file: Path
    watcher_mode: str = "legacy"
    poll_interval_ms: int = 25
    host: str = "0.0.0.0"
    port: int = 8000
    allow_admin_reset: bool = False
    # How long a watcher thread is allowed to drain during a hot swap.
    watcher_stop_timeout_s: float = 2.0

    @classmethod
    def from_env(cls) -> "Settings":
        report_file = Path(os.environ.get("REPORT_FILE", str(DEFAULT_REPORT_REL)))
        mode = os.environ.get("WATCHER_MODE", "legacy").strip().lower()
        if mode not in VALID_MODES:
            mode = "legacy"
        return cls(
            report_file=report_file,
            watcher_mode=mode,
            poll_interval_ms=max(1, _env_int("POLL_INTERVAL_MS", 25)),
            host=os.environ.get("API_HOST", "0.0.0.0"),
            port=_env_int("API_PORT", 8000),
            allow_admin_reset=_env_bool("ALLOW_ADMIN_RESET", False),
        )
