# How Manifest Pressure compresses a video

This describes what the code does in version 8.5.0 (which gave engine 10 a size to reach; 8.4.0 added the graphics processor). Every number comes from the measurements listed at the end.

## 1. The idea

A video repeats itself. Most of each picture was already in the picture before it, perhaps a little to the side. A
compressor therefore stores one whole picture from time to time (a **reference frame**, or keyframe), and for the
others only where each piece moved and what is left over.

Manifest Pressure prepares the video, splits it, and lets the AV1 encoder (SVT-AV1) do that work with settings
chosen by measurement.

## 2. The steps

1. **Find the scenes** (`scenes.py`). The frames are read at a small size and the moments where the picture changes
   completely are noted. Each moment is moved onto the exact time of a real frame.
2. **Plan the chunks.** The video is split into chunks of about 30 s (45 s at most) so that several can be encoded at
   once and an interrupted job can continue. A chunk begins on a scene whenever one is near: a chunk must begin with a
   reference frame anyway, so this one is not wasted.
3. **Clean the noise** (`hqdn3d`). Camera noise is random and expensive to store. Engine 10 does this only for sources
   above 0.10 bits per pixel. A file that came from a streaming site has lost its noise already, and cleaning it again
   removes real detail.
4. **Choose the strength.** The fewer bits per pixel the source has, the stronger the compression
   (`compute_anti_bloat_params`), with a ceiling on the bit rate. Engine 10 only begins there: a trial on the film then finds
   the way of writing that is small enough (`focus.py`). If the finished file is still
   not smaller than the source (it happens with files that were compressed hard before), the source's own picture is
   delivered instead.
5. **Encode** the chunks to 10-bit AV1 with one pass. `gpu.py` decides first which part of the work goes to the graphics
   processor (section 6, "8.4.0"), and tries its writing out on pieces of this film.
6. **Join** the chunks by copying, with the exact length of each, and encode the sound once from the original.

## 3. The engines

| Engine | What it does | Use it for |
|---|---|---|
| 7 | Keeps every frame. Fast preset. | A quick result |
| 8 | Drops every second frame. | Very slow connections |
| 9 | Keeps every frame. Encoder settings of engine 10, stronger compression, and 1920x1080 stored as 1600x900. | The smallest file, smooth in every player |
| 10 | Keeps every frame. Finds for every film how it becomes small enough (section 6, "8.5.0"); keeps the person clear. | The first choice |
| 9 `--drop` | Experimental: leaves out frames the painter can redraw (up to 7 in a row). | Study; watched in `manifestplayer` |

### What engine 10 changes

- **Detail the eye does not notice is dropped** (`enable-qm`, quantisation matrices). The eye is weak at very fine
  detail, so it gets fewer bits. The decoder rebuilds each small square of the picture from what remains, and smooths the
  edges between neighbours. This is the sound form of "drop pixels and predict them from their neighbours": the same
  idea applied to whole pixels was tried early in this project, and files grew 36 to 142 times larger than with
  motion prediction, because raw pixels know nothing about motion.
- **Dark and flat areas get more** (`enable-variance-boost`). Faults are easiest to see there. This lifted the weakest
  test scenes the most: a fire at night, and falling snow.
- **A more careful search for motion** (preset 6 instead of 8). The encoder tries more ways to follow each object.
- **Reference frames only where they are useful:** on scene starts, and otherwise every 10 s at most (engine 9: once per
  shot, with one more only in shots well over 20 s). Before, one was
  placed every 161 frames whatever the picture showed.

## 4. The scene index

The encoder is made to place a reference frame on the first frame of every scene. The scenes are numbered, and their
start times are stored inside the file, in its description field:

```
MPSCENES:1:0.2vp.3h0.194
```

`1` is the version of the format. Each item is the distance from the previous scene in milliseconds, written in base
36, so a scene costs 3 to 5 bytes. The scene's number is its place in the list. Nothing has to be done by hand.

```
mfpcut video.mp4                 # list the scenes: number, start, length
mfpcut video.mp4 --scene 5       # copy scene 5 into its own file
mfpcut video.mp4 --scene 2,7-9   # several scenes
```

A scene is copied exactly as it is stored: nothing is decoded, so no quality is lost however often it is reused. The
sound is copied in whole packets of about 20 ms, so it can begin or end that much away from the picture.

To cut in the middle of a scene, start at one of the other reference frames (at most 10 s apart with engine 10, 24 s with engine 9). Any other point needs
the frames up to the next reference frame to be encoded again.

## 5. The strong drop (`--drop`, experimental)

It was the normal way of engine 9 until it was compared with the same encoder keeping every frame (section 6): it made
larger files for the same score, and other players showed them less smoothly. So engine 9 now keeps every frame, and
dropping is an option.

Rebuilt in 8.2.0 around one idea of the project's founder: drop as much as possible, put the **number** of dropped
frames in their place, and let the effort go into rebuilding them.

### Choosing what to drop (`gaps.py`)

The compressor plays the painter's part first. From each kept frame it tries to drop 1, 2, 3, 4, 5 or 7 frames, has the
painter draw the middle one on a small copy (480x270), and compares the drawing with the real frame. The longest run
that passes is dropped. A quiet scene loses 4 to 7 frames of every 8; a scene of fast hands or flames loses few.

Three judgements must all pass. Each is a loss of structural similarity (SSIM):

| Judged area | Limit | Protects |
|---|---|---|
| The whole picture | 0.04 | The general look |
| The worst tenth | 0.20 | A person, a moving branch |
| The worst fiftieth | 0.50 for one dropped frame, down to 0.07 for seven | Fingers, a rope, the edge of a flame |

The last limit gets stricter with the length of the run, because a fault that stays seven frames is seen and one that
stays a single frame is not. Nothing has to be recognised as "a hand" or "hair": whatever the painter fails at counts.
A frame that lights up or goes dark between its neighbours is kept, and so are both sides of every cut.

### The numbers

They are stored in the file's comment field:

```
MPGAPS:1:1920x1080:30/1:0*3.4*12.2
```

