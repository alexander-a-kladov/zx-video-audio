#!/usr/bin/env python3
"""
mkptxplay.py - build the AY player binary for `zxvideo.py tap --ay-player` from Sergey Bulba's PTxPlay.asm

  python3 mkptxplay.py PTxPlay.asm ptxplay.bin [--org 0xC000]

PTxPlay.asm (the "Universal PT2 and PT3 player") is not bundled here: get it from Bulba's archive or, for
example, from the GitHub project electrified/rc2014-ym2149 (player/PTxPlay.asm), and check its licence.
This helper only prepares it for a ZX Spectrum / 128K build and assembles it with sjasmplus
(https://github.com/z00m128/sjasmplus must be in PATH):
  * selects the ZX AY ports (ZX=1, MSX=0, RC=0),
  * drops any demo/test code in front of the player and any `incbin` of a module,
  * assembles to a raw binary that starts at --org (default 0xC000).
The binary includes the player's variables, so the music module can follow it directly (the default
for --ay-music-addr), and its entry points are START+3 INIT, +5 PLAY, +8 MUTE, SETUP byte at +10.
"""
import argparse, os, re, subprocess, sys, tempfile

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source"); ap.add_argument("output")
    ap.add_argument("--org", default="0xC000")
    a = ap.parse_args()
    org = int(a.org, 0)
    src = open(a.source, "r", errors="replace").read().replace("\r", "")
    for name, val in (("ZX", 1), ("MSX", 0), ("RC", 0)):
        src, n = re.subn(rf"(?im)^(\s*{name}\s*(?:=|EQU)\s*)\d+", rf"\g<1>{val}", src, count=1)
        if not n and name == "ZX":
            sys.exit("could not find the ZX=... switch in the source: is this Bulba's PTxPlay.asm?")
    src = re.sub(r"(?im)^\s*incbin\b.*$", "", src)
    # variants with demo/test code between ORG and the player's own definitions: keep only the player
    m_org = re.search(r"(?im)^\s*ORG\b.*$", src)
    m_ton = re.search(r"(?m)^TonA\s+EQU\b", src)
    if m_org and m_ton and m_org.end() < m_ton.start():
        src = src[:m_org.start()] + f"\tORG {org:#x}\n" + src[m_ton.start():]
    elif m_org:
        src = src[:m_org.start()] + f"\tORG {org:#x}" + src[m_org.end():]
    else:
        src = f"\tORG {org:#x}\n" + src
    with tempfile.TemporaryDirectory() as d:
        asm = os.path.join(d, "ptx.asm"); sym = os.path.join(d, "ptx.sym")
        open(asm, "w").write(src)
        r = subprocess.run(["sjasmplus", f"--raw={a.output}", f"--sym={sym}", asm], capture_output=True, text=True)
        if r.returncode:
            sys.exit("sjasmplus failed:\n" + r.stdout + r.stderr)
        syms = dict(re.findall(r"(?m)^(\w+):\s+EQU\s+(0x[0-9A-Fa-f]+)", open(sym).read()))
    start = int(syms.get("START", "0"), 16)
    if start != org:
        sys.exit(f"START is at {start:#06x}, not at the ORG {org:#06x}: the source has code in front of the player; remove it")
    size = os.path.getsize(a.output)
    print(f"{a.output}: {size} bytes for {org:#06x}..{org + size - 1:#06x}; INIT {org + 3:#06x}, PLAY {org + 5:#06x}, "
          f"MUTE {org + 8:#06x}, SETUP {org + 10:#06x}", file=sys.stderr)
    if "MDLADDR" in syms: print(f"(the source's own module address MDLADDR = {int(syms['MDLADDR'], 16):#06x}; "
                                f"binary ends at {org + size:#06x})", file=sys.stderr)

if __name__ == "__main__":
    main()
