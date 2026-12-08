"""L2J geodata reader — walkability / height / line-of-sight for the movement layer.

Ported byte-for-byte from the L2J "GeoDriver" format (Orion source: geo/geodriver/*.java). The
`.l2j` region files live in the user's `game files/Geodata.zip` (169 regions, ~595 MB uncompressed);
we read one region at a time straight from the zip and cache it, so nothing is unpacked to disk.

Format recap (all little-endian):
  * World -> geo cell:  geoX = (worldX - WORLD_MIN_X) / 16 ; same for Y. WORLD_MIN_X=-655360,
    WORLD_MIN_Y=-589824. Region = geoX/2048 , geoY/2048 -> file "<rx>_<ry>.l2j".
  * A region file is 256*256 = 65536 blocks, each prefixed by a 1-byte TYPE:
      0 FLAT       : short height. Whole 8x8 block, walkable all directions.
      1 COMPLEX    : 64 shorts (8x8 cells). cell = (geoX%8)*8 + (geoY%8).
      2 MULTILAYER : per cell: 1 byte nLayers, then nLayers shorts (used for catacombs/overpasses).
    A cell short: nswe = s & 0x0F ; height = (short)(s & 0xFFF0) >> 1.
  * NSWE bits: EAST=1, WEST=2, SOUTH=4, NORTH=8.

What the bot uses this for (phase 1): reject targets we can't actually reach (through a wall / on
another catacomb floor) and answer "can I walk straight from A to B". A* routing is a later phase.
"""

from __future__ import annotations

import logging
import time
import zipfile
from pathlib import Path

_log = logging.getLogger("l2bot.geodata")

WORLD_MIN_X = -655360
WORLD_MIN_Y = -589824
WORLD_MAX_X = 393215
WORLD_MAX_Y = 458751

NSWE_EAST = 1
NSWE_WEST = 2
NSWE_SOUTH = 4
NSWE_NORTH = 8
NSWE_ALL = 15

_REGION_BLOCKS = 256 * 256   # 65536


def _s16(v: int) -> int:
    """Interpret the low 16 bits of v as a signed short (matches Java's (short) cast)."""
    v &= 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


