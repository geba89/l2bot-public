"""INVENTORY CSV (2026-10-28): the Craft tab's "⤓ inventory CSV" downloads the bag as a spreadsheet
for monitoring and planning -- stackables summed, enchant / equipped kept apart, plus whether a
recipe makes the item and how many recipes use it. Run: python test_inventory_csv.py"""
import csv
import io
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot import crafting
import test_assist as ta


class BagFrame(ta.AssistFrame):
    """A bag with a split stack, the same weapon at +0 and +3 (one worn), and a craft material."""
    def read_inventory(self):
        return [{"item_id": 57, "obj": 1, "count": 1000, "enchant": 0, "equipped": False},
                {"item_id": 1864, "obj": 2, "count": 30, "enchant": 0, "equipped": False},   # Stem
                {"item_id": 1864, "obj": 3, "count": 12, "enchant": 0, "equipped": False},   # 2nd stack
                {"item_id": 17, "obj": 4, "count": 500, "enchant": 0, "equipped": False},    # Wooden Arrow
                {"item_id": 2369, "obj": 5, "count": 1, "enchant": 0, "equipped": False},
                {"item_id": 2369, "obj": 6, "count": 1, "enchant": 3, "equipped": True}]


def test_csv_rows():
    from l2bot.webserver import BotWebServer
    srv = BotWebServer(FarmBrain(BagFrame(), FarmConfig()), port=0, save_cb=lambda c: None)
    data, fname = srv._inventory_csv()
    assert data.startswith(b"\xef\xbb\xbf"), "no BOM: Excel would garble the names"
    assert fname.endswith(".csv") and "/" not in fname and "\\" not in fname, fname
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    by = {}
    for r in rows:
        by.setdefault(int(r["item_id"]), []).append(r)
    assert [int(r["count"]) for r in by[1864]] == [42], "split stacks not summed"
    assert sorted((r["enchant"], r["equipped"]) for r in by[2369]) == [("0", ""), ("3", "yes")], by[2369]
    assert by[17][0]["craftable"] == "yes", "Wooden Arrow has a recipe"
    assert int(by[1864][0]["used_in_recipes"]) >= 1 and by[1864][0]["used_in_recipes"] == str(crafting.material_uses()[1864])
    assert all(r["name"] for r in rows)
    print("PASS: inventory CSV -- %d rows, stacks summed, +3 worn weapon apart, craft columns (%s)" % (len(rows), fname))


def test_empty_bag():
    from l2bot.webserver import BotWebServer
    srv = BotWebServer(FarmBrain(ta.AssistFrame(), FarmConfig()), port=0, save_cb=lambda c: None)
    data, _ = srv._inventory_csv()
    assert data.decode("utf-8-sig").strip().startswith("item_id,name,count"), "an empty bag still gets the header"
    print("PASS: an empty bag downloads just the header row")


if __name__ == "__main__":
    test_csv_rows()
    test_empty_bag()
    print("\nALL PASS")
