"""Regenerate dvdart's PRESETS list from DiscImageStudio's measured presets.

    python3 tools/extract_presets.py path/to/DiscImageStudio/src/DiscImageStudio.Core/Presets/built-in-disc-presets.json

Reads the JSON as data and prints Python lines to paste into dvdart.py. New preset ids need an
English name added to the `names` table below (unknown ids are skipped).
"""
import json, re, sys
src = sys.argv[1]
txt = re.sub(r'//.*', '', open(src, encoding='utf-8-sig').read())
d = json.loads(txt)
names = {
 'dvd-5-120mm': 'Nominal 12 cm DVD (spec values, not measured)',
 'verbatim-dvd-r-azo-43533': 'Verbatim DVD-R AZO (43533)',
 'verbatim-dvd-r-azo-43523': 'Verbatim DVD-R AZO (43523)',
 'ritek-dvd-r-e-series': 'Ritek DVD-R e-series',
 'mrd-data-dvd-r-cmcmag-ae1': 'Mr.DATA DVD-R 8x',
 'ronever-dvd-r-cmcmag-am3': 'RONEVER DVD-R 16x',
 'vpl-dvd-r-mcc-03rg20': 'VPL DVD-R (white plum blossom)',
 'philips-dvd-plus-r': 'Philips DVD+R',
 'ritek-dvd-plus-r-e-series': 'Ritek DVD+R e-series',
 'verbatim-dvd-plus-r-azo-43498': 'Verbatim DVD+R AZO (43498)',
 'arita-dvd-plus-r-f16': 'Arita DVD+R',
 'verbatim-dvd-plus-r-ze4302': 'Verbatim DVD+R (purple box)',
 'philips-dvd-plus-r-6849': 'Philips DVD+R (CSMWP03-6849)',
 'hp-dvd-plus-r-cmcmag-m01-5001': 'HP DVD+R 16x',
 'banana-dvd-plus-r-16x': 'Banana DVD+R 16x',
 'sony-dvd-plus-r-16x': 'Sony DVD+R 16x',
 'lenovo-thinkplus-dvd-plus-r-1239': 'Lenovo thinkplus DVD+R',
 'verbatim-dvd-rw-43284-43285': 'Verbatim DVD-RW (43284 / 43285)',
 'verbatim-dvd-plus-rw-94520-95043': 'Verbatim DVD+RW (94520 / 95043)',
 'ritek-dvd-plus-rw-4x': 'Ritek Excellent X DVD+RW 4x',
 'verbatim-dvd-plus-rw-ze5852': 'Verbatim DVD+RW 94520 (ZE5852)',
 'verbatim-dvd-plus-rw-ze5152': 'Mitsubishi Verbatim DVD+RW (ZE5152)',
}
out = []
for p in d['dvdPresets']:
    if p['id'] not in names:
        continue
    desc = p.get('description', '')
    mid = re.search(r'MID\s*(?:为|為)?\s*([^，。,；;]+?)(?:，|。|,|；|;|$)', desc)
    ring = re.search(r'圈码\s*(?:为)?\s*([^，。,；;）)]+)', desc)
    out.append(dict(id=p['id'], name=names[p['id']], mid=(mid.group(1).strip() if mid else ''),
                    ring=(ring.group(1).strip() if ring else ''), by=p.get('contributor', ''),
                    total=p['totalSectors'], usable=p.get('usableSectors', p['totalSectors']),
                    ri=p['innerRadiusMm'], ro=p['outerRadiusMm'], bit=p.get('channelBitLengthNm', 133.3),
                    c=(p.get('pitchLinear', 0.0), p.get('pitchQuadratic', 0.0), p.get('pitchCubic', 0.0))))
print('PRESETS = [')
for o in out:
    print(f"    P({o['id']!r}, {o['name']!r}, mid={o['mid']!r}, ring={o['ring']!r}, by={o['by']!r},")
    print(f"      total={o['total']}, usable={o['usable']}, ri={o['ri']!r}, ro={o['ro']!r}, c={tuple(o['c'])!r}),")
print(']')
