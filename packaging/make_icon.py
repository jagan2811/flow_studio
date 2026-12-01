"""Draw the app icon (navy tile, amber "V" with a slash) as a multi-size .ico, no image library needed."""
import math
import struct
import sys
import zlib
from pathlib import Path


def render(n: int) -> bytes:
    def seg_dist(px, py, ax, ay, bx, by):
        dx, dy = bx - ax, by - ay
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

    rows = []
    r = 0.2 * n                                   # corner radius
    for y in range(n):
        row = bytearray([0])                      # PNG filter byte
        for x in range(n):
            cx, cy = x + 0.5, y + 0.5
            # rounded square mask (anti-aliased)
            qx = max(abs(cx - n / 2) - (n / 2 - r), 0)
            qy = max(abs(cy - n / 2) - (n / 2 - r), 0)
            inside = max(0.0, min(1.0, r - math.hypot(qx, qy) + 0.5))
            # amber V
            w = 0.075 * n
            d = min(seg_dist(cx, cy, 0.27 * n, 0.27 * n, 0.5 * n, 0.74 * n),
                    seg_dist(cx, cy, 0.73 * n, 0.27 * n, 0.5 * n, 0.74 * n))
            v = max(0.0, min(1.0, w - d + 0.5))
            # white slash (the "removed" mark)
            s = max(0.0, min(1.0, 0.035 * n - seg_dist(cx, cy, 0.2 * n, 0.8 * n, 0.8 * n, 0.2 * n) + 0.5))
            bg = (16, 32, 64)
            col = tuple(round(bg[i] * (1 - v) + (245, 166, 35)[i] * v) for i in range(3))
            col = tuple(round(col[i] * (1 - s) + 255 * s) for i in range(3))
            row += bytes(col) + bytes([round(255 * inside)])
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(t, data):
        return struct.pack(">I", len(data)) + t + data + struct.pack(">I", zlib.crc32(t + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def main(out: str):
    sizes = [16, 24, 32, 48, 64, 128, 256]
    pngs = [render(s) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries = b""
    for s, png in zip(sizes, pngs):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    Path(out).write_bytes(header + entries + b"".join(pngs))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "icon.ico")
