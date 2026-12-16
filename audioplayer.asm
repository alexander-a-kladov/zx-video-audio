;==============================================================================
;  ZX Spectrum 48K  -  1-bit beeper audio player   (format .zxa, see zxaudio.py)
;
;  SERIAL=0 : audio block is loaded from tape at AUDIO
;  SERIAL=1 : audio is downloaded over the Interface 1 ROM channel #4 ("b") first
;  NOBANNER=1 : leave the screen as loaded (a picture), no text, start playing at once
;  GREET=1  : "postcard" build: cover picture + music on page 1, a greetings page on page 2,
;             SPACE flips between them with a screen-push effect (see below).  With the "cover once"
;             flag the cover is not kept: it is shown once, SPACE pushes it out, and on the greetings
;             page SPACE then plays the sound
;
;  Playback: one OUT (0xFE) every P = 36 + 16*n T-states (n >= 6), MSB first, interrupts off.
;  The keyboard is tested after every byte, so a key tap is seen within ~0.5 ms.
;
;  Keys   (no greetings):  SPACE or R  play again (also while playing, at once)
;                          Q  quit to BASIC       any other key  stop (then SPACE restarts)
;         (greetings)   :  SPACE  other page (the music plays on the cover page and restarts
;                          every time you come back to it)     R  restart the music
;                          Q  quit            any other key  stop the music
;==============================================================================
SERIAL      EQU 0
NOBANNER    EQU 0
GREET       EQU 0
SCREEN      EQU 0x4000
ATTR        EQU 0x5800
    IF GREET
AUDIO       EQU 0x8800              ; .zxa header (16 B) then the bit stream
STACK       EQU 0x8770
    ELSE
AUDIO       EQU 0x8400
STACK       EQU 0x83F0
    ENDIF

            ORG 0x8000
start:      jp main
extra:      DEFW 0                  ; GREET build: address of the extras block (patched by zxaudio.py)
main:       ld (oldsp),sp
            exx
            ld (savehl),hl          ; BASIC needs HL' = 0x2758 on return
            exx
            ld sp,STACK
    IF NOBANNER EQ 0
            call 0x0DAF             ; ROM: CLS
            ld a,2
            call 0x1601             ; ROM: open channel 2
            ld de,banner
pr:         ld a,(de)
            or a
            jr z,prdone
            rst 0x10
            inc de
            jr pr
prdone:     call waitrel
wkey:       xor a
            in a,(0xFE)
            or 0xE0
            inc a
            jr z,wkey
    ENDIF
    IF SERIAL
            ld a,4
            call 0x1601             ; stream 4 = OPEN #4;"b"
            call download
    ENDIF
    IF GREET
            call setup_cover        ; cover picture buffer -> screen (or a blank screen), colours
            ld a,(AUDIO+5)
            out (0xFE),a            ; border
    ENDIF
            call waitrel
mloop:      call play               ; A = why it returned: 0 end, 1 SPACE, 2 Q, 3 other key, 4 R
    IF GREET
            or a                    ; the music has played (to the end, or stopped by a key) on the cover page:
            jr z,ml_h               ; show the flashing "press SPACE" hint, once
            cp 3
            jr nz,ml_n
ml_h:       push af
            ld a,(gpage)
            or a
            call z,drawhint
            pop af
ml_n:
    ENDIF
            cp 2
            jp z,quit
            cp 4
            jr z,again
            cp 1
            jr z,space
idle:       call waitrel            ; finished (0) or stopped by another key (3): wait for a key
idl1:       ld a,0x7F
            in a,(0xFE)
            rra
            jr nc,space             ; SPACE
            ld a,0xFB
            in a,(0xFE)
            ld c,a
            and 1
            jp z,quit               ; Q
            ld a,c
            and 8
            jr z,again              ; R
            jr idl1
    IF GREET
space:      call waitrel
            ld a,(gpage)
            or a
            jp nz,again             ; "cover once": already on the greetings page, SPACE plays the sound
            xor a
            call switch             ; cover out, greetings in (the chosen effect)
            ld a,(gflags)
            bit 2,a
            jr z,gloop              ; normal postcard: two pages that SPACE flips between
            ld a,1
            ld (gpage),a
