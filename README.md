# ZX Spectrum 48K video/audio converter/player/tap-generator (could work Interface 1 RS232)

| file | what |
|---|---|
| `zxvideo.py` | host (Ubuntu): `encode`, `preview`, `play`, `test` |
| `player_fuse.tap` | **player for Fuse** - BASIC loader does `OPEN #4;"b"`, then the code reads bytes through the Interface 1 ROM channel (like your `INKEY$ #4` test) |
| `player_hw.tap`, `player_hw_19200.tap` | player for a **real** Interface 1 + serial cable (bit-banged receiver, 9600 / 19200 baud) |
| `player_fuse.asm` | **commented Z80 source of the Fuse video player** (build: `pasmo player_fuse.asm player_fuse.bin`, then `python3 mktap.py player_fuse.bin player_fuse.tap [19200]`) |
| `mkptxplay.py` | helper that builds Bulba's PTxPlay (AY player) for ZX from the `PTxPlay.asm` you supply (needs sjasmplus) |
| `mkfont.py`, `demo_font.fnt` | turn any TrueType font into a greetings font file (and a sample result) |
| `audiotest.py`, `postcardtest.py` | emulator tests of the beeper player: bit-exact timing, key taps, the postcard pages and push effect |
| `credtest.py` | emulator test of the credits scroll (pixel-exact model, picture untouched, video restarts, music undisturbed) |
| `aytest.py` | emulator test: AY registers of a music tape == a bare reference run of the player |
| `player_tape.asm` | Z80 source of the stand-alone looping tape player (embedded in `zxvideo.py`) |
| `player.asm`, `mktap.py` | `player.asm`: combined source incl. the real-hardware bit-banged receiver (`ROMIO`, `HANDSHAKE`, `BAUD` constants); `mktap.py`: loader-tap builder |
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

## On the Spectrum
The border never changes by itself; only `B` changes it.

| key | action |
|---|---|
| `SPACE` | pause / resume. Fuse build: a true pause - the player stops reading, the pipe fills and the host blocks, nothing is lost. Hardware build: freezes the display (stream keeps running) |
| `C` | **clear screen for the next video**: clears bitmap + attributes, resets the decoder and swallows anything left in the pipe. Works any time, also after a video has finished |
| `B` | cycle the base border colour |
| `Q` | quit to BASIC |

Playing several videos in a row: let the first one end (or stop `zxvideo.py play` with Ctrl-C), press `C`
on the Spectrum, then start `zxvideo.py play next.zxv` and press ENTER. Each `.zxv` starts with a full
keyframe, so it always begins correctly on a blank screen. (Press `C` only when the old `play` has
stopped, otherwise it keeps feeding the pipe.)

## Tuning the encoder
`--fps` is the main knob: bytes/frame = bps/fps (use the measured link rate with `--bps`, see above).

**Size** - `--size WxH` (multiples of 8, up to 256x192, default full screen). The video is scaled
(`--fit letterbox|crop|stretch`) into that area and shown **centred** on the Spectrum screen; the
surrounding screen is constant (`--bg white|black`, white matches the default border), so it costs
no bytes after the first frame. A smaller picture means fewer cells change per frame, i.e. better
quality for the same byte budget: try `--size 192x144` or `128x96`. Horizontal centring is exact
to the pixel (offset is a multiple of 4).

**Dithering** - `--dither`:
| mode | look | cost |
|---|---|---|
| `bayer8` (default) | regular crosshatch, very stable between frames | cheapest |
| `bayer4`, `bayer2` | coarser pattern, less grey levels, sharper edges | cheapest |
| `none` | plain threshold (`--threshold 0-255`): graphic/high-contrast, line art, titles | cheapest |
| `atkinson` | error diffusion with crisp highlights/shadows, classic Mac look | more flicker |
| `fs` | Floyd-Steinberg, smoothest tones | most flicker, most bytes |

`--hysteresis N` (default 24, for `none`/`bayer*`) stops pixels flickering from frame to frame; raise it
for noisy video. Error-diffusion modes ignore it and change more cells per frame, so use them with
lower `--fps` or a smaller `--size`.

Other: `--contrast/--brightness/--gamma/--invert`, `--vf "eq=saturation=0"` (any ffmpeg filter),
`--start/--duration`, `--refresh N`, `--no-keyframe`. `zxvideo.py preview movie.zxv out.mp4` shows
exactly what the Spectrum will draw.

