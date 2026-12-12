#!/usr/bin/env python3
"""
zxvideo.py - video -> 1-bit dithered 256x192 -> ZX Spectrum RS232 stream

  encode   video.mp4 out.zxv [--fps 6 --baud 9600 ...]   convert (offline)
  preview  out.zxv preview.mp4                           decode the stream like the
                                                         Spectrum would, render to mp4
  play     out.zxv --out /tmp/zx_rx                      stream to a FIFO (Fuse) ...
  play     out.zxv --serial /dev/ttyUSB0 --baud 9600     ... or a real serial port
  test     test.zxv                                      test-pattern stream (timing check)

Needs: python3, numpy, ffmpeg in PATH.   (pyserial only for --serial)

---------------------------------------------------------------------------------
Why it works this way
  * Line speed is ~960 bytes/s at 9600 baud, a raw 1-bit frame is 6144 bytes, so every
    frame is a *delta* against what the Spectrum currently shows (the host keeps a
    mirror of the Spectrum screen).
  * Per frame the encoder has a byte budget (baud/10/fps).  It ranks changed 8-pixel
    cells by error (bits wrong, plus an ageing term so nothing starves), takes as
    many as fit in the budget and packs them in screen-memory order.
  * The stream is continuous: every frame is padded to exactly `budget` bytes with
    0xFF (= end-of-frame token), so playback time is set by the baud rate alone. No
    timers, no handshaking.
  * Ordered (Bayer) dithering + hysteresis keeps static areas bit-identical from
    frame to frame, which is what makes delta coding pay off.

Token format (shared with player.asm):
  00..7F        skip s cells, then 1 literal byte                     2 bytes
  80..BF        run: n=(t&3F)+1 literal bytes follow                  1+n
  C0..DF        fill: n=(t&1F)+2 cells all set to the next byte       2
  E0..FE        skip ((t&1F)<<8 | next) cells, then 1 literal         3
  FF            end of frame (pointer := 0)                           1
Cell offset = byte offset into the ZX bitmap (0..6143), bit=1 -> INK (black).
"""
import argparse, os, struct, subprocess, sys, time
import numpy as np

W, H = 256, 192
CELLS = 6144
MAGIC = b"ZXV1"
HDR = struct.Struct("<4sIHHII")   # v1: magic, baud, fps*100, frame_bytes, nframes, key_len
MAGIC2 = b"ZXV2"
HDR2 = struct.Struct("<4sIHHIIHHHH")   # v2 = v1 + video area x, y, w, h (pixels) on the 256x192 screen

# ---- ZX screen layout --------------------------------------------------------
_y = np.arange(H)[:, None]
_x = np.arange(32)[None, :]
OFF = (((_y & 0xC0) << 5) | ((_y & 7) << 8) | ((_y & 0x38) << 2) | _x).astype(np.int32)
POP = np.array([bin(i).count("1") for i in range(256)], dtype=np.int16)


def pack_screen(ink):
    """ink: bool array HxW (True = black pixel) -> 6144 bytes in ZX memory order."""
    scr = np.zeros(CELLS, np.uint8)
    scr[OFF] = np.packbits(ink, axis=1)
    return scr


def unpack_screen(scr):
    return np.unpackbits(scr[OFF], axis=1).astype(bool)   # HxW, True = ink


# ---- dithering ---------------------------------------------------------------
def _bayer(n):
    m = np.array([[0]])
    while m.shape[0] < n:
        m = np.block([[4 * m, 4 * m + 2], [4 * m + 3, 4 * m + 1]])
    return m


