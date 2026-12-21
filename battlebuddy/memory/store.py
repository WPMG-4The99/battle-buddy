"""Local JSON memory. Lives on disk. No account. No cloud."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def default_home() -> Path:
    """Directory for on-disk state. Override with BATTLEBUDDY_HOME."""
    raw = os.environ.get("BATTLEBUDDY_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".battlebuddy"


def quarantine_file(path: Path) -> Path | None:
    """Move a damaged file aside so the next save cannot wipe it."""
    if not path.is_file():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = path.with_name(f"{path.name}.corrupt-{stamp}")
    suffix = 1
    while dest.exists():
        dest = path.with_name(f"{path.name}.corrupt-{stamp}-{suffix}")
        suffix += 1
    try:
        path.replace(dest)
    except OSError:
        return None
    return dest


def atomic_write_text(path: Path, payload: str) -> None:
    """Write via a unique temp file, then replace. Retry a locked destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(payload, encoding="utf-8")
    last_error: OSError | None = None
    for attempt in range(6):
        try:
            tmp.replace(path)
            return
        except OSError as exc:
            last_error = exc
            time.sleep(0.04 * (attempt + 1))
    try:
        tmp.unlink()
    except OSError:
        pass
    if last_error is not None:
        raise last_error
    raise OSError(f"Could not replace {path}")


class MemoryStore:
    """Atomic JSON file. Default path: ~/.battlebuddy/memory.json."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else default_home() / "memory.json"
        self.recovered_from: Path | None = None
        self._thread_lock = threading.RLock()
        self._lock_depth = 0
        self._lock_fh: Any = None

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the store across a read-modify-write. Reentrant on one thread."""
        with self._thread_lock:
            if self._lock_depth == 0:
                self._acquire_file_lock()
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
                if self._lock_depth == 0:
                    self._release_file_lock()

    def load(self) -> dict[str, Any]:
        with self.exclusive():
            return self._load_unlocked()

    def save(self, data: dict[str, Any]) -> None:
        with self.exclusive():
            self._save_unlocked(data)

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"reminders": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            self.recovered_from = quarantine_file(self.path)
            return {"reminders": []}
        if not isinstance(raw, dict):
            self.recovered_from = quarantine_file(self.path)
            return {"reminders": []}
        reminders = raw.get("reminders", [])
        if not isinstance(reminders, list):
            reminders = []
        return {"reminders": reminders}

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        atomic_write_text(self.path, payload)

    def _acquire_file_lock(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        handle = open(lock_path, "a+b")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except Exception:
            handle.close()
            raise
        self._lock_fh = handle

    def _release_file_lock(self) -> None:
        handle = self._lock_fh
        self._lock_fh = None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            handle.close()
        except OSError:
            pass
