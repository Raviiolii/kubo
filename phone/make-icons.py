#!/usr/bin/env python3
"""make-icons.py - genera los iconos PNG de la app Kubo sin dependencias.

Un cuadrado redondeado con degradado morado->azul y una "K" blanca, en los
tamaños que pide un manifest PWA (192 y 512). Escribe PNG RGBA a mano con zlib.

    python3 make-icons.py            # deja icon-192.png e icon-512.png aquí
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    L2 = vx * vx + vy * vy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, (wx * vx + wy * vy) / L2))
    dx, dy = px - (ax + t * vx), py - (ay + t * vy)
    return (dx * dx + dy * dy) ** 0.5


def render(size: int) -> bytes:
    """Devuelve filas RGBA (sin filtro) listas para empaquetar en PNG."""
    s = float(size)
    radius = s * 0.22          # esquinas del cuadrado
    stroke = s * 0.085         # grosor de la K
    # La K: palo vertical + dos diagonales.
    ax0, ay0, ax1, ay1 = s * 0.33, s * 0.26, s * 0.33, s * 0.74
    bx0, by0, bx1, by1 = s * 0.63, s * 0.27, s * 0.35, s * 0.50
    cx0, cy0, cx1, cy1 = s * 0.35, s * 0.50, s * 0.66, s * 0.75
    rows = bytearray()
    for y in range(size):
        rows.append(0)  # filtro "None"
        fy = y + 0.5
        for x in range(size):
            fx = x + 0.5
            # --- máscara del cuadrado redondeado
            dx = max(radius - fx, fx - (s - radius), 0.0)
            dy = max(radius - fy, fy - (s - radius), 0.0)
            d = (dx * dx + dy * dy) ** 0.5
            cov = 1.0 if d == 0 else (0.0 if d > radius else (radius - d) / radius)
            if cov <= 0.0:
                rows += b"\x00\x00\x00\x00"
                continue
            # --- degradado #a06bff -> #6d8cff (diagonal)
            t = (fx / s + fy / s) / 2.0
            t = t if t < 1.0 else 1.0
            r = lerp(0xA0, 0x6D, t)
            g = lerp(0x6B, 0x8C, t)
            b = lerp(0xFF, 0xFF, t)
            # --- K blanca encima
            dk = min(
                seg_dist(fx, fy, ax0, ay0, ax1, ay1),
                seg_dist(fx, fy, bx0, by0, bx1, by1),
                seg_dist(fx, fy, cx0, cy0, cx1, cy1),
            )
            if dk < stroke / 2:
                k = 1.0
            elif dk < stroke / 2 + 1.0:
                k = (stroke / 2 + 1.0 - dk) / 1.0
            else:
                k = 0.0
            if k:
                r = lerp(r, 0xFF, k)
                g = lerp(g, 0xFF, k)
                b = lerp(b, 0xFF, k)
            rows += bytes((int(r), int(g), int(b), int(255 * cov)))
    return bytes(rows)


def png(w: int, h: int, rgba_rows: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)  # 8 bit, RGBA
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(rgba_rows, 9))
        + chunk(b"IEND", b"")
    )


def main() -> int:
    for size in (192, 512):
        out = HERE / f"icon-{size}.png"
        out.write_bytes(png(size, size, render(size)))
        print(f"{out}  {out.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
