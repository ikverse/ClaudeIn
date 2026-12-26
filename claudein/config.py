"""Where ClaudeIn keeps its files, and its settings (settings.json)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

VERSION = "1.4.2"

#: What /hello says as "app". Today's phones only accept this name (plan 4.2).
HELLO_APP = "Signal Lab analyst host"
MAX_WORKERS = 10  # the most runs at once the owner can pick
PROTOCOL = 2  # 2: pictures in the question, answers in a set shape, the feature list (today's phones don't read it)


def home() -> Path:
    """%USERPROFILE%\\.claudein, or CLAUDEIN_HOME when set (tests)."""
    override = os.environ.get("CLAUDEIN_HOME")
    path = Path(override) if override else Path.home() / ".claudein"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_atomic(path: Path, text: str) -> None:
    """Writes the whole file or nothing, so a crash never leaves half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class Settings:
    phone_port: int = 8790
    local_port: int = 8791
    workers: int = 2  # runs at once, 1-10 (MAX_WORKERS)
    max_waiting: int = 20
    wait_limit_min: float = 10  # longest time in line before giving up
    background_wait_limit_min: float = 30  # the same for background runs (nobody is watching them)
    run_limit_min: float = 0  # longest a run may last; 0 or less: no limit
    stuck_limit_min: float = 60  # a run with no sign of activity for this long is stuck and is stopped; 0: never
    settings_version: int = 2  # 2: since 1.4.2, when the old 15-minute run limit was taken out of saved settings
    keep_awake: bool = False  # keep the PC awake all the time, not only while busy
    paused: bool = False
    own_login: bool = True  # ClaudeIn keeps its own Claude login (.claudein\claude), apart from the terminal's
    claude_copy: str = "pc"  # "pc": the Claude Code installed on this PC; "own": the copy ClaudeIn downloaded for itself
    check_updates: bool = True  # look for a newer ClaudeIn on GitHub now and then (installing always needs a click)
    restart_if_stopped: bool = False  # the restart task (every 5 minutes); off by default since phase 7
    keep_warm: bool = True  # keep Claude Code open after an answer, so a follow-up question starts about 1 s sooner
    warm_idle_min: float = 10  # how long it stays open with no follow-up (1-60)
    remote_keys: bool = False  # phase 10d: API keys on the owner's other devices, through Tailscale (off by default)
    remote_key_port: int = 8792  # phase 10d: the HTTPS door for those keys, on the Tailscale address only

    def clamp(self) -> "Settings":
        self.workers = max(1, min(MAX_WORKERS, int(self.workers)))
        self.max_waiting = max(0, int(self.max_waiting))
        try:
            self.warm_idle_min = max(1.0, min(60.0, float(self.warm_idle_min)))
        except (TypeError, ValueError):
            self.warm_idle_min = 10
        if self.claude_copy not in ("pc", "own"):
            self.claude_copy = "pc"
        return self

    @classmethod
    def load(cls, folder: Path | None = None) -> "Settings":
        path = (folder or home()) / "settings.json"
        known = {f.name for f in fields(cls)}
        data = {}
        if path.exists():
            try:
                data = {k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k in known}
            except (OSError, ValueError):
                data = {}
        older = bool(data) and "settings_version" not in data
        if older and data.get("run_limit_min") == 15:  # the old default, which every copy before 1.4.2 saved
            data["run_limit_min"] = 0
        s = cls(**data).clamp()
        if older or not path.exists():  # once only: a limit the owner sets later stays
            s.save(folder)
        return s

    def save(self, folder: Path | None = None) -> None:
        write_atomic((folder or home()) / "settings.json", json.dumps(asdict(self), indent=2))