gwait:      ld a,0x7F               ; "cover once": the greetings page stays, silent, until a key
            in a,(0xFE)
            rra
            jp nc,again             ; SPACE: play the sound
            ld a,0xFB
            in a,(0xFE)
            ld c,a
            and 1
            jp z,quit               ; Q
            ld a,c
            and 8
            jp z,again              ; R
            jr gwait
gloop:      ld a,0x7F
            in a,(0xFE)
            rra
            jr nc,gback             ; SPACE: back to the cover
            ld a,0xFB
            in a,(0xFE)
            rra
            jp nc,quit              ; Q
            jr gloop
gback:      call waitrel
            ld a,1
            call switch             ; greetings out, cover in
    ELSE
space:
    ENDIF
again:      call waitrel
            jp mloop

; ---- wait until every key is up, then a few ms of settling time (contact bounce) ---------
waitrel:    xor a
            in a,(0xFE)
            or 0xE0
            inc a
            jr nz,waitrel
            ld bc,500
wr2:        dec bc
            ld a,b
            or c
            jr nz,wr2
            xor a
            in a,(0xFE)
            or 0xE0
            inc a
            jr nz,waitrel
            ret

; ---- play: returns A = 0 end of audio, 1 SPACE, 2 Q, 3 other key, 4 R -----------------------
play:       di
            ld a,(AUDIO+4)          ; n
            ld (bn0+1),a
            ld (bn1+1),a
            ld (bn2+1),a
            ld (bn3+1),a
            ld (bn4+1),a
            ld (bn5+1),a
            ld (bn6+1),a
            sub 5
            ld (bn7+1),a
            ld a,(AUDIO+5)          ; border colour bits
            ld d,a
            ld a,(AUDIO+6)          ; pages of 256 bytes
            ld (pages),a
            ld hl,AUDIO+16
            ld c,(hl)
            inc hl
            ld b,0                  ; 256 bytes per page
byteloop:
b0:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn0:        ld e,0                  ; operand patched = n
dl0:        dec e
            jr nz,dl0
b1:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn1:        ld e,0                  ; operand patched = n
dl1:        dec e
            jr nz,dl1
b2:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn2:        ld e,0                  ; operand patched = n
dl2:        dec e
            jr nz,dl2
b3:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn3:        ld e,0                  ; operand patched = n
dl3:        dec e
            jr nz,dl3
b4:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn4:        ld e,0                  ; operand patched = n
dl4:        dec e
            jr nz,dl4
b5:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn5:        ld e,0                  ; operand patched = n
dl5:        dec e
            jr nz,dl5
b6:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn6:        ld e,0                  ; operand patched = n
dl6:        dec e
            jr nz,dl6
b7:         rlc c
            sbc a,a
            and 0x10
            or d
            out (0xFE),a
bn7:        ld e,0                  ; operand patched = n-5
dl7:        dec e
            jr nz,dl7
            ld a,(hl)               ; 3 x 7 T of padding: keeps every bit period exactly equal
            ld a,(hl)
            ld a,(hl)
            ld c,(hl)               ; next byte
            inc hl
            xor a                   ; keyboard test after EVERY byte (all rows, ~0.5 ms apart at 16 kHz):
            in a,(0xFE)             ; a short tap can no longer slip between two checks
            or 0xE0
            inc a
            jr nz,keyhit            ; (7 T when not taken)
bldjnz:     djnz byteloop
            ld a,(pages)            ; ---- page boundary (one tiny timing glitch / 256 bytes)
            dec a
            ld (pages),a
            jr nz,byteloop
            ld a,d
            out (0xFE),a            ; speaker low, border as it was
            xor a                   ; reason 0: played to the end
            ret

; a key was seen: wait a moment for the contacts to settle, then find out which one
keyhit:     ld e,40
kh1:        dec e
            jr nz,kh1
            ld a,0x7F
            in a,(0xFE)
            and 1
            jr z,kh_space
            ld a,0xFB
            in a,(0xFE)
            ld e,a
            and 1
            jr z,kh_q
            ld a,e
            and 8
            jr z,kh_r
            xor a
            in a,(0xFE)
            or 0xE0
            inc a
            jr nz,kh_other
            jp bldjnz               ; nothing is down any more: it was noise, carry on playing
kh_space:   ld a,d
            out (0xFE),a
            ld a,1
            ret
kh_q:       ld a,d
            out (0xFE),a
            ld a,2
            ret
kh_r:       ld a,d
            out (0xFE),a
            ld a,4
            ret
