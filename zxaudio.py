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
MIN_N = 6                               # the player tests the keyboard after every byte, which needs n >= 6 (<= 26.5 kHz)
def n_for(rate): return max(MIN_N, round((CLOCK / rate - 36) / 16))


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
    if n < MIN_N: sys.exit(f"--n must be at least {MIN_N} (the player checks the keyboard after every byte: max {rate_of(MIN_N):.0f} bit/s)")
    fs = rate_of(n)
    bw = a.bandwidth or min(4000.0, fs * 0.22)
    max_bytes = (a.max_pages or MAX_PAGES) * 256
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
        "wwWAAADtc32B2SJ/gdkx8IPNrw0+As0BFhGCgRq3KATXExj4zWOAr9v+9uA8KPjNY4DNfID+Aspugf4EKB/+ASgbzWOAPn/b"
        "/h8wET772/5P5gHKboF55ggoAhjozWOAwzKAr9v+9uA8IPgB9AELeLEg+6/b/vbgPCDoyfM6BIQytIAywYAyzoAy24Ay6IAy"
        "9YAyAoHWBTIPgToFhFc6BoQygYEhEIROIwYAywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy"
        "0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP1+fn5OI6/b/vbgPCAQ"
        "EIk6gYE9MoGBIIB60/6vyR4oHSD9Pn/b/uYBKBk++9v+X+YBKBZ75ggoF6/b/vbgPCAVwyCBetP+PgHJetP+PgLJetP+PgTJ"
        "etP+PgPJ+z4H0/7ZKn+B2e17fYHJAAAAAAAWAQFaWCBCRUVQRVIgQVVESU8gUExBWUVSFgQBUHJlc3MgYW55IGtleSB0byBw"
        "bGF5FgsBV2hpbGUgcGxheWluZzoWDANTUEFDRSAvIFIgIHBsYXkgYWdhaW4WDQNvdGhlciBrZXkgIHN0b3AWDgNRICAgICAg"
        "ICAgIHF1aXQgdG8gQkFTSUMA"
    ),
    "tape_scr": (
        "wwWAAADtc1+B2SJhgdkx8IPNRYDNXoD+AspQgf4EKB/+ASgbzUWAPn/b/h8wET772/5P5gHKUIF55ggoAhjozUWAwxSAr9v+"
        "9uA8IPgB9AELeLEg+6/b/vbgPCDoyfM6BIQyloAyo4AysIAyvYAyyoAy14Ay5IDWBTLxgDoFhFc6BoQyY4EhEIROIwYAywGf"
        "5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4A"
        "HSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP1+fn5OI6/b/vbgPCAQEIk6Y4E9MmOBIIB60/6vyR4oHSD9Pn/b/uYBKBk+"
        "+9v+X+YBKBZ75ggoF6/b/vbgPCAVwwKBetP+PgHJetP+PgLJetP+PgTJetP+PgPJ+z4H0/7ZKmGB2e17X4HJAAAAAAA="
    ),
    "serial": (
        "wwWAAADtc82B2SLPgdkx8IPNrw0+As0BFhHSgRq3KATXExj4zWuAr9v+9uA8KPg+BM0BFs2Fgc1rgM2EgP4CynaB/gQoH/4B"
        "KBvNa4A+f9v+HzARPvvb/k/mAcp2gXnmCCgCGOjNa4DDOoCv2/724Dwg+AH0AQt4sSD7r9v+9uA8IOjJ8zoEhDK8gDLJgDLW"
        "gDLjgDLwgDL9gDIKgdYFMheBOgWEVzoGhDLRgSEQhE4jBgDLAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAd"
        "IP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/X5+fk4j"
        "r9v+9uA8IBAQiTrRgT0y0YEggHrT/q/JHigdIP0+f9v+5gEoGT772/5f5gEoFnvmCCgXr9v+9uA8IBXDKIF60/4+Acl60/4+"
        "Asl60/4+BMl60/4+A8n7PgfT/tkqz4HZ7XvNgckhAIQBEADNlIE6BoRHDgDNq4F3I323IAV85gfT/gt4sSDtr9P+ycXV5c2+"
        "gf4BIAXNvoHWgOHRwcnN5hXz2D772/4fOPTDdoEAAAAAABYBAVpYIEJFRVBFUiBBVURJTyBQTEFZRVIWBAExLiBQcmVzcyBh"
        "bnkga2V5IEhFUkUWBgEyLiBTdGFydCB0aGUgc2VuZGVyIG9uIHRoZSBob3N0FggBKGJvcmRlciBzdHJpcGVzID0gZG93bmxv"
        "YWRpbmcpFgsBV2hpbGUgcGxheWluZzoWDANTUEFDRSAvIFIgIHBsYXkgYWdhaW4WDQNvdGhlciBrZXkgIHN0b3AWDgNRICAg"
        "ICAgICAgIHF1aXQgdG8gQkFTSUMA"
    ),
    "tape_greet": (
        "wwWAAADtc5uF2SKdhdkxcIfNxIE6BYjT/s2qgM3DgLcoBP4DIAn1On6Ft8w9hfH+Asq1gf4EKGz+ASgbzaqAPn/b/h8wET77"
        "2/5P5gHKtYF55ggoTxjozaqAOn6Ft8KkgK/NDoQ6fYXLVygfPgEyfoU+f9v+H9KkgD772/5P5gHKtYF55gjKpIAY5j5/2/4f"
        "MAo++9v+H9K1gRjvzaqAPgHNDoTNqoDDHICv2/724Dwg+AH0AQt4sSD7r9v+9uA8IOjJ8zoEiDL7gDIIgTIVgTIigTIvgTI8"
        "gTJJgdYFMlaBOgWIVzoGiDKfhSEQiE4jBgDLAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT"
        "/h4AHSD9ywGf5hCy0/4eAB0g/csBn+YQstP+HgAdIP3LAZ/mELLT/h4AHSD9ywGf5hCy0/4eAB0g/X5+fk4jr9v+9uA8IBAQ"
        "iTqfhT0yn4UggHrT/q/JHigdIP0+f9v+5gEoGT772/5f5gEoFnvmCCgXr9v+9uA8IBXDZ4F60/4+Acl60/4+Asl60/4+BMl6"
        "0/4+A8n7PgfT/tkqnYXZ7XubhckqA4ARCQAZfjJ/hREDABl+MoCFI34ygYUjfjKDhSN+MoSFKgOAfjJ9hSNGI34jh4eHsFd+"
        "I4eHh7BffuYBDw9PerEyi4V7sTKMhSoDgBEQABk6fYXLRygJIpOFEQADGRgM5So2XBEAARkik4XhIoeFOn+FXxYAGSKVhSoD"
        "gBEKABleI1btU5eFOn2Fy1coBctfwBgQy08oDCqXhREAQAEAG+2wySEAQBEBQAH/FzYA7bAhAFgRAVgB/wI2OO2wyTKOha8y"
        "jYX7zZ+CzdGCdjqNhTwyjYX+GCDu88khAEAGGMXlVF0BIAAJAeAA7bDh5XzGCP5YMAZnASAA7bDhJMEQ3yEgWBEAWAHgAu2w"
        "ySHgUCKJhTqOhbfKVYM6fYXLTyhIKpeFOo2F5hiEZzqNheYHDw8PhW8wASQR4FAGCMXl1QEgAO2w0eHBJBQQ8TqNhW8mACkp"
        "KSkp7VuXhRkRABgZEeBaASAA7bDJzT6DIeBaEeFaNjgBHwDtsMkqiYUGCMXlVF0cNgABHwDtsOHBJBDvySHgWhHhWjqNhbco"
        "GP4XKBQ6i4V3AR8A7bA6jIUy4Foy/1oYCTqMhXcBHwDtsM0+gyoDgBEGABlOOo2Fkdgyj4UjI0a40CoDgBEHABl+MpCFKgOA"
        "EQUAGX4ykYUhAAA6j4W3KApHOpCFXxYAGRD97VuVhRkimYWvMpKFKomFOpKFhFc6kYWFXyqZhTqQhUd+I+XWIG8mACkpKdXt"
        "W5OFGTqShV8WABl+0RIT4RDhOpKFPDKShf4IIMLJMo6FOn2Fy2fCH4Q6joXDg4L7rzKGhc12hDqOhbcgHa8yjYU6jYXNJ4Ui"
        "iYXNgoM6jYU8Mo2F/hgg6RghOn2Fy08oDSqXhREAQAEAGO2wGA0hAEARAUAB/xc2AO2wdj4BMoaFzXaE88mvMoWFzYqEdjqF"
        "hTwyhYX+JSDxyQYAeOYHXxYAITWFGTqFhZY4LE/+IDAKPh+RXzqDhc3PhHm3KBn+ITAVPiCRXzqGhbcgBTqEhRgDzeSEzc+E"
        "BHj+GCC+ycX1aCYAKSkpKSkWABkRAFgZ8XfBydU6joW3IBp4tygR/hcoDXu3KAn+HygFOouFGCU6jIUYIDp9hctPKBdoJgAp"
        "KSkpKRYAGe1bl4UZEQAYGX4YAj440clP5hjGQGd55gcPDw9vyQABAgMEAwIBOn+Ft8g6goW3wD4BMoKFIeBQIomFzT6DOoCF"
        "IeBaEeFadwEfAO2wKoeFIpmFOn+FMpCFOoGFMpGFrzKShcPPgwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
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


def load_font(path):
    """A font file = 8 bytes per glyph, one byte per pixel row, top row first (the ZX / .ch8 layout).
    768 bytes = characters 32..127; 1024 = characters 0..127; 2048 = characters 0..255."""
    try:
        d = open(path, "rb").read()
    except OSError as e:
        sys.exit(f"cannot read the font file: {e}")
    if len(d) == 768: return d
    if len(d) in (1024, 2048): return d[256:1024]
    sys.exit(f"{path}: a font file must be 768 bytes (characters 32..127), 1024 (0..127) or 2048 (0..255) - got {len(d)}")


GREET_COLS, GREET_ROWS = 28, 20          # text area of the postcard: cells 2..29 x rows 2..21 (the frame is the outer ring)


def make_greetings(path, align, ink, paper, frame, bright, font, cover_addr, once=False, pic_on_screen=False,
                   hint="", hint_ink=7, hint_paper=2, effect="slide", ecolor=5):
    import textwrap
    try:
        raw = open(path, "rb").read()
    except OSError as e:
        sys.exit(f"cannot read the greetings file: {e}")
    text = raw.decode("ascii", errors="replace").replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    lines = []
    for ln in text.split("\n"):
        ln = "".join(ch if 32 <= ord(ch) < 127 else ("?" if ord(ch) > 127 or ch == "\ufffd" else " ") for ch in ln).rstrip()
        lines += textwrap.wrap(ln, width=GREET_COLS, break_long_words=True, break_on_hyphens=False,
                               replace_whitespace=False, drop_whitespace=True) or [""]
    while lines and not lines[0]: lines.pop(0)
    while lines and not lines[-1]: lines.pop()
    if not lines: sys.exit(f"{path}: no text")
    if len(lines) > GREET_ROWS:
        sys.exit(f"{path}: {len(lines)} lines after wrapping, the postcard holds {GREET_ROWS} (lines are {GREET_COLS} characters wide)")
    w = max(len(t) for t in lines)
    pad = (lambda t: t.center(w)) if align == "center" else (lambda t: t.ljust(w))
    body = "".join(pad(t) for t in lines).encode("ascii")
    x0 = 2 + (GREET_COLS - w) // 2
    y0 = 2 + (GREET_ROWS - len(lines)) // 2
    hint = "".join(ch for ch in hint if 32 <= ord(ch) < 127)
    if len(hint) > 32: sys.exit(f"the hint is {len(hint)} characters, the screen is 32 wide")
    hx0 = (32 - len(hint)) // 2
    hattr = 0x80 | 0x40 | (hint_paper << 3) | hint_ink                # FLASH + BRIGHT
    flags = ((1 if font else 0) | (2 if cover_addr else 0) | (4 if once else 0) | (8 if pic_on_screen else 0) |
             (16 if effect == "wave" else 0))
    head = struct.pack("<BBBBBBBBBBHBBBB", flags, ink, paper, frame, bright, x0, y0, w, len(lines), len(hint), cover_addr,
                       hattr, hx0, 0x40 | (ecolor << 3) | ecolor, (ecolor << 3) | ecolor)
    assert len(head) == 16
    return head + (font or b"") + hint.encode("ascii") + body, len(lines)


def cmd_tap(a):
    n, border, pages, rate, dur, stream, raw = read_zxa(a.input)
    if n < MIN_N:
        sys.exit(f"{a.input} was made with n={n}; the player now needs n >= {MIN_N} (it tests the keyboard after every byte). "
                 f"Re-encode with --rate {int(rate_of(MIN_N))} or lower.")
    scr = load_scr(a.scr) if a.scr else None
    audio = raw[:16 + pages * 256]
    load = b"\xef\x22\x22\xaf"                                  # LOAD ""CODE
    scrload = b"\xef\x22\x22\xaa"                               # LOAD ""SCREEN$
    if a.cover_once and not a.greetings:
        sys.exit("--cover-once only makes sense together with --greetings")
    if a.greetings:
        # ---- postcard build: page 1 = cover (the .scr, or blank) with the music, page 2 = greetings, SPACE flips
        for v, nm in ((a.greetings_ink, "ink"), (a.greetings_paper, "paper"), (a.greetings_frame, "frame"),
                      (a.hint_ink, "hint-ink"), (a.hint_paper, "hint-paper"), (a.effect_colour, "effect-colour")):
            if not 0 <= v <= 7: sys.exit(f"--{nm if nm.startswith(('hint','effect')) else 'greetings-' + nm} must be 0..7")
        hint = "" if a.no_hint else "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in a.hint)   # like all other text: non-ASCII -> ?
        hkw = dict(hint=hint, hint_ink=a.hint_ink, hint_paper=a.hint_paper, effect=a.effect, ecolor=a.effect_colour)
        AUD = 0x8800
        font = load_font(a.greetings_font) if a.greetings_font else None
        once = a.cover_once
        extras, nlines = make_greetings(a.greetings, a.greetings_align, a.greetings_ink, a.greetings_paper,
                                        a.greetings_frame, a.greetings_bright, font, 0, once, bool(once and scr), **hkw)
        cover_len = 6912 if (scr and not once) else 0       # "cover once": the picture goes straight into the screen

        room = 0x10000 - (AUD + 16) - len(extras) - cover_len
        pages_fit = room // 256
        if pages > pages_fit:
            secs = pages_fit * 256 * 8 / rate
            if not a.fit_audio:
                sys.exit(f"the audio is {pages} pages ({dur / 1000:.1f} s) but with the postcard "
                         f"({len(extras)} B of greetings{' + font' if font else ''}{', 6912 B cover picture' if cover_len else ''}) "
                         f"only {pages_fit} pages ({secs:.1f} s) fit.\n"
                         f"Re-encode with --max-pages {pages_fit} (or a shorter --seconds), add --fit-audio to cut it here"
                         f"{'' if once or not scr else ', or use --cover-once so the cover picture takes no memory'}.")
            pages = pages_fit
            audio = bytearray(audio[:16 + pages * 256])
            audio[6] = pages
            audio[12:16] = struct.pack("<I", int(secs * 1000))
            audio = bytes(audio)
            print(f"note: audio cut to {pages} pages = {secs:.1f} s to make room for the postcard", file=sys.stderr)
        ea = AUD + len(audio)
        ca = ea + len(extras)
        extras, nlines = make_greetings(a.greetings, a.greetings_align, a.greetings_ink, a.greetings_paper,
                                        a.greetings_frame, a.greetings_bright, font, ca if (scr and not once) else 0,
                                        once, bool(once and scr), **hkw)
        player = bytearray(player_bin("tape_greet"))
        player[3:5] = struct.pack("<H", ea)                    # `extra` pointer in the player
        blocks = [(bytes(player), "player", 0x8000), (audio, "audio", AUD), (extras, "postcard", ea)]
        prog_lines = [b"\xfd" + _num(32767), load, load, load]
        if scr and once:                                    # shown once: loaded last (nothing can overprint it), no buffer
            blocks.append((scr, "cover", 0x4000)); prog_lines.append(scrload)
        elif scr:
            blocks.append((scr, "cover", ca)); prog_lines.append(load)
        prog_lines.append(b"\xf9\xc0" + _num(32768))
        if a.scr_first: print("note: --scr-first has no meaning with --greetings", file=sys.stderr)
        what = (f"postcard: {nlines} greeting lines{', own font' if font else ', ROM font'}"
                f"{', cover picture shown once (no memory used)' if scr and once else ', cover picture in a buffer' if scr else ', blank cover'}"
                f", {a.effect} effect{', hint \"' + hint + '\"' if hint else ', no hint'}")
    else:
        player = player_bin("tape_scr" if scr else "tape")
        blocks = [(player, "player", 0x8000), (audio, "audio", 0x8400)]
        prog_lines = [b"\xfd" + _num(32767)]                      # CLEAR 32767
        if scr is None:
            prog_lines += [load, load]
        elif a.scr_first:    # picture visible while loading; the loader's "Bytes:" text overprints its bottom rows
            prog_lines += [scrload, load, load]
            blocks = [(scr, "picture", 0x4000)] + blocks
        else:                # default: picture last, so nothing can overprint it
            prog_lines += [load, load, scrload]
            blocks = blocks + [(scr, "picture", 0x4000)]
        prog_lines.append(b"\xf9\xc0" + _num(32768))             # RANDOMIZE USR 32768
        what = "with screen picture" if scr else "no picture"
    prog = b"".join(_line(10 * (i + 1), l) for i, l in enumerate(prog_lines))
    tap = _header(0, "zxaudio", len(prog), 10, len(prog)) + _block(0xFF, prog)
    for data, name, addr in blocks:
        tap += _header(3, name, len(data), addr, 0x8000) + _block(0xFF, data)
    open(a.output, "wb").write(tap)
    print(f"{a.output}: {len(tap)} bytes ({what}); audio {pages * 256 * 8 / rate:.1f} s", file=sys.stderr)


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
    e.add_argument("--max-pages", type=int, default=0, help="longest stream in 256-byte pages (default 123 = all RAM; "
                   "use less to leave room for a postcard page, `tap` tells you how many fit)")
    e.set_defaults(fn=cmd_encode)
    p = sp.add_parser("preview"); p.add_argument("input"); p.add_argument("output"); p.set_defaults(fn=cmd_preview)
    t = sp.add_parser("tap"); t.add_argument("input"); t.add_argument("output")
    t.add_argument("--scr", help="native ZX .scr picture (6912 B) shown while playing; it lives in screen RAM, "
                   "so it costs the song no memory. No help text is shown in this mode, playback starts after loading")
    t.add_argument("--scr-first", action="store_true",
                   help="load the picture first (visible while the tape loads; the loader's 'Bytes:' messages "
                        "will then print over its bottom two rows)")
    t.add_argument("--greetings", metavar="TEXT.txt", help="ASCII text for a second 'postcard' page: SPACE then pushes the cover "
                   "out with a screen effect and the greetings in (and back again); the music plays on the cover page and "
                   "restarts each time you come back. Without it SPACE simply restarts the sound")
    t.add_argument("--greetings-font", metavar="FILE", help="font for the greetings: 8 bytes per glyph (one byte per pixel row, "
                   "top first), 768 B = chars 32..127, or 1024/2048 B = chars 0..127/0..255. Default: the ROM's BASIC font")
    t.add_argument("--greetings-align", choices=("center", "left"), default="center")
    t.add_argument("--greetings-ink", type=int, default=0, help="text colour 0-7 (default 0 black)")
    t.add_argument("--greetings-paper", type=int, default=7, help="page colour 0-7 (default 7 white)")
    t.add_argument("--greetings-frame", type=int, default=1, help="colour of the frame around the page 0-7 (default 1 blue)")
    t.add_argument("--greetings-bright", type=int, default=1, choices=(0, 1), help="bright colours (default 1)")
    t.add_argument("--effect", choices=("slide", "wave"), default="slide",
                   help="how the page changes: slide = the page is pushed up and out one character row at a time (default), "
                        "wave = only the colours move: a crest runs from right to left (a little wavy), blanks the old page, the new "
                        "page is put under the blank screen, and a second crest from right to left reveals it")
    t.add_argument("--effect-colour", type=int, default=5, metavar="0-7",
                   help="colour of the wave effect's crest (bright) and of the blank page it leaves (default 5 cyan)")
    t.add_argument("--hint", default="PRESS SPACE TO READ MESSAGE",
                   help="with --greetings: flashing message drawn on the bottom row of the cover page once the music has played "
                        "for the first time (default 'PRESS SPACE TO READ MESSAGE', up to 32 characters)")
    t.add_argument("--no-hint", action="store_true", help="do not show the hint")
    t.add_argument("--hint-ink", type=int, default=7, metavar="0-7"); t.add_argument("--hint-paper", type=int, default=2, metavar="0-7")
    t.add_argument("--cover-once", action="store_true", help="with --greetings: show the cover picture only once, at the start "
                   "(it is loaded straight into the screen, so it takes no memory from the sound), SPACE pushes it out for the "
                   "greetings page, and there SPACE plays the sound; the cover does not come back")
    t.add_argument("--fit-audio", action="store_true", help="with --greetings: cut the audio to the room that is left instead of failing")
    t.set_defaults(fn=cmd_tap)
    s = sp.add_parser("send"); s.add_argument("input"); s.add_argument("--out", default="/tmp/zx_rx"); s.set_defaults(fn=cmd_send)
    i = sp.add_parser("info"); i.add_argument("input"); i.set_defaults(fn=cmd_info)
    a = ap.parse_args(); a.fn(a)


if __name__ == "__main__":
    main()
