# dvdart: your files and a picture on one DVD

`dvdart.py` burns a DVD±R with two rings:

- **Inner ring:** your folder, as a normal disc that mounts in Finder.
- **Outer ring:** a picture or circular text ("I LOVE YOU"), drawn with the data itself, so it shows on the shiny side.

It runs on macOS and burns with the built-in `hdiutil`, so an external USB drive taken from an old MacBook should work.

## Install

```bash
xcode-select --install                     # only if python3 is missing
python3 -m pip install -r requirements.txt  # numpy, pillow, pycdlib
python3 dvdart.py selftest                 # should end with "selftest passed"
```

## The one thing that decides success: your blank discs

Every batch of blank discs has a slightly different spiral. A 0.26 % difference in track pitch smears the picture into rings:

![matched vs mismatched geometry](docs/decoded_matched_vs_nominal.png)

*Left: the test picture decoded from a built ISO with the right geometry. Right: the same bytes decoded with nominal spec values.*

So the script needs the geometry of **your** batch. You have three options:

1. **Use a batch someone already measured.** Run `python3 dvdart.py presets` to see them.
   - Put a blank in the drive and run `python3 dvdart.py disc`. It reads the media ID and suggests matching presets.
   - Then compare the **ring code**, the tiny text on the clear plastic near the hole. Two batches with the same media ID can differ (`MCC 004` has two presets 0.15 mm apart).
   - Common ones: Verbatim DVD+R "purple box" (`MCC-004-00`, ring `ZE4302-DVR-T47D`), Verbatim DVD-R AZO 43533 (`MCC 03RG20`), Ritek DVD-R e-series (`RITEKF1`), Sony DVD+R 16x (`SONY-D21-00`).
