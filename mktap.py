#!/usr/bin/env python3
"""Build a .tap with a BASIC loader that does what your working BASIC test does
(OPEN #4;"b"), then loads and starts the machine-code player.
usage: mktap.py player.bin out.tap [baud]   (baud: also sets FORMAT "b";baud, default 9600 = no FORMAT line)"""
import struct, sys

def block(flag, data):
    p = bytes([flag]) + data
    c = 0
    for b in p: c ^= b
    p += bytes([c])
    return struct.pack("<H", len(p)) + p

def header(typ, name, length, p1, p2):
    return block(0x00, bytes([typ]) + name.ljust(10).encode()[:10] + struct.pack("<HHH", length, p1, p2))

def num(n):                       # number literal as the Spectrum stores it in a program
    return str(n).encode() + b"\x0e\x00\x00" + struct.pack("<H", n) + b"\x00"

def line(no, body):
    body += b"\x0d"
    return struct.pack(">H", no) + struct.pack("<H", len(body)) + body

baud = int(sys.argv[3]) if len(sys.argv) > 3 else 9600
fmt = line(15, b"\xd0" + b'"b";' + num(baud)) if baud != 9600 else b""    # FORMAT "b";baud
prog = (line(10, b"\xfd" + num(32767)) +                         # CLEAR 32767
        fmt +
        line(20, b"\xd3" + num(4) + b";" + b'"b"') +             # OPEN #4;"b"
        line(30, b"\xef\x22\x22\xaf") +                          # LOAD ""CODE
        line(40, b"\xf9\xc0" + num(32768)))                      # RANDOMIZE USR 32768
code = open(sys.argv[1], "rb").read()
tap = (header(0, "zxplayer", len(prog), 10, len(prog)) + block(0xFF, prog) +
       header(3, "zxplayer", len(code), 0x8000, 0x8000) + block(0xFF, code))
open(sys.argv[2], "wb").write(tap)
print(f"{sys.argv[2]}: BASIC {len(prog)} B + code {len(code)} B")
