"""One local alert log entry per situation key in notified.json (Feishu / lead_dm.py dropped 2026-11-26)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional


class Notifier:
    def __init__(
        self,
        cfg: dict,
        rundir: Path,
        shadow: bool = False,
        sink: Optional[Callable[[str, str], None]] = None,
    ):
        self.cfg, self.rundir, self.shadow, self.sink = cfg, Path(rundir), shadow, sink
        self.path = self.rundir / "notified.json"

    def _sent(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def send(self, key: str, text: str) -> bool:
        """Record once per key in notified.json and stdout; never calls Feishu or external tools."""
        sent = self._sent()
        if key in sent:
            return True
        if self.shadow:
            print(f"[shadow] notify {key}: {text}")
        else:
            print(f"[notify] {key}: {text}")
            if self.sink is not None:
                self.sink(key, text)
        sent[key] = text
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sent, ensure_ascii=False, indent=1))
        os.replace(tmp, self.path)
        return True
