"""update_planner.py -- put the Interlude Craft Planner (a claude.ai artifact) into the console.

Takes the artifact's saved HTML, adds one <script src="planner-bridge.js"> before </body> (the bridge
that sends monsters to the bots -- the planner itself is not edited), and writes webui/planner.html,
which every bot console then serves at /planner.html.

    python tools/update_planner.py path/to/saved-artifact.html

Re-run it whenever the planner artifact gets a new version.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "webui" / "planner.html"
BRIDGE = '<script src="planner-bridge.js"></script>\n'


def build(src: Path) -> int:
    html = src.read_text(encoding="utf-8")
    if "window.L2DATA" not in html:
        raise SystemExit("%s does not look like the Craft Planner (no window.L2DATA)" % src)
    html = html.replace(BRIDGE, "")                      # never twice
    at = html.rfind("</body>")
    if at < 0:
        raise SystemExit("no </body> in %s" % src)
    html = html[:at] + BRIDGE + html[at:]
    OUT.write_text(html, encoding="utf-8")
    return len(html)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    n = build(Path(sys.argv[1]))
    print("wrote %s (%d KB) -- open http://127.0.0.1:8777/planner.html" % (OUT, n // 1024))