## Stand-alone tape: video + player, no Interface 1 (`zxvideo.py tap`)
The player is only ~270 bytes, so a short video fits in the 48K together with it (about 31 KB of
video data). `tap` packs a `.zxv` and the player into one tape; it starts playing as soon as it is
loaded and **loops forever** (the screen is cleared before every restart).

```
python3 zxvideo.py encode clip.mp4 clip.zxv --fps 10 --fit-tape --size 192x144
python3 zxvideo.py tap clip.zxv clip.tap
```
* **No serial link, so no byte budget from the baud rate.** `--fit-tape` sizes every frame so the whole
  clip fills the player's RAM (first frame = full keyframe, the rest share what is left); the smaller
  the clip, the better the quality. Alternatives: `--frame-bytes N`, `--no-keyframe` (saves ~2-6 KB; the picture
  then builds up after each clear), `--start/--duration` to cut a piece. If it doesn't fit, `tap` says so.
* **Timing** comes from the 50 Hz interrupt, so the frame rate must be 50/k: 25, 16.67, 12.5, 10, 8.33,
  7.14, 6.25, 5.56, 5 ... Encode with one of those `--fps` values (`tap` warns if the speed would be off, or
  force the divisor with `--interrupts K`).
* The first frame of each loop takes longer (about 0.1 s) because the keyframe has to be drawn after the clear.
* Keys: `SPACE` pause / resume, `B` border colour, `Q` quit to BASIC. No help text is shown.
* Runs on any 48K, in Fuse with plain tape loading (no `--interface1` needed).
* `python3 tapetest.py clip.tap clip.zxv [--border N]` runs the tape in a Z80 emulator and checks every frame
  (and the picture / attributes / border) against an independent pixel-by-pixel expectation.

### Border, background picture, and the area that is wiped on every loop
```
python3 zxvideo.py tap clip.zxv clip.tap --border 1 --scr back.scr
python3 zxvideo.py tap clip.zxv clip.tap --scr back.scr --clear-rect 32,24,192,144
```
* `--border 0-7`: border colour while playing (default 7 = white; `B` still changes it).
* `--scr back.scr`: a native 6912-byte `.scr` (6144 bitmap-only is accepted too) shown **around** the video
  and kept intact, attributes included. Use a smaller `--size` when encoding (e.g. `--size 192x144`): the video
  is drawn centred over the picture, the picture shows in the margins. The picture is the last tape block, so the
  loader's messages can't overprint it. Where the video does not line up with 8-pixel cells, the picture's pixels
  are merged into those edge cells, so nothing of the picture is lost.
* **What is wiped on each loop** is the *clear rectangle*. Default: the video area, which `encode` stores in the
  `.zxv` (so the picture outside survives); with no picture the whole screen is wiped, as before.
  `--clear-rect X,Y,W,H` (pixels, rounded out to 8-pixel cells) overrides it, e.g. to wipe a bigger frame that
  contains part of the picture; the picture's pixels inside it are redrawn by the first frame after each wipe.
  It must contain the video area, otherwise `tap` stops with an explanation (old frames would remain on screen).
* `tap` re-encodes the frames from what the Spectrum would show, with no byte budget and long fills, so a tape is
  usually smaller than the same stream sent over the serial link. Old v1 `.zxv` files still work but are treated as
  full-screen video (re-encode to get the video area recorded).

### Credits scroll (`tap --credits text.txt`)
```
python3 zxvideo.py tap clip.zxv clip.tap --scr back.scr --credits credits.txt
```
Pressing **C** on the Spectrum replaces the video with a movie-style **vertical scroll** of your text (an ASCII
file), drawn with the **ROM's own BASIC font** (read through the `CHARS` system variable, so nothing is embedded),
looping until **any key** is pressed; then the video restarts from its first frame. The music, if any, keeps playing,
and `C` also works while the video is paused. Tapes built without `--credits` ignore `C`.