The film was 1920x1080 at 30 frames a second. Three kept frames have nothing missing after them, twelve have 4 missing
after each, one has 2 missing. Two minutes of film need about 1.5 KB. If a tool cuts the file, the list no longer fits
its frames; the player notices and works from the time stamps instead.

### Storing the kept frames

Pictures with a short side of 1080 or more are stored at two thirds of their size and enlarged again when shown. There
are about half as many frames to encode, so the encoder may take longer over each (preset 4).

### The painter (`painter.py`)

It draws each missing frame at its share of the time between the two kept ones:

1. It measures where every part of the picture moves, from the first frame to the second and back (dense optical flow).
2. It carries each part along its own path to where it must be at that moment. Where a part covers or uncovers another,
   only the frame that can see the place is used.
3. It slides the colours of both frames there and mixes them.
4. It gives back the sharpness that mixing takes away, up to what the two kept frames have. Without this the film would
   pulse between sharp and soft.

### Seeing the whole film

- `manifestplayer video.mp4` paints while playing. It measures the computer first and picks a picture size from
  that (830x466 on the two-core laptop used here). Painted frames that are late are skipped: there it showed 340 of 360
  frames in a busy scene, but only 261 of 360 in a quiet one, where most frames are painted.
- `manifestplayer video.mp4 --restore` writes a normal film: every frame, first size, first speed, the same sound.
- Any other AV1 player opens the `.mp4` or `.mkv` and stays in time, but shows only the kept frames.

## 6. What was measured

### How

Two real films at 1920x1080: "cabin in the forest" (488.6 MB, VP9; moving camera, trees, snow, fire) in five windows of
2 s, and a lecture (388.1 MB) in three windows of 4 s. Every result was compared with the original by VMAF, PSNR-HVS and
MS-SSIM, three measures that imitate the eye. A dropped frame is compared as the viewer sees it: the previous frame
held still, or the painted one.

A smaller file proves nothing if it also looks worse. So the size is compared **at equal quality**: engine 7 was run at
two strengths, and each result is set against the size engine 7 needs for the same score.

### Frame dropping against keeping every frame (cabin)

| Setting | kbit/s | VMAF |
|---|---|---|
| Every frame kept, CRF 48 | 1699 | 88.5 |
| Every second frame dropped and painted back, CRF 40 | 1976 | 82.7 |
| Engine 9 (up to 5 frames dropped), CRF 48 | 1541 | 84.4 |
| **Engine 10, CRF 51** | **1369** | **89.1** |
| **Engine 10, CRF 56 (the default for this film)** | **1008** | **86.2** |
| Engine 10, CRF 59 | 796 | 83.3 |

Dropping and painting gave a file that is larger **and** worse. In a stricter form, where a frame was dropped only if the
painter could prove it could redraw it, 2 to 21 frames of 300 qualified and the file shrank by 2% at most.
Dropping only exact duplicates changed nothing in the lecture: there were none.

### Each encoder option alone (cabin, size at equal VMAF)

| Change to engine 7 | Size | Decision |
|---|---|---|
| Preset 6 instead of 8 | -16% | Used |
| Quantisation matrices | -11% | Used |
| No noise cleaning (source already compressed) | -9% | Used for such sources |
| `tune=1` | -8% | Not used: it is tuned for an error score, not for the eye |
| No overlay frames | -4% | Used |
| Variance boost | -3% | Used: it lifts the worst scenes |
| No temporal filter | -2% | Not used: too small to trust |
| No `fast-decode` | 0% | Removed: nothing gained by it here |

### All together (size at equal quality)

| Film | Setting | by VMAF | by PSNR-HVS | by MS-SSIM |
|---|---|---|---|---|
| Cabin | Engine 10, CRF 51 | -26% | -25% | -34% |
| Cabin | Engine 10, CRF 53 | -24% | -25% | -32% |
| Lecture | Engine 10, CRF 51 | -26% | -29% | -39% |

Engine 10 uses a CRF 8 steps above the one engine 7 would use. On the cabin film that still scores above the old
default (engine 9) on all three measures, and enlarged frames show fewer blocks. For a result as close to the original
as engine 7's, use `--crf 52`; the file is then about a quarter smaller than engine 7's.

Preset 5 saved 2 to 3% more and took 40% longer, so it was not chosen; `--preset 5` or `4` is there for whoever can wait.

### A real section, start to finish

Minutes 4:00 to 6:00 of the cabin film, compressed with the installed `mfpc` command and compared with the same two
minutes of the file made earlier by 8.0.1 with engine 9. VMAF is the mean of eight windows of 4 s.

| | Picture data | Frames | VMAF |
|---|---|---|---|
| 8.0.1, engine 9 | 11.25 MB | 2118 | 83.8 |
| 8.1.0, engine 10 | 9.13 MB (-19%) | 3600 (all) | 86.8 |

Six of the eight windows scored higher than before, two scored lower by less than one point. The work took 7 min 46 s
for the two minutes. The whole film was not compressed again; at the same rate it would shrink from 108 MB to about
88 MB, in about an hour.

### 8.2.0: the strong drop, start to finish

The same two minutes (61.50 MB, 3600 frames), compressed with the final code, rebuilt, and compared with the source.
VMAF is taken over the whole section, on every eighth frame (every tenth for the old file). The old file plays up to 4
frames late because of a fault fixed in 8.1.0; it was lined up with the source first, or it would have scored 61.

| | Picture data | Frames stored | VMAF | Smooth in every player |
|---|---|---|---|---|
| Engine 9 of 8.0.1 | 11.25 MB | 2117 | 85.2 | No |
| **`--drop`** | **5.63 MB (-50%)** | 1892 (47% dropped) | 79.1 | No: `manifestplayer` or `--restore` |
| Every frame, 1280x720, CRF 59 | 4.09 MB (-64%) | 3600 | 77.0 | Yes |
| **Engine 9 of 8.2.0**: every frame, 1600x900, CRF 61 | **4.37 MB (-61%)** | 3600 | 78.0 | Yes |

