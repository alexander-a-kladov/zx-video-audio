#!/usr/bin/env python3
"""
zxaudio.py - wav/mp3/anything-ffmpeg-reads -> 1-bit beeper stream (.zxa) for the ZX Spectrum 48K

  encode  in.mp3 out.zxa [--rate 16000] [--seconds 15] ...   convert
  preview out.zxa out.wav                                    hear what the beeper will (roughly) sound like
  tap     out.zxa out.tap                                    tape: BASIC loader + player + audio  (no serial needed)
  send    out.zxa --out /tmp/zx_rx                           stream to Fuse's RS232 FIFO (player_audio_serial.tap)
  info    out.zxa

Format (.zxa): 16-byte header + bit stream, MSB first, 1 bit per beeper step
  "ZXA1", n:u8, border:u8, pages:u8, flags:u8, rate_hz:u32, duration_ms:u32
  stream = pages*256 bytes. The player does one OUT (0xFE) every P = 36+16*n T-states
  (3.5 MHz), so bit rate = 3.5e6/P.  Only certain rates exist; the encoder picks the n
  nearest to --rate and generates the bit stream at exactly that rate, so pitch is right.

Why it is not a stream: the beeper loop needs the whole CPU, and so does the serial receive
routine. So the audio is loaded into RAM first (tape or RS232) and then played: ~31 KB.
That is ~15 s at 16.5 kHz, ~7 s at 33 kHz, ~21 s at 12 kHz.  (Video and audio at once: not possible.)

The 1-bit conversion is a sigma-delta modulator (noise shaping pushes quantisation noise
above the audio band, the loudspeaker and your ear low-pass it).
"""
import argparse, os, struct, subprocess, sys, wave
import numpy as np

CLOCK = 3_500_000
HDR = struct.Struct("<4sBBBBII")        # magic, n, border, pages, flags, rate_hz, duration_ms -> 16 bytes
MAX_PAGES = 123                         # 0x8410 + 123*256 <= 0x10000
HERE = os.path.dirname(os.path.abspath(__file__))


def period(n): return 36 + 16 * n
def rate_of(n): return CLOCK / period(n)
def n_for(rate): return max(3, round((CLOCK / rate - 36) / 16))


def decode_audio(path, fs, start, seconds, bw):
    cmd = ["ffmpeg", "-v", "error"]
    if start: cmd += ["-ss", str(start)]
    cmd += ["-i", path]
    if seconds: cmd += ["-t", str(seconds)]
    cmd += ["-ac", "1", "-ar", str(int(round(fs))),
            "-af", f"lowpass=f={bw:.0f},lowpass=f={bw:.0f}", "-f", "f32le", "-"]
    raw = subprocess.run(cmd, stdout=subprocess.PIPE, check=True).stdout
    return np.frombuffer(raw, np.float32).astype(np.float64)


def sigma_delta(x, order):
    """x in [-1,1] -> +-1 stream."""
    y = np.empty(len(x), np.int8)
    if order == 1:
        acc = 0.0
        for i, v in enumerate(x.tolist()):
            acc += v
            b = 1.0 if acc >= 0 else -1.0
            acc -= b
            y[i] = b
    else:                                # 2nd order (stable CIFB-style, clipped integrators)
        i1 = i2 = 0.0
        for i, v in enumerate(x.tolist()):
            b = 1.0 if i2 >= 0 else -1.0
            i1 += 0.5 * (v - b)
            i2 += 0.5 * (i1 - b)
            i1 = max(-4.0, min(4.0, i1)); i2 = max(-4.0, min(4.0, i2))
            y[i] = b
    return y