* **Where:** in the clear rectangle (the video area; the whole screen when there is no picture), one character per
  8-pixel cell, so a 136x80 video gives an 18-column, 10-line window. Attributes are left as they are (black on white,
  or your picture's colours), and everything outside the window - the picture - is untouched.
* **Text:** plain ASCII, one line per row. Long lines are word-wrapped to the window width (and over-long words are cut);
  lines are centred (`--credits-align left` for left aligned); blank lines make gaps; tabs become 4 spaces; anything that
  is not printable ASCII becomes `?`. The ROM font shows the backtick as a pound sign and `^` as an up arrow.
* **Speed:** `--credits-speed N` = 50 Hz interrupts per pixel row (default 3, about 17 pixel rows per second); `tap` raises it
  automatically if a big window (or music running at the same time) could not scroll that fast, and warns if you force it lower.
* **Memory:** the text takes (lines x window width) bytes, right after the video; `tap` checks that everything still fits
  (and, with music, below the AY player).
* The credits are scrolled by copying the window up one pixel row per step, so the text moves smoothly; when the last line
  has left the window the roll starts again from the top.
* Checked in the emulator against an independent pixel model, over more than a full cycle including the wrap-around
  (`credtest.py`): window, untouched picture and attributes, restart at frame 0, and (with AY music) the AY registers
  identical to a bare reference run all the time.

### AY music in the video tape (PT2 / PT3, Sergey Bulba's player)
```
python3 mkptxplay.py PTxPlay.asm ptxplay.bin                       # once: build the player (not bundled)
python3 zxvideo.py encode clip.mp4 clip.zxv --fps 10 --fit-tape --tape-bytes 14000 --size 192x144
python3 zxvideo.py tap clip.zxv clip.tap --ay-music song.pt2 --ay-player ptxplay.bin
```
The tape then plays the module continuously, independent of the video: the music keeps running across loops
(it loops by itself), `SPACE` pauses video **and** music (the AY is muted, and resumes from the same place),
`Q` mutes the AY and returns to BASIC with the ROM interrupt setup restored.

* **Hardware:** needs an AY chip: a 128K/+2/+3 (run the tape from the 128K "Tape Loader" or in 48K mode), or a 48K
  with an AY interface on the standard `$FFFD/$BFFD` ports (Melodik style). On a plain 48K the AY writes do nothing.
  The ZX build of the player writes through those ports.
* **The player is not bundled.** `PTxPlay.asm` is Sergey Bulba's universal PT2/PT3 player (it is also kept in e.g. the
  GitHub project electrified/rc2014-ym2149); `mkptxplay.py` sets it up for ZX (AY ports, ORG 0xC000, no demo
  module) and assembles it with sjasmplus. Check the player's licence before redistributing tapes. Any other player
  with the same style of entry points works: `--ay-offsets INIT,PLAY,MUTE,SETUP` (default `3,5,8,10`; SETUP -1 = none),
  `--ay-player-addr` (the ORG it was built for), `--ay-setup N` for its configuration byte.
* **How it is played:** the tape player switches to interrupt mode 2 (vector table `0xFE00..0xFF00`, `JP` at `0xFDFD`)
  and calls the player's `PLAY` on every 50 Hz interrupt, saving every register (also the alternate set, IX, IY), so
  the music is exact no matter how long a video frame takes to draw. The module type is set through the player's
  SETUP byte: `--ay-format pt2|pt3` (default: file extension, else pt2), `--ay-noloop` to play once.
* **Memory:** the player (PTxPlay is about 2.6 KB with its variables) and the module are loaded at `--ay-player-addr`
  (default `0xC000`) and `--ay-music-addr` (default: right after the player binary, where its variables end).
  Everything above `0xFDFD` is taken by the interrupt vector, and the video lives from `0x8418` up to the lowest AY
  address, so **the music costs video space**: with the defaults the stream can be about 15 KB. `tap` prints the
  room that is left; `encode --fit-tape --tape-bytes N` sizes the frames to exactly fit. To get more room,
  assemble the player for a higher address (`mkptxplay.py --org 0xE000`) and pass `--ay-player-addr 0xE000`.
* Checked in the emulator with the real PTxPlay and real `.pt2` / `.pt3` modules (`aytest.py clip.tap ptxplay.bin song.pt2
  clip.zxv`): the AY register file after every 50 Hz tick is identical to a bare reference run of the player
  (452 of 453 ticks; the last one is the quit-time mute), the video frames are unaffected, pause/resume continues
  the music exactly where it stopped. Not verified: how it sounds on real hardware, and Fuse's AY options.