With sound the files are 6.43, 4.94 and 5.21 MB (-89.5%, -92.0% and -91.5% of the source). Compressing took 448 s, 275 s
and 345 s, rebuilding the dropped frames 236 s. A difference of 6 VMAF points is about what a careful viewer begins to notice.

**What dropping itself is worth.** Most of the saving over the old engine 9 comes from storing smaller pictures and from
the encoder settings, not from dropping. On this section AV1 alone (1280x720, CRF 59, preset 6, every frame) gave 4.20 MB
at VMAF 78.4, so for about the same score `--drop` needs roughly a quarter more. The reason is that AV1 already stores an
in-between frame as a tiny correction. Dropping it saves that correction but loses what it repaired.

Five hard windows of 3 s, stored at 1280x720:

| Dropped and repainted (preset 4) | kbit/s | VMAF | AV1 alone at that size (preset 6) |
|---|---|---|---|
| CRF 50 | 488 | 80.1 | 80.3 |
| CRF 53 | 421 | 78.0 | 78.0 |
| CRF 56 | 347 | 75.0 | 74.6 |
| CRF 60 | 246 | 68.3 | 67.5 |
| CRF 64 | 128 | 51.6 | below 52 (outside the measured range) |

The last column is interpolated between four measured sizes (525 kbit/s: 81.5, 373: 76.1, 218: 65.0, 159: 55.2). Preset 4
alone is worth about 0.8 VMAF, so down to 246 kbit/s this is a draw, not a win. Dropping may win on still smaller files, but
those look poor either way. These windows also used a looser limit for small faults than the final code.

VMAF is strict with painted frames: it counts a leaf drawn two pixels away as a fault, which the eye does not. On
enlarged frames at equal size, painted ones show fewer blocks, and fast hands look cleaner with `--drop`,
because each stored frame gets more data.

**The painter.** On compressed frames with gaps of up to 7, the score of the painted middle frame rose from 64.4 (8.1.0)
to 66.8. Holding the earlier frame still scores 65.3, so most of what the painter gives is smooth movement, which this
measure does not see.

### 8.3.0: against the encoders the world uses

**This replaces the table of 8.2.0, which was wrong.** There, one of the six windows was compared one frame late for every
encoder except H.266, because of the container used for the test files. H.266 looked 20% smaller than engine 9; it was 5
to 10%.

Six windows of 3 s from three films (the cabin, two with people talking), 1920x1080 at 30 frames a second, 540 frames.
Each encoder ran at two or three strengths at full size; the table gives the size it needs for the scores of engine 9 of
8.3.0 (VMAF 81.6, SSIM 0.9895), interpolated between its own results. Four measured frames of 180 whose time stamps were
rounded to a neighbour were left out for everyone.

| Encoder | kbit/s at equal VMAF | kbit/s at equal SSIM | Picture on this Windows 10 computer |
|---|---|---|---|
| H.264 (x264, slow) | 772 | 690 | Yes |
| VP9 (libvpx, cpu-used 2) | 647 | 744 | Yes |
| H.265 (x265, slow) | 488 | 514 | **No**: sound only, an extension is missing |
| Engine 9 of 8.2.0 | about 360 | about 360 | Yes |
| AV1 (SVT-AV1, preset 4, its defaults) | 316 | 370 | Yes |
| H.266 (VVenC, fast) | 338 | 320 | **No**: sound only |
| **Engine 9 of 8.3.0** | **336** | **336** | **Yes** |

So engine 9 now draws with H.266 at its fast preset, and with plain AV1, on which it is built; it is far ahead of the
others. By plain pixel difference (PSNR) H.266 is 12% and plain AV1 13% smaller: engine 9 spends on dark and flat areas, which that measure does
not reward. The slower presets of H.266 would be smaller still, and were not measured. Engine 9 stores 1600x900 while the
others stored 1920x1080; every score compares the picture enlarged to 1920x1080 with the source. At such low rates the
smaller picture helps, and it would help the other encoders as well.

These windows are too short to show the other gain of 8.3.0, one reference frame per shot. It would help the other
encoders too.

The last column was tested with the playback engine of Windows that its own video apps use.

### 8.3.0: what changed in engine 9

| Change | Effect |
|---|---|
| Preset 4 instead of 6 (a more careful search for motion) | 7% smaller at equal VMAF and SSIM; 1.9 times the processor time |
| One reference frame per shot, and one more in shots well over 20 s, instead of every 10 s | Without any limit: 6% and 11% smaller on two films, VMAF +0.0 and -0.3. With it: most of that |
| CRF 62 instead of 61 | Smaller, and gives back part of the quality the first change won |

The limit of 20 s is a choice for the viewer. With 30 s, a jump to the worst place (28 s into a shot) took 5.8 s on this
computer in the Windows playback engine; with the old 10 s it took 1.6 s. With 20 s it takes 2.7 s.

The whole tool on two-minute sections, sound included, both versions measured the same way:

| Section | Source | 8.2.0 | 8.3.0 | VMAF 8.2.0 | VMAF 8.3.0 |
|---|---|---|---|---|---|
| Cabin (picture changes a lot) | 61.50 MB | 5.21 MB | **4.25 MB** | 82.9 | 80.8 |
| A person talking, 50 frames a second | 39.31 MB | 3.14 MB | **3.13 MB** | 84.7 | 86.0 |

The second source is stored tightly already, so both versions used the strongest CRF there is (63); 8.3.0 turned its gain
into quality. The cabin scored 78.0 in the table further up, where the measuring script paired some frames wrongly.

**What whole films come to.** Two minutes are not a film. Eight pieces of about 17 s, spread evenly over each whole film,
were compressed by the whole tool, and the result scaled to the film's length:

| Film | Length | Source | Engine 9, estimated | A 300 MB source of this kind |
|---|---|---|---|---|
| Cabin | 15.6 min | 488.6 MB | **about 37 MB** (8.1.0 really made 108.2 MB) | about 23 MB |
| A person talking, 50 frames a second | 23.1 min | 388.1 MB | **about 32 MB** | about 25 MB |

