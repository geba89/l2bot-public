"""beastfarm.py -- the Beast Farm's feedable monsters: which npc id is which growth stage.

Interlude's feedable beasts (Alpen Kookaburra / Buffalo / Cougar) grow when fed Golden or Crystal
Spice: the young one is replaced by a stronger "adult" with a NEW object id, then again, up to the
final form -- which has 4x the young one's HP and the best drops. Every grown form attacks its
feeder at once, and only the player who fed it can feed it further. The young one always grows
(100 %); the later stages grow on a chance (40 % / 25 % per feeding in L2J), so a stage can take
a few spices. The spice fed to the young one picks the line (golden or crystal), and that line
keeps eating the same spice.

Ids from the L2J datapack's FeedableBeasts table (cross-checked against the npc list: each stage
doubles the HP, 1733 -> 3466 -> 6931 -> 13862 for the Kookaburra). Stage 0 = young, 3 = final.
"""
from __future__ import annotations

GOLDEN_SPICE = 6643
CRYSTAL_SPICE = 6644
SPICES = (GOLDEN_SPICE, CRYSTAL_SPICE)

FINAL_STAGE = 3

# species -> (young, {line: [stage-1 ids, stage-2 ids, stage-3 ids]})
_LINES = {
    "Kookaburra": (21451, {"golden": [range(21452, 21456), range(21460, 21464), (21468, 21824)],
                           "crystal": [range(21456, 21460), range(21464, 21468), (21469, 21825)]}),
    "Buffalo": (21470, {"golden": [range(21471, 21475), range(21479, 21483), (21487, 21826)],
                        "crystal": [range(21475, 21479), range(21483, 21487), (21488, 21827)]}),
    "Cougar": (21489, {"golden": [range(21490, 21494), range(21498, 21502), (21506, 21828)],
                       "crystal": [range(21494, 21498), range(21502, 21506), (21507, 21829)]}),
}

# a beast tamed at the last feeding: it follows its feeder and buffs; never a target
TAMED = frozenset(range(16013, 16019))

# npc id -> (species, stage, line or None)
STAGES: dict[int, tuple[str, int, str | None]] = {}
for _sp, (_young, _lines) in _LINES.items():
    STAGES[_young] = (_sp, 0, None)
    for _line, _stages in _lines.items():
        for _i, _ids in enumerate(_stages, start=1):
            for _n in _ids:
                STAGES[_n] = (_sp, _i, _line)


def stage_of(npc_id: int):
    """(species, stage 0..3, 'golden' | 'crystal' | None) for a feedable beast, else None."""
    return STAGES.get(int(npc_id or 0))


def is_beast(npc_id: int) -> bool:
    return int(npc_id or 0) in STAGES


def spice_for(line: str | None, prefer: str = "golden") -> int:
    """The spice to feed: a grown beast eats its line's spice; a young one gets the preferred one."""
    if line == "crystal":
        return CRYSTAL_SPICE
    if line == "golden":
        return GOLDEN_SPICE
    return CRYSTAL_SPICE if prefer == "crystal" else GOLDEN_SPICE


def other_spice(item_id: int) -> int:
    return CRYSTAL_SPICE if item_id == GOLDEN_SPICE else GOLDEN_SPICE