kh_other:   ld a,d
            out (0xFE),a
            ld a,3
            ret

quit:       ei
            ld a,7
            out (0xFE),a
            exx
            ld hl,(savehl)
            exx
            ld sp,(oldsp)
            ret
    IF SERIAL
; ---- download: header (16 B) then pages*256 bytes, via ROM channel, with 00/01 stuffing
download:   ld hl,AUDIO
            ld bc,16
            call recvblk
            ld a,(AUDIO+6)
            ld b,a
            ld c,0
recvblk:    call getbs
            ld (hl),a
            inc hl
            ld a,l
            or a
            jr nz,rb1
            ld a,h                  ; border shows progress, one step per page
            and 7
            out (0xFE),a
rb1:        dec bc
            ld a,b
            or c
            jr nz,recvblk
            xor a
            out (0xFE),a
            ret
getbs:      push bc
            push de
            push hl
            call getb
            cp 1
            jr nz,gbdone
            call getb
            sub 0x80
gbdone:     pop hl
            pop de
            pop bc
            ret
getb:       call 0x15E6             ; ROM INPUT-AD: carry + A = byte
            di
            ret c
            ld a,0xFB               ; waiting: Q aborts
            in a,(0xFE)
            rra
            jr c,getb
            jp quit                 ; (quit resets SP, so the pending calls are simply dropped)
    ENDIF
    IF GREET
; =============================================================================
;  Greetings page  (GREET build)
;
;  Extras block at (extra):  +0 flags: bit0 font embedded (768 B after the header: characters
;                                      32..127, 8 bytes each), bit1 cover picture buffer present,
;                                      bit2 cover shown once (no buffer), bit3 ... and it is already on screen,
;                                      bit4 page change = attribute wave (else the push effect)
;                            +9 hint length, +12 hint attribute (flash!), +13 hint x, +14/+15 wave crest / blank attribute
;                            (the hint text sits between the font and the greeting lines)
;                            +1 ink  +2 paper  +3 frame colour  +4 bright (0/1)
;                            +5 x0  +6 y0  (first text cell)   +7 W (cells per text line)  +8 nlines
;                            +10 u16 address of the cover buffer (a 6912-byte screen dump)
;                            +16 font (if bit0), then nlines*W ASCII characters
;  Without an embedded font the ROM's BASIC font is used (CHARS system variable).
; =============================================================================
setup_cover:
            ld hl,(extra)           ; +9 hint length, +12 hint attribute, +13 hint x, +14 wave crest attr, +15 wave blank attr
            ld de,9
            add hl,de
            ld a,(hl)
            ld (hlen),a
            ld de,3
            add hl,de
            ld a,(hl)
            ld (hattr),a
            inc hl
            ld a,(hl)
            ld (hx0),a
            inc hl
            ld a,(hl)
            ld (gcrest),a
            inc hl
            ld a,(hl)
            ld (gblank),a
            ld hl,(extra)
            ld a,(hl)
            ld (gflags),a
            inc hl
            ld b,(hl)               ; ink
            inc hl
            ld a,(hl)               ; paper
            inc hl
            add a,a
            add a,a
            add a,a
            or b
            ld d,a                  ; D = paper*8 + ink
            ld a,(hl)               ; frame colour
            inc hl
            add a,a
            add a,a
            add a,a
            or b
            ld e,a                  ; E = frame*8 + ink
            ld a,(hl)               ; bright
            and 1
            rrca
            rrca                    ; -> 0x40
            ld c,a
            ld a,d
            or c
            ld (gai),a              ; inner attribute
            ld a,e
            or c
            ld (gaf),a              ; frame attribute
            ld hl,(extra)
            ld de,16
            add hl,de
            ld a,(gflags)
            bit 0,a
            jr z,sc_rom
            ld (gfont),hl           ; embedded font
            ld de,768
            add hl,de
            jr sc_fd
sc_rom:     push hl
            ld hl,(23606)           ; CHARS: the ROM font (character 32 is at CHARS+256)
            ld de,256
            add hl,de
            ld (gfont),hl
            pop hl
sc_fd:      ld (htext),hl           ; the hint text (if any) comes before the greeting lines
            ld a,(hlen)
            ld e,a
            ld d,0
            add hl,de
            ld (gtext),hl
            ld hl,(extra)
            ld de,10
            add hl,de
            ld e,(hl)
            inc hl
            ld d,(hl)
            ld (gcover),de
            ld a,(gflags)
            bit 2,a
            jr z,sc_rep
            bit 3,a                 ; "cover once": a picture that the tape loaded into the screen stays as it is,
            ret nz                  ; otherwise start with a blank screen
            jr sc_blank
