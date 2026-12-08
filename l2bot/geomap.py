"""Geodata map renderer -- a debugging picture of the ground the bot walks on.

Paints the geodata cells around a point as a PNG: which cells exist, which directions each one
allows (a wall shows as a dark edge), and which FLOOR a cell is on relative to a reference height
(a ledge / another storey shows as a different tint). Overlays (our trail, the walk legs the bot
issued, give-up points, mobs) are drawn by the console on top of the picture, or by
tools/geomap.py into the same picture for a session file.

Pure Python: the PNG is written with zlib (no Pillow on the VM). One cell = SCALE x SCALE pixels,
so the blocked edges of a cell can be painted on its outer pixel rows/columns.

    Colours   no geodata here ............ near-black
              cell, same floor, all open . light green
              cell, same floor, edge shut  the shut edge painted dark red
              cell fully closed .......... dark red
              higher floor (> +climb) .... tinted amber, lower (< -climb) tinted blue
"""
from __future__ import annotations

import struct
import zlib

from .geodata import GeoData, NSWE_EAST, NSWE_NORTH, NSWE_SOUTH, NSWE_WEST

SCALE = 3                   # pixels per 16-unit geodata cell
CLIMB = 64                  # height difference that means "another floor" (matches can_move's max_climb)

C_NOGEO = (18, 18, 22)
C_OPEN = (78, 140, 90)
C_OPEN_HI = (150, 120, 60)
C_OPEN_LO = (60, 95, 150)
C_SHUT = (130, 40, 40)
C_EDGE = (95, 25, 25)


def _band(dz: int):
    """Base colour for a cell by its height relative to the reference: same floor / higher / lower."""
    if dz > CLIMB:
        return C_OPEN_HI
    if dz < -CLIMB:
        return C_OPEN_LO
    return C_OPEN


class Raster:
    """An RGB pixel buffer with a world -> pixel mapping and a few drawing primitives."""

    def __init__(self, x0: int, y0: int, cells: int, scale: int = SCALE, cells_y: int | None = None):
        self.x0, self.y0 = x0, y0                   # world coords of the top-left pixel
        self.scale = scale
        self.w = cells * scale                      # cells = columns; rows default to square
        self.h = (cells if cells_y is None else cells_y) * scale
        self.buf = bytearray(self.w * self.h * 3)

    # --- mapping
    def px(self, wx: float, wy: float):
        return int((wx - self.x0) / 16.0 * self.scale), int((wy - self.y0) / 16.0 * self.scale)

    # --- primitives
    def put(self, px: int, py: int, rgb) -> None:
        if 0 <= px < self.w and 0 <= py < self.h:
            i = (py * self.w + px) * 3
            self.buf[i:i + 3] = bytes(rgb)

    def rect(self, px: int, py: int, w: int, h: int, rgb) -> None:
        for yy in range(max(0, py), min(self.h, py + h)):
            i0 = (yy * self.w + max(0, px)) * 3
            i1 = (yy * self.w + min(self.w, px + w)) * 3
            if i1 > i0:
                self.buf[i0:i1] = bytes(rgb) * ((i1 - i0) // 3)

    def line(self, x1: float, y1: float, x2: float, y2: float, rgb, world: bool = True) -> None:
        if world:
            x1, y1 = self.px(x1, y1); x2, y2 = self.px(x2, y2)
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        n = max(dx, dy, 1)
        for k in range(n + 1):
            self.put(int(x1 + (x2 - x1) * k / n), int(y1 + (y2 - y1) * k / n), rgb)

    def dot(self, wx: float, wy: float, rgb, r: int = 2) -> None:
        px, py = self.px(wx, wy)
        self.rect(px - r, py - r, 2 * r + 1, 2 * r + 1, rgb)

    def ring(self, wx: float, wy: float, rgb, r: int = 4) -> None:
        px, py = self.px(wx, wy)
        for k in range(24):
            import math
            a = k / 24 * 2 * math.pi
            self.put(int(px + r * math.cos(a)), int(py + r * math.sin(a)), rgb)

    # --- output
    def png(self) -> bytes:
        raw = bytearray()
        row = self.w * 3
        for y in range(self.h):
            raw.append(0)                           # filter: none
            raw += self.buf[y * row:(y + 1) * row]

        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
                + chunk(b"IEND", b""))