So 300 MB becomes about 23 to 25 MB, not 5. For the cabin, 5 MB would leave 43 kbit/s for picture and sound together; the
sound alone takes 48. The length decides the size far more than the size of the source does.

### 8.3.0: still background, moving stickers, and a stronger player (measured, not used)

The founder asked for this: fix the background completely, store only the moving object as a sticker with its direction,
drop most of its frames, ignore small changes, and let the player draw the rest. Each part was built and measured on the
six windows above.

| Idea | Result |
|---|---|
| Background frozen completely, only moving blocks updated (68 to 87% of the picture frozen) | Size +0.8%, VMAF -0.7. With H.266: size -1.8%, VMAF -1.3 |
| Half the frames dropped, the painter draws them | Saves at most 5%; VMAF -2.5, which is worth about 13% of the size |
| Three frames of four dropped | Saves at most 11%; VMAF -7.7, worth about 35% |
| The player remembers each background and reuses it after cuts | 2% and 4.5% more than one reference per shot, but only a special player could show the file |
| A small neural network in the player, trained on the film itself (8,132 numbers) | +0.09 dB; 0.24 s for each frame, 7 times too slow to watch |

**Why.** AV1 and H.266 already work this way inside. A block that stands still costs almost nothing, and a moving one is
stored as a direction plus a correction. In the whole cabin film the smaller half of the stored frames holds **0.3%** of the
data and the largest tenth holds 84%. The data is in the pictures of new things, which no player can guess. Dropping frames
can therefore save only what they cost, and they cost next to nothing.

What did work came from the same thought: pay for a background once. That is the one reference frame per shot.

The limits of these tests: the painter uses classic motion measurement, not a large neural network. Such networks draw
better frames, but need a strong graphics card to run live, and cannot save more than the dropped frames cost.

What the first comparison (8.2.0) also showed; its scores are affected by the fault above, so read only the order:

- The choice of `tune`, matrices and variance boost changes little with this version of SVT-AV1 at these sizes.
- Near 380 kbit/s, 1600x900 scored 80.9, 1280x720 about 79.7. Below 300 kbit/s they are equal, and full size falls behind.
- Preset 4 seemed to gain nothing over 6 at 1280x720. Measured correctly at 1600x900 it gains 7%, so engine 9 now uses it.
- On the two-minute section one uninterrupted 1280x720 encode scored 78.4 with 4.20 MB, slightly better than the tool's
  77.0 with 4.09 MB. Reference frames on every scene start, which `mfpcut` needs, are the likely cause: in a test they
  added 6% to the size.

### 8.2.0: keeping the important parts only (tried, not used)

The founder asked for partial dropping: keep what the viewer looks at (flames, hair, hands) and empty the rest. A map
of importance was built from movement against the camera, flicker and warm colours; on enlarged frames it found the hands,
the face, the rope and a distant man correctly. Then the rest of each frame was emptied in three ways (stored at 1280x720,
preset 8):

| What happens outside the important parts | kbit/s | VMAF |
|---|---|---|
| Nothing (CRF 50) | 772 | 85.7 |
| Nothing (CRF 55) | 590 | 82.0 |
| Frozen when it changes little | 754 to 767 | 80.8 to 84.5 |
| Softened | 549 to 687 | 57.6 to 78.7 |
| 4 frames of 5 keep only the important parts, the rest is painted | 783 | 80.7 |

None gained anything. The encoder already skips what stands still, and a painted background is not the one it would have
predicted, so it costs data again. Softening saves, but the same saving costs far less quality by raising the CRF. The
encoder in use offers no way to give regions different strengths (a region filter left the file unchanged, byte for byte).
The useful part of the idea went into choosing the frames: the worst tenth and worst fiftieth of section 5.

### 8.4.0: the graphics processor

Measured on the computer used here: Intel HD Graphics 520 (2015), beside a processor with 2 cores, while another film was
being compressed. Processor seconds are given instead of waiting time, because the computer was shared.

**What it can do.** Each ability was tried, not looked up. It writes HEVC and H.264, not AV1. It reads H.264 and HEVC, not
VP9 or AV1, the formats of the YouTube films measured here.

**Reading** 5 s of 1920x1080. Every picture was the same as the processor's (equal checksums):

| Format | Processor alone | With the graphics processor |
|---|---|---|
| H.264 | 3.2 s of processor time | 1.9 s |
| HEVC | 4.3 s | 2.2 s |

