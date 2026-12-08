;==============================================================================
;  ZX Spectrum 48K  -  1-bit beeper audio player   (format .zxa, see zxaudio.py)
;
;  SERIAL=0 : audio block is loaded from tape at AUDIO (0x8400)
;  SERIAL=1 : audio is downloaded over the Interface 1 ROM channel #4 ("b") first
;
;  Playback: one OUT (0xFE) every P = 36 + 16*n T-states, MSB first, no interrupts.
;  SPACE/other key: stop.  After playback SPACE = again, Q = quit to BASIC.
;==============================================================================

        DEVICE ZXSPECTRUM48

SERIAL      EQU 0
AUDIO       EQU 0x8400              ; .zxa header (16 B) then the bit stream
STACK       EQU 0x83F0

            ORG 0x8000
start:      ld (oldsp),sp
            exx
            ld (savehl),hl          ; BASIC needs HL' = 0x2758 on return
            exx
            ld sp,STACK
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
            and 0x1F
            cp 0x1F
            jr z,wkey
    IF SERIAL
            ld a,4
            call 0x1601             ; stream 4 = OPEN #4;"b"
            call download
    ENDIF
            call waitrel
play:       di
            ld a,(AUDIO+4)          ; n
            ld (bn0+1),a
            ld (bn1+1),a
            ld (bn2+1),a
            ld (bn3+1),a
            ld (bn4+1),a
            ld (bn5+1),a
            ld (bn6+1),a
            sub 2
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
bn7:        ld e,0                  ; operand patched = n-2
dl7:        dec e
            jr nz,dl7
            ld sp,hl                ; 6 T of padding (SP is restored before any RET)
            ld c,(hl)               ; next byte
            inc hl
            djnz byteloop
            ld a,(pages)            ; ---- page boundary (one tiny timing glitch / 256 bytes)
            dec a
            ld (pages),a
            jr z,done
            xor a
            in a,(0xFE)
            and 0x1F
            cp 0x1F
            jr z,byteloop           ; no key: continue (B = 0 -> next page of 256)
done:       ld sp,STACK
            xor a
            out (0xFE),a
            call waitrel
again:      ld a,0x7F
            in a,(0xFE)
            rra
            jp nc,play              ; SPACE
            ld a,0xFB
            in a,(0xFE)
            rra
            jr c,again              ; not Q
quit:       exx
            ld hl,(savehl)
            exx
            ld sp,(oldsp)
            ld a,7
            out (0xFE),a
            ei
            ret

waitrel:    xor a
            in a,(0xFE)
            and 0x1F
            cp 0x1F
            jr nz,waitrel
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

oldsp:      DEFW 0
savehl:     DEFW 0
pages:      DEFB 0
banner:     DEFB 22,1,1,"ZX BEEPER AUDIO PLAYER"
    IF SERIAL
            DEFB 22,4,1,"1. Press any key HERE"
            DEFB 22,6,1,"2. Start the sender on the host"
            DEFB 22,8,1,"(border stripes = downloading)"
    ELSE
            DEFB 22,4,1,"Press any key to play"
    ENDIF
            DEFB 22,11,1,"Any key stops playback."
            DEFB 22,12,1,"Then SPACE = again, Q = quit"
            DEFB 0
end:
            
        SAVESNA "zxaudio.sna",start
        SAVEBIN "audio_player_tape.bin",start,end-start