def cmd_encode(a):
    n = a.n or n_for(a.rate)
    fs = rate_of(n)
    bw = a.bandwidth or min(4000.0, fs * 0.22)
    max_bytes = MAX_PAGES * 256
    max_seconds = max_bytes * 8 / fs
    x = decode_audio(a.input, fs, a.start, a.seconds, bw)
    if len(x) == 0: sys.exit("no audio decoded")
    if len(x) / fs > max_seconds:
        print(f"note: clip is {len(x) / fs:.1f}s, RAM holds {max_seconds:.1f}s at this rate: truncating", file=sys.stderr)
        x = x[: int(max_seconds * fs)]
    x = x - x.mean()
    peak = np.abs(x).max() or 1.0
    x = x / peak
    if a.drive > 0:                      # soft clip = loudness for the beeper
        x = np.tanh(x * a.drive) / np.tanh(a.drive)
    x *= a.level
    fade = int(0.02 * fs)
    x[:fade] *= np.linspace(0, 1, fade); x[-fade:] *= np.linspace(1, 0, fade)
    y = sigma_delta(x, a.order)
    bits = (y > 0).astype(np.uint8)
    pad = (-len(bits)) % (256 * 8) or 0
    if pad:                              # alternating bits = mid level = silence
        bits = np.concatenate([bits, np.tile([1, 0], pad // 2 + 1)[:pad].astype(np.uint8)])
    stream = np.packbits(bits).tobytes()
    pages = len(stream) // 256
    dur = int(1000 * len(x) / fs)
    with open(a.output, "wb") as f:
        f.write(HDR.pack(b"ZXA1", n, a.border & 7, pages, 0, int(round(fs)), dur) + stream)
    print(f"{a.output}: n={n} -> {fs:.0f} bit/s (asked {a.rate:.0f}), band-limit {bw:.0f} Hz, "
          f"{dur / 1000:.1f} s, {pages} pages = {len(stream)} B", file=sys.stderr)


def read_zxa(path):
    raw = open(path, "rb").read()
    magic, n, border, pages, flags, rate, dur = HDR.unpack_from(raw)
    assert magic == b"ZXA1", "not a .zxa file"
    return n, border, pages, rate, dur, raw[16:16 + pages * 256], raw


def cmd_preview(a):
    n, border, pages, rate, dur, stream, raw = read_zxa(a.input)
    fs = rate_of(n)
    y = np.unpackbits(np.frombuffer(stream, np.uint8)).astype(np.float64) * 2 - 1
    # what the loudspeaker + ear do: low-pass (windowed sinc) at ~5 kHz, then to 16 bit
    fc = min(5000.0, fs * 0.3) / fs
    k = np.arange(-64, 65)
    h = np.sinc(2 * fc * k) * np.hamming(len(k)); h /= h.sum()
    z = np.convolve(y, h, mode="same")
    z = z / (np.abs(z).max() or 1)
    with wave.open(a.output, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(int(round(fs)))
        w.writeframes((z * 32000).astype("<i2").tobytes())
    print(f"wrote {a.output} ({len(y) / fs:.1f} s at {fs:.0f} Hz)", file=sys.stderr)


# ---- embedded Z80 players (assembled from audioplayer.asm; the file next to the script wins if present)
_PLAYERS = {
    "tape": (
        "7XMNgdkiD4HZMfCDza8NPgLNARYREoEatygE1xMY+M0Dga/b/uYf/h8o980DgfM6BIQyZoAyc4AygIAyjYAymoAyp4AytIDW"
        "AjLBgDoFhFc6BoQyEYEhEIROIwYAywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g"
        "/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP35TiMQkzoRgT0yEYEoCa/b/uYf"
        "/h8ogTHwg6/T/s0DgT5/2/4f0i6APvvb/h848dkqD4HZ7XsNgT4H0/77ya/b/uYf/h8g98kAAAAAABYBAVpYIEJFRVBFUiBB"
        "VURJTyBQTEFZRVIWBAFQcmVzcyBhbnkga2V5IHRvIHBsYXkWCwFBbnkga2V5IHN0b3BzIHBsYXliYWNrLhYMAVRoZW4gU1BB"
        "Q0UgPSBhZ2FpbiwgUSA9IHF1aXQA"
    ),
    "tape_scr": (
        "7XPugNki8IDZMfCDzeSA8zoEhDJHgDJUgDJhgDJugDJ7gDKIgDKVgNYCMqKAOgWEVzoGhDLygCEQhE4jBgDLAZ/mELLT/h4A"
        "HSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/m"
        "ELLT/h4AHSD9ywGf5hCy0/4eAB0g/flOIxCTOvKAPTLygCgJr9v+5h/+HyiBMfCDr9P+zeSAPn/b/h/SD4A++9v+Hzjx2Srw"
        "gNnte+6APgfT/vvJr9v+5h/+HyD3yQAAAAAAFgEBWlggQkVFUEVSIEFVRElPIFBMQVlFUhYEAVByZXNzIGFueSBrZXkgdG8g"
        "cGxheRYLAUFueSBrZXkgc3RvcHMgcGxheWJhY2suFgwBVGhlbiBTUEFDRSA9IGFnYWluLCBRID0gcXVpdAA="
    ),
    "serial": (
        "7XNdgdkiX4HZMfCDza8NPgLNARYRYoEatygE1xMY+M0Lga/b/uYf/h8o9z4EzQEWzRWBzQuB8zoEhDJugDJ7gDKIgDKVgDKi"
        "gDKvgDK8gNYCMsmAOgWEVzoGhDJhgSEQhE4jBgDLAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/m"
        "ELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/flOIxCTOmGBPTJh"
        "gSgJr9v+5h/+HyiBMfCDr9P+zQuBPn/b/h/SNoA++9v+Hzjx2Spfgdnte12BPgfT/vvJr9v+5h/+HyD3ySEAhAEQAM0kgToG"
        "hEcOAM07gXcjfbcgBXzmB9P+C3ixIO2v0/7JxdXlzU6B/gEgBc1OgdaA4dHByc3mFfPYPvvb/h849MP8gAAAAAAAFgEBWlgg"
        "QkVFUEVSIEFVRElPIFBMQVlFUhYEATEuIFByZXNzIGFueSBrZXkgSEVSRRYGATIuIFN0YXJ0IHRoZSBzZW5kZXIgb24gdGhl"
        "IGhvc3QWCAEoYm9yZGVyIHN0cmlwZXMgPSBkb3dubG9hZGluZykWCwFBbnkga2V5IHN0b3BzIHBsYXliYWNrLhYMAVRoZW4g"
        "U1BBQ0UgPSBhZ2FpbiwgUSA9IHF1aXQA"
    ),
}


def player_bin(name):
    import base64
    f = os.path.join(HERE, f"audio_player_{name}.bin")
    if os.path.exists(f):
        return open(f, "rb").read()
    return base64.b64decode("".join(_PLAYERS[name]))


# ---- tape ------------------------------------------------------------------------------
def _block(flag, data):
    p = bytes([flag]) + data
    c = 0
    for b in p: c ^= b
    return struct.pack("<H", len(p) + 1) + p + bytes([c])

def _header(typ, name, length, p1, p2):
    return _block(0, bytes([typ]) + name.ljust(10).encode()[:10] + struct.pack("<HHH", length, p1, p2))

def _num(n): return str(n).encode() + b"\x0e\x00\x00" + struct.pack("<H", n) + b"\x00"
def _line(no, body):
    body += b"\x0d"
    return struct.pack(">H", no) + struct.pack("<H", len(body)) + body


def load_scr(path):
    d = open(path, "rb").read()
    if len(d) == 6144: d += bytes([0x38]) * 768           # bitmap only: black ink on white paper
    if len(d) != 6912: sys.exit(f"{path}: a .scr file must be 6912 bytes (or 6144 bitmap-only), got {len(d)}")
    return d


def cmd_tap(a):
    n, border, pages, rate, dur, stream, raw = read_zxa(a.input)
    scr = load_scr(a.scr) if a.scr else None
    player = player_bin("tape_scr" if scr else "tape")
    audio = raw[:16 + pages * 256]
    load = b"\xef\x22\x22\xaf"                                  # LOAD ""CODE
    scrload = b"\xef\x22\x22\xaa"                               # LOAD ""SCREEN$
    blocks = [(player, "player", 0x8000), (audio, "audio", 0x8400)]
    prog_lines = [b"\xfd" + _num(32767)]                          # CLEAR 32767
    if scr is None:
        prog_lines += [load, load]
    elif a.scr_first:    # picture visible while loading; the loader's "Bytes:" text overprints its bottom rows
        prog_lines += [scrload, load, load]
        blocks = [(scr, "picture", 0x4000)] + blocks
    else:                # default: picture last, so nothing can overprint it
        prog_lines += [load, load, scrload]
        blocks = blocks + [(scr, "picture", 0x4000)]
    prog_lines.append(b"\xf9\xc0" + _num(32768))                 # RANDOMIZE USR 32768
    prog = b"".join(_line(10 * (i + 1), l) for i, l in enumerate(prog_lines))
    tap = _header(0, "zxaudio", len(prog), 10, len(prog)) + _block(0xFF, prog)
    for data, name, addr in blocks:
        tap += _header(3, name, len(data), addr, 0x8000) + _block(0xFF, data)
    open(a.output, "wb").write(tap)
    print(f"{a.output}: {len(tap)} bytes" + (" (with screen picture)" if scr else ""), file=sys.stderr)


def cmd_send(a):
    raw = read_zxa(a.input)[-1]
    n, border, pages, *_ = read_zxa(a.input)
    data = raw[:16 + pages * 256]
    out = bytearray()
    for b in data:                        # Fuse treats 00 as an escape: 00 -> 01 80, 01 -> 01 81
        if b < 2: out += bytes((1, 0x80 | b))
        else: out.append(b)
    input("Press any key on the Spectrum, THEN press ENTER here to send: ")
    if not os.path.exists(a.out): os.mkfifo(a.out)
    fd = os.open(a.out, os.O_WRONLY)
    pos = 0
    while pos < len(out):
        pos += os.write(fd, bytes(out[pos:pos + 256]))
    print("sent", len(data), "bytes", file=sys.stderr)


def cmd_info(a):
    n, border, pages, rate, dur, stream, raw = read_zxa(a.input)
    print(f"n={n} period={period(n)}T bit rate={rate_of(n):.1f}/s pages={pages} duration={dur / 1000:.1f}s")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    e = sp.add_parser("encode"); e.add_argument("input"); e.add_argument("output")
    e.add_argument("--rate", type=float, default=16500, help="target bit rate (steps/s), default 16500")
    e.add_argument("--n", type=int, default=0, help="exact delay constant (overrides --rate); rate = 3.5e6/(36+16n)")
    e.add_argument("--start", type=float, default=0); e.add_argument("--seconds", type=float, default=0)
    e.add_argument("--bandwidth", type=float, default=0, help="Hz, default min(4000, 0.22*rate)")
    e.add_argument("--order", type=int, default=1, choices=(1, 2), help="sigma-delta order (1 is the robust one at these low rates)")
    e.add_argument("--level", type=float, default=0.8, help="peak level 0..1")
    e.add_argument("--drive", type=float, default=1.5, help="soft-clip drive (0 = off): louder quiet parts")
    e.add_argument("--border", type=int, default=0, help="border colour while playing (0-7)")
    e.set_defaults(fn=cmd_encode)
    p = sp.add_parser("preview"); p.add_argument("input"); p.add_argument("output"); p.set_defaults(fn=cmd_preview)
    t = sp.add_parser("tap"); t.add_argument("input"); t.add_argument("output")
    t.add_argument("--scr", help="native ZX .scr picture (6912 B) shown while playing; it lives in screen RAM, "
                   "so it costs the song no memory. No help text is shown in this mode, playback starts after loading")
    t.add_argument("--scr-first", action="store_true",
                   help="load the picture first (visible while the tape loads; the loader's 'Bytes:' messages "
                        "will then print over its bottom two rows)")
    t.set_defaults(fn=cmd_tap)
    s = sp.add_parser("send"); s.add_argument("input"); s.add_argument("--out", default="/tmp/zx_rx"); s.set_defaults(fn=cmd_send)
    i = sp.add_parser("info"); i.add_argument("input"); i.set_defaults(fn=cmd_info)
    a = ap.parse_args(); a.fn(a)


if __name__ == "__main__":
    main()
