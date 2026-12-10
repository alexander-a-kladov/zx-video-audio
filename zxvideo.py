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
HDR = struct.Struct("<4sIHHII")   # magic, baud, fps*100, frame_bytes, nframes, key_len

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
            enc.budget = budget = max(8, TAPE_CAP // total_frames)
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
        f.write(HDR.pack(MAGIC, a.baud, int(a.fps * 100), budget, nf, key_len))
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


def read_zxv(path):
    raw = open(path, "rb").read()
    magic, baud, fps100, fb, nf, kl = HDR.unpack_from(raw)
    assert magic == MAGIC, "not a .zxv file"
    return baud, fps100 / 100, fb, nf, kl, raw[HDR.size:]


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
TAPE_DATA = 0x8300
TAPE_CAP = 0x10000 - TAPE_DATA - 4 - 6            # stream bytes that fit after the 4-byte header
_TAPE_PLAYER = (
    "7XMIgdkiCoHZMfCC7VY6AIMyDoEqAoMRBIMZIgyBzdmA+wEEgyEAQBYACgO3+jiAXxkKA3cjGPL+/ygy/sA4E/7gOBzmH1cK"
    "A18ZFgAKA3cjGNfmPzxfCgN3Ix0g+RjK5h/GAl8KA3cjHSD7GLw6DoF2PSD8zZaAOhCBtygDdhj0KgyBt+1CIAbN2YABBIMh"
    "AEAWABiUxdXlPn/b/i/mEU8++9v+L+YBB7FPOg+BL6FfeTIPgctDKAg6EIHuATIQgctLwvmAy2MoCzoRgTzmBzIRgdP+4dHB"
    "ySEAQBEBQAH/FzYA7bAhAFgRAVgB/wI2OO2wOhGB0/7JPgfT/tkqCoHZ7XsIgfvJAAAAAAAAAAAABw=="
)


def tape_player():
    f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "player_tape.bin")
    if os.path.exists(f):
        return open(f, "rb").read()
    import base64
    return base64.b64decode(_TAPE_PLAYER)


def trim_frame(chunk):
    """The .zxv frames are padded with FF to a constant size for the serial link; a tape doesn't
    need that. Walk the tokens and keep everything up to and including the first end-of-frame."""
    i, n = 0, len(chunk)
    while i < n:
        t = chunk[i]
        if t == 0xFF: return chunk[:i + 1]
        if t < 0x80: i += 2
        elif t < 0xC0: i += 2 + (t & 0x3F)
        elif t < 0xE0: i += 2
        else: i += 3
    return chunk + b"\xff"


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


def cmd_tap(a):
    baud, fps, fb, nf, kl, data = read_zxv(a.input)
    k = a.interrupts or max(1, round(50 / fps))
    eff = 50.0 / k
    if abs(eff - fps) / fps > 0.03:
        print(f"note: the video was encoded for {fps:g} fps but the tape player runs at 50/{k} = {eff:g} fps "
              f"(it will play {100 * (eff / fps - 1):+.0f}% in speed). Encode with --fps {eff:g} "
              f"(possible: 25, 16.67, 12.5, 10, 8.33, 7.14, 6.25, 5.56, 5 ...) or pass --interrupts.", file=sys.stderr)
    sizes = ([kl] if kl else []) + [fb] * nf
    stream, pos = bytearray(), 0
    for s_ in sizes:
        stream += trim_frame(data[pos:pos + s_]); pos += s_
    if len(stream) > TAPE_CAP:
        sys.exit(f"the video needs {len(stream)} bytes but the tape player has room for {TAPE_CAP}.\n"
                 f"Re-encode with --fit-tape (sizes frames to fit), or fewer frames (--duration), a lower --fps, "
                 f"a smaller --size, or a smaller --frame-bytes / --bps.")
    video = bytes([k, 0]) + struct.pack("<H", len(stream)) + bytes(stream)
    player = tape_player()
    prog = b"".join(_tline(10 * (i + 1), l) for i, l in enumerate([
        b"\xfd" + _tnum(32767),                      # CLEAR 32767
        b"\xef\x22\x22\xaf",                        # LOAD ""CODE   (player)
        b"\xef\x22\x22\xaf",                        # LOAD ""CODE   (video)
        b"\xf9\xc0" + _tnum(32768)]))               # RANDOMIZE USR 32768
    tap = (_theader(0, "zxvideo", len(prog), 10, len(prog)) + _tblock(0xFF, prog) +
           _theader(3, "player", len(player), 0x8000, 0x8000) + _tblock(0xFF, player) +
           _theader(3, "video", len(video), TAPE_DATA, 0x8000) + _tblock(0xFF, video))
    open(a.output, "wb").write(tap)
    frames = len(sizes)
    print(f"{a.output}: {frames} frames at {eff:g} fps = {frames / eff:.1f} s per loop, stream {len(stream)} B "
          f"({TAPE_CAP - len(stream)} B free), tape {len(tap)} B", file=sys.stderr)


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