sc_rep:     bit 1,a
            jr z,sc_blank
            ld hl,(gcover)
            ld de,SCREEN
            ld bc,6912
            ldir
            ret
sc_blank:   ld hl,SCREEN
            ld de,SCREEN+1
            ld bc,6143
            ld (hl),0
            ldir
            ld hl,ATTR
            ld de,ATTR+1
            ld bc,767
            ld (hl),0x38
            ldir
            ret

; ---- slide: push the screen up, one character row (8 pixel rows) per step, while the other
;      page comes in from below.  A = 0: greetings come in, A = 1: the cover comes in
slide:      ld (sltype),a
            xor a
            ld (slk),a
            ei
sl1:        call scrollcell
            call newrow
            halt
            ld a,(slk)
            inc a
            ld (slk),a
            cp 24
            jr nz,sl1
            di
            ret

; move bitmap and attributes up by one character row (the bottom row is left to newrow)
scrollcell: ld hl,SCREEN
            ld b,24                 ; 24 blocks of 256 bytes: (third, pixel row)
sc_blk:     push bc
            push hl
            ld d,h
            ld e,l                  ; DE = block
            ld bc,32
            add hl,bc               ; HL = block + 32
            ld bc,224
            ldir                    ; character rows 1..7 move up one row
            pop hl
            push hl
            ld a,h
            add a,8                 ; same block of the next third
            cp 0x58
            jr nc,sc_skip           ; (last third: the new row is drawn by newrow)
            ld h,a
            ld bc,32
            ldir                    ; its first row becomes our last row
sc_skip:    pop hl
            inc h
            pop bc
            djnz sc_blk
            ld hl,ATTR+32
            ld de,ATTR
            ld bc,736
            ldir
            ret

; draw character row (slk) of the incoming page into the bottom character row
newrow:     ld hl,0x50E0            ; slide draws on the bottom character row
            ld (gdp),hl
            ld a,(sltype)
            or a
            jp z,nr_greet
            ld a,(gflags)           ; --- incoming = cover
            bit 1,a
            jr z,nr_blank
            ld hl,(gcover)
            ld a,(slk)
            and 0x18                ; third * 8 = high byte offset of that third (0x800 each)
            add a,h
            ld h,a
            ld a,(slk)
            and 7
            rrca
            rrca
            rrca                    ; (row in third) * 32
            add a,l
            ld l,a
            jr nc,nr_c1
            inc h
nr_c1:      ld de,0x50E0            ; bottom character row, pixel row 0
            ld b,8
nr_c2:      push bc
            push hl
            push de
            ld bc,32
            ldir
            pop de
            pop hl
            pop bc
            inc h
            inc d
            djnz nr_c2
            ld a,(slk)
            ld l,a
            ld h,0
            add hl,hl
            add hl,hl
            add hl,hl
            add hl,hl
            add hl,hl               ; k * 32
            ld de,(gcover)
            add hl,de
            ld de,6144
            add hl,de               ; attribute row k of the cover
            ld de,ATTR+736
            ld bc,32
            ldir
            ret
nr_blank:   call zerorows
            ld hl,ATTR+736
            ld de,ATTR+737
            ld (hl),0x38
            ld bc,31
            ldir
            ret

zerorows:   ld hl,(gdp)             ; 8 pixel rows of the character row at gdp = 0
            ld b,8
zr1:        push bc
            push hl
            ld d,h
            ld e,l
            inc e
            ld (hl),0
            ld bc,31
            ldir
            pop hl
            pop bc
            inc h
            djnz zr1
            ret

nr_greet:   ld hl,ATTR+736          ; --- incoming = greetings: attributes first
            ld de,ATTR+737
            ld a,(slk)
            or a
            jr z,ng_fr
            cp 23
            jr z,ng_fr
            ld a,(gai)              ; middle rows: frame cell, inner cells, frame cell
            ld (hl),a
            ld bc,31
            ldir
            ld a,(gaf)
            ld (ATTR+736),a
            ld (ATTR+767),a
            jr ng_px
ng_fr:      ld a,(gaf)              ; first and last row: all frame
            ld (hl),a
            ld bc,31
            ldir
