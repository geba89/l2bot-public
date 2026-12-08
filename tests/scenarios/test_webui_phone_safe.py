"""The console must run on an iPhone browser, which has no `Notification` on a normal page.

Naming a global that does not exist throws. One bare read in patchCopilot killed every panel after
it (stats, log, chat, alerts) and showed "helper not running" on a healthy bot. A desktop browser
cannot catch this, so the source is checked. Run: python test_webui_phone_safe.py
"""
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "webui" / "app.js"


def test_notification_is_never_read_bare():
    """Every line touching Notification.* either checks it exists or sits inside a try."""
    bad = [(n, line.strip()[:100]) for n, line in enumerate(APP.read_text(encoding="utf-8").splitlines(), 1)
           if re.search(r"\bNotification\.", line) and '"Notification" in window' not in line and "try {" not in line]
    assert not bad, "unguarded Notification (use notifAllowed()): %s" % bad
    print("PASS: Notification is only read behind a guard")


def test_a_drawing_bug_is_not_reported_as_a_dead_helper():
    """poll(): only a failed fetch may say 'helper not running', never an exception from patch()."""
    src = APP.read_text(encoding="utf-8")
    body = src[src.index("async function poll()"):src.index("async function pollLoop()")]
    assert "try { patch(LIVE); }" in body, "patch() must have its own try, apart from the fetch"
    assert body.index("helper not running") < body.index("try { patch(LIVE); }"), "the fetch failure branch must come first"
    print("PASS: a page bug and a dead helper are told apart")


if __name__ == "__main__":
    test_notification_is_never_read_bare()
    test_a_drawing_bug_is_not_reported_as_a_dead_helper()
    print("\nALL PASS")
