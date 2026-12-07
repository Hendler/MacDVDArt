#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
dvdart.py - put your files AND a picture (or circular text) on one DVD+-R, from macOS.

The disc gets two rings:
  inner ring  your folder, as a normal disc that mounts in Finder (ISO 9660 + Joliet + Rock Ridge)
  outer ring  your picture, drawn with the data itself

How the picture works: the drive scrambles every 2048-byte sector with a known sequence
before modulating it. We pre-cancel that scrambling, so the bytes the drive actually
records are 0xA5 for dark cells and 0x92 for light cells. Those two bytes become two
different mark textures (5 vs 2 transitions per EFMPlus codeword) that look darker or
lighter under a small light. Where each sector lands on the disc comes from a measured
geometry ("preset"): without one, the picture swirls into a whirlpool.

Commands
  presets   list the measured disc geometries you can use with --preset
  disc      read the media ID of the blank in the drive and suggest a matching preset
  preview   layout PNG: where your files go, which part of the image is cropped out
  build     write the burnable .iso (files + picture)
  check     write a grid test disc to confirm a preset before a real burn
  burn      burn an .iso with macOS hdiutil (read-back check off: art sectors may not read)
  verify    compare the burned disc (or the .iso) with what was put in it
  selftest  internal checks

Quick start
  python3 dvdart.py presets
  python3 dvdart.py preview --data ~/Desktop/ForMom --image heart.jpg --preset verbatim-dvd-plus-r-ze4302
  python3 dvdart.py build   --data ~/Desktop/ForMom --image heart.jpg --preset verbatim-dvd-plus-r-ze4302 -o mom.iso
  python3 dvdart.py burn mom.iso

  Circular text instead of a picture:  --text "I LOVE YOU"

Credits. The textures (A5/92), the WriteSafe byte substitutions, the cubic-pitch spiral
model and the measured presets come from two GPL-3.0 projects: DiscImageStudio
(github.com/JiaFeiMiao-K-Cat/DiscImageStudio) and disc-probe (github.com/Ashley-QwQ/disc-probe).
This file is GPL-3.0-or-later for that reason. To measure your own blanks on a Mac, see
discprobe-macos (github.com/NaiveTomcat/discprobe-macos); feed its preset JSON to --geometry.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import math
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import namedtuple
from pathlib import Path

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except ImportError:  # pragma: no cover
    sys.exit("dvdart needs numpy and Pillow:  python3 -m pip install numpy pillow pycdlib")

VERSION = "1.0"

# ----------------------------------------------------------------------------------------
# DVD physical format (ECMA-267 / ECMA-359)
# ----------------------------------------------------------------------------------------
SECTOR = 2048                 # user bytes per sector
ECC = 16                      # sectors per ECC block
PSN0 = 0x30000                # physical sector number of LBA 0 on single-layer DVD+-R
SECTOR_BITS = 38688           # channel bits per recorded sector (13 rows x 2 sync frames x 1488)
BIT_NM = 133.3                # nominal channel-bit length
MB = 1024 * 1024
ONE_X_BYTES = 1_385_000       # DVD 1x user data rate, bytes/s

# Scrambler: 15-bit LFSR, x^15 + x^4 + 1 (feedback r14 xor r10), low byte out, then 8 shifts.
# The preset is chosen by bits 7..4 of the physical sector number.
_SEEDS = (0x0001, 0x5500, 0x0002, 0x2A00, 0x0004, 0x5400, 0x0008, 0x2800,
          0x0010, 0x5000, 0x0020, 0x2001, 0x0040, 0x4002, 0x0080, 0x0005)


def _scramble_sequence(seed: int) -> np.ndarray:
    reg, out = seed, bytearray(SECTOR)
    for i in range(SECTOR):
        out[i] = reg & 0xFF
        for _ in range(8):
            reg = ((reg << 1) | (((reg >> 14) ^ (reg >> 10)) & 1)) & 0x7FFF
    return np.frombuffer(bytes(out), np.uint8)


MASKS = np.stack([_scramble_sequence(s) for s in _SEEDS])          # (16, 2048)


def masks_for(lbas: np.ndarray) -> np.ndarray:
    """Scrambling bytes the drive XORs into each of these sectors."""
    return MASKS[((lbas + PSN0) >> 4) & 0xF]


def _byte_bits() -> np.ndarray:
    """Channel-bit offset of the middle of each user byte inside its recorded sector.
    12 header bytes (ID, IED, CPR_MAI) precede the user data in 172-byte rows; each row is
    two sync frames (32 sync bits + 91 bytes x 16 bits); 10 PI parity bytes end each row and
    a 13th row of PO parity ends the sector."""
    j = np.arange(SECTOR) + 12
    row, col = j // 172, j % 172
    inrow = np.where(col < 91, 32 + 16 * col, 1488 + 32 + 16 * (col - 91))
    return (row * 2976 + inrow + 8).astype(np.float64)


BYTE_BITS = _byte_bits()
GROUP = 16                                     # bytes that share one picture sample (~34 um of track)
GROUP_BITS = BYTE_BITS.reshape(-1, GROUP).mean(axis=1)

# Recorded-domain textures (after scrambling). A5: 5 transitions per codeword in every
# EFMPlus state -> looks dark. 92: 2 transitions -> looks light. (DiscImageStudio palette.)
DARK, LIGHT = 0xA5, 0x92

# WriteSafe (DiscImageStudio PR #188): some slim drives abort mid-burn on large single-tone
# areas. Replacing every 4th byte with rotating near-tone bytes helped there, at ~17 % contrast.
_WS_WHITE = [0x90, 0x94, 0x98, 0x9D]
_WS_BLACK = {1: (4, [0x3B, 0x3C, 0x63, 0x64]), 2: (2, [0x58, 0x5D, 0xB0, 0xB7])}