## Beeper audio (separate format, `.zxa`)
`zxaudio.py` converts wav/mp3 (anything ffmpeg reads) to a 1-bit sigma-delta bit stream for
the 48K beeper. It is **not a live stream**: the beeper loop and the serial receive routine
each need the whole CPU, so the audio is loaded into RAM first (about 31 KB), then played.
Video + audio at the same time is not possible on this hardware.

```
python3 zxaudio.py encode song.mp3 song.zxa --rate 16500 --start 30 --seconds 15
python3 zxaudio.py preview song.zxa song_preview.wav        # listen before you load it
python3 zxaudio.py tap song.zxa song.tap                    # tape: load it in Fuse / real Spectrum
python3 zxaudio.py tap song.zxa song.tap --scr cover.scr    # + native .scr picture shown while playing

# or over the RS232 link, like the video player:
fuse-gtk --machine 48 --interface1 --no-rs232-handshake --rs232-rx /tmp/zx_rx \
         --rs232-tx /dev/null --auto-load --tape player_audio_serial_19200.tap
python3 zxaudio.py send song.zxa --out /tmp/zx_rx           # after pressing a key on the Spectrum
```
Capacity vs quality: ~15 s at 16.5 kHz, ~9.5 s at the maximum 26.5 kHz, ~21 s at 12 kHz (`--rate`; the
available rates are 3.5e6/(36+16n) with n >= 6, the encoder picks the nearest and keeps the pitch exact).
Expect telephone-like sound: speech and simple music are fine, dense music is noisy.

