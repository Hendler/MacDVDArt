"""Independent decoder for dvdart builds.

Reads an ISO's picture sectors, undoes the DVD scrambler (its own copy), and plots each 16-byte
group where a closed-form constant-pitch spiral puts it. Shares no code with dvdart.py.

    python3 tests/decode_back.py disc.iso disc.dvdart.json out.png [matched|nominal]

matched: decode with the geometry recorded in the .dvdart.json (should show your picture).
nominal: decode with spec values (shows the swirl a geometry mismatch causes).
Exact for constant-pitch presets; presets with a pitch curve come out slightly smeared.
"""
import json, math, sys, numpy as np
from PIL import Image
iso, meta_path, out = sys.argv[1], sys.argv[2], sys.argv[3]
mode = sys.argv[4] if len(sys.argv) > 4 else "matched"
meta = json.load(open(meta_path))
L = meta["layout"]; G = meta["geometry"]
seeds = (0x0001,0x5500,0x0002,0x2A00,0x0004,0x5400,0x0008,0x2800,0x0010,0x5000,0x0020,0x2001,0x0040,0x4002,0x0080,0x0005)
def seq(s):
    r, o = s, []
    for _ in range(2048):
        o.append(r & 255)
        for _ in range(8): r = ((r << 1) | (((r >> 14) ^ (r >> 10)) & 1)) & 0x7FFF
    return o
M = np.array([seq(s) for s in seeds], np.uint8)
DARKSET = np.zeros(256, bool); DARKSET[[0xA5, 0x3B, 0x3C, 0x63, 0x64, 0x58, 0x5D, 0xB0, 0xB7]] = True
# byte position: own derivation of the recorded-sector layout
j = np.arange(2048) + 12; row, col = j // 172, j % 172
pos = row * 2976 + np.where(col < 91, 32 + 16 * col, 1520 + 16 * (col - 91)) + 8
gpos = pos.reshape(128, 16).mean(1)
bit = 133.3e-6
if mode == "matched":
    ri, ro, total = G["ri"], G["ro"], G["total"]
else:                                   # what you'd get assuming nominal spec values
    ri, ro, total = 24.0, 58.0, 2295104
Ltot = total * 38688 * bit
prim = lambda r, b: 0.5 * (r * math.sqrt(r * r + b * b) + b * b * math.asinh(r / b))
arc = lambda b: (prim(ro, b) - prim(ri, b)) / b
lo, hi = 1e-9, 1e-3
for _ in range(200):
    mid = (lo + hi) / 2
    if arc(mid) > Ltot: lo = mid
    else: hi = mid
b = (lo + hi) / 2
print(f"{mode}: growth b = {b*1e6:.6f} nm/rad, pitch {2*math.pi*b*1e3:.5f} um")
N = 1200; acc = np.zeros((N, N)); cnt = np.zeros((N, N))
f = open(iso, "rb")
step = 7
for lba in range(L["art_a"], L["art_b"], step):
    f.seek(lba * 2048); user = np.frombuffer(f.read(2048), np.uint8)
    q = user ^ M[((lba + 0x30000) >> 4) & 15]
    dark = DARKSET[q].reshape(128, 16).mean(1) > 0.5
    s = (lba * 38688 + gpos) * bit
    r = np.sqrt(ri * ri + 2 * b * s)          # area form of the same constant-pitch spiral
    th = (r - ri) / b
    ang = -th                                  # clockwise seen from the data side
    x, y = r * np.cos(ang), r * np.sin(ang)
    ix = ((x + 60) / 120 * N).astype(int); iy = ((60 - y) / 120 * N).astype(int)
    np.add.at(acc, (iy, ix), (~dark).astype(float)); np.add.at(cnt, (iy, ix), 1)
img = np.where(cnt > 0, acc / np.maximum(cnt, 1), 0.15)
Image.fromarray((img * 255).astype(np.uint8)).save(out)
print("wrote", out)
