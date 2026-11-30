"""When a finished result goes into the project on its own, as chosen under the console's input box.

Kept in <data>/apply_setting.json (next to the database, so a demo or test data set has its own). It wins over
config.yaml `autonomy.auto_apply`, which stays the default until the person picks one in the console. Only new tasks
read it: a task keeps the choice it started with (core/mission.py stores it on the task).

    {"auto_apply": "on_pass"}      # on_pass | on_done | off
"""
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Optional

CHOICES = ("on_pass", "on_done", "off")
LOCK = threading.Lock()


def _path() -> Path:
    from core.db_path import get_db_path
    return get_db_path().parent / "apply_setting.json"


def normal(value) -> Optional[str]:
    """A known choice, or None (an unknown word never turns into applying on its own)."""
    return _norm(value)


def _norm(value) -> Optional[str]:
    if value is False:                       # YAML reads a bare `off` as false
        return "off"
    return value if value in CHOICES else None


def saved() -> Optional[str]:
    """The console's choice, or None when none was made (or the file cannot be read)."""
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _norm(data.get("auto_apply")) if isinstance(data, dict) else None


def current(config: Optional[dict]) -> str:
    """What a new task uses: the console's choice, else config.yaml's, else on_pass."""
    from core import autopilot
    return saved() or _norm(autopilot.setting(config, "auto_apply", "on_pass")) or "on_pass"


def save(choice: str) -> str:
    if choice not in CHOICES:
        raise ValueError("auto_apply must be one of " + ", ".join(CHOICES))
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with LOCK:                               # the console server answers each request on its own thread
        fd, tmp = tempfile.mkstemp(prefix="apply_setting.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"auto_apply": choice}, f, indent=2)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return choice


def forget() -> None:
    """Back to config.yaml's value."""
    with LOCK:
        try:
            _path().unlink()
        except FileNotFoundError:
            pass