**Keys** (plain tape / `--scr` / serial builds): `SPACE` or `R` **restart the sound** (also while it plays, and after it has ended),
`Q` quits to BASIC, any other key stops the sound (then SPACE restarts it). The player now tests the keyboard **after every
byte** (about every 0.5 ms at 16 kHz) with no change to the sample timing (every bit period is still exactly 36+16n T-states -
the extra instructions are absorbed into the last bit's delay), then waits for the key to be released and settle. Before, it only
looked once per 256-byte page (~128 ms), so a normal tap often fell between two checks: in the emulator the old build reacted to
1 of 24 random 10 ms taps, the new one to 24 of 24 (also 3 ms taps, and at the fastest rate). A held key restarts only once.
Because of that test the playback rate is limited to n >= 6 (26.5 kHz); `.zxa` files made for a higher rate must be re-encoded.
(On real hardware each keyboard read is a ULA port access and may add a few T-states of contention jitter once per byte; that was
not measurable here and should be inaudible, but I could not test it on a real machine.)
`audioplayer.asm` is the player source (`SERIAL=1` RS232 download, `NOBANNER=1` picture build, `GREET=1` postcard build);
the prebuilt `audio_player_*.bin` are what `zxaudio.py tap` and `mktap.py` embed.

### Picture while playing (`tap --scr cover.scr`)
A standard 6912-byte `.scr` (a 6144-byte bitmap-only file is accepted too) is loaded straight into
screen RAM, so it costs the song no memory. In this mode the player prints no help text and starts
playing as soon as loading finishes (keys as above).
By default the picture is the *last* tape block, so the tape loader's "Bytes:" messages cannot
overprint it; `--scr-first` loads it first so it is visible while the tape loads, at the price of
those messages overprinting its bottom two rows.

### Postcard: a second page with greetings (`tap --greetings text.txt`)
```
python3 zxaudio.py tap song.zxa card.tap --scr cover.scr --greetings greetings.txt
python3 zxaudio.py tap song.zxa card.tap --scr cover.scr --greetings greetings.txt --greetings-font myfont.fnt \
        --greetings-ink 2 --greetings-paper 6 --greetings-frame 1
```
Page 1 is the cover (your `.scr`, or a blank screen) and the music plays on it, starting by itself. **SPACE** flips to page 2, the
greetings "postcard": a coloured frame and your text, centred. The change is a screen effect: the current page is **pushed up and
out of the screen one character row at a time while the other page rises into it** (the music is silent during the effect, since the
beeper loop needs the whole CPU). SPACE again pushes the cover back in and the **music restarts from the beginning** each time you
return to it. On the cover page `R` restarts the music without flipping, `Q` quits anywhere, any other key stops the music.

* **Text:** plain ASCII, word-wrapped to 28 characters, at most 20 lines (blank lines make gaps), centred or `--greetings-align left`,
  and centred vertically. Non-printable / non-ASCII characters become `?`.
* **Font:** by default the ROM's own BASIC font (read through the `CHARS` system variable, nothing embedded). `--greetings-font FILE`
  embeds your own: a raw "sprite file of letters", 8 bytes per glyph (one byte per pixel row, top row first, most significant bit =
  leftmost pixel; the ROM font layout), **768 bytes = characters 32..127** (1024 = 0..127 and 2048 = 0..255 are accepted too).
  `mkfont.py font.ttf out.fnt [--size 8 --dx 0 --dy 0 --show "Hello"]` makes one from any TrueType font (pixel fonts such as
  "Press Start 2P" come out perfectly at 8; `demo_font.fnt` is a sample made from DejaVu Sans Mono Bold with `--size 10 --dy -2`).
* **Cover shown only once (`--cover-once`):** the normal postcard keeps the cover in a 6912-byte buffer so it can come back, which
  costs sound memory. With `--cover-once` the picture is just loaded into the screen by the tape (like the plain `--scr` builds), shown
  once at the start with the music, and **never repeated**: the first SPACE pushes it out and the greetings page rises in, and from then on
  **SPACE (or R) plays the sound on the greetings page** (silent until you press it; a SPACE while it plays restarts it; Q quits). The
  greetings page stays on screen while the sound plays. Nothing is stored for the cover, so the audio keeps its full length:
  e.g. 14.8 s instead of 11.4 s at 16.5 kHz with a picture. Works with or without `--scr` (without it the first page is blank).
  `python3 zxaudio.py tap song.zxa card.tap --scr cover.scr --greetings greetings.txt --cover-once` (see `demo_postcard_once.tap`).
* **Page-change effect (`--effect slide|wave`):**
  * `slide` (default): the page is pushed up and out one character row at a time while the other rises into it.
  * `wave`: **only the colours move**. A bright crest runs across the screen from the **right edge to the left edge** (each row a little
    later or earlier than its neighbours, so the front ripples), leaving the old page blanked out in the wave colour; with nothing to see,
    the new page's bitmap is put in; then a second crest runs right to left and reveals the new page's colours. It takes about 1.5 s and the
    old picture never moves. `--effect-colour 0-7` sets the crest/blank colour (default 5, cyan).
  Both work in both directions, with or without `--cover-once`; during an effect the music is silent (the beeper needs the CPU).
* **Flashing hint on the cover:** once the music has played on the cover page (to its end, or stopped by a key) a message is drawn on the
  bottom row of the cover, **flashing** (the hardware FLASH attribute, no CPU needed): by default `PRESS SPACE TO READ MESSAGE`, white on red.
  It is drawn once, with the same font as the greetings, centred. `--hint "TEXT"` (up to 32 characters), `--hint-ink`, `--hint-paper`, or
  `--no-hint`. If you press SPACE before the music has finished, there is no hint (you found the page already); in the two-page postcard the
  cover that comes back from its buffer has no hint and it is not drawn a second time.
* **Colours:** `--greetings-ink/-paper/-frame` 0-7 (default black on white with a blue frame), `--greetings-bright 0|1`.
* **Memory:** the cover is kept in a 6912-byte buffer (the player copies it to the screen at start and for every return), the
  greetings take about 200 bytes (plus 768 with an own font) and the player grows to 940 bytes, so the audio loses about 7.5 KB:
  roughly 11 s at 16.5 kHz instead of 15 s (use `--cover-once` to avoid that). `tap` says exactly how much fits; `--fit-audio` cuts the audio to fit, or re-encode
  with `encode --max-pages N` / a shorter `--seconds`.
* The same screen effect is used in both directions; the colours move with the page in whole character rows, so there is no
  colour clash while it slides.
* Checked in the emulator (`postcardtest.py card.tap`): all 24 intermediate screens of both transitions equal an independent model
  (a tall image of the two pages with a window sliding over it, pixels and attributes), the greetings page and the restored cover are
  exact, the music is silent while on page 2 and the second playback is the whole audio from bit 0, Q quits. Not checked: how the
  effect looks and feels on a real screen (each push step takes about two frames), and the font through the real ROM: the emulator has
  no ROM, so the BASIC-font path was tested with a stand-in font placed where `CHARS` points.