def bayer_thresholds(n, shape=(H, W)):
    m = _bayer(n)
    t = (m + 0.5) / (n * n) * 255.0
    return np.tile(t, (-(-shape[0] // n), -(-shape[1] // n)))[: shape[0], : shape[1]]


def dither_fs(g):
    """Floyd-Steinberg (slow, pure python). Returns bool 'lit' array."""
    h, w = g.shape
    buf = g.astype(np.float64).tolist()
    out = np.zeros((h, w), bool)
    for y in range(h):
        row, nxt = buf[y], buf[y + 1] if y + 1 < h else None
        for x in range(w):
            old = row[x]
            new = 255.0 if old >= 128 else 0.0
            out[y, x] = new > 0
            e = old - new
            if x + 1 < w: row[x + 1] += e * 7 / 16
            if nxt is not None:
                if x > 0: nxt[x - 1] += e * 3 / 16
                nxt[x] += e * 5 / 16
                if x + 1 < w: nxt[x + 1] += e * 1 / 16
    return out


def dither_atkinson(g):
    """Atkinson: diffuses only 6/8 of the error -> higher contrast, cleaner highlights/shadows."""
    h, w = g.shape
    buf = g.astype(np.float64).tolist()
    out = np.zeros((h, w), bool)
    for y in range(h):
        r0 = buf[y]
        r1 = buf[y + 1] if y + 1 < h else None
        r2 = buf[y + 2] if y + 2 < h else None
        for x in range(w):
            old = r0[x]
            new = 255.0 if old >= 128 else 0.0
            out[y, x] = new > 0
            e = (old - new) / 8.0
            if x + 1 < w: r0[x + 1] += e
            if x + 2 < w: r0[x + 2] += e
            if r1 is not None:
                if x > 0: r1[x - 1] += e
                r1[x] += e
                if x + 1 < w: r1[x + 1] += e
            if r2 is not None: r2[x] += e
    return out


DITHERS = ("none", "bayer2", "bayer4", "bayer8", "fs", "atkinson")
ORDERED = ("none", "bayer2", "bayer4", "bayer8")


class Ditherer:
    """size=(w,h) of the video area, offset=(x0,y0) of that area on the 256x192 screen (so the
    ordered-dither matrix keeps its phase relative to the screen).  Ordered modes + 'none' support
    temporal hysteresis (pixel flips only if clearly past its threshold) which keeps static
    areas bit-identical from frame to frame - that is what makes delta coding cheap."""
    def __init__(self, mode, hysteresis, size=(W, H), offset=(0, 0), threshold=127.5):
        if mode == "threshold": mode = "none"                    # old name
        self.mode, self.h, self.prev = mode, hysteresis, None
        w, h = size; x0, y0 = offset
        if mode == "none":
            self.thr = np.full((h, w), float(threshold))
        elif mode.startswith("bayer"):
            self.thr = bayer_thresholds(int(mode[5:]), (H, W))[y0:y0 + h, x0:x0 + w]
        else:
            self.thr = None

    def __call__(self, g):
        if self.mode == "fs": return dither_fs(g)
        if self.mode == "atkinson": return dither_atkinson(g)
        if self.prev is None or self.h <= 0:
            lit = g > self.thr
        else:
            lit = np.where(self.prev, g > self.thr - self.h, g > self.thr + self.h)
        self.prev = lit
        return lit


# ---- stream encoder / decoder ------------------------------------------------
def encode_cells(offs, vals, max_fill):
    """offs sorted ascending (python ints), vals python ints -> token bytes (no EOF)."""
    out = bytearray()
    ptr, n, i = 0, len(offs), 0
    can_fill = max_fill >= 3
    while i < n:
        j = i + 1
        while j < n and offs[j] == offs[j - 1] + 1:
            j += 1                                   # contiguous segment [i, j)
        gap = offs[i] - ptr
        if gap < 128:
            out += bytes((gap, vals[i]))
        else:
            out += bytes((0xE0 | (gap >> 8), gap & 255, vals[i]))
        k = i + 1
        while k < j:
            r = 1
            if can_fill:
                v = vals[k]
                while k + r < j and vals[k + r] == v and r < max_fill:
                    r += 1
            if r >= 3:
                out += bytes((0xC0 | (r - 2), vals[k]))
                k += r
            else:
                s = k
                while k < j and k - s < 64:
                    if can_fill and k + 2 < j and vals[k] == vals[k + 1] == vals[k + 2] and k > s:
                        break
                    k += 1
                out.append(0x80 | (k - s - 1))
                out += bytes(vals[s:k])
        ptr = offs[j - 1] + 1
        i = j
    return bytes(out)


def decode_stream(data, scr, ptr=0):
    """Same semantics as player.asm. Mutates scr (uint8[6144]); returns bytes consumed
    state (ptr). Unterminated trailing tokens are ignored."""
    i, n = 0, len(data)

    def put(v):
        nonlocal ptr
        if 0 <= ptr < CELLS:
            scr[ptr] = v
        ptr += 1

    while i < n:
        t = data[i]; i += 1
        if t < 0x80:
            if i >= n: break
            ptr += t; put(data[i]); i += 1
        elif t < 0xC0:
            c = (t & 0x3F) + 1
            for _ in range(c):
                if i >= n: return ptr
                put(data[i]); i += 1
        elif t < 0xE0:
            if i >= n: break
            c = (t & 0x1F) + 2
            v = data[i]; i += 1
            for _ in range(c): put(v)
        elif t < 0xFF:
            if i + 1 >= n: break
            ptr += ((t & 0x1F) << 8) | data[i]; put(data[i + 1]); i += 2
        else:
            ptr = 0
    return ptr


class Encoder:
    def __init__(self, budget, max_fill=8, refresh=4):
        self.budget, self.max_fill, self.refresh = budget, max_fill, refresh
        self.mirror = np.zeros(CELLS, np.uint8)          # what the Spectrum shows
        self.age = np.zeros(CELLS, np.int32)
        self.rpos = 0

    def _enc(self, sel, target):
        return encode_cells(sel.tolist(), target[sel].tolist(), self.max_fill)

    def frame(self, target, budget=None, pad=True):
        budget = budget or self.budget
        diff = self.mirror ^ target
        err = POP[diff]
        cand = np.flatnonzero(err)
        forced = np.array([], dtype=np.int64)
        if self.refresh and budget > 40:
            forced = (self.rpos + np.arange(self.refresh)) % CELLS
            if forced[0] > forced[-1]:                   # don't wrap inside one frame
                forced = np.arange(0, self.refresh)
            self.rpos = int(forced[-1]) + 1
        pri = err[cand].astype(np.int64) * 64 + np.minimum(self.age[cand], 63)
        order = cand[np.argsort(-pri, kind="stable")]

        def build(k):
            sel = np.union1d(order[:k], forced).astype(np.int64)
            return sel, (self._enc(sel, target) if len(sel) else b"")

        if budget >= 10**6:                              # unlimited (keyframe/test)
            sel, payload = build(len(order))
        else:
            lo, hi = 0, min(len(order), budget)          # largest k with size <= budget-1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(build(mid)[1]) <= budget - 1: lo = mid
                else: hi = mid - 1
            sel, payload = build(lo)
        self.age[cand] += 1
        self.age[sel] = 0
        self.mirror[sel] = target[sel]
        out = payload + b"\xff"
        if pad and budget < 10**6:
            out += b"\xff" * (budget - len(out))
        return out


# ---- video input -------------------------------------------------------------
def ffmpeg_frames(path, fps, fit, start, duration, vf_extra, w=W, h=H):
    if fit == "letterbox":
        vf = (f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black")
    elif fit == "crop":
        vf = f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h}"
    else:
        vf = f"fps={fps},scale={w}:{h}:flags=lanczos"
    if vf_extra:
        vf += "," + vf_extra
    cmd = ["ffmpeg", "-v", "error"]
    if start: cmd += ["-ss", str(start)]
    cmd += ["-i", path]
    if duration: cmd += ["-t", str(duration)]
    cmd += ["-vf", vf + ",format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    n = w * h
    while True:
        buf = p.stdout.read(n)
        if len(buf) < n: break
        yield np.frombuffer(buf, np.uint8).reshape(h, w)
    p.wait()


def synthetic_frames(fps, seconds=6, w=W, h=H):
    """No-video demo: bouncing disc over a gradient."""
    yy, xx = np.mgrid[0:h, 0:w]
    for f in range(int(fps * seconds)):
        t = f / fps
        cx = w / 2 + 0.3 * w * np.sin(t * 2.0); cy = h / 2 + 0.26 * h * np.cos(t * 1.3)
        bg = 40 + 120 * xx / w
        disc = (xx - cx) ** 2 + (yy - cy) ** 2 < (0.18 * w) ** 2
        yield np.where(disc, 235, bg).astype(np.uint8)


def parse_size(txt):
    try:
        w, h = (int(v) for v in txt.lower().replace("*", "x").split("x"))
    except ValueError:
        sys.exit("--size must look like 192x144")
    if not (8 <= w <= W and 8 <= h <= H and w % 8 == 0 and h % 8 == 0):
        sys.exit(f"--size: width and height must be multiples of 8, at most {W}x{H}")
    return w, h


# ---- commands ----------------------------------------------------------------
def cmd_encode(a):
    if a.fuse:                       # ROM-channel build: no timing windows, so long fills are fine
        a.max_fill = a.max_fill or 33
    bps = a.bps or a.baud / 10       # bytes/s the link really delivers (measure it, see README)
    budget = a.frame_bytes or int(bps * a.util / a.fps)
    max_fill = a.max_fill or (8 if a.baud <= 9600 else 3)
    vw, vh = parse_size(a.size)
    x0, y0 = (W - vw) // 2, (H - vh) // 2                 # centred on the 256x192 screen
    enc = Encoder(budget, max_fill, a.refresh)
    dith = Ditherer(a.dither, a.hysteresis, (vw, vh), (x0, y0), a.threshold)
    if a.dither in ("fs", "atkinson") and a.hysteresis: print("note: hysteresis only applies to none/bayer dithers", file=sys.stderr)
    src = (synthetic_frames(a.fps, w=vw, h=vh) if a.input == "synthetic"
           else ffmpeg_frames(a.input, a.fps, a.fit, a.start, a.duration, a.vf, vw, vh))
    bg_lit = a.bg == "white"                              # lit pixel = paper (bit 0)
    chunks, key_len, n = [], 0, 0
    t0 = time.time()
    if a.fit_tape:                   # size every frame so the whole video just fits in the tape player's RAM
        src = list(src)
        total_frames = len(src)
        if not a.keyframe:
            enc.budget = budget = max(8, (a.tape_bytes or TAPE_CAP) // total_frames)
    for g in src:
        g = g.astype(np.float32)
        if a.gamma != 1.0: g = 255.0 * (g / 255.0) ** (1.0 / a.gamma)
        g = np.clip((g - 128) * a.contrast + 128 + a.brightness, 0, 255)
        lit = dith(g)
        if a.invert: lit = ~lit
        canvas = np.full((H, W), bg_lit, bool)            # margins: constant, cost nothing after the keyframe
        canvas[y0:y0 + vh, x0:x0 + vw] = lit
        target = pack_screen(~canvas)                     # bright -> paper (0), dark -> ink (1)
        if n == 0 and a.keyframe:
            blob = enc.frame(target, budget=10**6)
            key_len = len(blob)
            if a.fit_tape:
                enc.budget = budget = max(8, (TAPE_CAP - key_len) // max(1, total_frames - 1))
        else:
            blob = enc.frame(target)
        chunks.append(blob)
        n += 1
        if n % 25 == 0:
            print(f"\r{n} frames  {sum(map(len, chunks)) / 1024:.0f} KiB", end="", file=sys.stderr)
    nf = n - (1 if key_len else 0)
    with open(a.output, "wb") as f:
        f.write(HDR2.pack(MAGIC2, a.baud, int(a.fps * 100), budget, nf, key_len, x0, y0, vw, vh))
        for c in chunks: f.write(c)
    total = sum(map(len, chunks))
    print(f"\n{vw}x{vh} at ({x0},{y0}), dither {a.dither}: {n} frames, budget {budget} B/frame, "
          f"keyframe {key_len} B, total {total} B = {total / bps:.1f} s at {bps:.0f} B/s "
          f"({time.time() - t0:.1f}s to encode)", file=sys.stderr)


def stuff(data):
    """Transport escaping for the Fuse/ROM channel build: 00 -> 01 80, 01 -> 01 81
    (Fuse treats 0x00 on its RS232 FIFO as an escape byte)."""
    out = bytearray()
    for b in data:
        if b < 2: out += bytes((1, 0x80 | b))
        else: out.append(b)
    return bytes(out)


def read_zxv_ex(path):
    """-> baud, fps, frame_bytes, nframes, key_len, data, (video x, y, w, h)"""
    raw = open(path, "rb").read()
    if raw[:4] == MAGIC2:
        _, baud, fps100, fb, nf, kl, x, y, w, h = HDR2.unpack_from(raw)
        return baud, fps100 / 100, fb, nf, kl, raw[HDR2.size:], (x, y, w, h)
    magic, baud, fps100, fb, nf, kl = HDR.unpack_from(raw)
    assert magic == MAGIC, "not a .zxv file"
    return baud, fps100 / 100, fb, nf, kl, raw[HDR.size:], (0, 0, W, H)


def read_zxv(path):
    return read_zxv_ex(path)[:6]


def cmd_preview(a):
    baud, fps, fb, nf, kl, data = read_zxv(a.input)
    scr, ptr, pos = np.zeros(CELLS, np.uint8), 0, 0
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}",
           "-r", str(fps), "-i", "-", "-vf", f"scale={W * a.zoom}:{H * a.zoom}:flags=neighbor",
           "-pix_fmt", "yuv420p", a.output]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    sizes = ([kl] if kl else []) + [fb] * nf
    for s in sizes:
        ptr = decode_stream(data[pos:pos + s], scr, ptr); pos += s
        img = np.where(unpack_screen(scr), 0, 255).astype(np.uint8)
        p.stdin.write(img.tobytes())
    p.stdin.close(); p.wait()
    print(f"wrote {a.output}", file=sys.stderr)


def cmd_test(a):
    """Frames that exercise every token type; compare on screen with the picture."""
    enc = Encoder(10**6, max_fill=8, refresh=0)
    rows = np.arange(H)[:, None] * np.ones((1, 32), int)
    cols = np.arange(32)[None, :] * np.ones((H, 1), int)
    pats = [
        np.where(rows % 2, 0xAA, 0x55),                       # 1-pixel checkerboard
        np.where((rows // 8) % 2, 0xFF, 0x00),                # horizontal bands (fills)
        (cols * 8 + rows) % 256,                              # every byte value (literals)
        np.where(cols % 2, 0xF0, 0x0F),                       # vertical bars
        np.zeros((H, 32), int),
    ]
    out = b""
    for p in pats:
        tgt = np.zeros(CELLS, np.uint8); tgt[OFF] = p.astype(np.uint8)
        out += enc.frame(tgt, budget=10**6)
    with open(a.output, "wb") as f:
        f.write(HDR.pack(MAGIC, 9600, 100, 0, 0, len(out)) + out)
    print(f"{a.output}: {len(out)} bytes ({len(out) * 10 / 9600:.1f} s at 9600 baud)", file=sys.stderr)


# ---- stand-alone tape (no serial) ---------------------------------------------------------------
TAPE_DATA = 0x8400
TAPE_HDR = 24
ISR_STUB = 0xFDFD                                  # music build: JP isr here, vector table 0xFE00..0xFF00
TAPE_CAP = 0x10000 - TAPE_DATA - TAPE_HDR - 6     # stream bytes that fit after the 12-byte header
_TAPE_PLAYER = (
    "8+1zMoPZIjSD2THwg+1WOgCEMjiDOgSEMjuDKgKEERiEGSI2gzoBhOYBIAXNL4EYBs0pgc1LgToBhMtPxLCC+wEYhCEAQBYA"
    "CgO3+laAXxkKA3cjGPL+/ygy/sA4E/7gOBzmH1cKA18ZFgAKA3cjGNfmPzxfCgN3Ix0g+RjK5h/GAl8KA3cjHSD7GLw6OIN2"
    "PSD8zcKAOiGDtygIzaCBARiEGBc6OoO3KAN2GOYqNoO37UIgBs1LgQEYhCEAQBYAGIbF1eU+f9v+L+YRTz772/4v5gEHsU8+"
    "/tv+L+YIsU86OYMvoV95MjmDy0MoCDo6g+4BMjqDy0vCfYHLYygLOjuDPOYHMjuD0/7LWygMOgGEy1coBT4BMiGDy0MoBzo6"
    "g7fE54Lh0cHJOjuD0/7JIQBAEQFAAf8XNgDtsCEAWBEBWAH/AjY47bAY3ioIhDoGhEfF5ToFhE8GADYADSgFVF0c7bDhwc1u"
    "gRDnFgDJJHzmB8B9xiBv2HzWCGfJ8zoBhMtPKAwqEITN5oLtVj4/7Uc+B9P+2So0g9ntezKD+8nNFYKvMjqDMiGDzUuBKhSE"
    "XiNWI34yIoMjIyIkg+spKSkiJoM6BoRfFgAZIiiDKjZcEQABGSIqgyEAACIsgzoig3Y9IPyv2/7mH/4fICHNIIIiLoPNQIIq"
    "LIMjIiyD7Vsog7ftUjjXIQAAIiyDGM/NFYLDS4Gv2/7mH/4fyHYY9SoIhDoGhD3IR8XlzW6BVF3h1ToFhE8GAOvtsOHBEOrJ"
    "KiyD7Vsmg7ftUjBXKiyDfeYHXxYAKiqDGSIwgyosg8s8yx3LPMsdyzzLHeshAAA6BYRHGRD97VskgxntWy6D7UswgzoFhDIj"
    "g34j5dYgbyYAKSkpCX4SE+E6I4M9MiODIOfJKi6DOgWERzYAIxD7ySoKhHy1KAQ6B4R3KhKE7VsMhM3kgiEA/hEB/gEAATb9"
    "7bA+wzL9/SH2giL+/T7+7UftXsnVyek6AYTLT8jzKhCEzeaC+8n1xdXl3eX95dkI9cXV5To6g7cgBioOhM3mguHRwfEI2f3h"
    "3eHh0cHx++1NAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAH"
)


def tape_player():
    f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "player_tape.bin")
    if os.path.exists(f):
        return open(f, "rb").read()
    import base64
    return base64.b64decode(_TAPE_PLAYER)


def _tblock(flag, data):
    p = bytes([flag]) + data
    c = 0
    for b in p: c ^= b
    return struct.pack("<H", len(p) + 1) + p + bytes([c])


def _theader(typ, name, length, p1, p2):
    return _tblock(0, bytes([typ]) + name.ljust(10).encode()[:10] + struct.pack("<HHH", length, p1, p2))


def _tnum(n): return str(n).encode() + b"\x0e\x00\x00" + struct.pack("<H", n) + b"\x00"


def _tline(no, body):
    body += b"\x0d"
    return struct.pack(">H", no) + struct.pack("<H", len(body)) + body


def load_scr(path):
    d = open(path, "rb").read()
    if len(d) == 6144: d += bytes([0x38]) * 768            # bitmap only: black ink on white paper
    if len(d) != 6912: sys.exit(f"{path}: a .scr file must be 6912 bytes (or 6144 bitmap-only), got {len(d)}")
    return d


def cell_rect_mask(cx0, cx1, y0, y1):
    """bool[6144] of the bitmap cells covering columns cx0..cx1 (8-pixel cells) and pixel rows y0..y1."""
    m = np.zeros(CELLS, bool)
    m[OFF[y0:y1 + 1, cx0:cx1 + 1]] = True
    return m


def make_credits(path, cells, rows, align, speed, music):
    """ASCII text file -> credits block: u16 lines, u8 speed, 0, then lines x `cells` characters, centred or
    left aligned. Long lines are word-wrapped to the width of the clear rectangle (one character per cell)."""
    import textwrap
    try:
        raw = open(path, "rb").read()
    except OSError as e:
        sys.exit(f"cannot read the credits file: {e}")
    text = raw.decode("ascii", errors="replace").replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    lines = []
    for ln in text.split("\n"):
        ln = "".join(ch if 32 <= ord(ch) < 127 else ("?" if ord(ch) > 127 or ch == "\ufffd" else " ") for ch in ln).rstrip()
        parts = textwrap.wrap(ln, width=cells, break_long_words=True, break_on_hyphens=False,
                              replace_whitespace=False, drop_whitespace=True) or [""]
        lines += parts
    while lines and not lines[-1]: lines.pop()
    if not lines: sys.exit(f"{path}: no text")
    if len(lines) > 4000: sys.exit(f"{path}: {len(lines)} lines is too many")
    pad = (lambda t: t.center(cells)) if align == "center" else (lambda t: t.ljust(cells))
    body = "".join(pad(t) for t in lines).encode("ascii")
    # time needed per scrolled pixel row: move (rows-1) rows of `cells` bytes, then draw one row of text
    cost = (rows - 1) * (21 * cells + 75) + cells * 110 + 3000
    need = -(-int(cost * (1.45 if music else 1.15)) // 69888)
    spd = speed if speed else max(3, need)
    if spd < need:
        print(f"note: --credits-speed {spd} is faster than this window can scroll ({need} interrupts per pixel "
              f"row needed{' with music' if music else ''}): the scroll will stutter", file=sys.stderr)
    if not 1 <= spd <= 255: sys.exit("--credits-speed must be 1..255")
    return struct.pack("<HBB", len(lines), spd, 0) + body, len(lines), spd


def cmd_tap(a):
    baud, fps, fb, nf, kl, data, (vx, vy, vw, vh) = read_zxv_ex(a.input)
    k = a.interrupts or max(1, round(50 / fps))
    eff = 50.0 / k
    if abs(eff - fps) / fps > 0.03:
        print(f"note: the video was encoded for {fps:g} fps but the tape player runs at 50/{k} = {eff:g} fps "
              f"(it will play {100 * (eff / fps - 1):+.0f}% in speed). Encode with --fps {eff:g} "
              f"(possible: 25, 16.67, 12.5, 10, 8.33, 7.14, 6.25, 5.56, 5 ...) or pass --interrupts.", file=sys.stderr)
    # what the Spectrum displayed after every frame of the serial-link stream
    sizes = ([kl] if kl else []) + [fb] * nf
    scr, ptr, pos, states = np.zeros(CELLS, np.uint8), 0, 0, []
    for s_ in sizes:
        ptr = decode_stream(data[pos:pos + s_], scr, ptr); pos += s_
        states.append(scr.copy())

    # --- geometry: video pixels, and the rectangle that is wiped on every loop
    vx0c, vx1c, vy0, vy1 = vx // 8, (vx + vw - 1) // 8, vy, vy + vh - 1
    pic = load_scr(a.scr) if a.scr else None
    if a.clear_rect:
        try:
            rx, ry, rw, rh = (int(v) for v in a.clear_rect.replace("x", ",").split(","))
        except ValueError:
            sys.exit("--clear-rect must be X,Y,W,H in pixels, e.g. 32,24,192,144")
        if rw < 1 or rh < 1 or rx < 0 or ry < 0 or rx + rw > W or ry + rh > H:
            sys.exit(f"--clear-rect must lie inside the {W}x{H} screen")
        c0, c1, r0, r1 = rx // 8, (rx + rw - 1) // 8, ry, ry + rh - 1       # rounded outwards to whole cells
        if not (c0 <= vx0c and c1 >= vx1c and r0 <= vy0 and r1 >= vy1):
            sys.exit(f"--clear-rect (cells {c0}..{c1}, rows {r0}..{r1}) must contain the video area "
                     f"(x {vx}..{vx + vw - 1}, y {vy}..{vy1}), otherwise old frames would stay on screen after a loop")
    elif pic is not None:
        c0, c1, r0, r1 = vx0c, vx1c, vy0, vy1             # with a picture: only the video area
    else:
        c0, c1, r0, r1 = 0, 31, 0, H - 1                   # no picture: the whole screen, as a plain clear
    R = cell_rect_mask(c0, c1, r0, r1)

    # --- target screens T_i, and the screen S0 the loop restarts from
    if pic is not None:
        P = np.frombuffer(pic[:6144], np.uint8)
        vm = np.zeros((H, W), bool); vm[vy:vy + vh, vx:vx + vw] = True
        M = pack_screen(vm)                               # 1 bits = video pixels
        targets = [(st & M) | (P & ~M) for st in states]  # video pixels from the video, the rest from the picture
        S0 = P.copy(); S0[R] = 0
    else:
        targets = states
        S0 = np.zeros(CELLS, np.uint8)
    if not R.all():
        for i, t in enumerate(targets):
            if (t[~R] != targets[0][~R]).any():
                sys.exit(f"frame {i}: the video changes cells outside the clear rectangle; enlarge --clear-rect")

    # --- re-encode as plain deltas: no byte budget on a tape, so every change goes in, with long fills
    enc = Encoder(10**6, max_fill=33, refresh=0)
    enc.mirror = S0.copy()
    stream = b"".join(enc.frame(t, budget=10**6) for t in targets)
    ay = None
    cap = TAPE_CAP
    if a.ay_music:
        if not a.ay_player:
            sys.exit("--ay-music needs --ay-player: the assembled AY player binary (e.g. Sergey Bulba's PTxPlay "
                     "assembled for ZX, see README). It is not bundled.")
        music = open(a.ay_music, "rb").read()
        player_ay = open(a.ay_player, "rb").read()
        pa = int(a.ay_player_addr, 0)
        ma = int(a.ay_music_addr, 0) if a.ay_music_addr else pa + len(player_ay)
        fmt = a.ay_format or ("pt3" if a.ay_music.lower().endswith(".pt3") else "pt2")
        try:
            off_init, off_play, off_mute, off_setup = (int(v) for v in a.ay_offsets.split(","))
        except ValueError:
            sys.exit("--ay-offsets must be INIT,PLAY,MUTE,SETUP offsets from the player start, e.g. 3,5,8,10 (SETUP -1 = none)")
        setup = a.ay_setup if a.ay_setup is not None else (2 if fmt == "pt2" else 0) | (1 if a.ay_noloop else 0)
        for name, lo, ln in (("AY player", pa, len(player_ay)), ("AY music", ma, len(music))):
            if lo < TAPE_DATA + TAPE_HDR + 64 or lo + ln > ISR_STUB:
                sys.exit(f"{name} at {lo:#06x}..{lo + ln - 1:#06x} must lie inside {TAPE_DATA + TAPE_HDR:#06x}..{ISR_STUB - 1:#06x} "
                         f"(0xFDFD.. is the interrupt vector of the music build)")
        if pa < ma + len(music) and ma < pa + len(player_ay):
            sys.exit("the AY player and the music overlap; set --ay-music-addr (PTxPlay's variables follow its code)")
        cap = min(pa, ma) - (TAPE_DATA + TAPE_HDR) - 6
        ay = dict(player=player_ay, pa=pa, music=music, ma=ma, setup=setup & 255,
                  init=pa + off_init, play=pa + off_play, mute=pa + off_mute,
                  setupa=(pa + off_setup) if off_setup >= 0 else 0, fmt=fmt)
    if len(stream) > cap:
        sys.exit(f"the video needs {len(stream)} bytes but the tape player has room for {cap}"
                 f"{' (the AY player and music take the memory above ' + hex(min(pa, ma)) + ')' if ay else ''}.\n"
                 f"Re-encode with --fit-tape (sizes frames to fit), or fewer frames (--duration), a lower --fps, "
                 f"a smaller --size, or a smaller --frame-bytes / --bps.{' With --fit-tape add --tape-bytes ' + str(cap) + '.' if ay else ''}")

    credits = None
    if a.credits:
        credits, n_lines, c_speed = make_credits(a.credits, c1 - c0 + 1, r1 - r0 + 1, a.credits_align,
                                                 a.credits_speed, bool(ay))
        if len(stream) + len(credits) > cap:
            room = cap - len(credits)
            hint = (f"make the video smaller (encode with --fit-tape --tape-bytes {room})" if room > 1000 else
                    f"shorten the credits: they alone ({len(credits)} B) leave only {max(room, 0)} B for the video")
            sys.exit(f"the video ({len(stream)} B) and the credits ({len(credits)} B) need {len(stream) + len(credits)} bytes "
                     f"but there is room for {cap}.\n{hint[0].upper() + hint[1:]}.")
    flags = (1 if pic is not None else 0) | (2 if ay else 0) | (4 if credits else 0)
    addr = 0x4000 + int(OFF[r0, c0])
    head = (bytes([k, flags]) + struct.pack("<H", len(stream)) +
            bytes([a.border & 7, c1 - c0 + 1, r1 - r0 + 1, ay["setup"] if ay else 0]) + struct.pack("<H", addr) +
            (struct.pack("<HHHHH", ay["setupa"], ay["init"], ay["play"], ay["mute"], ay["ma"]) if ay else b"\0" * 10) +
            struct.pack("<H", TAPE_DATA + TAPE_HDR + len(stream) if credits else 0) + b"\0\0")
    assert len(head) == TAPE_HDR
    video = head + stream
    player = tape_player()
    lines = [b"\xfd" + _tnum(32767),                     # CLEAR 32767
             b"\xef\x22\x22\xaf",                        # LOAD ""CODE   (player)
             b"\xef\x22\x22\xaf"]                        # LOAD ""CODE   (video)
    if credits: lines.append(b"\xef\x22\x22\xaf")                # LOAD ""CODE   (credits text)
    if ay: lines += [b"\xef\x22\x22\xaf", b"\xef\x22\x22\xaf"]      # LOAD ""CODE x2 (AY player, music)
    if pic is not None: lines.append(b"\xef\x22\x22\xaa")   # LOAD ""SCREEN$  (last: the loader's text can't touch it)
    lines.append(b"\xf9\xc0" + _tnum(32768))              # RANDOMIZE USR 32768
    prog = b"".join(_tline(10 * (i + 1), l) for i, l in enumerate(lines))
    tap = (_theader(0, "zxvideo", len(prog), 10, len(prog)) + _tblock(0xFF, prog) +
           _theader(3, "player", len(player), 0x8000, 0x8000) + _tblock(0xFF, player) +
           _theader(3, "video", len(video), TAPE_DATA, 0x8000) + _tblock(0xFF, video))
    if credits:
        tap += _theader(3, "credits", len(credits), TAPE_DATA + TAPE_HDR + len(stream), 0x8000) + _tblock(0xFF, credits)
    if ay:
        tap += (_theader(3, "ayplayer", len(ay["player"]), ay["pa"], 0x8000) + _tblock(0xFF, ay["player"]) +
                _theader(3, "music", len(ay["music"]), ay["ma"], 0x8000) + _tblock(0xFF, ay["music"]))
    if pic is not None:
        tap += _theader(3, "picture", len(pic), 0x4000, 0x8000) + _tblock(0xFF, pic)
    open(a.output, "wb").write(tap)
    frames = len(sizes)
    print(f"{a.output}: {frames} frames at {eff:g} fps = {frames / eff:.1f} s per loop, stream {len(stream)} B "
          f"({cap - len(stream)} B free), tape {len(tap)} B | border {a.border & 7}, "
          f"{'credits ' + str(n_lines) + ' lines, speed ' + str(c_speed) + ', ' if credits else ''}"
          f"{'AY ' + ay['fmt'] + ' music ' + str(len(ay['music'])) + ' B at ' + hex(ay['ma']) + ', player at ' + hex(ay['pa']) + ', ' if ay else ''}"
          f"{'picture, ' if pic is not None else ''}cleared each loop: x {c0 * 8}..{c1 * 8 + 7}, y {r0}..{r1}", file=sys.stderr)


def cmd_play(a):
    baud, fps, fb, nf, kl, data = read_zxv(a.input)
    input("Press any key on the Spectrum (player banner), THEN press ENTER here to start streaming: ")
    if a.serial:
        import serial
        port = serial.Serial(a.serial, a.baud or baud, bytesize=8, parity="N", stopbits=1,
                             rtscts=False)
        write = port.write
    else:
        if not os.path.exists(a.out):
            os.mkfifo(a.out)
        fd = os.open(a.out, os.O_WRONLY)       # opened late, once the Spectrum is ready
        write = lambda b: os.write(fd, b)
    if a.stuff if a.stuff is not None else not a.serial:   # default: on for FIFO/Fuse, off for serial
        data = stuff(data)
    chunk, pos, t0 = 128, 0, time.time()
    while pos < len(data):
        b = data[pos:pos + chunk]
        while b:
            n = write(b) or 0
            b = b[n:] if isinstance(n, int) and n < len(b) else b""
        pos += chunk
        if a.pace:                                  # optional real-time pacing
            delay = t0 + pos * 10 / (a.baud or baud) - time.time()
            if delay > 0: time.sleep(delay)
    print("done", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    e = sp.add_parser("encode", help="video -> .zxv")
    e.add_argument("input", help="video file, or 'synthetic' for a demo")
    e.add_argument("output")
    e.add_argument("--fps", type=float, default=6.0)
    e.add_argument("--baud", type=int, default=9600, choices=(9600, 19200))
    e.add_argument("--bps", type=float, default=0,
                   help="real bytes/s of the link (default baud/10); use the measured value for Fuse")
    e.add_argument("--fuse", action="store_true", help="preset for player_fuse*.tap (long fills allowed)")
    e.add_argument("--frame-bytes", type=int, default=0, help="bytes per frame (overrides --bps/--fps based budget)")
    e.add_argument("--tape-bytes", type=int, default=0,
                   help="with --fit-tape: stream bytes available (default: all RAM; smaller when AY music/player are added, "
                        "see `tap` which prints the room left)")
    e.add_argument("--fit-tape", action="store_true",
                   help="for the `tap` command: choose the per-frame budget so the whole video fills the tape player's RAM")
    e.add_argument("--util", type=float, default=1.0, help="fraction of the line bandwidth to use")
    e.add_argument("--dither", default="bayer8", choices=DITHERS + ("threshold",),
                   help="none = plain threshold, bayer2/4/8 = ordered, fs = Floyd-Steinberg, atkinson")
    e.add_argument("--threshold", type=float, default=127.5, help="level for --dither none (0-255)")
    e.add_argument("--size", default="256x192",
                   help="video area WxH, multiples of 8, max 256x192; shown centred on the screen")
    e.add_argument("--bg", default="white", choices=("white", "black"),
                   help="colour of the screen around a smaller video (white matches the default border)")
    e.add_argument("--gamma", type=float, default=1.0, help=">1 brightens midtones")
    e.add_argument("--hysteresis", type=float, default=24.0,
                   help="none/bayer only: grey-level margin before a pixel may flip (0 = off)")
    e.add_argument("--contrast", type=float, default=1.0)
    e.add_argument("--brightness", type=float, default=0.0)
    e.add_argument("--invert", action="store_true")
    e.add_argument("--fit", default="letterbox", choices=("letterbox", "crop", "stretch"))
    e.add_argument("--start", type=float, default=0)
    e.add_argument("--duration", type=float, default=0)
    e.add_argument("--vf", default="", help="extra ffmpeg filters, e.g. 'eq=gamma=1.4'")
    e.add_argument("--max-fill", type=int, default=0, help="longest fill token (default 8 @9600, 3 @19200)")
    e.add_argument("--refresh", type=int, default=4, help="cells re-sent per frame regardless of change")
    e.add_argument("--no-keyframe", dest="keyframe", action="store_false",
                   help="don't send the first frame in full (picture builds up progressively)")
    e.set_defaults(fn=cmd_encode)

    v = sp.add_parser("preview", help="decode .zxv to an mp4")
    v.add_argument("input"); v.add_argument("output")
    v.add_argument("--zoom", type=int, default=3)
    v.set_defaults(fn=cmd_preview)

    t = sp.add_parser("test", help="write a test-pattern stream")
    t.add_argument("output"); t.set_defaults(fn=cmd_test)

    tp = sp.add_parser("tap", help=".zxv -> stand-alone looping tape (player + video, no serial interface)")
    tp.add_argument("input"); tp.add_argument("output")
    tp.add_argument("--interrupts", type=int, default=0,
                    help="frame time in 50 Hz interrupts (default: from the video's fps; fps = 50/k)")
    tp.add_argument("--border", type=int, default=7, choices=range(8), metavar="0-7",
                    help="border colour (0 black 1 blue 2 red 3 magenta 4 green 5 cyan 6 yellow 7 white)")
    tp.add_argument("--scr", help="background picture, a native ZX .scr (6912 B): shown around the video and kept "
                                  "intact; only the video area (or --clear-rect) is wiped on every loop")
    tp.add_argument("--ay-music", metavar="FILE", help="AY module (.pt2 / .pt3) to play continuously, needs --ay-player "
                    "and a 128K (or 48K + AY interface) Spectrum")
    tp.add_argument("--ay-player", metavar="FILE", help="assembled AY player binary, e.g. Bulba's PTxPlay built for ZX "
                    "(entry points: +3 INIT with HL = module, +5 PLAY every 1/50 s, +8 MUTE, SETUP byte at +10)")
    tp.add_argument("--ay-player-addr", default="0xC000", help="address the player binary was assembled for (default 0xC000)")
    tp.add_argument("--ay-music-addr", default="", help="where to load the module (default: right after the player binary, "
                    "which for PTxPlay is where its variables end)")
    tp.add_argument("--ay-format", choices=("pt2", "pt3"), help="module type (default: from the file extension, else pt2)")
    tp.add_argument("--ay-noloop", action="store_true", help="play the music once instead of looping")
    tp.add_argument("--ay-offsets", default="3,5,8,10", help="INIT,PLAY,MUTE,SETUP offsets from the player's start "
                    "(default 3,5,8,10 = PTxPlay; SETUP -1 = player has none)")
    tp.add_argument("--ay-setup", type=int, default=None, help="raw value for the player's SETUP byte (overrides --ay-format/--ay-noloop)")
    tp.add_argument("--credits", metavar="TEXT.txt", help="ASCII text shown as a movie-style vertical scroll, in the "
                    "clear rectangle and with the BASIC ROM font, when key C is pressed; any key then brings the video "
                    "back from its first frame. Lines are word-wrapped to the window width (one character per 8 pixels) and centred")
    tp.add_argument("--credits-align", choices=("center", "left"), default="center")
    tp.add_argument("--credits-speed", type=int, default=0, metavar="N",
                    help="50 Hz interrupts per scrolled pixel row (default: 3, or more if the window is large)")
    tp.add_argument("--clear-rect", metavar="X,Y,W,H",
                    help="screen area in pixels that is wiped on every loop (rounded out to 8-pixel cells; must "
                         "contain the video area). Default: the video area as stored in the .zxv, or the whole "
                         "screen when there is no picture")
    tp.set_defaults(fn=cmd_tap)

    p = sp.add_parser("play", help="stream .zxv to Fuse (FIFO) or a serial port")
    p.add_argument("input")
    p.add_argument("--out", default="/tmp/zx_rx", help="FIFO path for fuse --rs232-rx")
    p.add_argument("--serial", help="real serial device instead of a FIFO")
    p.add_argument("--baud", type=int, default=0)
    p.add_argument("--pace", action="store_true", help="throttle writes to the line rate")
    p.add_argument("--stuff", action=argparse.BooleanOptionalAction, default=None,
                   help="escape 00/01 bytes (needed for the Fuse/ROM-channel build; default on for FIFO)")
    p.set_defaults(fn=cmd_play)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