2. **Measure your own batch on the Mac** with [discprobe-macos](https://github.com/NaiveTomcat/discprobe-macos).
   - It uses your drive's read timing: no photos, no root.
   - Burn one disc full of random data, then run its `timing` command. That tells you whether your drive can do it.
   - Then run `geo` and `disexport`, and pass the exported JSON here with `--geometry`.
3. **Confirm before the real burn (optional, one disc):** run `python3 dvdart.py check --preset ...` and burn the result. You should see straight radial lines and round circles. Lines curling into spirals mean the preset doesn't match your batch.

## Making the disc

![preview example](docs/example_preview.png)

*`preview` output. Left: your image, bright where it will be burned, dimmed and hatched where it is cropped. Right: a rough simulation of the finished disc.*

```bash
# 1. Look at the layout: what lands on the ring, what gets cropped (opens a PNG)
python3 dvdart.py preview --data ~/Desktop/ForMom --image ~/Pictures/us.jpg \
    --preset verbatim-dvd-plus-r-ze4302

# 2. Build the image (writes mom.iso, mom.dvdart.json, mom.preview.png)
python3 dvdart.py build --data ~/Desktop/ForMom --image ~/Pictures/us.jpg \
    --preset verbatim-dvd-plus-r-ze4302 -o ~/Desktop/mom.iso

# 3. Burn (asks you to insert a blank, checks its media ID, then runs hdiutil)
python3 dvdart.py burn ~/Desktop/mom.iso

# 4. Reinsert and check every file against the build record
python3 dvdart.py verify /Volumes/DVDART --meta ~/Desktop/mom.dvdart.json
```

Circular text instead of (or on top of) the picture:

```bash
--text "I LOVE YOU"                                   # repeated around the ring
--text "HAPPY BIRTHDAY MOM" --repeat 1 --text-height 6  # once, centred at the top
--image us.jpg --text "I LOVE YOU" --text-radius 54.5 --text-height 4.5   # both
```

Useful picture options:

| Option | What it does |
|---|---|
| `--fit cover` / `fit` | `cover` (the default) fills the whole ring. `fit` keeps the whole image inside the ring's square |
| `--scale 0.8`, `--offset X Y`, `--rotate 15` | Zoom, move (mm) and turn the image. Check with `preview` |
| `--tone dither` / `threshold` | Dither suits photos; threshold suits logos and line art. `auto` picks one |
| `--invert`, `--background dark` | Swap light and dark |
| `--inner 45 --outer 52` | Limit the picture to a band. Past `--outer` the disc stays blank |
| `--safe 0/1/2` | Settings for slim drives (see below). The default is 1 |
| `--font "Futura"` | Any installed font, or a path |

The preview's left panel shows your image bright where it will be burned, and dimmed and hatched where it is cropped. A centred face often lands in the files ring, so move or shrink it.

HEIC photos are converted with macOS `sips` automatically.

## Seeing the picture

The data side acts like a mirror, so you mostly see whatever it reflects.

- Darken the room and use one small light (a phone torch works) right next to your eye or camera, about 1 m from the disc.
- Tilt the disc until it reflects something dark. The picture appears then.
- The rainbow "pizza slices" come from the factory groove. They aren't your picture.
- On a phone, lower the exposure a little.

## What can go wrong

- **Slim drives can stop mid-burn on large areas of a single shade.** Old MacBook drives are slim drives.
  - `--safe 1` (the default) swaps every 4th byte to break up those areas. It cost about 17 % contrast in the one report available.
  - If a burn still fails, rebuild with `--safe 2`, or try `--speed 4` or `--speed 8`.
  - `--safe 0` gives the most contrast.
- **Picture sectors may not read back on some drives.** Your files sit in their own ring and read normally.
  - This is why `burn` turns off hdiutil's read-back check. `verify` checks your files instead.
- **The picture's rotation on the disc is arbitrary.** It depends on where the factory started the spiral. Text and round designs don't care.
- **It's not a hologram.** You get a flat picture with the disc's rainbow sheen.
- **Single-layer DVD±R only.** CDs use different encoding, and dual-layer discs aren't supported.

## How it works

- The drive scrambles each 2048-byte sector with a known sequence before recording it. The script reverses that scrambling ahead of time.
- As a result, the bytes the drive actually records are `0xA5` in dark areas and `0x92` in light areas. They produce two mark textures (5 vs 2 transitions per EFMPlus codeword) that scatter light differently.
- A spiral model tells where each 16-byte group lands on the disc. Each group gets the picture's value at that spot.

## Testing

`python3 dvdart.py selftest` checks the scrambler, sector layout, geometry, picture bytes and an ISO round trip.

The encoding was checked end to end in software:

- The test picture was rebuilt from a full 4.3 GB ISO by a separate decoder.
- The geometry code matches an independent macOS drive-timing measurement of Ritek F1 discs to 0.14° rms over about 40,700 turns.

It has **not** yet been tested on a real burner. The encoding choices come from projects whose users have burned working discs. Reports of real burns (drive, media ID, ring code, result) are welcome as issues.

To repeat the decode test on an ISO you built:

```bash
python3 tests/decode_back.py mom.iso mom.dvdart.json decoded.png matched   # should show your picture
python3 tests/decode_back.py mom.iso mom.dvdart.json swirl.png nominal     # same bytes, nominal geometry
```

`decode_back.py` shares no code with `dvdart.py`. It uses the closed-form constant-pitch spiral, so run it on builds made with a constant-pitch preset such as `mrd-data-dvd-r-cmcmag-ae1`; presets with a pitch curve will look slightly smeared.

`tools/extract_presets.py` regenerates the `PRESETS` list from DiscImageStudio's `built-in-disc-presets.json` when new measured batches appear upstream.

## Credits and license

GPL-3.0-or-later. These pieces come from two GPL-3.0 projects:

- the textures, the WriteSafe byte substitutions, the cubic-pitch spiral model and the measured presets come from [DiscImageStudio](https://github.com/JiaFeiMiao-K-Cat/DiscImageStudio). The presets were measured by its contributors, credited in the script.
- the drive-timing method and the macOS port come from [disc-probe](https://github.com/Ashley-QwQ/disc-probe) and [discprobe-macos](https://github.com/NaiveTomcat/discprobe-macos).

DiscImageStudio is the most complete tool for this, with photo calibration, colour and a GUI. It runs on Windows, with an experimental command-line version for macOS.