def writesafe_tables(level: int):
    idx = np.arange(SECTOR)
    white = np.full(SECTOR, -1, np.int16)
    black = np.full(SECTOR, -1, np.int16)
    if level:
        m = idx % 4 == 0
        white[m] = np.array(_WS_WHITE)[(idx[m] // 4) % 4]
        period, inserts = _WS_BLACK[level]
        m = idx % period == 0
        black[m] = np.array(inserts)[(idx[m] // period) % 4]
    return white, black


def apply_writesafe(q: np.ndarray, white: np.ndarray, black: np.ndarray) -> np.ndarray:
    """q: (sectors, 2048) recorded-domain bytes. Only A5/92 bytes are touched."""
    is_dark = (q == DARK) & (black >= 0)
    is_light = (q == LIGHT) & (white >= 0)
    out = q.copy()
    out[is_dark] = np.broadcast_to(black, q.shape)[is_dark].astype(np.uint8)
    out[is_light] = np.broadcast_to(white, q.shape)[is_light].astype(np.uint8)
    return out


# ----------------------------------------------------------------------------------------
# Measured blanks (DiscImageStudio built-in presets; contributors credited in `by`)
# A preset belongs to one batch: match the MID and the ring code printed near the hub.
# ----------------------------------------------------------------------------------------
P = namedtuple("P", "id name mid ring by total usable ri ro c")
PRESETS = [
    P('dvd-5-120mm', 'Nominal 12 cm DVD (spec values, not measured)', mid='', ring='', by='',
      total=2295104, usable=2295104, ri=24.0, ro=58.0, c=(0.0, 0.0, 0.0)),
    P('verbatim-dvd-r-azo-43533', 'Verbatim DVD-R AZO (43533)', mid='MCC 03RG20', ring='ZE5788-DVR-J47F4', by='',
      total=2297888, usable=2297888, ri=23.991460627731737, ro=57.964893657925366, c=(-3.9256854319227684e-05, 6.964795915429256e-05, -4.670918950137523e-05)),
    P('verbatim-dvd-r-azo-43523', 'Verbatim DVD-R AZO (43523), same as 43533', mid='', ring='', by='H4CNPE',
      total=2297888, usable=2297888, ri=23.991460627731737, ro=57.964893657925366, c=(-3.9256854319227684e-05, 6.964795915429256e-05, -4.670918950137523e-05)),
    P('ritek-dvd-r-e-series', 'Ritek DVD-R e-series', mid='RITEKF1', ring='DR5F6O-PW104', by='bczhc',
      total=2298496, usable=2297888, ri=24.063109184084034, ro=58.23373375457525, c=(-3.2229430281730407e-06, 1.0507210681810583e-05, -8.562064227346657e-06)),
    P('mrd-data-dvd-r-cmcmag-ae1', 'Mr.DATA DVD-R 8x', mid='CMC MAG. AE1', ring='CMDR47G-CAEMM07-002', by='skillhunter184',
      total=2297888, usable=2297888, ri=23.9861614, ro=57.961045, c=(0.0, 0.0, 0.0)),
    P('ronever-dvd-r-cmcmag-am3', 'RONEVER DVD-R 16x', mid='CMC MAG. AM3', ring='CMDR47G-CFMWM03-6865 65GR1817', by='jiajia729',
      total=2297888, usable=2297888, ri=23.9667913, ro=57.9550043, c=(0.0011325572, -0.0024193841, 0.0015954637)),
    P('vpl-dvd-r-mcc-03rg20', 'VPL DVD-R (white plum blossom)', mid='MCC 03RG20', ring='0190929091502B', by='Doctor-shengru',
      total=2297888, usable=2297888, ri=24.012425302231147, ro=58.07515066160717, c=(1.945230643188436e-05, -3.931937476240587e-05, 2.080399830394152e-05)),
    P('philips-dvd-plus-r', 'Philips DVD+R', mid='CMC MAG-M01-00', ring='CPDR47G-CSMWP03-1239 L304', by='DBPolp',
      total=2295104, usable=2295104, ri=24.157723798864616, ro=57.8810391592571, c=(-0.00015487792452410765, 0.0001962455822194293, -8.668360288829188e-05)),
    P('ritek-dvd-plus-r-e-series', 'Ritek DVD+R e-series', mid='', ring='', by='EternalEve',
      total=2295104, usable=2295104, ri=24.048201325754512, ro=58.02648816120639, c=(4.448895078187968e-05, -0.00010130233076827166, 6.625808735161595e-05)),
    P('verbatim-dvd-plus-r-azo-43498', 'Verbatim DVD+R AZO (43498)', mid='', ring='', by='Disappear9',
      total=2295104, usable=2295104, ri=23.954070288547207, ro=57.981456053451275, c=(-1.1055153059816393e-05, -1.7233535436312236e-06, 5.55123860136712e-06)),
    P('arita-dvd-plus-r-f16', 'Arita DVD+R', mid='RITEK-F16-01', ring='UL0505100', by='RichardYi-SYSU',
      total=2295104, usable=2295104, ri=23.961390747478745, ro=58.05595857145594, c=(-4.654344089021281e-06, 1.1485827810121039e-05, -8.592250715220095e-06)),
    P('verbatim-dvd-plus-r-ze4302', 'Verbatim DVD+R (purple box)', mid='MCC-004-00', ring='ZE4302-DVR-T47D', by='HDR',
      total=2295104, usable=2295104, ri=23.951609168781605, ro=57.97877301487387, c=(-2.079565843497247e-05, 1.9995050236783982e-05, -8.292511347519892e-06)),
    P('philips-dvd-plus-r-6849', 'Philips DVD+R (CSMWP03-6849)', mid='CMC MAG-M01-00', ring='CPDR47G-CSMWP03-6849 49CA0316', by='DBPolp',
      total=2295104, usable=2295104, ri=23.908301803322303, ro=57.962540424538744, c=(-3.209241927583418e-05, 3.09241816824692e-05, -7.829975978652599e-06)),
    P('hp-dvd-plus-r-cmcmag-m01-5001', 'HP DVD+R 16x', mid='CMC MAG-M01-00', ring='CPDR47G-CSMWP03-5001 13AA0206', by='LinkBarley-1',
      total=2295104, usable=2295104, ri=23.90648669437204, ro=57.961782720315824, c=(-5.218178874270669e-05, 7.357593390567762e-05, -3.540257795402445e-05)),
    P('banana-dvd-plus-r-16x', 'Banana DVD+R 16x', mid='MCC 004-00', ring='PR25014-P16', by='WindowsNoEditor',
      total=2295104, usable=2295104, ri=24.098021857879267, ro=58.02561744070519, c=(-4.308253807032049e-08, 8.712717542617487e-08, -5.4362018597712174e-08)),
    P('sony-dvd-plus-r-16x', 'Sony DVD+R 16x', mid='SONY-D21-00', ring='DRP5GG0001', by='Iron237',
      total=2295104, usable=2295104, ri=23.933879893109697, ro=57.957884267199745, c=(3.0133964007494058e-05, -7.447423575670042e-05, 5.376838738985465e-05)),
    P('lenovo-thinkplus-dvd-plus-r-1239', 'Lenovo thinkplus DVD+R', mid='CMC MAG-M01-00', ring='CPDR47G-CSMWP03-1239 393T1511', by='x2ydl',
      total=2295104, usable=2295104, ri=24.15778319264555, ro=57.881046466963696, c=(-9.040566077415117e-05, 7.139518501858615e-05, -1.0428625768137902e-05)),
    P('verbatim-dvd-rw-43284-43285', 'Verbatim DVD-RW (43284 / 43285)', mid='MCC 01RW4X', ring='CD2260-DVRW-E47B2', by='',
      total=2297888, usable=2297888, ri=23.987195309256087, ro=57.96147511900821, c=(-6.895292187853084e-05, 0.00011961924687769748, -7.110501507157955e-05)),
    P('verbatim-dvd-plus-rw-94520-95043', 'Verbatim DVD+RW (94520 / 95043)', mid='MKM A02', ring='CC5410-DVRW-Q47H', by='',
      total=2295104, usable=2295104, ri=23.980218014466367, ro=57.992242964473164, c=(-1.1634886202119528e-05, -3.3979833896105916e-07, 4.091381687648905e-06)),
    P('ritek-dvd-plus-rw-4x', 'Ritek Excellent X DVD+RW 4x', mid='RITEK-004-48', ring='VW47H-01062', by='FanJZSS',
      total=2295104, usable=2295104, ri=23.94175055849737, ro=58.14381800018976, c=(2.527588772812498e-05, -6.043471664833591e-06, -8.489947530016172e-08)),
    P('verbatim-dvd-plus-rw-ze5852', 'Verbatim DVD+RW 94520 (ZE5852)', mid='MKM A02', ring='ZE5852-DVRW-Q47G', by='bczhc',
      total=2295104, usable=2295104, ri=23.98134934523504, ro=57.992701244921406, c=(-3.0498331834814088e-05, 3.3756034912398656e-05, -1.4861259383674079e-05)),
    P('verbatim-dvd-plus-rw-ze5152', 'Mitsubishi Verbatim DVD+RW (ZE5152)', mid='MKM A02', ring='ZE5152-DVDRW-Q47G', by='00160530',
      total=2295104, usable=2295104, ri=23.98003980490451, ro=57.992082240948, c=(-3.0498331834814088e-05, 3.3756034912398656e-05, -1.4861259383674079e-05)),
]
NOMINAL_ID = 'dvd-5-120mm'


# ----------------------------------------------------------------------------------------
# Geometry: where every byte lands
# ----------------------------------------------------------------------------------------
def _cumtrapz(f: np.ndarray, dx: float) -> np.ndarray:
    out = np.empty_like(f)
    out[0] = 0.0
    np.cumsum((f[1:] + f[:-1]) * (0.5 * dx), out=out[1:])
    return out


class Geometry:
    """Spiral of one batch of blanks, in DiscImageStudio's model:

        dr/dtheta = b (1 + c1 x + c2 x^2 + c3 x^3),   x = (r - ri) / (ro - ri)

    b is solved so the whole physical track (total sectors x 38688 bits x bit length) ends
    at ro. A constant-pitch measurement (u = r0/bit, v = pitch/bit, as disc-probe and
    discprobe-macos report it) is the same model with c = 0 and b given.

    Angles are in the data-side view with y up. The disc spins counter-clockwise as seen by
    the laser, so seen from the data side the track runs clockwise: polar angle = -theta.
    The picture's rotation on the disc is arbitrary (it depends on where the stamper
    started the groove), so only the shape matters.
    """

    def __init__(self, name, ri, ro, total, usable=None, bit_nm=BIT_NM, c=(0.0, 0.0, 0.0),
                 growth_mm=None, source='', mid='', ring='', nominal=False, correction=None):
        self.name, self.source, self.mid, self.ring = name, source, mid, ring
        self.nominal = nominal
        self.ri, self.ro = float(ri), float(ro)
        self.total = int(total)
        self.usable = int(usable or total) // ECC * ECC
        self.bit_nm = float(bit_nm)
        self.bit_mm = self.bit_nm * 1e-6
        self.c = tuple(float(x) for x in c)
        self.correction = correction
        self.length = self.total * SECTOR_BITS * self.bit_mm
        rmax = self.ro if growth_mm is None else max(self.ro + 0.5, 60.5)
        k = 400_001
        R = np.linspace(self.ri, rmax, k)
        dr = R[1] - R[0]
        x = (R - self.ri) / (self.ro - self.ri)
        c1, c2, c3 = self.c
        shape = 1.0 + x * (c1 + x * (c2 + x * c3))
        if np.any(shape[R <= self.ro + 1e-9] <= 0):
            raise ValueError("pitch polynomial must stay positive between the inner and outer radius")
        if growth_mm is None:
            q = R / shape
            trap = lambda f: float(np.sum((f[1:] + f[:-1]) * 0.5) * dr)
            g = self.length / trap(q)                       # 1/b, thin-track start
            for _ in range(12):
                z = g * q
                root = np.sqrt(1.0 + z * z)
                err = trap(root) - self.length
                g -= err / trap(z * q / root)
                if abs(err) < self.length * 1e-15:
                    break
            self.b = 1.0 / g
        else:
            self.b = float(growth_mm)
        dth = 1.0 / (self.b * shape)
        ds = np.sqrt(1.0 + (R * dth) ** 2)
        self.R = R
        self.TH = _cumtrapz(dth, dr)
        self.S = _cumtrapz(ds, dr)
        if growth_mm is None:
            self.S *= self.length / self.S[-1]

    # -- constructors --
    @classmethod
    def preset(cls, pid: str) -> "Geometry":
        for p in PRESETS:
            if p.id == pid:
                return cls(p.name, p.ri, p.ro, p.total, p.usable, BIT_NM, p.c, source=f"preset {p.id}",
                           mid=p.mid, ring=p.ring, nominal=(p.id == NOMINAL_ID))
        close = [p.id for p in PRESETS if pid.lower() in p.id or pid.lower() in p.name.lower()]
        hint = f" Did you mean: {', '.join(close)}?" if close else " Run `dvdart.py presets` for the list."
        raise SystemExit(f"Unknown preset '{pid}'.{hint}")

    @classmethod
    def from_uv(cls, u, v, bit_nm=BIT_NM, usable=None, name='measured (u, v)', source=''):
        bit_mm = bit_nm * 1e-6
        ri, pitch = u * bit_mm, v * bit_mm
        total = int(usable or 2295104)
        ro = math.sqrt(ri * ri + pitch * total * SECTOR_BITS * bit_mm / math.pi)
        return cls(name, ri, ro, total, usable, bit_nm, (0.0, 0.0, 0.0), growth_mm=pitch / (2 * math.pi),
                   source=source)

    @classmethod
    def from_file(cls, path: str, usable=None) -> "Geometry":
        with open(path, encoding="utf-8-sig") as fh:
            txt = re.sub(r"^\s*//.*$", "", fh.read(), flags=re.M)
        d = json.loads(txt)
        if isinstance(d, dict) and isinstance(d.get("dvdPresets"), list) and d["dvdPresets"]:
            d = d["dvdPresets"][0]
        if isinstance(d, list) and d:
            d = d[0]
        if isinstance(d, dict) and "innerRadiusMm" in d:
            total = int(d.get("totalSectors") or d.get("sectors"))
            return cls(d.get("displayName") or d.get("id") or Path(path).stem, d["innerRadiusMm"],
                       d["outerRadiusMm"], total, usable or d.get("usableSectors") or total,
                       d.get("channelBitLengthNm", BIT_NM),
                       (d.get("pitchLinear", 0.0), d.get("pitchQuadratic", 0.0), d.get("pitchCubic", 0.0)),
                       source=f"file {path}")
        fit = d.get("fit") if isinstance(d, dict) else None
        src = fit if isinstance(fit, dict) and "u" in fit else d
        if isinstance(src, dict) and "u" in src and "v" in src:
            bit = float(d.get("bit_nm_assumed") or d.get("bit_nm") or src.get("bit_nm") or BIT_NM)
            return cls.from_uv(float(src["u"]), float(src["v"]), bit, usable, name=f"measured {Path(path).name}",
                               source=f"file {path}")
        raise SystemExit(f"{path}: not a DiscImageStudio preset or a disc-probe summary (need innerRadiusMm... or u/v)")

    # -- queries --
    def radius_at_lba(self, lba):
        return np.interp(np.asarray(lba, np.float64) * SECTOR_BITS * self.bit_mm, self.S, self.R)

    def lba_at_radius(self, r) -> int:
        return int(np.interp(float(r), self.R, self.S) / (SECTOR_BITS * self.bit_mm))

    def polar(self, bits: np.ndarray):
        """bits: global channel-bit positions -> (radius mm, polar angle rad, data-side view, y up)."""
        s = bits * self.bit_mm
        r = np.interp(s, self.S, self.R)
        ang = -np.interp(s, self.S, self.TH)
        if self.correction is not None:
            ang = ang + np.radians(self.correction(r))
        return r, ang

    def turns(self, lba_a, lba_b) -> float:
        a, b = (np.interp(x * SECTOR_BITS * self.bit_mm, self.S, self.TH) for x in (lba_a, lba_b))
        return float(b - a) / (2 * math.pi)

    def describe(self) -> str:
        bits = [self.name]
        if self.mid:
            bits.append(f"MID {self.mid}")
        if self.ring:
            bits.append(f"ring code {self.ring}")
        return ", ".join(bits)


class Correction:
    """disc-probe angle correction phi(r) in degrees: polynomial in x = (r - 40) / 15, or a spline."""

    def __init__(self, path):
        with open(path, encoding="utf-8") as fh:
            c = json.load(fh)
        self.lo, self.hi = (float(v) for v in c["radius_valid_mm"])
        if "spline" in c:
            from scipy.interpolate import BSpline  # optional dependency, only for spline corrections
            s = c["spline"]
            self.f = BSpline(s["t"], s["c"], s["k"])
        else:
            coef = np.asarray(c["poly_in_x"], np.float64)
            self.f = lambda r: np.polyval(coef, (r - 40.0) / 15.0)

    def __call__(self, r):
        return self.f(np.clip(r, self.lo, self.hi))


def load_geometry(args, required: bool) -> Geometry:
    usable = getattr(args, "usable", None)
    if getattr(args, "geometry", None):
        g = Geometry.from_file(args.geometry, usable)
    elif getattr(args, "preset", None):
        g = Geometry.preset(args.preset)
        if usable:
            g.usable = int(usable) // ECC * ECC
    else:
        if required:
            raise SystemExit(
                "Pick the geometry of your blanks first:\n"
                "  --preset ID      a measured batch (see `dvdart.py presets`; match the MID/ring code), or\n"
                "  --geometry FILE  a preset/summary JSON measured with discprobe-macos or disc-probe, or\n"
                "  --preset dvd-5-120mm   nominal values: the picture WILL swirl on real discs.")
        g = Geometry.preset(NOMINAL_ID)
    if getattr(args, "correction", None):
        g.correction = Correction(args.correction)
    return g


# ----------------------------------------------------------------------------------------
# Files -> ISO 9660 + Joliet + Rock Ridge (pycdlib)
# ----------------------------------------------------------------------------------------
SKIP_NAMES = {".DS_Store", ".Spotlight-V100", ".fseventsd", ".Trashes", ".TemporaryItems",
              ".DocumentRevisions-V100", ".VolumeIcon.icns", "Icon\r", ".localized"}
JOLIET_BAD = re.compile(r'[*/:;?\\\x00-\x1f]')


def _pycdlib():
    try:
        import pycdlib
        return pycdlib
    except ImportError:
        raise SystemExit("dvdart needs pycdlib to pack your folder:  python3 -m pip install pycdlib")


def _truncate_utf8(name: str, limit: int) -> str:
    """Shorten to `limit` UTF-8 bytes, keeping the extension."""
    if len(name.encode("utf-8")) <= limit:
        return name
    stem, ext = os.path.splitext(name)
    if len(ext.encode("utf-8")) > 12:
        stem, ext = name, ""
    room = limit - len(ext.encode("utf-8"))
    out = ""
    for ch in stem:
        if len((out + ch).encode("utf-8")) > room:
            break
        out += ch
    return out + ext


def _unique(name: str, used: set, limit: int) -> str:
    cand, n = name, 1
    while cand.lower() in used:
        stem, ext = os.path.splitext(name)
        tag = f"~{n}"
        cand = _truncate_utf8(stem, limit - len(ext.encode()) - len(tag)) + tag + ext
        n += 1
    used.add(cand.lower())
    return cand


class FolderPlan:
    """The pycdlib object for a folder, built from metadata only (contents are read at write time)."""

    def __init__(self, folder, label="DVDART"):
        pycdlib = _pycdlib()
        self.folder = Path(folder).expanduser().resolve() if folder else None
        self.label = (re.sub(r"[^A-Z0-9_]", "_", label.upper())[:32] or "DVDART")
        self.iso = pycdlib.PyCdlib()
        self.iso.new(interchange_level=3, joliet=3, rock_ridge="1.09", vol_ident=self.label,
                     sys_ident="MACOS", app_ident_str=f"DVDART {VERSION}")
        self.files, self.skipped, self.dirs = [], [], 0
        self.bytes = 0
        self.max_depth = 0
        if self.folder is None:
            return
        if not self.folder.is_dir():
            raise SystemExit(f"Not a folder: {self.folder}")
        counter = [0]
        iso_of = {(): ("", "", "")}            # rel parts -> (iso path, joliet path, rr path)
        used = {(): (set(), set(), set())}

        def add_entry(parts, is_dir, src=None, size=0):
            parent = parts[:-1]
            name = unicodedata.normalize("NFC", parts[-1])
            p_iso, p_jol, p_rr = iso_of[parent]
            u_iso, u_jol, u_rr = used[parent]
            counter[0] += 1
            ext = re.sub(r"[^A-Z0-9]", "", os.path.splitext(name)[1].upper())[:3]
            iso_name = f"D{counter[0]:06d}" if is_dir else f"F{counter[0]:06d}" + (f".{ext}" if ext else ".") + ";1"
            jol = _unique(_truncate_utf8(JOLIET_BAD.sub("_", name) or "_", 64), u_jol, 64)
            rr = _unique(_truncate_utf8(name.replace("/", ":") or "_", 255), u_rr, 255)
            iso_path, jol_path, rr_path = f"{p_iso}/{iso_name}", f"{p_jol}/{jol}", f"{p_rr}/{rr}"
            if is_dir:
                self.iso.add_directory(iso_path, rr_name=rr, joliet_path=jol_path)
                iso_of[parts], used[parts] = (iso_path, jol_path, rr_path), (set(), set(), set())
                self.dirs += 1
            else:
                self.iso.add_file(src, iso_path, rr_name=rr, joliet_path=jol_path)
                self.files.append({"rel": "/".join(parts), "joliet": jol_path, "rr": rr_path, "size": size,
                                   "src": src})
                self.bytes += size
            self.max_depth = max(self.max_depth, len(parts))

        for dirpath, dirnames, filenames in os.walk(self.folder):
            rel = Path(dirpath).relative_to(self.folder).parts
            keep = []
            for d in sorted(dirnames):
                full = os.path.join(dirpath, d)
                if d in SKIP_NAMES:
                    continue
                if os.path.islink(full):
                    self.skipped.append((os.path.join(*rel, d) if rel else d, "symlink"))
                    continue
                keep.append(d)
                add_entry(rel + (d,), True)
            dirnames[:] = keep
            for fn in sorted(filenames):
                if fn in SKIP_NAMES or fn.startswith("._"):
                    continue
                full = os.path.join(dirpath, fn)
                st = os.lstat(full)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    self.skipped.append(("/".join(rel + (fn,)), "not a regular file"))
                    continue
                if st.st_size >= 4 * 1024 ** 3:
                    raise SystemExit(f"{full} is 4 GiB or larger; split it first (ISO 9660 limit).")
                add_entry(rel + (fn,), False, full, st.st_size)

    @property
    def sectors(self) -> int:
        return int(self.iso.pvd.space_size)

    def write(self, path):
        self.iso.write(str(path))
        self.iso.close()


def patch_volume_size(path, total_sectors):
    """Make the ISO's volume descriptors cover the whole image (files + picture + tail)."""
    with open(path, "r+b") as f:
        for s in range(16, 64):
            f.seek(s * SECTOR)
            d = f.read(7)
            if d[1:6] != b"CD001":
                break
            if d[0] in (1, 2):
                f.seek(s * SECTOR + 80)
                f.write(struct.pack("<I", total_sectors) + struct.pack(">I", total_sectors))
            if d[0] == 255:
                break


# ----------------------------------------------------------------------------------------
# Layout of the disc
# ----------------------------------------------------------------------------------------
def align_up(n, a=ECC):
    return -(-int(n) // a) * a


def align_down(n, a=ECC):
    return int(n) // a * a


def plan_layout(geom: Geometry, data_sectors: int, inner=None, outer=57.5, gap_mm=0.5,
                lead_mb=32, tail_sectors=4096) -> dict:
    if data_sectors > geom.usable - tail_sectors - 64 * ECC:
        raise SystemExit(f"Your files ({human(data_sectors * SECTOR)} with the file system) don't fit on this disc "
                         f"({human(geom.usable * SECTOR)}), let alone with a picture.")
    files_end = align_up(max(data_sectors, 32))
    r_files = float(geom.radius_at_lba(files_end))
    lead_end = max(files_end, align_up(lead_mb * MB // SECTOR))
    r_art0 = max(float(geom.radius_at_lba(lead_end)), r_files + gap_mm, inner or 0.0)
    art_a = align_up(geom.lba_at_radius(r_art0))
    last_ok = geom.usable - tail_sectors - ECC
    r_limit = float(geom.radius_at_lba(last_ok))
    r_art1 = min(outer, r_limit)
    art_b = align_down(geom.lba_at_radius(r_art1))
    if art_b - art_a < 32 * ECC or r_art1 - float(geom.radius_at_lba(art_a)) < 0.5:
        width = r_art1 - r_files
        raise SystemExit(
            f"No room for the picture: your files reach {r_files:.1f} mm and the art ring would end at "
            f"{r_art1:.1f} mm ({width:.1f} mm). Remove some files, or lower --gap/--lead.")
    total = art_b + tail_sectors
    return dict(files_end=files_end, art_a=art_a, art_b=art_b, total=total,
                r_files0=float(geom.radius_at_lba(0)), r_files=r_files,
                r_art0=float(geom.radius_at_lba(art_a)), r_art1=float(geom.radius_at_lba(art_b)),
                r_end=float(geom.radius_at_lba(total)), usable=geom.usable)


# ----------------------------------------------------------------------------------------
# The picture: a boolean "dark" raster covering the 120 mm disc, data-side view, y up
# ----------------------------------------------------------------------------------------
HALF_MM = 60.0
CELL_MM = 0.025
SIZE = int(round(2 * HALF_MM / CELL_MM))          # 4800 x 4800 cells

FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/SFNS.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]
UI_FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
FONT_DIRS = ["/System/Library/Fonts", "/System/Library/Fonts/Supplemental", "/Library/Fonts",
             os.path.expanduser("~/Library/Fonts"), "/usr/share/fonts"]


def find_font(name=None, candidates=FONT_CANDIDATES):
    if name:
        if os.path.isfile(name):
            return name
        key = name.lower().replace(" ", "")
        for d in FONT_DIRS:
            for root, _, files in os.walk(d) if os.path.isdir(d) else []:
                for f in sorted(files):
                    if f.lower().endswith((".ttf", ".otf", ".ttc")) and key in f.lower().replace(" ", ""):
                        return os.path.join(root, f)
        raise SystemExit(f"Font not found: {name} (give a .ttf/.otf/.ttc path)")
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def load_font(path, size):
    if path:
        return ImageFont.truetype(path, size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def open_image(path):
    Image.MAX_IMAGE_PIXELS = 400_000_000
    if str(path).lower().endswith((".heic", ".heif")):
        try:
            import pillow_heif  # optional
            pillow_heif.register_heif_opener()
        except ImportError:
            if sys.platform == "darwin" and shutil.which("sips"):
                tmp = Path(tempfile.mkdtemp()) / (Path(path).stem + ".png")
                subprocess.run(["sips", "-s", "format", "png", str(path), "--out", str(tmp)],
                               check=True, capture_output=True)
                path = tmp
            else:
                raise SystemExit("HEIC needs `python3 -m pip install pillow-heif` (or export the photo as JPEG).")
    im = Image.open(path)
    im = ImageOps.exif_transpose(im)
    return im.convert("RGBA")


def placement(im_size, ring, fit="cover", scale=1.0, offset=(0.0, 0.0), rotate=0.0, size_mm=None):
    """Where the image sits on the disc (mm, data-side view)."""
    w, h = im_size
    target = 2 * ring["r_art1"]
    if size_mm:
        k = size_mm / w
    elif fit == "fit":
        k = target / max(w, h)
    else:                                    # cover: the shorter side spans the art ring's diameter
        k = target / min(w, h)
    k *= scale
    return dict(cx=float(offset[0]), cy=float(offset[1]), w_mm=w * k, h_mm=h * k, rot=float(rotate))


def render_placed(im: Image.Image, place: dict, out_px: int, half_mm: float, resample=Image.BILINEAR):
    """The image as it lands on a square canvas of +-half_mm (out_px wide). Returns RGBA."""
    W, H = im.size
    cell = 2 * half_mm / out_px
    th = math.radians(place["rot"])
    ct, st = math.cos(th), math.sin(th)
    kx, ky = W / place["w_mm"], H / place["h_mm"]
    cx, cy = place["cx"], place["cy"]
    a, b = kx * cell * ct, -kx * cell * st
    c = kx * (ct * (-half_mm - cx) + st * (half_mm - cy)) + W / 2
    d, e = ky * cell * st, ky * cell * ct
    f = H / 2 + ky * (-st * (half_mm + cx) - ct * (half_mm - cy))
    return im.transform((out_px, out_px), Image.AFFINE, (a, b, c, d, e, f), resample=resample,
                        fillcolor=(0, 0, 0, 0))


def tone_to_dark(gray: np.ndarray, alpha: np.ndarray, tone="auto", threshold=128, gamma=1.0,
                 invert=False, background="light") -> np.ndarray:
    """Grey levels (0..255) -> boolean dark cells, with transparent areas set to the background."""
    g = gray.astype(np.float32)
    if gamma != 1.0:
        g = 255.0 * (g / 255.0) ** (1.0 / gamma)
    if invert:
        g = 255.0 - g
    bg = 255.0 if background == "light" else 0.0
    a = alpha.astype(np.float32) / 255.0
    g = g * a + bg * (1.0 - a)
    if tone == "auto":
        covered = alpha > 127
        vals = g[covered]
        if vals.size == 0:
            tone = "threshold"
        else:
            extreme = np.mean((vals < 40) | (vals > 215))
            tone = "threshold" if extreme > 0.9 else "dither"
    if tone == "dither":
        img = Image.fromarray(np.clip(g, 0, 255).astype(np.uint8), "L")
        bw = np.asarray(img.convert("1", dither=Image.Dither.FLOYDSTEINBERG))
        dark = ~bw
    else:
        dark = g < threshold
    return dark, tone


def disc_xy(size=SIZE, half=HALF_MM):
    c = ((np.arange(size) + 0.5) * (2 * half / size) - half).astype(np.float32)
    return c[None, :], -c[:, None]


def ring_text_mask(text, ring_r, height_mm, font_path=None, repeat=0, sep="  \u2022  ", angle_deg=90.0,
                   size=SIZE, half=HALF_MM):
    """Dark cells for text running clockwise around a circle, letter tops pointing outward."""
    px_mm = size / (2 * half)
    h_px = max(12, int(round(height_mm * px_mm)))
    circ_px = int(round(2 * math.pi * ring_r * px_mm))
    # font size so the tallest glyphs fill ~92 % of the band
    probe = load_font(font_path, 200)
    bb = probe.getbbox("ÁHgjy|" + text)
    fsize = max(8, int(200 * 0.92 * h_px / max(1, bb[3] - bb[1])))
    font = load_font(font_path, fsize)

    def strip_for(s):
        bb = font.getbbox(s)
        w = max(1, bb[2] - bb[0])
        im = Image.new("L", (w, h_px), 255)
        dr = ImageDraw.Draw(im)
        fb = font.getbbox("ÁHgjy|")
        y0 = (h_px - (fb[3] - fb[1])) / 2 - fb[1]
        dr.text((-bb[0], y0), s, font=font, fill=0)
        return im

    if repeat != 1:
        unit = strip_for(text + sep)
        n = repeat if repeat > 1 else max(1, int(circ_px // unit.width))
        if n * unit.width > circ_px:
            raise SystemExit(f"Text is too long for a {ring_r:.1f} mm circle at {height_mm:.1f} mm high; "
                             f"lower --text-height, fewer --repeat, or --repeat 1.")
        tiled = Image.new("L", (unit.width * n, h_px), 255)
        for i in range(n):
            tiled.paste(unit, (i * unit.width, 0))
        strip = tiled.resize((circ_px, h_px), Image.LANCZOS)     # spread the repeats evenly round the circle
        start = math.radians(angle_deg) + math.pi                # strip middle sits at angle_deg
    else:
        one = strip_for(text)
        if one.width > circ_px:
            raise SystemExit("Text is longer than the circle; lower --text-height.")
        strip = Image.new("L", (circ_px, h_px), 255)
        strip.paste(one, ((circ_px - one.width) // 2, 0))
        start = math.radians(angle_deg) + math.pi
    sarr = np.asarray(strip)
    x, y = disc_xy(size, half)
    r = np.hypot(x, y)
    band = np.abs(r - ring_r) <= height_mm / 2
    yy, xx = np.nonzero(band)
    rr = r[yy, xx]
    phi = np.arctan2(y[yy, 0], x[0, xx])
    sx = (np.mod(start - phi, 2 * math.pi) * ring_r * px_mm).astype(np.int64) % circ_px
    sy = np.clip(((ring_r + height_mm / 2 - rr) * px_mm).astype(np.int64), 0, h_px - 1)
    mask = np.zeros((size, size), bool)
    mask[yy, xx] = sarr[sy, sx] < 128
    return mask


def grid_mask(r_min, r_max, spacing=5.0, line=0.3, size=SIZE, half=HALF_MM):
    """Check pattern: circles every `spacing` mm, radial lines every 30 deg, and an F to catch mirroring."""
    x, y = disc_xy(size, half)
    r = np.hypot(x, y)
    th = np.degrees(np.arctan2(y, x))
    hw = line / 2
    dark = np.abs(r - np.round(r / spacing) * spacing) < hw
    for a in range(0, 360, 30):
        dd = np.abs(((th - a + 180) % 360) - 180)
        dark |= (np.radians(dd) * r < max(0.2, hw)) & (dd < 90)
    fx, fy, s = -3.0, r_min + 0.45 * (r_max - r_min), 1.2
    dark |= (x >= fx) & (x < fx + s) & (y >= fy) & (y < fy + 10)
    dark |= (x >= fx) & (x < fx + 6) & (y >= fy + 10 - s) & (y < fy + 10)
    dark |= (x >= fx) & (x < fx + 4.5) & (y >= fy + 5 - s / 2) & (y < fy + 5 + s / 2)
    return dark & (r >= r_min) & (r <= r_max)


class Design:
    """Everything about the picture: the dark raster plus what the preview needs."""

    def __init__(self, dark, kind, info, image=None, place=None, text=None):
        self.dark, self.kind, self.info, self.image, self.place, self.text = dark, kind, info, image, place, text


def make_design(args, ring) -> Design:
    info = {}
    image = place = None
    dark = np.zeros((SIZE, SIZE), bool)
    if getattr(args, "background", "light") == "dark":
        dark[:] = True
    kind = []
    if getattr(args, "image", None):
        image = open_image(args.image)
        place = placement(image.size, ring, args.fit, args.scale, (args.offset[0], args.offset[1]),
                          args.rotate, args.size_mm)
        placed = render_placed(image, place, SIZE, HALF_MM)
        arr = np.asarray(placed)
        gray = np.asarray(placed.convert("L"))
        dark, tone = tone_to_dark(gray, arr[..., 3], args.tone, args.threshold, args.gamma, args.invert,
                                  args.background)
        info.update(image=os.path.basename(args.image), image_px=list(image.size), tone=tone,
                    placed_mm=[round(place["w_mm"], 1), round(place["h_mm"], 1)])
        kind.append("image")
    if getattr(args, "text", None):
        ring_r = args.text_radius or (ring["r_art0"] + ring["r_art1"]) / 2
        width = ring["r_art1"] - ring["r_art0"]
        height = args.text_height or max(1.5, min(8.0, 0.6 * width))
        if ring_r - height / 2 < ring["r_art0"] or ring_r + height / 2 > ring["r_art1"]:
            print(f"  note: text band {ring_r - height / 2:.1f}-{ring_r + height / 2:.1f} mm reaches outside the "
                  f"art ring ({ring['r_art0']:.1f}-{ring['r_art1']:.1f} mm); the outside part is cropped")
        tmask = ring_text_mask(args.text, ring_r, height, find_font(args.font), args.repeat, args.separator,
                               args.text_angle)
        if args.background == "dark" and not args.image:
            dark &= ~tmask
        else:
            dark |= tmask
        info.update(text=args.text, text_radius_mm=round(ring_r, 2), text_height_mm=round(height, 2))
        kind.append("text")
    if not kind:
        raise SystemExit("Give a picture (--image FILE) and/or circular text (--text \"I LOVE YOU\").")
    if getattr(args, "invert", False) and not getattr(args, "image", None):
        dark = ~dark
    return Design(dark, "+".join(kind), info, image, place, getattr(args, "text", None))


def visible_fraction(place, ring, samples=360) -> float:
    """Share of the image's area that lands inside the art ring."""
    u = (np.arange(samples) + 0.5) / samples - 0.5
    uu, vv = np.meshgrid(u * place["w_mm"], u * place["h_mm"])
    th = math.radians(place["rot"])
    x = place["cx"] + uu * math.cos(th) - vv * math.sin(th)
    y = place["cy"] + uu * math.sin(th) + vv * math.cos(th)
    r = np.hypot(x, y)
    return float(np.mean((r >= ring["r_art0"]) & (r <= ring["r_art1"])))


# ----------------------------------------------------------------------------------------
# Writing the picture into sectors
# ----------------------------------------------------------------------------------------
def art_sectors(geom: Geometry, dark: np.ndarray, lba0: int, count: int, ws_white, ws_black):
    """User bytes (count x 2048) for sectors lba0.. so the recorded bytes draw `dark`."""
    lbas = np.arange(lba0, lba0 + count, dtype=np.int64)
    bits = lbas[:, None].astype(np.float64) * SECTOR_BITS + GROUP_BITS[None, :]
    r, ang = geom.polar(bits)
    size = dark.shape[0]
    cell = 2 * HALF_MM / size
    ix = np.clip(((r * np.cos(ang) + HALF_MM) / cell).astype(np.int64), 0, size - 1)
    iy = np.clip(((HALF_MM - r * np.sin(ang)) / cell).astype(np.int64), 0, size - 1)
    groups = np.where(dark[iy, ix], np.uint8(DARK), np.uint8(LIGHT))
    q = np.repeat(groups, GROUP, axis=1)
    if ws_white is not None:
        q = apply_writesafe(q, ws_white, ws_black)
    return q ^ masks_for(lbas)


def recorded_bytes(user: np.ndarray, lba0: int) -> np.ndarray:
    lbas = np.arange(lba0, lba0 + user.shape[0], dtype=np.int64)
    return user ^ masks_for(lbas)


def fill_random(f, lba_a, lba_b, seed=7):
    """Plain random data (looks and reads like ordinary files)."""
    step = 4096
    for a in range(lba_a, lba_b, step):
        n = min(step, lba_b - a)
        f.seek(a * SECTOR)
        f.write(np.random.default_rng(seed * 1_000_003 + a).integers(0, 256, n * SECTOR, dtype=np.uint8).tobytes())


def write_art(f, geom, dark, lba_a, lba_b, ws_level, log=print):
    ws = writesafe_tables(ws_level) if ws_level else (None, None)
    step = 2048
    t0, last = time.time(), -1
    for a in range(lba_a, lba_b, step):
        n = min(step, lba_b - a)
        f.seek(a * SECTOR)
        f.write(art_sectors(geom, dark, a, n, *ws).tobytes())
        pct = int(100 * (a + n - lba_a) / (lba_b - lba_a))
        if pct // 10 != last // 10:
            last = pct
            log(f"    picture {pct:3d} %  ({time.time() - t0:4.0f} s)")


# ----------------------------------------------------------------------------------------
# Preview
# ----------------------------------------------------------------------------------------
def _circle(dr, cx, cy, r, **kw):
    dr.ellipse([cx - r, cy - r, cx + r, cy + r], **kw)


def _dashed_circle(dr, cx, cy, r, color, width=2, dash_deg=4):
    for a in range(0, 360, dash_deg * 2):
        dr.arc([cx - r, cy - r, cx + r, cy + r], a, a + dash_deg, fill=color, width=width)


def render_preview(path, geom, ring, design: Design, stats_lines, title):
    P_ = 900                                     # panel size
    W, H = 2 * P_ + 120, P_ + 140 + 24 * (len(stats_lines) + 1)
    canvas = Image.new("RGB", (W, H), (24, 24, 28))
    dr = ImageDraw.Draw(canvas)
    f_title = load_font(find_font(None, UI_FONT_CANDIDATES), 30)
    f_ui = load_font(find_font(None, UI_FONT_CANDIDATES), 19)
    f_small = load_font(find_font(None, UI_FONT_CANDIDATES), 16)
    dr.text((40, 18), title, font=f_title, fill=(240, 240, 240))

    # ---- left: layout and crop ----
    view = HALF_MM + 2
    if design.place is not None:
        p = design.place
        th = math.radians(p["rot"])
        ex = 0.5 * (abs(p["w_mm"] * math.cos(th)) + abs(p["h_mm"] * math.sin(th))) + abs(p["cx"])
        ey = 0.5 * (abs(p["w_mm"] * math.sin(th)) + abs(p["h_mm"] * math.cos(th))) + abs(p["cy"])
        view = min(max(view, max(ex, ey) + 2), 110.0)
    ox, oy = 40, 80
    px_mm = P_ / (2 * view)
    cx, cy = ox + P_ / 2, oy + P_ / 2
    left = Image.new("RGB", (P_, P_), (40, 40, 46))
    x, y = disc_xy(P_, view)
    r = np.hypot(x, y)
    in_ring = (r >= ring["r_art0"]) & (r <= ring["r_art1"])
    if design.image is not None:
        placed = np.asarray(render_placed(design.image, design.place, P_, view)).astype(np.float32)
        rgb, a = placed[..., :3], placed[..., 3:4] / 255.0
        base = np.asarray(left).astype(np.float32)
        full = rgb * a + base * (1 - a)
        dim = (full * 0.28 + base * 0.72)
        hatch = ((np.add.outer(np.arange(P_), np.arange(P_)) // 6) % 4 == 0)
        dim[hatch & (a[..., 0] > 0.05)] *= 0.55
        out = np.where(in_ring[..., None], full, dim)
    else:
        dark_small = np.asarray(Image.fromarray((~design.dark).astype(np.uint8) * 255).resize(
            (int(P_ * HALF_MM / view),) * 2, Image.BOX)).astype(np.float32)
        pad = (P_ - dark_small.shape[0]) // 2
        g = np.full((P_, P_), 46.0, np.float32)
        g[pad:pad + dark_small.shape[0], pad:pad + dark_small.shape[1]] = dark_small
        out = np.where(in_ring[..., None], np.repeat(g[..., None], 3, 2), np.asarray(left).astype(np.float32))
    left = Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))
    canvas.paste(left, (ox, oy))
    # rings
    k = px_mm
    ring_col = (255, 210, 80)
    data_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dl = ImageDraw.Draw(data_layer)
    _circle(dl, cx, cy, ring["r_files"] * k, fill=(70, 130, 255, 150))
    _circle(dl, cx, cy, ring["r_files0"] * k, fill=(0, 0, 0, 0))
    canvas.paste(Image.alpha_composite(canvas.convert("RGBA"), data_layer).convert("RGB"))
    dr = ImageDraw.Draw(canvas)
    _circle(dr, cx, cy, ring["r_files0"] * k, fill=(205, 205, 210))       # clear hub area
    _circle(dr, cx, cy, 7.5 * k, fill=(24, 24, 28))                       # centre hole
    _circle(dr, cx, cy, 60 * k, outline=(230, 230, 230), width=2)
    _dashed_circle(dr, cx, cy, ring["r_art0"] * k, ring_col, 2)
    _dashed_circle(dr, cx, cy, ring["r_art1"] * k, ring_col, 2)
    lab = f"your files  {ring['r_files0']:.1f}-{ring['r_files']:.1f} mm"
    if ring["r_files"] - ring["r_files0"] > 0.8:
        dr.text((cx - dr.textlength(lab, font=f_small) / 2, cy - (ring["r_files0"] + ring["r_files"]) / 2 * k - 9),
                lab, font=f_small, fill=(255, 255, 255), stroke_width=3, stroke_fill=(20, 30, 70))
    lab = f"picture ring {ring['r_art0']:.1f}-{ring['r_art1']:.1f} mm"
    ly = min(cy + ring["r_art1"] * k + 8, oy + P_ - 24)
    dr.text((cx - dr.textlength(lab, font=f_small) / 2, ly), lab, font=f_small,
            fill=ring_col, stroke_width=3, stroke_fill=(20, 20, 20))
    dr.text((ox, oy + P_ + 8), "Layout. Bright = what gets burned. Dim + hatched = cropped out.", font=f_ui,
            fill=(200, 200, 200))

    # ---- right: simulated look ----
    sx0 = ox + P_ + 40
    sim_px = P_
    sview = HALF_MM + 2
    x2, y2 = disc_xy(sim_px, sview)
    r2 = np.hypot(x2, y2)
    tone = np.asarray(Image.fromarray((~design.dark).astype(np.uint8) * 255).resize(
        (int(sim_px * HALF_MM / sview),) * 2, Image.BOX)).astype(np.float32) / 255.0
    pad = (sim_px - tone.shape[0]) // 2
    t = np.zeros((sim_px, sim_px), np.float32)
    t[pad:pad + tone.shape[0], pad:pad + tone.shape[1]] = tone
    rng = np.random.default_rng(1)
    unwritten = np.array([176, 168, 196], np.float32)                  # blank dye
    data_col = np.array([112, 108, 128], np.float32)
    darkc, lightc = np.array([62, 60, 74], np.float32), np.array([214, 212, 224], np.float32)
    sim = np.zeros((sim_px, sim_px, 3), np.float32)
    sim[:] = (14, 14, 16)
    disc = r2 <= 60
    sim[disc] = unwritten
    hub = r2 < ring["r_files0"]
    sim[hub] = (222, 224, 228)
    sim[r2 < 16.5] = (236, 238, 240)
    written_data = (r2 >= ring["r_files0"]) & (r2 < ring["r_art0"])
    sim[written_data] = data_col + rng.normal(0, 4, (int(written_data.sum()), 1))
    art = (r2 >= ring["r_art0"]) & (r2 <= ring["r_art1"])
    sim[art] = darkc + (lightc - darkc) * t[art][:, None]
    tail = (r2 > ring["r_art1"]) & (r2 <= ring["r_end"])
    sim[tail] = data_col
    sim[r2 < 7.5] = (14, 14, 16)
    canvas.paste(Image.fromarray(np.clip(sim, 0, 255).astype(np.uint8)), (sx0, oy))
    dr.text((sx0, oy + P_ + 8), "Rough simulation (dark = A5, light = 92). Real contrast depends on the light.",
            font=f_ui, fill=(200, 200, 200))

    y0 = oy + P_ + 48
    for line in stats_lines:
        col = (255, 150, 120) if line.startswith("!") else (225, 225, 225)
        dr.text((40, y0), line.lstrip("! "), font=f_ui, fill=col)
        y0 += 24
    canvas.save(path)


# ----------------------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------------------
def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def _prepare(args, required_geometry):
    geom = load_geometry(args, required_geometry)
    fp = FolderPlan(args.data, args.label)
    ring = plan_layout(geom, fp.sectors, args.inner, args.outer, args.gap, args.lead_mb)
    design = make_design(args, ring)
    return geom, fp, ring, design


def _stats(geom, fp, ring, design, args):
    lines = []
    if fp.folder:
        lines.append(f"Files: {len(fp.files)} files in {fp.dirs} folders, {human(fp.bytes)} -> inner ring "
                     f"{ring['r_files0']:.1f}-{ring['r_files']:.1f} mm  (folder: {fp.folder.name})")
    else:
        lines.append("Files: none (picture only; the disc still mounts, empty)")
    if fp.skipped:
        lines.append(f"! Skipped {len(fp.skipped)} item(s) (symlinks or special files), e.g. {fp.skipped[0][0]}")
    if fp.max_depth > 7:
        lines.append("! Folders nest deeper than 7 levels: fine in Finder (Joliet/Rock Ridge), old ISO readers flatten them")
    area = (ring["r_art1"] ** 2 - ring["r_art0"] ** 2) / (60 ** 2 - 7.5 ** 2) * 100
    lines.append(f"Picture ring: {ring['r_art0']:.1f}-{ring['r_art1']:.1f} mm, {ring['r_art1'] - ring['r_art0']:.1f} mm "
                 f"wide ({area:.0f} % of the disc face).  Content: {design.kind}")
    if design.place is not None:
        vis = visible_fraction(design.place, ring)
        lines.append(f"Image: {design.info['image_px'][0]}x{design.info['image_px'][1]} px placed at "
                     f"{design.place['w_mm']:.0f}x{design.place['h_mm']:.0f} mm; {vis * 100:.0f} % of it lands on the "
                     f"ring, the rest is cropped.  Tone: {design.info['tone']}")
    if design.text:
        lines.append(f"Text: \"{design.text}\" at {design.info['text_radius_mm']:.1f} mm radius, "
                     f"{design.info['text_height_mm']:.1f} mm tall")
    size = ring["total"] * SECTOR
    secs = size / (args_speed(args) * ONE_X_BYTES) * 1.15
    lines.append(f"Burn: {human(size)} ({ring['total']} sectors, ends at {ring['r_end']:.1f} mm), roughly "
                 f"{secs / 60:.0f} min at {args_speed(args):g}x.  WriteSafe level {args.safe}.")
    lines.append(f"Disc geometry: {geom.describe()}  [{geom.source}]")
    if geom.nominal:
        lines.append("! No measured geometry yet: radii are nominal (fine for layout). Pick --preset or --geometry "
                     "before `build`, or the picture will swirl.")
    return lines


def args_speed(args):
    return float(getattr(args, "speed", 8) or 8)


def _norm_mid(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _mid_keys(s):
    """'MCC-004-00' -> {'MCC00400', 'MCC004'}: full ID, and the ID without a trailing revision number."""
    tokens = re.findall(r"[A-Z0-9]+", (s or "").upper())
    keys = {"".join(tokens)}
    if len(tokens) >= 3 and tokens[-1].isdigit() and len(tokens[-1]) <= 3:
        keys.add("".join(tokens[:-1]))
    keys.discard("")
    return keys


def presets_for_mid(mid):
    want = _mid_keys(mid)
    return [p for p in PRESETS if p.mid and _mid_keys(p.mid) & want]


def drutil_status():
    """(raw text, media id or '') from macOS `drutil status`."""
    if not shutil.which("drutil"):
        return "", ""
    try:
        txt = subprocess.run(["drutil", "status"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return "", ""
    m = re.search(r"Media ID\s*:\s*(.+)", txt, re.I) or re.search(r"Manufacturer ID\s*:\s*(.+)", txt, re.I)
    return txt, (m.group(1).strip() if m else "")


def cmd_disc(args):
    """What blank is in the drive, and which preset matches it."""
    if sys.platform != "darwin":
        raise SystemExit("`disc` reads the drive with macOS drutil. Elsewhere: dvd+rw-mediainfo /dev/sr0")
    txt, mid = drutil_status()
    print(txt.rstrip() or "(drutil printed nothing: is the drive connected and a disc inserted?)")
    if not mid:
        print("\nNo media ID found in that output. A blank DVD+-R should report one; try reinserting it.")
        return
    hits = presets_for_mid(mid)
    print(f"\nMedia ID: {mid}")
    if hits:
        print("Presets measured on blanks with this media ID (also compare the ring code near the hole):")
        for p in hits:
            print(f"  --preset {p.id:34s} {p.name}  ring code {p.ring or '?'}")
    else:
        print("No preset for this media ID. Measure the batch with discprobe-macos and use --geometry,\n"
              "or buy a listed batch (`dvdart.py presets`).")


def cmd_presets(args):
    print(f"{'id':36s} {'name':38s} {'MID':16s} ring code")
    for p in PRESETS:
        print(f"{p.id:36s} {p.name[:38]:38s} {p.mid[:16]:16s} {p.ring}")
    print("\nA preset describes one batch of blanks. Match the MID (your drive reports it) and the ring code\n"
          "printed on the clear plastic near the hole. Same brand but different code = possibly different\n"
          "geometry. To measure your own batch on a Mac: github.com/NaiveTomcat/discprobe-macos, then\n"
          "pass its exported preset with --geometry.")


def cmd_preview(args):
    geom, fp, ring, design = _prepare(args, required_geometry=False)
    out = args.out or "dvdart-preview.png"
    lines = _stats(geom, fp, ring, design, args)
    render_preview(out, geom, ring, design, lines, "dvdart preview  (data-side view)")
    print("\n".join("  " + l for l in lines))
    print(f"\nPreview written to {out}")
    if args.open and sys.platform == "darwin":
        subprocess.run(["open", out])


def cmd_build(args):
    geom, fp, ring, design = _prepare(args, required_geometry=True)
    out = Path(args.out or "dvdart.iso").expanduser().resolve()
    if fp.folder and out.is_relative_to(fp.folder):
        raise SystemExit("Write the .iso outside the folder you are burning.")
    lines = _stats(geom, fp, ring, design, args)
    print("\n".join("  " + l for l in lines))
    free = shutil.disk_usage(out.parent).free
    if free < ring["total"] * SECTOR + 64 * MB:
        raise SystemExit(f"Not enough free space next to {out} ({human(free)} free).")
    t0 = time.time()
    print(f"\n[1/4] packing files ({human(fp.bytes)})")
    hashes = {}
    for f in fp.files:
        h = hashlib.sha256()
        with open(f["src"], "rb") as fh:
            for chunk in iter(lambda: fh.read(4 * MB), b""):
                h.update(chunk)
        hashes[f["rel"]] = h.hexdigest()
    fp.write(out)
    written = os.path.getsize(out) // SECTOR
    if written != fp.sectors:
        raise SystemExit(f"internal: ISO has {written} sectors, expected {fp.sectors}")
    with open(out, "r+b") as f:
        print(f"[2/4] plain data from {fp.sectors} to sector {ring['art_a']} (lead-in for the picture)")
        fill_random(f, fp.sectors, ring["art_a"])
        print(f"[3/4] picture, sectors {ring['art_a']}-{ring['art_b']} ({human((ring['art_b'] - ring['art_a']) * SECTOR)})")
        write_art(f, geom, design.dark, ring["art_a"], ring["art_b"], args.safe)
        print(f"[4/4] tail of plain data to sector {ring['total']}")
        fill_random(f, ring["art_b"], ring["total"], seed=11)
        f.truncate(ring["total"] * SECTOR)
    patch_volume_size(out, ring["total"])
    meta = dict(tool=f"dvdart {VERSION}", created=_dt.datetime.now().isoformat(timespec="seconds"),
                iso=str(out), label=fp.label, sectors=ring["total"], layout=ring,
                geometry=dict(name=geom.name, source=geom.source, mid=geom.mid, ring=geom.ring, ri=geom.ri,
                              ro=geom.ro, total=geom.total, usable=geom.usable, bit_nm=geom.bit_nm, c=geom.c,
                              growth_mm=geom.b, nominal=geom.nominal),
                textures=dict(dark=f"{DARK:02X}", light=f"{LIGHT:02X}", writesafe=args.safe),
                design=design.info,
                files=[dict(rel=f["rel"], joliet=f["joliet"], rr=f["rr"], size=f["size"],
                            sha256=hashes[f["rel"]]) for f in fp.files])
    side = out.with_suffix(".dvdart.json")
    side.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    prev = out.with_suffix(".preview.png")
    render_preview(prev, geom, ring, design, lines, f"dvdart: {out.name}")
    problems = verify_iso(out, meta, samples=64)
    print(f"\nDone in {time.time() - t0:.0f} s:\n  {out}  ({human(ring['total'] * SECTOR)})\n  {side}\n  {prev}")
    if problems:
        print("\n".join("  ! " + p for p in problems))
        raise SystemExit(1)
    print("  self-check: file contents and picture sectors match the design")
    print(f"\nNext: python3 {Path(sys.argv[0]).name} burn \"{out}\"")


def cmd_check(args):
    """A grid disc to confirm the geometry of a batch before burning the real thing."""
    args.data, args.image, args.text = None, None, None
    geom = load_geometry(args, required=True)
    fp = FolderPlan(None, "DVDART_CHECK")
    ring = plan_layout(geom, fp.sectors, args.inner, args.outer, args.gap, args.lead_mb)
    dark = grid_mask(ring["r_art0"] + 0.3, ring["r_art1"] - 0.3)
    design = Design(dark, "grid", {"pattern": "circles every 5 mm, radial lines every 30 deg, letter F"})
    out = Path(args.out or "dvdart-check.iso").expanduser().resolve()
    fp.write(out)
    with open(out, "r+b") as f:
        fill_random(f, fp.sectors, ring["art_a"])
        write_art(f, geom, dark, ring["art_a"], ring["art_b"], args.safe)
        fill_random(f, ring["art_b"], ring["total"], seed=11)
        f.truncate(ring["total"] * SECTOR)
    patch_volume_size(out, ring["total"])
    lines = [f"Check disc for {geom.describe()} [{geom.source}]",
             f"Grid ring {ring['r_art0']:.1f}-{ring['r_art1']:.1f} mm, {human(ring['total'] * SECTOR)}.",
             "After burning: the radial lines should be straight and the circles round. Lines that curl into",
             "spirals mean this preset does not match your batch. A mirrored F means please report a bug."]
    render_preview(out.with_suffix(".preview.png"), geom, ring, design, lines, f"dvdart check disc: {out.name}")
    print("\n".join(lines) + f"\nWritten {out}")


def verify_iso(iso_path, meta, samples=64):
    """Read files back from the .iso and compare hashes; descramble sampled picture sectors."""
    pycdlib = _pycdlib()
    import io
    problems = []
    iso = pycdlib.PyCdlib()
    iso.open(str(iso_path))
    try:
        for f in meta["files"]:
            h = hashlib.sha256()

            class W(io.RawIOBase):
                def writable(self):
                    return True

                def write(self, b):
                    h.update(b)
                    return len(b)
            try:
                iso.get_file_from_iso_fp(W(), joliet_path=f["joliet"])
            except Exception as e:  # noqa: BLE001
                problems.append(f"{f['rel']}: unreadable in ISO ({e})")
                continue
            if h.hexdigest() != f["sha256"]:
                problems.append(f"{f['rel']}: content differs")
    finally:
        iso.close()
    lay = meta["layout"]
    wsl = meta["textures"]["writesafe"]
    allowed = {DARK, LIGHT}
    if wsl:
        allowed |= set(_WS_WHITE) | set(_WS_BLACK[wsl][1])
    rng = np.random.default_rng(5)
    with open(iso_path, "rb") as fh:
        for lba in rng.integers(lay["art_a"], lay["art_b"], samples):
            fh.seek(int(lba) * SECTOR)
            q = recorded_bytes(np.frombuffer(fh.read(SECTOR), np.uint8)[None, :], int(lba))[0]
            if not set(np.unique(q).tolist()) <= allowed:
                problems.append(f"sector {lba}: recorded bytes are not picture textures")
                break
    return problems


def cmd_verify(args):
    target = Path(args.target).expanduser()
    side = Path(args.meta).expanduser() if args.meta else None
    if side is None:
        cands = [target.with_suffix(".dvdart.json")] if target.suffix.lower() == ".iso" else []
        cands += sorted(Path.cwd().glob("*.dvdart.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        side = next((c for c in cands if c.exists()), None)
    if side is None:
        raise SystemExit("Need the .dvdart.json written by `build` (use --meta).")
    meta = json.loads(side.read_text(encoding="utf-8"))
    if target.suffix.lower() == ".iso" and target.is_file():
        problems = verify_iso(target, meta, samples=256)
    else:
        problems = []
        for f in meta["files"]:
            cands = [target / f["rr"].lstrip("/"), target / f["joliet"].lstrip("/"), target / f["rel"]]
            p = next((c for c in cands if c.is_file()), None)
            if p is None:
                problems.append(f"{f['rel']}: missing on {target}")
                continue
            h = hashlib.sha256()
            try:
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(4 * MB), b""):
                        h.update(chunk)
            except OSError as e:
                problems.append(f"{f['rel']}: read error ({e})")
                continue
            if h.hexdigest() != f["sha256"]:
                problems.append(f"{f['rel']}: content differs")
    n = len(meta["files"])
    if problems:
        print(f"{len(problems)} problem(s) out of {n} files:")
        print("\n".join("  " + p for p in problems[:50]))
        raise SystemExit(1)
    print(f"OK: all {n} files match" + (" and sampled picture sectors are intact" if target.suffix == ".iso" else ""))


def _run(cmd):
    print("$ " + " ".join(f'"{c}"' if " " in c else c for c in cmd), flush=True)
    return subprocess.run(cmd)


def cmd_burn(args):
    iso = Path(args.iso).expanduser().resolve()
    if not iso.is_file():
        raise SystemExit(f"No such file: {iso}")
    if sys.platform != "darwin":
        raise SystemExit("burn uses macOS hdiutil. On Linux: growisofs -dvd-compat -Z /dev/sr0=" + str(iso))
    side = iso.with_suffix(".dvdart.json")
    meta = json.loads(side.read_text(encoding="utf-8")) if side.exists() else None
    if meta:
        g = meta["geometry"]
        print(f"Image: {iso.name}, {human(meta['sectors'] * SECTOR)}, made for {g['name']}"
              + (f" (MID {g['mid']}, ring code {g['ring']})" if g.get("mid") else ""))
        if g.get("nominal"):
            print("  ! made with nominal geometry: the picture will likely swirl")
    if not args.yes:
        input("\nInsert a blank DVD-R/DVD+R from that batch, wait for the drive to settle, then press Enter... ")
    mid = ""
    for _ in range(6):                       # give the drive a moment to read the blank
        txt, mid = drutil_status()
        if mid or not txt:
            break
        time.sleep(4)
    if txt:
        print(txt.rstrip())
    if mid and meta and meta["geometry"].get("mid") and not (_mid_keys(mid) & _mid_keys(meta["geometry"]["mid"])):
        print(f"\n  ! The blank reports media ID {mid}, but the image was made for {meta['geometry']['mid']}."
              f"\n    On a different batch the picture will swirl (your files are fine either way).")
    cmd = ["hdiutil", "burn", str(iso), "-noverifyburn"]
    if args.speed:
        cmd += ["-speed", f"{args.speed:g}"]
    if args.device:
        cmd += ["-device", args.device]
    if args.test:
        cmd += ["-testburn"]
    if not args.yes:
        if input("A burn cannot be undone. Type 'burn' to start: ").strip().lower() != "burn":
            raise SystemExit("Cancelled.")
    t0 = time.time()
    rc = _run(cmd).returncode
    if rc:
        raise SystemExit(f"hdiutil burn failed (exit {rc}). Slim drives sometimes abort on large one-tone areas: "
                         f"rebuild with --safe 2, or try another --speed.")
    print(f"Burned in {(time.time() - t0) / 60:.1f} min. Reinsert the disc, then:  "
          f"python3 {Path(sys.argv[0]).name} verify /Volumes/{meta['label'] if meta else 'DVDART'}"
          f" --meta \"{side}\"")


def cmd_selftest(args):
    ok = True

    def check(name, cond):
        nonlocal ok
        print(f"  {'ok ' if cond else 'FAIL'}  {name}")
        ok &= bool(cond)

    print("scrambler")
    reg, n = 1, 0
    while True:
        reg = ((reg << 1) | (((reg >> 14) ^ (reg >> 10)) & 1)) & 0x7FFF
        n += 1
        if reg == 1 or n > 40000:
            break
    check("x^15+x^4+1 register has period 32767", n == 32767)
    check("16 different sequences", len({MASKS[i].tobytes() for i in range(16)}) == 16)
    check("first preset starts 01 00", MASKS[0][0] == 0x01 and MASKS[0][1] == 0x00)
    print("sector layout")
    check("user byte offsets increase and fit in a sector", np.all(np.diff(BYTE_BITS) > 0) and BYTE_BITS[-1] < SECTOR_BITS)
    check("12 rows of user data before the PO row", BYTE_BITS[-1] < 12 * 2976)
    print("geometry")
    g = Geometry.preset("verbatim-dvd-plus-r-ze4302")
    check("sector 0 at the inner radius", abs(float(g.radius_at_lba(0)) - g.ri) < 1e-9)
    check("last sector at the outer radius", abs(float(g.radius_at_lba(g.total)) - g.ro) < 1e-6)
    n0 = 1_000_000
    check("radius -> sector -> radius round trip", abs(g.lba_at_radius(float(g.radius_at_lba(n0))) - n0) <= 1)
    t = g.turns(0, g.total)
    check(f"about 46,000 turns ({t:,.0f})", 45000 < t < 47000)
    gn = Geometry.preset(NOMINAL_ID)
    uv = Geometry.from_uv(24.0 / (BIT_NM * 1e-6), (gn.b * 2 * math.pi) / (BIT_NM * 1e-6))
    nn = np.array([1e5, 1e6, 2e6]) * SECTOR_BITS
    d = np.degrees(np.abs(gn.polar(nn)[1] - uv.polar(nn)[1]))
    check(f"constant-pitch preset == (u, v) form ({d.max():.2e} deg)", d.max() < 1e-3)
    print("picture bytes")
    dark = np.zeros((SIZE, SIZE), bool)
    dark[:, : SIZE // 2] = True
    for lvl in (0, 1, 2):
        ws = writesafe_tables(lvl) if lvl else (None, None)
        user = art_sectors(g, dark, 600_000, 32, *ws)
        q = recorded_bytes(user, 600_000)
        vals = set(np.unique(q).tolist())
        allowed = {DARK, LIGHT} | ((set(_WS_WHITE) | set(_WS_BLACK[lvl][1])) if lvl else set())
        check(f"WriteSafe {lvl}: recorded bytes are {sorted(f'{v:02X}' for v in vals)}", vals <= allowed and len(vals) >= 2)
    print("ISO")
    with tempfile.TemporaryDirectory() as td:
        src = Path(td, "My Files", "Été 2026")
        src.mkdir(parents=True)
        (src / "hello.txt").write_text("hello\n", encoding="utf-8")
        (src / ("a" * 70 + ".jpg")).write_bytes(os.urandom(100_000))
        (src.parent / ".DS_Store").write_bytes(b"x")
        ns = argparse.Namespace(data=str(src.parent), label="SELFTEST", preset="verbatim-dvd-plus-r-ze4302",
                                geometry=None, correction=None, usable=None, image=None, text="SELF TEST",
                                inner=None, outer=25.6, gap=0.5, lead_mb=2, background="light", invert=False,
                                text_radius=None, text_height=None, font=None, repeat=0, separator="  \u2022  ",
                                text_angle=90.0, safe=1, speed=8, out=str(Path(td, "t.iso")))
        cmd_build(ns)
        check("built ISO verifies", not verify_iso(Path(td, "t.iso"),
                                                     json.loads(Path(td, "t.dvdart.json").read_text())))
    print("\nselftest " + ("passed" if ok else "FAILED"))
    if not ok:
        raise SystemExit(1)


# ----------------------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(prog="dvdart.py", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"dvdart {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def geometry_opts(p):
        g = p.add_argument_group("disc geometry")
        g.add_argument("--preset", help="measured batch id (see `presets`)")
        g.add_argument("--geometry", help="preset or summary JSON from discprobe-macos / disc-probe / DiscImageStudio")
        g.add_argument("--correction", help="optional disc-probe angle-correction JSON")
        g.add_argument("--usable", type=int, help="writable sectors of your blank (default from the preset)")

    def layout_opts(p):
        g = p.add_argument_group("layout")
        g.add_argument("--inner", type=float, help="start the picture at this radius in mm (default: just after the files)")
        g.add_argument("--outer", type=float, default=57.5, help="end the picture at this radius in mm (default 57.5)")
        g.add_argument("--gap", type=float, default=0.5, help="plain-data gap between files and picture, mm (default 0.5)")
        g.add_argument("--lead-mb", type=int, default=32, help="minimum plain data before the picture, MB (default 32)")
        g.add_argument("--safe", type=int, choices=(0, 1, 2), default=1,
                       help="WriteSafe level for slim drives: 0 off (most contrast), 1 default, 2 strongest")
        g.add_argument("--speed", type=float, default=8, help="burn speed used for time estimates (default 8)")

    def design_opts(p):
        p.add_argument("--data", help="folder to store on the disc (inner ring)")
        p.add_argument("--label", default="DVDART", help="volume name (A-Z, 0-9, _)")
        g = p.add_argument_group("picture")
        g.add_argument("--image", help="picture file (PNG, JPEG, HEIC needs pillow-heif)")
        g.add_argument("--fit", choices=("cover", "fit"), default="cover",
                       help="cover: fill the whole ring (default); fit: whole image inside the ring's square")
        g.add_argument("--scale", type=float, default=1.0, help="extra zoom factor")
        g.add_argument("--size-mm", type=float, help="image width on the disc in mm (overrides --fit)")
        g.add_argument("--offset", type=float, nargs=2, default=(0.0, 0.0), metavar=("X", "Y"),
                       help="move the image, mm (data-side view, y up)")
        g.add_argument("--rotate", type=float, default=0.0, help="rotate the image, degrees counter-clockwise")
        g.add_argument("--tone", choices=("auto", "dither", "threshold"), default="auto",
                       help="photos: dither; logos/line art: threshold (auto decides)")
        g.add_argument("--threshold", type=int, default=128)
        g.add_argument("--gamma", type=float, default=1.0)
        g.add_argument("--invert", action="store_true", help="swap dark and light")
        g.add_argument("--background", choices=("light", "dark"), default="light",
                       help="texture outside the image / around the text")
        t = p.add_argument_group("circular text")
        t.add_argument("--text", help='text around the ring, e.g. "I LOVE YOU"')
        t.add_argument("--text-radius", type=float, help="centre radius of the text band, mm (default: middle of the ring)")
        t.add_argument("--text-height", type=float, help="letter band height, mm (default: 60%% of the ring, max 8)")
        t.add_argument("--font", help="font file or name (default Arial Bold on macOS)")
        t.add_argument("--repeat", type=int, default=0, help="0 = repeat to fill the circle (default), 1 = once, N = N times")
        t.add_argument("--separator", default="  \u2022  ", help="between repeats (default a bullet)")
        t.add_argument("--text-angle", type=float, default=90.0, help="where single text is centred, degrees (90 = top)")

    p = sub.add_parser("presets", help="list measured disc geometries")
    p.set_defaults(func=cmd_presets)

    p = sub.add_parser("disc", help="read the blank's media ID (macOS drutil) and suggest a preset")
    p.set_defaults(func=cmd_disc)

    p = sub.add_parser("preview", help="layout PNG showing what is cropped out")
    design_opts(p)
    geometry_opts(p)
    layout_opts(p)
    p.add_argument("-o", "--out", help="PNG path (default dvdart-preview.png)")
    p.add_argument("--no-open", dest="open", action="store_false", help="don't open the PNG (macOS)")
    p.set_defaults(func=cmd_preview)

    p = sub.add_parser("build", help="write the burnable .iso")
    design_opts(p)
    geometry_opts(p)
    layout_opts(p)
    p.add_argument("-o", "--out", help="ISO path (default dvdart.iso)")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("check", help="write a grid test disc for a preset")
    geometry_opts(p)
    layout_opts(p)
    p.add_argument("-o", "--out", help="ISO path (default dvdart-check.iso)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("burn", help="burn an .iso with hdiutil (macOS)")
    p.add_argument("iso")
    p.add_argument("--speed", type=float, default=8, help="write speed (default 8; hdiutil picks the nearest)")
    p.add_argument("--device", help="hdiutil burn device (see `hdiutil burn -list`)")
    p.add_argument("--test", action="store_true", help="simulate (DVD-R only; laser off)")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.set_defaults(func=cmd_burn)

    p = sub.add_parser("verify", help="compare the burned disc (or the .iso) with the build record")
    p.add_argument("target", help="mounted disc (e.g. /Volumes/DVDART) or the .iso")
    p.add_argument("--meta", help="the .dvdart.json from build (default: next to the .iso / newest here)")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("selftest", help="internal checks")
    p.set_defaults(func=cmd_selftest)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
