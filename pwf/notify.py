"""One Feishu DM to the user per situation key, through the workspace's lead_dm.py (design §17 "Notify")."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Callable


class Notifier:
    def __init__(self, cfg: dict, rundir: Path, shadow: bool = False, run: Callable = subprocess.run):
        self.cfg, self.rundir, self.shadow, self.run = cfg, Path(rundir), shadow, run
        self.path = self.rundir / "notified.json"

    def _sent(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def send(self, key: str, text: str) -> bool:
        """Send once per key; True when sent now or earlier."""
        sent = self._sent()
        if key in sent:
            return True
        if self.shadow:
            print(f"[shadow] notify {key}: {text}")
        else:
            idem = "pwf-" + hashlib.sha256(key.encode()).hexdigest()[:40]
            cmd = ["python3", "-I", self.cfg["lead_dm"], "--to", "me", "--key", idem, "--text", f"[pwf] {text}"]
            try:
                res = self.run(cmd, cwd=self.cfg["workspace"], capture_output=True, text=True, timeout=120)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"notify {key} failed: {exc}")
                return False
            if res.returncode != 0:
                print(f"notify {key} failed: {(res.stderr or res.stdout)[-300:]}")
                return False
        sent[key] = text
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sent, ensure_ascii=False, indent=1))
        os.replace(tmp, self.path)
        return True