def render(geo: GeoData | None, cx: int, cy: int, cz: int, radius: int = 1200, scale: int = SCALE,
           aspect: float = 1.0, stride: int = 1) -> Raster:
    """The geodata around (cx, cy) within `radius` world units north/south (and radius * aspect
    east/west -- the console asks for its panel's shape, so a wide screen is map edge to edge
    instead of a square between two black bands), judged against floor height cz. `stride` paints
    every n-th cell only: an 8000-unit picture is ~10x the cells of a 2400 one (12 s of pure Python
    that competes with the bot loop), and that detail is invisible at that zoom anyway.
    The picture's top-left cell is the centre cell minus half the painted cells x stride -- the
    console mirrors exactly this to map clicks back to the world."""
    stride = max(1, int(stride))
    rows = max(8, int(radius * 2 / (16 * stride)))
    cols = max(8, int(rows * max(0.5, min(2.5, aspect))))
    gx0 = GeoData.geoX(cx) - (cols * stride) // 2
    gy0 = GeoData.geoY(cy) - (rows * stride) // 2
    x0 = GeoData.worldX(gx0) - 8
    y0 = GeoData.worldY(gy0) - 8
    r = Raster(x0, y0, cols, scale, cells_y=rows)
    avail = geo is not None and geo.available
    for j in range(rows):
        gy = gy0 + j * stride
        for i in range(cols):
            gx = gx0 + i * stride
            px, py = i * scale, j * scale
            if not avail or geo._region(gx, gy) is None:
                r.rect(px, py, scale, scale, C_NOGEO)
                continue
            nswe, z = geo._cell_geo(gx, gy, cz)
            if nswe == 0:
                r.rect(px, py, scale, scale, C_SHUT)
                continue
            r.rect(px, py, scale, scale, _band(z - cz))
            if scale >= 2:
                # geodata Y grows SOUTH, so the top pixel row of a cell is its NORTH edge
                if not nswe & NSWE_NORTH:
                    r.rect(px, py, scale, 1, C_EDGE)
                if not nswe & NSWE_SOUTH:
                    r.rect(px, py + scale - 1, scale, 1, C_EDGE)
                if not nswe & NSWE_WEST:
                    r.rect(px, py, 1, scale, C_EDGE)
                if not nswe & NSWE_EAST:
                    r.rect(px + scale - 1, py, 1, scale, C_EDGE)
    return r


# overlay colours shared by the console and the offline tool
COL_ME = (255, 255, 255)
COL_TRAIL = (230, 230, 120)
COL_WALK = (80, 200, 255)
COL_ROUTED = (255, 140, 255)
COL_ESCAPE = (255, 90, 90)
COL_GIVEUP = (255, 40, 40)
COL_MOB = (255, 200, 60)
COL_DEAD = (110, 110, 110)


def draw_trail(r: Raster, events: list) -> None:
    """Draw a list of trail events (the brain's recorder / a session file) onto the raster."""
    last_pos = None
    for e in events:
        k = e.get("k") or e.get("event")
        if k == "step" or k == "pos":
            x, y = e.get("x"), e.get("y")
            if x is None:
                continue
            if last_pos is not None:
                r.line(last_pos[0], last_pos[1], x, y, COL_TRAIL)
            r.dot(x, y, COL_TRAIL, 1)
            last_pos = (x, y)
        elif k == "walk":
            (fx, fy), (tx, ty) = e["from_"], e["to"]
            col = COL_ESCAPE if e.get("escape") else (COL_ROUTED if e.get("routed") else COL_WALK)
            r.line(fx, fy, tx, ty, col)
            r.dot(tx, ty, col, 1)
        elif k == "giveup":
            r.ring(e["x"], e["y"], COL_GIVEUP, 5)
            if e.get("mx") is not None:
                r.line(e["x"], e["y"], e["mx"], e["my"], COL_GIVEUP)
                r.ring(e["mx"], e["my"], COL_GIVEUP, 3)
        elif k == "stuck":
            r.ring(e["x"], e["y"], COL_ESCAPE, 4)