Reading is a small part of the work (here about a twentieth of engine 10's processor time), so this saves a few percent in
compression. It helps the search for scenes more, which does little besides reading.

**Writing** 5 s of the cabin (VP9, 1920x1080, 30 frames a second; every fifth frame scored):

| Writer | kbit/s | VMAF | Processor time |
|---|---|---|---|
| Engine 10 (SVT-AV1, preset 6) | **941** | 87.3 | 61.9 s |
| The same at preset 8, CRF 54 | 1084 | 87.4 | 28.7 s |
| HEVC, graphics processor, quality 30 | 1868 | 87.8 | **4.0 s** |
| HEVC, graphics processor, quality 34 | 1121 | 79.9 | 4.3 s |

So at equal quality its file is **about twice as large**, for a fifteenth of the processor's work. Size is what this tool is
for, so the comparison is turned around: both write **the same size**, and the pictures are compared.

**The trial at the engine's size** (`gpu.SizeTrial`). Three pieces of the film at hand, at 20, 50 and 80% of its length, 12 s in all and at most
5% of it, are written by the engine with the very settings of this film. Then the graphics processor writes them, and its quality
number is searched until the file has 90 to 98% of the engine's size. The score is XPSNR (Fraunhofer HHI), because every
ffmpeg since 7.1 has it, while VMAF is often missing. The pieces carry no marks of the maker, so this also covers graphics
processors that did not exist when it was written.

| Film (all 1080p) | Engine | Size of its file | Picture |
|---|---|---|---|
| Cabin, VP9 | 10 | 91% | 4.9 dB worse |
| Camping, VP9 | 10 | 93% | 5.4 dB worse |
| Lecture, AV1 | 10 | 91% | 5.6 dB worse |
| Travel, AV1 | 10 | 94% | 3.7 dB worse |
| Cabin, VP9 | 9 | 94% | 6.1 dB worse |
| Lecture, AV1 | 9 | 95% | 7.1 dB worse |

The limit for "Automatic" is 1.5 dB. On the camping film, 2.5 dB were 4.3 points of VMAF (86.6 and 82.3), so 1.5 dB are
about 3 points; a difference of 6 is usually called just noticeable. The HD Graphics 520 fails by far, and the processor writes.

**A whole film** (camping, 23:55, 848 MB), written by hand with the graphics processor, to see whether 12 seconds foretell the size:

| Writer | Size with sound | Picture, 6 places of 6 s | Time |
|---|---|---|---|
| Engine 10 | 142.7 MB | VMAF 81.5, XPSNR 33.9 dB | 2 h 23 min |
| Graphics processor at the engine's size | **125.3 MB** | VMAF 61.5, XPSNR 27.9 dB | 45 min |

The promise about the size held, with 12% to spare. The trial foretold 5.4 dB of loss; it was 6.0, at the smaller size. Both
runs shared the computer with other work, so the times are rough.

**Ideas that did not change this.** Smaller pictures (two thirds of the width) at 940 to 1000 kbit/s: VMAF about 79, against about 76 at full size
and 87.3 for engine 10. The engine itself cannot run on a graphics processor: SVT-AV1 is written for processors, and each of its decisions depends on
the one before. Cleaning the picture on the graphics processor (`nlmeans_vulkan`) before the engine writes it: 5 s of film were not
finished after several minutes here.

**Can general computing make any card do the engine's work?** A graphics processor without AV1 still runs programs (Vulkan, OpenCL):
its driver turns them into the card's machine code. This computer's card does, too. But what helps there is work that can be cut into
thousands of equal pieces, and most of an encoder is a chain of decisions in which each needs the one before. What could be handed over is
the preparation of the pictures: reading, cleaning, scaling. So its worth was measured first (camping, 4 s of 1920x1080, engine 10):

| The engine | Time, two runs |
|---|---|
| prepares its pictures itself | 16.4 s, 18.1 s |
| gets them ready-made, as if from an endlessly fast card | 15.1 s, 15.0 s |

8 to 17% is therefore the most it could ever save, before the pictures are carried to the card and back. Carrying costs 0.8 s for 8 s of film, and
the cleaning it would save costs 1.1 s. Scaling on the card took 6.7 s instead of 2.0 s. Not built.

**What does work: one common language** (`gpu.MATES`). Parts can be joined only if all have one format. Where the card writes HEVC, the
processor writes its own parts as HEVC too, also tried out at the engine's size:

| Writer, camping at 95% of engine 10's size | Picture | Speed on this computer |
|---|---|---|
| Engine 10 (AV1) | | 4.2 s for 1 s of film |
| The processor with HEVC (x265, medium) | 1.9 dB worse | 2.9 s |
| This graphics processor with HEVC | 5.4 dB worse | 1.2 s |

**Both together, start to finish** (camping, 3 minutes from the middle, 98.5 MB, on this computer):

| Who wrote | Size | Time | Picture (VMAF), each half minute |
|---|---|---|---|
| Engine 10 alone | 14.9 MB, AV1 | 12 min 42 s | **84.8** (90, 87, 88, 90, 78, 75) |
| Both together | **14.1 MB**, HEVC | **5 min 44 s** | 63.9 (68, 73, 66, 68, 56, 53) |

5400 of 5400 pictures in both, same colours as the original, read to the end without an error. The graphics processor wrote 5 of the 6 parts (87% of the film).
So on an old card the time is cut to less than half, and the price is the picture: about 21 points of VMAF, which is plainly visible. "Automatic"
therefore does not choose it here. The parts of a newer card are expected to cost much less, but that was not measured.

**Fast** (`--speed fast`, `video.PRESETS`). The question that decides how to save time on an old computer: is the card worth it, or a quicker search by
the engine itself? Camping, engine 10, through the whole tool, normal and fast in turns:

| | Size | Time | Picture (VMAF) |
|---|---|---|---|
| 30 s, normal (twice) | 3.20 MB | 192 s, 180 s | 84.8 |
| 30 s, fast (twice) | 3.07 MB | 82 s, 80 s | 82.5 |
| 3 minutes, normal | 14.9 MB | (other conditions) | 84.8 (90, 87, 88, 90, 78, 75) |
| 3 minutes, fast | 14.5 MB | (other conditions) | 82.1 (88, 84, 86, 88, 75, 72) |
| 3 minutes, both processors (HEVC) | 14.1 MB | (other conditions) | 63.9 |

Fast is SVT-AV1 preset 8 instead of 6. At the same CRF its files were 5% larger, so it uses CRF one step higher, and they are 3 to 4% smaller. Engine 9 goes from preset 4 to 6
at the same CRF: two places of 10 s took 63 and 86 s normally, 40 and 48 s fast, 3 and 5% smaller, 2.5 and 1.8 points lower. (One CRF step more cost it 8 points.)

The three minutes cannot be compared by time: meanwhile the laptop had been unplugged, and its processor ran at less than half of its speed. A first reading without turns
therefore said "12% quicker", which was wrong. **Times are comparable only when measured in turns.**

Fast is the first choice since 2026-12-20.

**Size or picture** (`video.STRENGTH_STEPS`, `image.STRENGTHS`). Two places of 10 s of the camping film, engine 10, fast; three pictures of it as AVIF:

| Setting | Film: CRF | Size | VMAF | Picture: CRF | Size |
|---|---|---|---|---|---|
| Balanced | as chosen for the film | 566 and 473 KB | 85.2 and 75.1 | 34 | 14, 37 and 37 KB |
| Smaller file | 3 higher | 30 and 31% smaller | 5.2 and 7.6 lower | 39 | 26 to 29% smaller |
| Better picture | 5 lower | 51% larger | 5.0 and 7.9 higher | 28 | 36 to 42% larger |

**Can the engine itself run inside the card?** Others tried. MetalAV1 moves part of SVT-AV1's search for motion to Apple's cards: the same film, 1.04 to 1.11 times as quick by its
author's numbers. av1cuda is a whole AV1 encoder for NVIDIA: quick with large files, or small files at 4 to 6 pictures a second. x264 can hand its look ahead to any card through
OpenCL; on this one it saved nothing (medium 10.6 and 12.0 s without, 12.2 s with; slow 13.3 and 13.5 s). Not built.

**Two writers in one film.** AV1 from three different encoders and H.264 from two joined without any fault. HEVC did not: ffmpeg joined the parts
without a word, and half of the pictures were spoiled, because each writer describes its stream differently and the description of the first
was used for all. Now every full picture carries the description of its own writer (`dump_extra`): 120 of 120 pictures equal, also after jumps, with
the processor's decoder and with the card's. As soon as both writers have finished a part, two of them are joined and compared
picture by picture (`video.fit_together`); if they do not fit, the engine alone writes the film.

**The last part.** The slower writer stops taking parts when the faster one would be done with all of them before it
finished a single one (`gpu.better_left`).

**Direct3D 12 and Vulkan** are tried after the makers' own ways. This card's driver offers neither for writing; they are not tested.

**Not measured:** every graphics processor except this one. The options of NVIDIA, AMD and Linux (VAAPI) were checked against ffmpeg's own
list; those of Apple were not. Each is tried with exactly the options it would be used with, and counts only if that works.

**What can go wrong, and what happens then.** A driver that hangs while being tried: 15 s, then it counts as unable. One that
fails or loses pictures while reading: the part is done again by the processor, which keeps reading from there on. One that
fails while writing: the film is begun again by the processor, because parts of two formats cannot be joined. One that stops
moving for 3 minutes: it is ended and counts as failed.

**The preview.** Watching a real job (24 minutes of film, 47 parts) showed 28 to 30 s lost after each part, half way through:
all of the sound was encoded again for the preview each time, and more of it every time. Now it is encoded once. With 33 real
parts the preview takes 1.5 s.

### 8.5.0: every film gets a size to reach

**What was wrong.** Until 8.4.0 engine 10 was given a strength (CRF), not a size. At one strength the camping film became 83% smaller and a walk through a
forest only 28%: every leaf of every picture moves. Engine 9 had hidden this, because it stores a smaller picture at a higher strength; since engine 10
became the first choice, hard films stayed large. The old engines are all still there. Four seconds of film, with the tool's own commands:

| Engine | Forest, 190 s | Forest, 450 s | Camping, 400 s |
|---|---|---|---|
| Source | 3240 kbit/s | 3240 kbit/s | 4630 kbit/s |
| 7 | 3715 (15% larger) | 3048 (6% smaller) | 1165 (75%) |
| 9, normal | 1425 (56% smaller) | 711 (78%) | 222 (95%) |
| 9, fast | 1369 (58%) | 716 (78%) | 201 (96%) |
| 10, normal | 2183 (33%) | 1904 (41%) | 653 (86%) |
| 10, fast (8.4.0) | 2132 (34%) | 1862 (43%) | about the same |

**What it does now.** `focus.ladder` lists up to eight ways of writing the film, from the largest file to the smallest; `SizeTrial.smallest` writes three pieces
(12 s in all) and takes the first way that stays below a sixth of the source (`video.GOALS`) and is not better than anyone needs (VMAF 84).

**The whole forest film** (9 min 50 s, 1920x1080, 248.8 MB):

- Now 33.4 MB (86.6% smaller) at 960x540, CRF 61, softening 2.5; with 8.4.0 it was 180.1 MB (27.6% smaller).
- 30 minutes for everything, as with 8.4.0 (an earlier run on the same evening, with almost the same settings, took 21: the laptop's speed varies). Average load:
  processor 87%, graphics processor 16% (0% before).
- The trial: 1229 kbit/s at 1280x720, 866 at 960x540 and CRF 58, 596 at CRF 60, 505 at CRF 61; the aim was 551.
- Places without anybody were softened like surroundings at first, and looked like fog. Now they are softened only a little (`focus.NOBODY`): there the
  place itself is what one looks at.

**The founder's idea: the person clear, the surroundings cheaper.** Four seconds of the forest film with a person in front of the camera, 1280x720, CRF 60,
preset 6:

| Surroundings | kbit/s | VMAF |
|---|---|---|
| As they are | 1601 | 66.8 |
| 57 of 120 pictures left out there (1 to 3 in a row, as many as the prediction bears) and predicted along their motion | 1393 (13% smaller) | 54.7 |
| Softened | 807 (50% smaller) | 32.0 |

Both were built and compared. Leaving pictures out gains little, because AV1 itself already stores such places as "the same, moved by so much"; what costs
is the fine detail that the motion does not explain. Softening removes exactly that, so it is what is used. VMAF judges the whole picture and
therefore calls it worse; the person is written as well as before.

**A smaller picture, or a coarser one?** The same place, at about the same size, looked at enlarged:

| Picture | CRF | Softening | Preset | kbit/s | The face |
|---|---|---|---|---|---|
| 1280x720 | 63 | 1.3 | 8 | 494 | blocks in the hair, around the glasses and on the hand |
| 1280x720 | 62 | 3.0 | 6 | 442 | blocks in the hair |
| 1280x720 | 61 | 3.0 | 6 | 560 | a few blocks in the hair |
| 960x540 | 57 | 3.0 | 6 | 562 | clean |

So the last steps make the picture smaller and keep the strength moderate. Small pictures are written with preset 6 in the fast mode too.

**Other films**, three pieces of each, balanced:

| Film | Source | Way found | Size | VMAF |
|---|---|---|---|---|
| Camping, winter | 4626 kbit/s, VP9 | full size, CRF 60, softening 0.8 | 581 kbit/s, 87% smaller | 77.3 |
| Lecture | 2107 kbit/s, AV1 | full size, CRF 59, softening 0.6 | 328 kbit/s, 84% smaller | 82.6 |

**The graphics processor.** The card of this computer (Intel HD 520) can neither read AV1 or VP9 nor write AV1, and its HEVC is about 5 dB worse at the same
size, so in 8.4.0 it had nothing to do with such films. Now it makes every picture ready with a program of its own (`focus.KERNEL`, OpenCL): it
makes it smaller and softens the surroundings. That saves the processor about a tenth of its work; the writing of AV1 itself stays with the processor, so its
load stays the higher one. At 1280x720: the HEVC of the card at 841 kbit/s scored 36.0, AV1 at 699 kbit/s 49.6. If the card's driver fails in the
middle of a film, the processor goes on with the same filters.

**A picture in 32 or 64 separate parts.** Each part as a film of its own: 24% larger and three times as slow on the cabin film with 32 parts, 43% larger with
64; 30% larger at equal picture even with the parts that stand still left out. A separate part cannot take anything from its neighbours when something moves
across the border.

### 8.6.0: a clear scene, softening that grows away from the person

**What the founder saw in 8.5.0.** The size was right, but right behind the person the picture was natural and a little further it was suddenly hazy;
engine 9 (8.3.1) kept whole scenes clear. Both are true: the map that says what to keep ended at the person's edge within a few pixels, and the hardest
films were stored at 960x540 with strong softening.

**Engine 9 itself, measured.** The cabin film written by engine 9 (8.3.1): 488.6 MB to 108.2 MB (77.9% smaller), 1600x900, about 924 kbit/s.
Three seconds of the forest film, as a part of the source (3240 kbit/s), graphics processor preparing every picture:

| Way | Forest, 22 s (a person) | Forest, 190 s (nobody) |
|---|---|---|
| 1920x1080, CRF 62 | 59.7% | 59.0% |
| 1600x900, CRF 62, preset 4 (as engine 9) | 41.0% | 42.5% |
| 1600x900, CRF 62, preset 6 | 42.3% | 42.2% |
| 1280x720, CRF 62 | 29.2% | 28.8% |
| 1280x720, CRF 62, softening 2.0 growing from the person | 22.3% | 21.7% |
| 1280x720, CRF 62, softening 2.5 growing from the person | 21.2% | 19.8% |
| 1280x720, CRF 63, softening 1.0 growing from the person | 18.5% | 18.6% |
| 1280x720, CRF 63, softening 1.5 growing from the person | 17.2% | 17.1% |
| 960x540, CRF 61, softening 2.5 (8.5.0) | 16.8% | 14.3% |

So 1280x720 with gentle softening reaches the same size as 8.5.0 on the person (17.2% against 16.8%) and keeps the scene clear; preset 4 gains nothing
over preset 6 here and takes twice as long. Looked at enlarged: at CRF 63 the face shows a few more blocks than at CRF 62, but no haze.

**What changed.**

- `focus.Attention.around`: what is kept falls smoothly from the person's edge to nothing over 30% of the picture's width (`focus.RAMP`). Before, it fell
  within about 50 pixels of a 1920 picture.
- `focus.ladder`: never smaller than 1280x720 (`focus.SMALLEST`); the last steps write a little more coarsely and soften at most 2.0, instead of
  shrinking to 960x540 and softening 2.5.

**The whole forest film** (9 min 50 s, 1920x1080, 248.8 MB): 38.8 MB (84.4% smaller), 1280x720, CRF 63, softening 2.0 growing from the person; 8.5.0 made 33.4 MB at 960x540, 8.4.0 180.1 MB.
48 minutes; average load: processor 87%, graphics processor 11%.

**The founder's idea of reference pictures, measured and not used.** Built as asked: the background of the pictures between two reference pictures 10 apart
was drawn from those two, moved along the camera's path (its motion measured picture by picture), the person and whatever moves on its own kept.
Four seconds at 1280x720, CRF 60:

| Forest | Every picture | References 10 apart | References 16 apart | Everything between drawn (upper bound) |
|---|---|---|---|---|
| 190 s | 1404 kbit/s | 1310 (7% smaller) | 1334 (5%) | 22% smaller, two seconds |
| 450 s | 715 kbit/s | 629 (12% smaller) | 648 (9%) | 15% smaller, two seconds |

Even drawing everything between the references saved at most 22%, and leaves were then visibly stretched where trees stand at different distances (a
picture moves as one plane, a forest does not). It took 0.6 s for each picture on this computer. AV1 already does the same inside: it stores reference
pictures and, between them, only motion and what the motion does not explain. What it pays for is exactly that rest, and it is what the eye sees as the
leaves moving.

**Leaving out every third picture of the person.** Even the cheapest prediction there is, a copy of the picture before, made three seconds of the forest film
2% larger (338,893 against 345,496 bytes, 1280x720, CRF 63): the motion becomes uneven and harder to predict. Not used.

**Quality by place inside the encoder.** SVT-AV1 can give each block of 64x64 pixels its own strength (`roi-map-file`), which would keep the person sharp
without softening anything. The ffmpeg used here ignores it: the same file came out with and without the map. It needs SVT-AV1's own program.

**The graphics processor writing the film.** Where a card can write AV1 (Intel Arc, NVIDIA from the RTX 40 series, AMD from the RX 7000 series), the trial
already lets it write when its picture keeps up at the engine's size (`gpu.choose_writers`). The card of this computer has no AV1 writer and its HEVC is about
5 dB worse at the same size; a writer of our own on the card was measured in 8.4.0 at 8 to 17% faster at most. So here the card prepares every picture
(smaller, softened, `focus.KERNEL`) and the processor writes.

## 7. Limits

- The measures imitate the eye; they are not the eye. The final settings were also checked on enlarged frames.
- Two films were measured for 8.1.0, and short windows of three for 8.2.0. Cartoons, games and screen recordings may behave differently.
- Very fine, random texture (falling snow, rain, distant leaves) costs the most, and is softened first.
- Engine 10 needs about 3.5 to 4 seconds of work for each second of 1080p film on the computer used here, engine 9 about
  5 (fast: about half of that), and restoring about 2.
- With engine 9 a jump to a place deep inside a long shot takes longer, because the player must start from the shot's first
  picture: at most 24 s of film, instead of 10.
- At the strength of engine 9, fast hands and fine drawing on them are visibly smudged. Use engine 10 where that matters.
- A hard film is stored at 1280x720 and written coarsely: the face shows a few blocks when enlarged, and the far surroundings are softer. "Better picture" keeps more.
- Who is looked at is found by motion, place and the colour of skin. Somebody at the edge of a moving picture can be softened with the surroundings.
- AV1 needs a device that knows it: most made since about 2020, and Windows 10 and 11 with Microsoft's free extension.
- The painter cannot invent: flames, splashing water and hands that turn over look smudged for a moment.
- `--drop` needs ffmpeg 7 or later (the list of kept frames is passed in a file).
- Scene marks exist only in files compressed by 8.1.0 or later, and a slow cross-fade is not seen as a new scene.
- Re-encoding a file that is already well compressed gains little; the tool caps the result below the source's size.

## 8. Faults found and fixed

Each has a test in `tests/`. The last two belong to 8.5.0, the fifteen before them to 8.4.0, the seven before those to 8.3.1 (six of them from Gemini's review), the two before those to
8.3.0, the four before those to 8.2.0, the others to 8.1.0.

| Fault | Cause | Fix |
|---|---|---|
| The film grew about 8 ms at every join (0.25 s in 15 minutes) | Chunk lengths were rounded up by the sound | Sound is encoded once from the source; chunks carry exact lengths |
| The sound of an `.mp4` was compressed twice | Opus in the chunks, then AAC | Encoded once |
| Motion data matched the wrong frames | Numbered by kept frames, read by source frames | Removed; motion is measured from the picture |
| An apostrophe in a folder's name could break the join | Wrong quoting in the chunk list | Correct quoting |
| A job stopped under one engine could be finished under another | The settings were not recorded | Recorded; a job with other settings starts afresh |
| Scene marks were early when the picture starts after the sound | Counted from the first picture | Counted from the start of the file |
| The sound restarted seconds early after a pause | `ffplay` seeks to the previous reference frame | `ffmpeg` finds the exact place |
| A climber's leg turned half transparent | Only the worst tenth of the picture was judged; the leg was 2% of it | The worst fiftieth is judged too, more strictly for long runs |
| Painted frames were softer than kept ones | Mixing two pictures blurs both | Their sharpness is restored |
| Reference frames could be a minute apart with dropped frames | The encoder counts frames, and most were dropped | They are placed by time |
| A result could be larger than the source | Only a limit on the bit rate guarded against it | The sizes are compared; the source is delivered if it is smaller |
| A source that is already well compressed could ask for CRF 64, which the encoder refuses | Strength steps were added without a limit | Limited to 63, and tested for every kind of source |
| A reference frame was stored one frame before a cut | The encoder counted 10 s by itself | Reference frames are placed shot by shot |
| A film with missing pictures could be delivered, and the watcher could then delete the original | `ffmpeg` reports success when it joins a missing or cut chunk | Every chunk must have the size it was finished with, and the joined film must hold as many pictures as its chunks |
| The result could still be larger than the source when the source was kept in another container | The new container was not measured, and a failed copy was ignored | Measured; if it is larger or fails, the source is delivered unchanged in its own container |
| Another film saved under the same name could continue the old film's job | Only the path and settings were compared | Size and time of the source are recorded too |
| A job could be continued with another graphics encoder | Only "gpu" was recorded | The encoder's name is recorded |
| The backup downloader blamed YouTube for every failure | Its errors were dropped | It names the real reason |
| A hostile list of dropped frames could take 160 MB of memory | The limit allowed 20 million frames | 5 million: 23 hours at 60 frames a second |
| A compressed image or sound could be larger than its source | The sizes were not compared | The source is kept |
| A fifth of the time was lost on a long film | The preview encoded all of the sound again after every part | Encoded once |
| A graphics processor that writes AV1 could be reported as unable | It was tried with a picture of 128x128, smaller than some encoders accept | Tried with 640x360 |
| `ffmpeg` tried for minutes to read AV1 with a graphics processor that cannot | It asks again for every frame | Stopped at the first error, and after 15 s in any case |
| The screen stood still for minutes while the scenes were searched | No progress was shown | A bar of its own |
| A mistyped engine number in the menu meant engine 7 | Anything unknown fell through to it | Asked again |
| By hand, the graphics processor made files about twice as large | Its quality was a fixed number | The number is searched for each film, at the engine's size |
| The container could not use any graphics processor | Its ffmpeg was fully static, and such a program cannot load a driver | Another build, with the drivers inside |
| One film that could not be read ended the folder watcher | The error ended the whole program | Reported, the next film follows, and it is tried again after an hour |
| The watcher could take a film that was still being copied | Nothing looked at that | It waits until nothing was written for 15 s |
| No `ffmpeg` of its own on macOS and ARM64 | Only Windows and Linux x64 had a download | All of them, checked by SHA-256 |
| **A film could be delivered with its end missing**: 160 of 360 pictures, reported as done (container on Windows; every earlier version) | When a source suddenly cannot be read any further, ffmpeg takes it for the end and reports success. Only chunks made with the graphics processor were counted | The pictures of every chunk are counted against the plan, up to three tries; then the ends of the picture and the sound are read again from both files before anything is handed over. `mfpv` checks the sound the same way |
| HEVC films were marked so that Apple's players refuse them | The mark was lost between the parts and the film | Set again when the parts are joined |
| The folder watcher kept the engine and the processor it was started with | They were read once | Read again before every film, and the change is announced |
| A film shared by both processors ended with an error when the processor's own writer failed | Only a failure of the graphics processor led back to the engine | The engine itself writes the whole film |
| With a full disk, a film begun by the graphics processor would have been thrown away and begun again | Every failure was blamed on the card | With almost no space left the parts are kept, and the error is shown |
| A hard film became only 28% smaller | One strength for every film, and nothing that looked at the size | A trial finds the way of writing that reaches the size |
| The processor's own filters softened the person and kept the surroundings (found by a test before any release) | The two pictures were handed to `maskedmerge` the wrong way round | Exchanged; both processors are tested against the same picture |
