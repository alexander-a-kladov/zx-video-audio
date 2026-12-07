# ZX Spectrum 48K video player over Interface 1 RS232

| file | what |
|---|---|
| `zxvideo.py` | host (Ubuntu): `encode`, `preview`, `play`, `test` |
| `player_fuse.tap` | **player for Fuse** - BASIC loader does `OPEN #4;"b"`, then the code reads bytes through the Interface 1 ROM channel (like your `INKEY$ #4` test) |
| `player_hw.tap`, `player_hw_19200.tap` | player for a **real** Interface 1 + serial cable (bit-banged receiver, 9600 / 19200 baud) |
| `player.asm`, `mktap.py` | Z80 source (`ROMIO`, `HANDSHAKE`, `BAUD` constants) and the loader-tap builder |
| `simtest.py` | Z80-emulator tests of the real binary (`pip install z80`, needs `pasmo`) |
| `demo.zxv`, `test.zxv` | demo stream (no video needed) / test-pattern stream |

Needs `python3`, `numpy`, `ffmpeg`.

## Fuse
```
fuse-gtk --machine 48 --interface1 --no-rs232-handshake \
         --rs232-rx /tmp/zx_rx --rs232-tx /dev/null --auto-load --tape player_fuse.tap
python3 zxvideo.py play movie.zxv --out /tmp/zx_rx
```
(`mkfifo /tmp/zx_rx` once.) Order: let the tape load; the player shows a banner; press a key
on the Spectrum; then press ENTER in the `play` terminal.

Why a separate Fuse build: Fuse's RS232 is not a raw pipe. It is driven by the handshaking of the
Interface 1 ROM routines, and it uses byte 0x00 as an escape. So the Fuse build calls the ROM's
own channel input, and `play` byte-stuffs the stream (00 -> 01 80, 01 -> 01 81, handled
automatically). Fuse is not real-time-limited, so ROM speed does not matter there.

## Real hardware
`python3 zxvideo.py play movie.zxv --serial /dev/ttyUSB0 --baud 9600` with `player_hw.tap`
(8N1, no stuffing; the receive loop is cycle-timed for the chosen baud). Untested on hardware.

## Keys on the Spectrum
`SPACE` freeze/unfreeze display (stream keeps running), `B` border colour, `Q` quit to BASIC.

## Tuning the encoder
`--fps` is the main knob: bytes/frame = baud/10/fps (160 B at 6 fps / 9600). `--hysteresis`
(default 24) suppresses dither flicker, `--dither bayer8|bayer4|threshold|fs`,
`--contrast/--brightness/--invert`, `--vf "eq=gamma=1.4"`, `--fit`, `--start/--duration`,
`--refresh N`, `--no-keyframe`. `zxvideo.py preview movie.zxv out.mp4` shows what the
Spectrum will draw. `zxvideo.py test test.zxv` makes a test-pattern stream.
