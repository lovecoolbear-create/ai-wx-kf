#!/usr/bin/env python3
"""停止 scripts/dev_up.py 拉起的网关与临时隧道。"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PID_FILE = ROOT / ".dev_run" / "pids.txt"
PORT = int(os.environ.get("APP_PORT", "8000"))


def kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def main() -> int:
    if PID_FILE.exists():
        for line in PID_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                try:
                    kill_pid(int(line.split("=", 1)[1].strip()))
                except ValueError:
                    pass
    try:
        out = subprocess.check_output(
            ["lsof", f"-tiTCP:{PORT}", "-sTCP:LISTEN"], text=True)
        for p in out.splitlines():
            if p.strip():
                kill_pid(int(p.strip()))
    except subprocess.CalledProcessError:
        pass
    try:
        out = subprocess.check_output(["pgrep", "-fl", "cloudflared"], text=True)
        for line in out.splitlines():
            if "tunnel --url" in line and f":{PORT}" in line:
                kill_pid(int(line.split(None, 1)[0]))
    except subprocess.CalledProcessError:
        pass
    time.sleep(0.3)
    if PID_FILE.exists():
        PID_FILE.unlink(missing_ok=True)
    print("已停止网关与临时隧道。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
