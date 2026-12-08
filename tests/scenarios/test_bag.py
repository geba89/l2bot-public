"""BAG TAB (2026-11-04): use items from the console / a phone, and leave the game. What matters is
what must NOT happen: a tap taking worn gear off, or the bot still farming a character that is
logging out. Run: python test_bag.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.webserver import BotWebServer
from l2bot import names
import test_assist as ta

ADENA, STEM, POTION, SWORD = 57, 1864, 1539, 2369       # 1539 = Greater Healing Potion


class BagFrame(ta.AssistFrame):
    """Adena, a split potion stack, a material, and a weapon: one worn, one spare of the same id."""
    def __init__(self):
        super().__init__()
        self.used, self.left = [], []

    def read_inventory(self):
        return [{"item_id": ADENA, "obj": 1, "count": 5000, "enchant": 0, "equipped": False},
                {"item_id": POTION, "obj": 2, "count": 30, "enchant": 0, "equipped": False},
                {"item_id": POTION, "obj": 3, "count": 12, "enchant": 0, "equipped": False},
                {"item_id": STEM, "obj": 4, "count": 7, "enchant": 0, "equipped": False},
                {"item_id": SWORD, "obj": 5, "count": 1, "enchant": 0, "equipped": False},
                {"item_id": SWORD, "obj": 6, "count": 1, "enchant": 3, "equipped": True}]

    def use_item(self, iid, name=""):
        self.used.append(iid)

    def restart(self):
        self.left.append("char_select")

    def logout(self):
        self.left.append("logout")


def server():
    f = BagFrame()
    return f, BotWebServer(FarmBrain(f, FarmConfig()), port=0, save_cb=lambda c: None)


def test_bag_rows():
    _, srv = server()
    bag = srv._bag()
    by = {r["id"]: r for r in bag["items"]}
    assert ADENA not in by, "adena is not an item to use"
    assert SWORD not in by, "an item with a worn copy would be taken off by Use"
    assert by[POTION]["ct"] == 42 and by[POTION]["use"], by[POTION]
    assert not by[STEM]["use"], "a craft material is not a consumable: it needs the confirming tap"
    assert bag["items"][0]["id"] == POTION, "consumables come first"
    assert bag["worn"] == 1
    print("PASS: bag rows -- stacks summed, adena and worn gear left out, consumables first")


def test_names_are_judged_by_word():
    _, srv = server()
    real = names.item_name
    names.item_name = lambda i: {POTION: "Recipe: Greater Healing Potion", STEM: "Sweet Confection"}.get(i, "")
    try:
        by = {r["id"]: r for r in srv._bag()["items"]}
    finally:
        names.item_name = real
    assert not by[POTION]["use"], "a recipe FOR a potion is no potion"
    assert by[STEM]["use"]
    print("PASS: a recipe for a potion is not a potion; Sweet Confection is food")


def test_use_item():
    f, srv = server()
    assert srv._command({"type": "use_item", "id": POTION}).get("ok") is not False
    assert f.used == [POTION]
    r = srv._command({"type": "use_item", "id": SWORD})
    assert r["ok"] is False and "equipped" in r["error"] and f.used == [POTION], "took the worn weapon off"
    r = srv._command({"type": "use_item", "id": 999999})
    assert r["ok"] is False and f.used == [POTION], "used something not in the bag"
    print("PASS: Use works, and refuses worn gear and items no longer in the bag")


def test_leave_game_stops_farming_first():
    f, srv = server()
    srv.brain.cfg.enabled = True
    order = []
    run = srv._set_running
    srv._set_running = lambda on: (order.append("stop"), run(on))[1]
    f.logout = lambda: order.append("logout")
    srv._command({"type": "leave_game", "where": "logout"})
    assert order == ["stop", "logout"], order
    srv._command({"type": "leave_game", "where": "char_select"})
    assert f.left == ["char_select"]
    assert srv._command({"type": "leave_game", "where": "nowhere"})["ok"] is False
    print("PASS: leaving the game stops farming first; an unknown destination does nothing")


if __name__ == "__main__":
    for t in (test_bag_rows, test_names_are_judged_by_word, test_use_item, test_leave_game_stops_farming_first):
        t()
    print("\nALL PASS")
