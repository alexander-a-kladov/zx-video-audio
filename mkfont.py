#!/usr/bin/env python3
"""
mkfont.py - make a font file for `zxaudio.py tap --greetings-font` from any TrueType/OpenType font

  python3 mkfont.py font.ttf out.fnt [--size 8] [--dx 0] [--dy 0] [--threshold 128] [--show "Hello"]

Output: 768 bytes = the glyphs of characters 32..127, 8 bytes each, one byte per pixel row, top row first,
most significant bit = leftmost pixel (the same layout as the ZX Spectrum ROM font). Pixel fonts designed for
8x8 (e.g. "Press Start 2P", most retro/8-bit fonts) come out perfectly at --size 8; ordinary fonts are only
legible at 8x8 with luck - use --size/--dx/--dy/--threshold and --show to tune. Needs Pillow.
(You can also write a font file by hand or with any tool: it is just 96 x 8 bytes.)
"""
import argparse, sys
from PIL import Image, ImageDraw, ImageFont

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("font"); ap.add_argument("output")
    ap.add_argument("--size", type=int, default=8, help="font size in pixels (default 8)")
    ap.add_argument("--dx", type=int, default=0); ap.add_argument("--dy", type=int, default=0)
    ap.add_argument("--threshold", type=int, default=128, help="0-255: lower = bolder (default 128)")
    ap.add_argument("--show", default="", help="print this text as ASCII art to check the result")
    a = ap.parse_args()
    f = ImageFont.truetype(a.font, a.size)
    out = bytearray()
    for c in range(32, 128):
        ch = "\u00a9" if c == 127 else chr(c)                  # the ZX font has a copyright sign at 127
        im = Image.new("L", (8, 8), 0)
        ImageDraw.Draw(im).text((a.dx, a.dy), ch, font=f, fill=255)
        px = im.load()
        for y in range(8):
            out.append(sum(1 << (7 - x) for x in range(8) if px[x, y] >= a.threshold))
    open(a.output, "wb").write(bytes(out))
    print(f"{a.output}: {len(out)} bytes", file=sys.stderr)
    if a.show:
        for y in range(8):
            print("".join("".join("#" if (out[(ord(ch) - 32) * 8 + y] >> (7 - x)) & 1 else "." for x in range(8)) + " " for ch in a.show if 32 <= ord(ch) < 128))

if __name__ == "__main__":
    main()
