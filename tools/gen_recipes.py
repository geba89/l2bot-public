"""Build l2bot/data/recipes.json from the server's recipes.csv (the L2J Orion datapack under
`game files/`): every recipe with its materials, product, level, MP cost and success rate. The
crafting planner expands a recipe down to raw materials through the intermediate recipes in this
same table (Coarse Bone Powder = 10 Animal Bone is a recipe here, not a hand-typed rule).

    python tools\\gen_recipes.py

Columns (RecipeTable.parseList): type; name; id; recipeItemId; level; [mat(n)],...; productId;
productCount; (unused); mpCost; successRate."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "l2bot" / "data" / "recipes.json"


def find_csv() -> Path | None:
    hits = list((ROOT / "game files").glob("*/Orion/dataPack/game/data/csv/recipes.csv"))
    return hits[0] if hits else None


def main() -> int:
    src = find_csv()
    if src is None:
        print("recipes.csv not found under 'game files' (unpack the datapack first)")
        return 1
    from l2bot import names
    out = []
    for line in src.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        f = line.split(";")
        if len(f) < 11:
            continue
        try:
            mats = [(int(a), int(b)) for a, b in re.findall(r"\[(\d+)\((\d+)\)\]", f[5])]
            product, count = int(f[6]), int(f[7])
            rec = {"id": int(f[2]), "type": f[0].strip().lower(), "name": f[1].strip(), "scroll": int(f[3]),
                   "level": int(f[4]), "mats": mats, "product": product, "count": count,
                   "mp": int(f[9]), "rate": int(f[10])}
        except ValueError:
            continue
        rec["label"] = names.item_name(product) or rec["name"]
        out.append(rec)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    by_product = {}
    for r in out:
        by_product.setdefault(r["product"], []).append(r)
    inter = sum(1 for r in out if any(m in by_product for m, _ in r["mats"]))
    print(f"{len(out)} recipes -> {OUT} ({OUT.stat().st_size // 1024} KB); {inter} use an intermediate that has a recipe of its own")
    for r in out[:3]:
        print("  ", r["label"], r["mats"], "->", r["count"], "x", r["product"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