class _Region:
    """One parsed region file: the raw bytes plus a per-block (type, data-offset) index so a cell
    lookup is O(1) after the single parse walk."""

    __slots__ = ("raw", "types", "starts", "_mcache")

    # Cap on decoded multilayer cells kept per region. A* touches ~10k cells per search and a
    # farming session revisits the same area, so this stays small in practice; the cap only guards
    # against a session that wanders a whole region.
    MCACHE_MAX = 300_000

    def __init__(self, raw: bytes):
        self.raw = raw
        self._mcache = {}          # cell key -> tuple of (nswe, height) layers, decoded once
        types = bytearray(_REGION_BLOCKS)
        starts = [0] * _REGION_BLOCKS
        off = 0
        n = len(raw)
        for i in range(_REGION_BLOCKS):
            t = raw[off]
            off += 1
            starts[i] = off
            types[i] = t
            if t == 0:            # FLAT: one short
                off += 2
            elif t == 1:          # COMPLEX: 64 shorts
                off += 128
            elif t == 2:          # MULTILAYER: 64 cells, each 1 byte count + count shorts
                for _ in range(64):
                    nl = raw[off]
                    off += 1 + nl * 2
            else:
                raise ValueError(f"bad geo block type {t} at block {i} (offset {off})")
        # Only an OVERRUN (we read past the end) means the walk desynced -- that is fatal because
        # every offset after the bad block is garbage. A small SURPLUS is not: 77 of the 166 regions
        # in the shipped pack end with 2-5 stray bytes (21_21's are the ASCII tag "Kuoja", the pack
        # author's signature). Treating that as a parse failure silently disabled geodata for nearly
        # half the world, catacombs included -- the bot then "couldn't judge" and allowed every
        # target, walls and other rooms alike.
        if off > n:
            raise ValueError(f"geo region overrun: consumed {off} of {n} bytes")
        if off != n:
            _log.debug("geo region: %d trailing byte(s) ignored (author tag / padding)", n - off)
        self.types = types
        self.starts = starts

    def cell(self, geoX: int, geoY: int, worldZ: int):
        """Return (nswe, height) for the cell, picking the multilayer layer nearest to worldZ."""
        raw = self.raw
        bi = (((geoX // 8) % 256) * 256) + ((geoY // 8) % 256)
        t = self.types[bi]
        o = self.starts[bi]
        if t == 0:
            return NSWE_ALL, _s16(raw[o] | (raw[o + 1] << 8))
        cx, cy = geoX % 8, geoY % 8
        if t == 1:
            co = o + ((cx * 8 + cy) * 2)
            data = raw[co] | (raw[co + 1] << 8)
            return data & 0x0F, _s16(data & 0xFFF0) >> 1
        # MULTILAYER. Reaching cell (cx,cy) means walking the block's byte chain past every earlier
        # cell, then decoding its layers -- ~54 us in pure Python, and A* asks for the same cell
        # again for each of its 8 neighbours. Profiled at 65% of a search. So the chain walk and
        # the decode happen ONCE per cell; only the nearest-layer pick (a few comparisons) is per
        # call, because it depends on the caller's z.
        key = bi * 64 + cx * 8 + cy
        layers = self._mcache.get(key)
        if layers is None:
            co = o
            for _ in range(cx * 8 + cy):
                co += 1 + raw[co] * 2
            nl = raw[co]
            layers = tuple(
                (L & 0x0F, _s16(L & 0xFFF0) >> 1)
                for L in ((raw[co + 1 + k * 2] | (raw[co + 2 + k * 2] << 8)) for k in range(nl))
            )
            if len(self._mcache) >= self.MCACHE_MAX:
                self._mcache.clear()
            self._mcache[key] = layers
        if not layers:
            return 0, worldZ               # no layer at all: closed (matches the pre-cache result)
        best = layers[0]
        best_dz = abs(best[1] - worldZ)
        for lay in layers:
            dz = abs(lay[1] - worldZ)
            if dz < best_dz:
                best_dz, best = dz, lay
        return best


class GeoData:
    """Lazy L2J geodata. `source` is the Geodata.zip path (default) or a directory of .l2j files.
    Regions load on first touch and stay cached. `available` is False if the source is missing, so
    the caller can treat geodata as an optional enhancement."""

    def __init__(self, source: Path | str | None = None):
        if source is None:
            source = Path(__file__).resolve().parent.parent / "game files" / "Geodata.zip"
        self.source = Path(source)
        self._zip = None
        self._zip_prefix = ""
        self.available = False
        self._regions: dict[tuple[int, int], _Region | None] = {}
        self._open_source()

    def _open_source(self) -> None:
        if self.source.is_file() and self.source.suffix.lower() == ".zip":
            try:
                self._zip = zipfile.ZipFile(self.source)
                # the archive stores files under "geodata/RRR_CCC.l2j"
                names = self._zip.namelist()
                self._zip_prefix = "geodata/" if any(x.startswith("geodata/") for x in names) else ""
                self.available = True
            except Exception:
                self.available = False
        elif self.source.is_dir():
            self.available = True

    # --- world <-> geo -----------------------------------------------------
    @staticmethod
    def geoX(worldX: int) -> int:
        return (worldX - WORLD_MIN_X) // 16

    @staticmethod
    def geoY(worldY: int) -> int:
        return (worldY - WORLD_MIN_Y) // 16

    def _region_bytes(self, rx: int, ry: int) -> bytes | None:
        name = f"{rx}_{ry}.l2j"
        try:
            if self._zip is not None:
                return self._zip.read(self._zip_prefix + name)
            p = self.source / name
            return p.read_bytes() if p.is_file() else None
        except KeyError:
            return None            # region not in the archive (unmapped area of the world)
        except Exception:
            return None

    def _region(self, geoX: int, geoY: int) -> _Region | None:
        rx, ry = geoX // 2048, geoY // 2048
        key = (rx, ry)
        if key not in self._regions:
            raw = self._region_bytes(rx, ry)
            try:
                self._regions[key] = _Region(raw) if raw else None
            except Exception:
                self._regions[key] = None
        return self._regions[key]

    # --- queries -----------------------------------------------------------
    def has_geo(self, worldX: int, worldY: int) -> bool:
        if not self.available:
            return False
        try:
            return self._region(self.geoX(worldX), self.geoY(worldY)) is not None
        except Exception:
            return False

    def nswe(self, worldX: int, worldY: int, worldZ: int) -> int:
        """Walkable-direction flags of the cell under (x,y) at height z. NSWE_ALL if no geo here."""
        reg = self._region(self.geoX(worldX), self.geoY(worldY))
        if reg is None:
            return NSWE_ALL
        return reg.cell(self.geoX(worldX), self.geoY(worldY), worldZ)[0]

    def nearest_z(self, worldX: int, worldY: int, worldZ: int) -> int:
        """The geo height nearest to z at (x,y) — i.e. which floor we're on. z itself if no geo."""
        reg = self._region(self.geoX(worldX), self.geoY(worldY))
        if reg is None:
            return worldZ
        return reg.cell(self.geoX(worldX), self.geoY(worldY), worldZ)[1]

    # --- geo-coord cell queries (for pathfinding, which works in cell space) ---
    @staticmethod
    def worldX(geoX: int) -> int:
        return (geoX * 16) + WORLD_MIN_X + 8

    @staticmethod
    def worldY(geoY: int) -> int:
        return (geoY * 16) + WORLD_MIN_Y + 8

    def _cell_geo(self, gx: int, gy: int, z: int):
        reg = self._region(gx, gy)
        if reg is None:
            return NSWE_ALL, z
        return reg.cell(gx, gy, z)

    def _diag_ok(self, gx: int, gy: int, dx: int, dy: int, z: int) -> bool:
        """A diagonal step must not cut a CORNER. Besides the current cell allowing both directions,
        the two cells it passes between must each allow the other axis (L2J's checkNearestNswe):
        going (+1,+1) needs cell(gx+1,gy) open to the SOUTH and cell(gx,gy+1) open to the EAST.
        Without this the straight-line check and A* both squeezed through the corner of a rock or
        a house that the game does not let you pass -- the character walks into it and sticks."""
        need_y = NSWE_SOUTH if dy > 0 else NSWE_NORTH
        need_x = NSWE_EAST if dx > 0 else NSWE_WEST
        if (self._cell_geo(gx + dx, gy, z)[0] & need_y) != need_y:
            return False
        if (self._cell_geo(gx, gy + dy, z)[0] & need_x) != need_x:
            return False
        return True

    # What the last find_path concluded: "found", "exhausted" (the reachable area was fully
    # explored / the node budget hit -- a genuine dead end), or "timeout" (the wall-clock deadline
    # cut it short -- UNDETERMINED). Callers cache these differently: a dead end can be remembered
    # for a long time (walls don't move), a timeout only briefly.
    last_search: str = "found"

    def find_path(self, x: int, y: int, z: int, tx: int, ty: int,
                  max_nodes: int = 9000, max_climb: int = 64, deadline: float | None = None):
        """A* over geodata cells from (x,y,z) to (tx,ty), routing AROUND walls. Returns a list of
        (wx, wy) WAYPOINTS (string-pulled to the fewest turns), or None if no path within the node
        budget / deadline / no geodata. The bot walks waypoint to waypoint; each leg is guaranteed
        clear by can_move. `deadline` is a wall-clock budget in seconds: this runs on the brain
        thread, and a failed search in a multilayer catacomb region measured 4-10 s before the
        cell cache -- an unconditional stall of the whole bot. With a deadline it can never take
        more than that, whatever the terrain. See `last_search` for why it stopped."""
        self.last_search = "exhausted"
        if not self.available:
            return None
        import heapq
        gx0, gy0 = self.geoX(x), self.geoY(y)
        gx1, gy1 = self.geoX(tx), self.geoY(ty)
        if self._region(gx0, gy0) is None:
            return None
        start = (gx0, gy0)                # the goal test below compares against gx1/gy1 directly
        z0 = self._cell_geo(gx0, gy0, z)[1]
        # 8 neighbours; a diagonal needs BOTH its orthogonal NSWE flags open (matches can_move / L2J).
        NB = ((1, 0, NSWE_EAST, 1.0), (-1, 0, NSWE_WEST, 1.0),
              (0, 1, NSWE_SOUTH, 1.0), (0, -1, NSWE_NORTH, 1.0),
              (1, 1, NSWE_EAST | NSWE_SOUTH, 1.4142), (1, -1, NSWE_EAST | NSWE_NORTH, 1.4142),
              (-1, 1, NSWE_WEST | NSWE_SOUTH, 1.4142), (-1, -1, NSWE_WEST | NSWE_NORTH, 1.4142))

        def hcost(cx, cy):
            return ((cx - gx1) ** 2 + (cy - gy1) ** 2) ** 0.5

        openh = [(hcost(gx0, gy0), gx0, gy0)]
        gscore = {start: 0.0}
        zof = {start: z0}
        came = {}
        nodes = 0
        t_end = (time.perf_counter() + deadline) if deadline else None
        while openh and nodes < max_nodes:
            _, cx, cy = heapq.heappop(openh)
            nodes += 1
            if t_end is not None and (nodes & 31) == 0 and time.perf_counter() > t_end:
                self.last_search = "timeout"
                return None
            if abs(cx - gx1) <= 1 and abs(cy - gy1) <= 1:      # reached (within a cell)
                self.last_search = "found"
                path = [(cx, cy)]
                cur = (cx, cy)
                while cur in came:
                    cur = came[cur]
                    path.append(cur)
                path.reverse()
                return self._smooth(path, x, y, z0, max_climb)
            cz = zof[(cx, cy)]
            nswe, _ = self._cell_geo(cx, cy, cz)
            base = gscore[(cx, cy)]
            for dx, dy, need, cost in NB:
                if (nswe & need) != need:
                    continue
                if dx and dy and not self._anti_corner_cut(cx, cy, cz, need):
                    continue                                    # no corner cutting (the server's rule)
                nx, ny = cx + dx, cy + dy
                nz = self._cell_geo(nx, ny, cz)[1]
                if abs(nz - cz) > max_climb:
                    continue
                ng = base + cost
                if ng < gscore.get((nx, ny), 1e18):
                    gscore[(nx, ny)] = ng
                    zof[(nx, ny)] = nz
                    came[(nx, ny)] = (cx, cy)
                    heapq.heappush(openh, (ng + hcost(nx, ny), nx, ny))
        return None

    def _smooth(self, cellpath, x0: int, y0: int, z0: int, max_climb: int):
        """String-pull a cell path into the fewest world waypoints: keep only the corners where the
        straight line to the next kept point would be blocked. Guarantees each returned leg is clear."""
        pts = [(x0, y0)] + [(self.worldX(gx), self.worldY(gy)) for gx, gy in cellpath]
        out = []
        i, z = 0, z0
        while i < len(pts) - 1:
            j = len(pts) - 1
            while j > i + 1 and not self.can_move(pts[i][0], pts[i][1], z, pts[j][0], pts[j][1], max_climb):
                j -= 1
            out.append(pts[j])
            z = self.nearest_z(pts[j][0], pts[j][1], z)
            i = j
        return out

    # --- the SERVER's own walk test, ported verbatim (Orion GeoData.moveCheck / canMove) --------
    # A leg the bot issues is accepted by the server only if ITS check passes; ours used to differ
    # (a per-step climb limit, no final floor test, a different line rasterizer), and a leg we
    # accepted but the server refused put the character back where it started -- the "stuck in
    # this section" report at the arena ledges. So: the same iterator, the same corner rule (its
    # north-west quirk included), the same nearest-layer heights, the same final floor test.
    @staticmethod
    def _line_points(sx: int, sy: int, dx_: int, dy_: int):
        """Orion util.LinePointIterator: cells from (sx,sy) to (dx_,dy_), first point included."""
        dx, dy = abs(dx_ - sx), abs(dy_ - sy)
        stx, sty = (1 if sx < dx_ else -1), (1 if sy < dy_ else -1)
        err = dx // 2 if dx >= dy else dy // 2
        x, y = sx, sy
        yield x, y
        if dx >= dy:
            while x != dx_:
                x += stx
                err += dy
                if err >= dx:
                    y += sty
                    err -= dx
                yield x, y
        else:
            while y != dy_:
                y += sty
                err += dx
                if err >= dy:
                    x += stx
                    err -= dy
                yield x, y

    def _check_nswe(self, gx: int, gy: int, z: int, nswe: int) -> bool:
        reg = self._region(gx, gy)
        if reg is None:
            return True
        return (reg.cell(gx, gy, z)[0] & nswe) == nswe

    def _anti_corner_cut(self, gx: int, gy: int, z: int, nswe: int) -> bool:
        """Orion GeoData.checkNearestNsweAntiCornerCut -- verbatim, including its north-west case
        that tests (gx, gy-1) twice: matching the server matters more than fixing it."""
        NE, NW = NSWE_NORTH | NSWE_EAST, NSWE_NORTH | NSWE_WEST
        SE, SW = NSWE_SOUTH | NSWE_EAST, NSWE_SOUTH | NSWE_WEST
        can = True
        if (nswe & NE) == NE:
            can = self._check_nswe(gx, gy - 1, z, NSWE_EAST) and self._check_nswe(gx + 1, gy, z, NSWE_NORTH)
        if can and (nswe & NW) == NW:
            can = self._check_nswe(gx, gy - 1, z, NSWE_WEST) and self._check_nswe(gx, gy - 1, z, NSWE_NORTH)
        if can and (nswe & SE) == SE:
            can = self._check_nswe(gx, gy + 1, z, NSWE_EAST) and self._check_nswe(gx + 1, gy, z, NSWE_SOUTH)
        if can and (nswe & SW) == SW:
            can = self._check_nswe(gx, gy + 1, z, NSWE_WEST) and self._check_nswe(gx - 1, gy, z, NSWE_SOUTH)
        return can and self._check_nswe(gx, gy, z, nswe)

    def move_check(self, x: int, y: int, z: int, tx: int, ty: int, tz: int | None = None):
        """Where a straight walk from (x,y,z) toward (tx,ty) actually ENDS, exactly as the server
        decides it (Orion GeoData.moveCheck): (tx, ty) when the whole line is clear, the last clear
        cell's centre when a wall / corner stops it, or None when the line ends on a different
        floor than the destination's layer nearest to `tz` (the server then refuses the move
        altogether). `tz` defaults to z -- the DLL sends our own height as the destination's."""
        if not self.available:
            return (tx, ty)
        gx, gy = self.geoX(x), self.geoY(y)
        tgx, tgy = self.geoX(tx), self.geoY(ty)
        if self._region(gx, gy) is None:
            return (tx, ty)
        z = self.nearest_z(x, y, z)
        tz = self._cell_geo(tgx, tgy, z if tz is None else tz)[1]
        pts = self._line_points(gx, gy, tgx, tgy)
        px, py = next(pts)
        pz = z
        for cx, cy in pts:
            cz = self._cell_geo(cx, cy, pz)[1]
            if self._region(px, py) is not None:
                nswe = (NSWE_EAST if cx > px else NSWE_WEST if cx < px else 0) |                        (NSWE_SOUTH if cy > py else NSWE_NORTH if cy < py else 0)
                if not self._anti_corner_cut(px, py, pz, nswe):
                    return (self.worldX(px), self.worldY(py))
            px, py, pz = cx, cy, cz
        if self._region(px, py) is not None and pz != tz:
            return None
        return (tx, ty)

    def can_move(self, x: int, y: int, z: int, tx: int, ty: int, max_climb: int = 64) -> bool:
        """True if the server would walk us straight from (x,y,z) to (tx,ty): move_check reaches
        the destination. (`max_climb` is kept for callers; the server applies no climb limit --
        the NSWE flags already encode what is walkable.)"""
        return self.move_check(x, y, z, tx, ty) == (tx, ty)
