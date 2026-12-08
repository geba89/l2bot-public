"""Headless launcher: double-click (or point Task Scheduler at pythonw.exe with this file) and the
bot starts with NO console window and NO browser. Same as:

    pythonw run_web.py --create --headless

Open the panel at http://127.0.0.1:8777/. To open it from ANOTHER device (game in a VM, panel on
the host), add "--host", "0.0.0.0" to ARGS -- trusted networks only: the console has no login.
Everything is logged to logs/bot.log; the session log lands in sessions/. Edit ARGS below to change
flags (e.g. add "--dry", or "--server", "myserver").
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
ARGS = ["--create", "--headless"]

if __name__ == "__main__":
    sys.argv = [sys.argv[0], *ARGS, *sys.argv[1:]]
    import run_web
    raise SystemExit(run_web.main())