ng_px:      call zerorows
            ld hl,(extra)           ; text on this row?
            ld de,6
            add hl,de
            ld c,(hl)               ; y0
            ld a,(slk)
            sub c
            ret c
            ld (gline),a
            inc hl
            inc hl
            ld b,(hl)               ; nlines (+8)
            cp b
            ret nc
            ld hl,(extra)
            ld de,7
            add hl,de
            ld a,(hl)
            ld (gw),a               ; W
            ld hl,(extra)
            ld de,5
            add hl,de
            ld a,(hl)
            ld (gx0),a
            ld hl,0                 ; text line pointer = gtext + line * W
            ld a,(gline)
            or a
            jr z,ng_m2
            ld b,a
            ld a,(gw)
            ld e,a
            ld d,0
ng_m1:      add hl,de
            djnz ng_m1
ng_m2:      ld de,(gtext)
            add hl,de
            ld (gtp),hl
            xor a
            ld (gp),a               ; glyph row 0..7
ng_p:       ld hl,(gdp)
            ld a,(gp)
            add a,h
            ld d,a
            ld a,(gx0)
            add a,l
            ld e,a                  ; DE = row address (gdp) + glyph row * 256 + x0
            ld hl,(gtp)
            ld a,(gw)
            ld b,a
ng_c:       ld a,(hl)               ; character
            inc hl
            push hl
            sub 32
            ld l,a
            ld h,0
            add hl,hl
            add hl,hl
            add hl,hl               ; * 8
            push de
            ld de,(gfont)
            add hl,de
            ld a,(gp)
            ld e,a
            ld d,0
            add hl,de               ; + glyph row
            ld a,(hl)
            pop de
            ld (de),a
            inc de
            pop hl
            djnz ng_c
            ld a,(gp)
            inc a
            ld (gp),a
            cp 8
            jr nz,ng_p
            ret


; ---- switch: change the page with the effect chosen at build time (flags bit 4: wave, else push)
;      A = 0: greetings come in, A = 1: the cover comes in
switch:     ld (sltype),a
            ld a,(gflags)
            bit 4,a
            jp nz,wave
            ld a,(sltype)
            jp slide

; ---- wave: only attributes move.  A coloured crest runs from the right edge to the left edge (a little
;      wavy, row by row) and leaves the page blank in the wave colour; then, while nothing can be seen, the
;      incoming page's bitmap is put on the screen; then a second crest runs right to left and reveals the
;      new page's colours.
wave:       ei
            xor a
            ld (wmode),a            ; 0: hide the outgoing page
            call wavepass
            ld a,(sltype)
            or a
            jr nz,wv_cov
            xor a                   ; greetings bitmap, character row by character row
            ld (slk),a
wv_g:       ld a,(slk)
            call rowaddr
            ld (gdp),hl
            call ng_px
            ld a,(slk)
            inc a
            ld (slk),a
            cp 24
            jr nz,wv_g
            jr wv_done
wv_cov:     ld a,(gflags)
            bit 1,a
            jr z,wv_blank
            ld hl,(gcover)          ; cover bitmap from its buffer
            ld de,SCREEN
            ld bc,6144
            ldir
            jr wv_done
wv_blank:   ld hl,SCREEN
            ld de,SCREEN+1
            ld bc,6143
            ld (hl),0
            ldir
wv_done:    halt                    ; (the screen is a flat colour now)
            ld a,1
            ld (wmode),a            ; 1: reveal the incoming page's colours
            call wavepass
            di
            ret

wavepass:   xor a
            ld (ws),a
wp1:        call wavestep
            halt
            ld a,(ws)
            inc a
            ld (ws),a
            cp 37
            jr nz,wp1
            ret

; one step of the wave: in each row the crest is at column 31-t, t = step - offset(row)
wavestep:   ld b,0
wst_r:      ld a,b
            and 7
            ld e,a
            ld d,0
            ld hl,wofft
            add hl,de
            ld a,(ws)
            sub (hl)                ; t = step - offset of this row
            jr c,wst_next           ; the wave has not reached this row yet
            ld c,a
            cp 32
            jr nc,wst_settle
            ld a,31
            sub c
            ld e,a                  ; crest column
            ld a,(gcrest)
            call setcell
