"""Install/uninstall exam-alert as a macOS LaunchAgent (starts at login, restarts on crash).

    venv/bin/python scripts/mac_agent.py install     write the plist and start it
    venv/bin/python scripts/mac_agent.py uninstall   stop it and remove the plist
    venv/bin/python scripts/mac_agent.py status      is it loaded/running?
    venv/bin/python scripts/mac_agent.py show        print the plist without installing

Note: a LaunchAgent only runs while you are logged in and the Mac is awake.
It pauses while the Mac sleeps (including lid closed) and resumes on wake.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.examalert.monitor"
PROJECT_DIR = Path(__file__).resolve().parent.parent
PYTHON = PROJECT_DIR / "venv" / "bin" / "python"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
DOMAIN = f"gui/{os.getuid()}" if hasattr(os, "getuid") else ""


def build_plist() -> bytes:
    logs = PROJECT_DIR / "logs"
    return plistlib.dumps({
        "Label": LABEL,
        # Absolute paths as separate arguments, so the space in the folder name is safe.
        "ProgramArguments": [str(PYTHON), "-m", "exam_alert", "--quiet"],
        "WorkingDirectory": str(PROJECT_DIR),
        "RunAtLoad": True,                         # start at login
        "KeepAlive": {"SuccessfulExit": False},    # restart if it crashes / exits with an error
        "ThrottleInterval": 30,                    # wait at least 30 s between restarts
        "StandardOutPath": str(logs / "launchd.out.log"),
        "StandardErrorPath": str(logs / "launchd.err.log"),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
    })


def launchctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=check)


def install() -> int:
    if not PYTHON.exists():
        print(f"venv not found at {PYTHON}. Create it first (see README).")
        return 1
    if not (PROJECT_DIR / ".env").exists():
        print("No .env file yet. Set up TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first (see README).")
        return 1
    (PROJECT_DIR / "logs").mkdir(exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_bytes(build_plist())
    lint = subprocess.run(["plutil", "-lint", str(PLIST_PATH)], capture_output=True, text=True)
    if lint.returncode != 0:
        print(lint.stdout + lint.stderr)
        return 1
    launchctl("bootout", f"{DOMAIN}/{LABEL}")          # if an old copy is loaded
    result = launchctl("bootstrap", DOMAIN, str(PLIST_PATH))
    if result.returncode != 0:
        print(f"launchctl bootstrap failed: {result.stderr.strip()}")
        return 1
    print(f"Installed and started: {PLIST_PATH}")
    print("Logs: logs/app.log (details), logs/launchd.err.log (warnings/crashes)")
    return 0


def uninstall() -> int:
    launchctl("bootout", f"{DOMAIN}/{LABEL}")
    if PLIST_PATH.exists():
        PLIST_PATH.unlink()
        print(f"Stopped and removed {PLIST_PATH}")
    else:
        print("Not installed.")
    return 0


def status() -> int:
    result = launchctl("print", f"{DOMAIN}/{LABEL}")
    if result.returncode != 0:
        print("Not loaded.")
        return 1
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith(("state =", "pid =", "last exit code =", "runs =")):
            print(line)
    return 0


def main() -> int:
    if sys.platform != "darwin":
        print("This script is for macOS. On Windows use run.bat with Task Scheduler (see README).")
        return 1
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "show":
        sys.stdout.write(build_plist().decode())
        return 0
    actions = {"install": install, "uninstall": uninstall, "status": status}
    if command not in actions:
        print(__doc__)
        return 2
    return actions[command]()


if __name__ == "__main__":
    sys.exit(main())