wst_settle: ld a,c
            or a
            jr z,wst_next
            cp 33
            jr nc,wst_next
            ld a,32
            sub c
            ld e,a                  ; the cell the crest has just left
            ld a,(wmode)
            or a
            jr nz,wst_fin
            ld a,(gblank)
            jr wst_set
wst_fin:    call finalattr
wst_set:    call setcell
wst_next:   inc b
            ld a,b
            cp 24
            jr nz,wst_r
            ret

; attribute A -> cell (row B, column E).  Keeps B, C, E.
setcell:    push bc
            push af
            ld l,b
            ld h,0
            add hl,hl
            add hl,hl
            add hl,hl
            add hl,hl
            add hl,hl               ; row * 32
            ld d,0
            add hl,de               ; + column
            ld de,ATTR
            add hl,de
            pop af
            ld (hl),a
            pop bc
            ret

; the attribute the incoming page has at (row B, column E) -> A.  Keeps B, C, E.
finalattr:  push de
            ld a,(sltype)
            or a
            jr nz,fa_cov
            ld a,b                  ; greetings: frame ring, else inner colour
            or a
            jr z,fa_f
            cp 23
            jr z,fa_f
            ld a,e
            or a
            jr z,fa_f
            cp 31
            jr z,fa_f
            ld a,(gai)
            jr fa_end
fa_f:       ld a,(gaf)
            jr fa_end
fa_cov:     ld a,(gflags)           ; cover: from its buffer, or blank
            bit 1,a
            jr z,fa_blank
            ld l,b
            ld h,0
            add hl,hl
            add hl,hl
            add hl,hl
            add hl,hl
            add hl,hl
            ld d,0
            add hl,de
            ld de,(gcover)
            add hl,de
            ld de,6144
            add hl,de
            ld a,(hl)
            jr fa_end
fa_blank:   ld a,0x38
fa_end:     pop de
            ret

; A = character row -> HL = address of its first pixel row
rowaddr:    ld c,a
            and 0x18
            add a,0x40
            ld h,a
            ld a,c
            and 7
            rrca
            rrca
            rrca
            ld l,a
            ret

wofft:      DEFB 0,1,2,3,4,3,2,1    ; per-row delay of the wave: a ripple

; ---- the flashing hint on the bottom character row of the cover, drawn once
drawhint:   ld a,(hlen)
            or a
            ret z
            ld a,(hdone)
            or a
            ret nz
            ld a,1
            ld (hdone),a
            ld hl,0x50E0
            ld (gdp),hl
            call zerorows
            ld a,(hattr)
            ld hl,ATTR+736
            ld de,ATTR+737
            ld (hl),a
            ld bc,31
            ldir
            ld hl,(htext)
            ld (gtp),hl
            ld a,(hlen)
            ld (gw),a
            ld a,(hx0)
            ld (gx0),a
            xor a
            ld (gp),a
            jp ng_p                 ; draws the glyph rows, returns to our caller

gflags:     DEFB 0
gpage:      DEFB 0
hlen:       DEFB 0
hattr:      DEFB 0
hx0:        DEFB 0
hdone:      DEFB 0
gcrest:     DEFB 0
gblank:     DEFB 0
ws:         DEFB 0
wmode:      DEFB 0
htext:      DEFW 0
gdp:        DEFW 0
gai:        DEFB 0
gaf:        DEFB 0
slk:        DEFB 0
sltype:     DEFB 0
gline:      DEFB 0
gw:         DEFB 0
gx0:        DEFB 0
gp:         DEFB 0
gfont:      DEFW 0
gtext:      DEFW 0
gcover:     DEFW 0
gtp:        DEFW 0
    ENDIF

oldsp:      DEFW 0
savehl:     DEFW 0
pages:      DEFB 0
    IF NOBANNER EQ 0
banner:     DEFB 22,1,1,"ZX BEEPER AUDIO PLAYER"
      IF SERIAL
            DEFB 22,4,1,"1. Press any key HERE"
            DEFB 22,6,1,"2. Start the sender on the host"
            DEFB 22,8,1,"(border stripes = downloading)"
      ELSE
            DEFB 22,4,1,"Press any key to play"
      ENDIF
            DEFB 22,11,1,"While playing:"
            DEFB 22,12,3,"SPACE / R  play again"
            DEFB 22,13,3,"other key  stop"
            DEFB 22,14,3,"Q          quit to BASIC"
            DEFB 0
    ENDIF
            END start
