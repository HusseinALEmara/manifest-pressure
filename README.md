# Manifest Pressure 8.6

An open-source command line tool (**GPL-3.0**) by **`HusseinALEmara`** that compresses **video with its sound**,
**images**, and **speech or music**, and cuts compressed videos by scene without re-encoding them.

## 1. Install once

Everything goes into `~/.manifest_pressure/` (its own Python environment, and its own `ffmpeg` when one is missing, on
Windows, macOS and Linux, with Intel/AMD or ARM64 processors). The system's Python is not touched.

- **Windows:** unpack the archive and double-click `start.bat`.
- **macOS / Linux:** unpack the archive and run `bash start.sh`.

The first time, the launcher says that it is setting itself up, downloads what is needed, and then opens the menu. Afterwards it opens
at once, and `mfpc` works in every new terminal. (`python install.py` only sets it up.)

**Before every use** the tool checks its environment and shows the result: its folders, its packages, `ffmpeg` and the formats it
writes, the graphics processor, free memory and disk space. What is missing is downloaded by itself; work never begins without it.
New versions of the tools are looked for automatically (Settings, 3 Downloads and updates, switches that off).

### Or run it from a container (any computer, nothing else to install)

The container carries everything: Python, `ffmpeg` with the drivers for graphics processors, the download tools and Manifest Pressure itself. It needs only
[Docker](https://docs.docker.com/get-docker/), and runs on Windows, macOS and Linux, on Intel/AMD and ARM64 processors.
Phones cannot run it; they can play its results.

| | Windows | macOS / Linux |
|---|---|---|
| Menu, or a link | double-click `manifest-pressure.bat` | `bash manifest-pressure.sh` |
| A file | drop it on `manifest-pressure.bat`, or `manifest-pressure.bat film.mp4 --v9` | `bash manifest-pressure.sh film.mp4 --v9` |
| Another command | `manifest-pressure.bat mfpcut film.mp4` | `bash manifest-pressure.sh mfpcut film.mp4` |
| Newest download tool | `manifest-pressure.bat update` | `bash manifest-pressure.sh update` |

- The first run loads `manifest-pressure-image-<processor>.tar.gz` when it lies next to the launcher, and otherwise
  builds the image from the `Dockerfile` (needs the internet once).
- Results are in `ManifestPressure_Results` on the Desktop (or the home folder where there is no Desktop;
  `MANIFEST_PRESSURE_DIR` chooses another place). The container sees only that folder, `ManifestPressure_Inputs`, and
  the folder of the file you give it, which it cannot change. It runs without administrator rights.
- Inside the menu, a path such as `C:\films\a.mp4` is not visible to the container: give the file to the launcher instead.
- There is no playback window in the container. Open the result in any player. `manifestplayer film.mp4 --restore` works.
- Give Docker at least 4 GB of memory for 1080p films. On Windows, when Docker's memory is small and has been in use for a
  while, its shared folders can answer `Cannot allocate memory`: they need pieces of 64 KB, and only smaller ones are left.
  The tool waits and tries again; finished parts are kept. Restarting Docker cures it. Linux servers do not have this.

### The graphics processor inside the container

Docker decides what a container may see. The launchers hand in whatever it allows:

| Computer | Intel, AMD | NVIDIA | Apple |
|---|---|---|---|
| Linux, also a rented server | yes | yes, with the NVIDIA Container Toolkit | |
| Windows | no | yes, with Docker's WSL 2 engine | |
| macOS | no | | no |

Where it says "no", the container uses the processor, with the same result. To use the graphics processor there, install the
tool on the computer itself (above): it is just as separate from the rest of the system.

### On a server

`compose.yaml` runs the container day and night. Every film put into `ManifestPressure_Inputs` comes out compressed in
`ManifestPressure_Results`:

```bash
mkdir -p ManifestPressure_Inputs ManifestPressure_Results
docker compose up -d
docker compose logs -f
```

A file is taken once nothing was written to it for 15 seconds. One that cannot be compressed is reported, the
others go on, and it is tried again after an hour or when it changes. After a restart an unfinished film is continued. Originals are kept, unless `--delete-original` is added to the
command; then each one is deleted after its result was checked. Lines for the graphics processor are in the file.

## 2. Commands

| Command | What it does |
|---|---|
| `startmf` | Checks the tools it needs and installs what is missing |
| `mfpc` | Compresses a video, from a file, a folder or a link |
| `mfpc-gui` | The same tool in a desktop window with buttons; the terminal command stays |
| `mfpcut` | Lists the scenes of a compressed video and cuts them out |
| `manifestplayer` | Plays a video with sound, and paints back the frames that engine 8 and `--drop` left out. `--restore` writes the whole film again |
| `mfpp` | Compresses an image to 10-bit AVIF |
| `mfpv` | Compresses speech or music to Opus |

### Desktop window

```bash
mfpc-gui
```

A modern Flutter window, opened as a desktop window without browser bars (Chrome or Edge is used for the window; the page
comes from the tool itself on 127.0.0.1, so nothing leaves the computer). Its buttons: compress a file (chosen in the file
dialog), paste links, scan now, see how many results are on the computer, open the folders, open the settings. The title of
a film is shown as soon as it is known from the link, with a progress bar and the activity log. The work itself is the same
code, and the terminal is installed beside it: use whichever you like. Settings stay the terminal menu, opened from the
window by its own button. `mfpc-gui --simple` opens the older Tk window instead.

The Flutter source is in `gui_app/` (`flutter build web --release`); its built page is packed into
`manifest_pressure/web_app.zip` so no Flutter is needed on another computer. A native Windows build (no browser at all)
needs Visual Studio's C++ tools, which are not always installed; the window works without them.

### Video

```bash
mfpc                           # the menu: give it a link, a file or a folder, and nothing more is asked
mfpc video.mp4                 # as chosen in Settings (at first: engine 10, fast, .mp4)
mfpc video.mp4 --v9            # one strong setting for every film, every frame kept
mfpc video.mp4 --v10           # the first choice: every film becomes as small as Settings say, the person stays clear
mfpc video.mp4 --v7            # every frame kept, faster, larger
mfpc video.mp4 --v8            # drops every second frame
mfpc video.mp4 --drop          # engine 9, experimental: leaves out frames that manifestplayer can redraw
mfpc video.mp4 --crf 38        # better quality, larger file (lower number = better)
mfpc video.mp4 --speed normal  # engines 9 and 10: the best picture, in about twice the time
mfpc video.mp4 --both          # both processors share the parts of the film: much faster; an older graphics processor writes worse parts
mfpc video.mp4 --gpu           # the graphics processor writes the whole film at the same size
mfpc video.mp4 --cpu           # leaves the graphics processor alone
mfpc "https://youtu.be/..."    # downloads first, at the best quality the free space allows
mfpc links.txt                 # downloads and compresses every link in the list; finished links become "# DONE ..."
```

### Folder scan

**The tool starts with `ManifestPressure_Inputs` (the folder of originals) itself, without any path in Settings.** It is
created when missing, and the tool looks inside it and its subfolders recursively for **only** files whose ending is a video,
picture or sound format; every other file is left alone, whatever its name. A folder pasted into Settings -> Folder scan or
given to `mfpc scan` is accepted too, even if it does not exist yet: it is created instead of being refused. The output is
written beside each original as `<name>_compressed.<ext>` and the original is kept, unless "Scan: move originals to Recycle
Bin" is turned on. A small registry remembers finished files, so later scans skip them.

**Text files in the folder of originals need no path copying.** Put any `.txt` file into `Desktop\ManifestPressure_Inputs`
(or your own "Folder of originals") and open `mfpc` (or run `mfpc scan`):

- a `.txt` whose lines are links (`https://...`) is downloaded and compressed one by one until done; each finished link
  becomes `# DONE ...` and is not downloaded again;
- a `.txt` whose lines are folder paths (such as `D:\Media`) adds those folders to the scan for pictures, sound and video;
- comments starting with `#`, helper files (`cookies.txt`, `concat.txt`, `fit.txt`, `tags.txt`) and other text are ignored.

This is on by default in Settings -> Folder scan -> "Scan: text files (.txt)"; turn it off there if you want text files left alone.
"Scan at every start" is also on by default, so all of this happens first when `mfpc` opens. A `.txt` folder list or links
file found in any folder being scanned is read the same way. Downloaded originals are marked as finished, so the media scan
does not compress them a second time.

**A film that was already compressed is not compressed again.** Before each file, the results are searched by title and
size; a candidate must be smaller than the original, and then the first 10 seconds of both are compared. If they show the
same thing, the file is skipped. The result files decide, not a `# DONE` line that can be deleted or written again by
mistake. This is on by default (Settings -> Folder scan -> "Scan: skip films already compressed"); `--force` compresses
anyway. The menu and the live screen also show how many results the tool has on this computer: deleting one lowers the
number, a new one raises it.

```bash
mfpc scan                      # one pass over the links `.txt`, then the folder of originals and any folder chosen in Settings
mfpc scan "D:\Media"           # one pass over this folder as well (created if missing); links inside it are taken too
mfpc scan --dry-run            # only list what would be compressed
mfpc                           # with "Scan at every start" on, links and media are processed first, then the menu opens
```

Only a drive root (`C:\`, `/`) and the operating system's own folders (`Windows`, `System32`, `/etc`) are refused.

`Ctrl + C` stops at any time. The original is never touched, and the same command continues from where it stopped.
The results are in `Desktop/ManifestPressure_Results/<video name>/` (Settings can name another folder), and the last line printed gives the full path. A
downloaded original stays in `Desktop/ManifestPressure_Inputs/`. A result that would not be smaller than the original is
never handed over: the original takes its place. A film is handed over only after every picture in it was counted.

### Settings

`mfpc`, then 6. Everything that can be chosen is there, on five pages. A choice is saved at once and used **at every later start**, by the folder
watcher too (from its next film on), until it is changed. What is written on the command line counts for that one start, and is stronger.

| Page | Settings (the first value in bold) |
|---|---|
| Compression | Engine (**always the newest**, 10, 9, 8, 7). Speed (**fast**, best picture). Size or picture (**balanced**, smaller file, better picture, or an exact number). Who does the work (**automatic**, both, graphics processor, processor). File format (**.mp4**, .mkv). Sound of films (**48** kilobits per second, 16 to 320). Camera noise (**cleaned when needed**, never). Leave out pictures (**no**, yes). Search effort and parts at the same time (**automatic**, or a number) |
| Folders and watcher | Folder of originals, folder of results (**on the Desktop**). Delete originals (**no**, yes). Preview while working (**on**, off). Keep paused films (**7** days). Folder watcher on and off |
| Downloads and updates | Highest quality of downloads (**the best that fits the disk**, 2160, 1440, 1080, 720 or 480 lines). Automatic updates (**on**, off). YouTube cookies. Update now |
| Pictures and sound files | Strength for pictures and cleaning of their noise. Speech, music or low delay, and the size of sound files |
| Folder scan | Scan folder (**empty = the folder of originals first**; may stay empty). Scan at every start (**on**). Scan: text files (.txt) in the folder of originals (**on**). Scan: skip films already compressed (**on**). Scan videos, pictures, sound (**on** each). Move originals to Recycle Bin (**no**, yes) |

"First values" sets everything back. Engine 10 aims at a size, whatever the film shows:
"Balanced" at a sixth of the original or less, "Smaller file" at a ninth, "Better picture" at two fifths. Engine 9 is near its limit already: "Smaller file"
hardly changes it. In the container the launcher chooses the folders.

### How small, and what stays clear

Engine 10 first writes 12 seconds from three places of the film in up to four ways, and takes the first way that is small enough. A film that is easy to
compress keeps its full size; a hard one (a walk through a forest) is stored as a smaller picture, which every player enlarges to its window. What the
camera follows, a person above all, is kept clear; the surroundings that rush past are softened, because the eye cannot read them while
they move. When the camera stands still nothing is softened. `--crf` with a number switches all of this off and keeps the full size.

The graphics processor makes every picture of the film ready for this: it makes it smaller and softens the surroundings. Any card with OpenCL can do
it (Intel, AMD, NVIDIA, also old ones). Where there is none, the processor does the same.

### Fast, or the best picture

Fast is the first choice. Settings, or `--speed normal` for one film, gives the engine its full time. Measured on a camping film, at about the same file size:

| | Time | Picture (VMAF, of 100) |
|---|---|---|
| Engine 10, fast | 2.3 times as quick | 2 to 3 points lower |
| Engine 9, fast | 1.6 to 1.8 times as quick | 2 to 3 points lower |

It works on every computer, with or without a graphics processor. With an old graphics processor it is the better way to save time than handing
the film to the card. Engines 7 and 8 are quick already. A laptop on battery can take twice as long for everything: plug it in.

### Who does the work

Settings (6) -> Who does the work. A change counts from the next film on, also for the folder watcher.

| Choice | What happens |
|---|---|
| **Automatic** (default) | Every film is tried out. Whoever keeps up with the picture of the engine, at its file size, gets to write |
| Both together (`--both`) | The film is cut into parts, and each processor takes the next part that nobody has taken. Every part goes back to its own place |
| Graphics processor only (`--gpu`) | It writes the whole film |
| Processor only (`--cpu`) | The best picture at this size |

**None of them makes the file larger.** Before a film is compressed, the engine writes three short pieces of it (12 seconds in
all), the others write the same pieces at no more than the engine's size, and the pictures are measured:

| Result of the trial | What "Automatic" does |
|---|---|
| The graphics processor is as good, or only a little worse (up to 1.5 dB), and writes AV1 | Both write the film together |
| The same, but it writes HEVC | It writes. The processor joins in if its own HEVC is good enough too |
| Its picture is clearly worse, or it cannot write this film | The processor writes. The graphics processor makes every picture ready, and reads the film if it can |
| There is no graphics processor | The processor does everything |
| The film is shorter than a minute | The processor writes, after a shorter trial of the size; the graphics processor makes the pictures ready |

**A graphics processor that does not know AV1** can still work: the parts are then written as HEVC (or H.264) by both, because all
parts of one film must have one format. The tool translates the order to write into what the card understands: its maker's own commands
(NVIDIA, Intel, AMD, Apple), or Direct3D 12 and Vulkan, which work for every maker. On an older card its parts look worse than
the engine's, and Settings recommends the fast speed instead; that is why "Automatic" leaves it out there, and the screen says so. Apple's players may refuse a film whose HEVC parts
come from both processors; "Graphics processor only" makes one they accept.

The trial takes 2 to 5 minutes on a slow laptop and is made once per film. Nothing depends on the maker or the year. If the
graphics processor fails in the middle of a film, the processor takes over by itself. A paused film is continued by whoever
began it, with the settings it was begun with; `mfpc work` asks whether to begin again if they were changed meanwhile. The numbers are in [ALGORITHMS.md](ALGORITHMS.md), section 6.

### What the screen shows

Everything stands in tables with whole words, over the full width of the window: the film, the progress, who is at work on which
part, how busy each processor is, and the computer. The last screen compares the original with the result (file size, picture size, format),
and says how long it took, how long each processor worked, which share of the film it wrote, and its average load.

### Playing the result

The compressed file itself is the finished film: an ordinary `.mp4` (AV1 picture, AAC sound) or `.mkv` (AV1, Opus) with
every frame in it. Nothing has to be unpacked or turned back into a large file. It opens in any player that knows AV1:
the Windows apps (with Microsoft's free AV1 Video Extension), VLC, Chrome and most devices made since about 2020. A
device without AV1 cannot show it.

Only `--drop` and engine 8 leave frames out. Other players stay in time but show such files less smoothly:

```bash
manifestplayer video.mp4                     # redraws the missing frames while playing
manifestplayer video.mp4 --restore           # optional: writes a new, large film with every frame
```

### Cutting by scene

```bash
mfpcut video.mp4                 # list the scenes: number, start, length
mfpcut video.mp4 --scene 5       # copy scene 5 into its own file
mfpcut video.mp4 --scene 2,7-9 --out clips
```

The scenes are found and marked during compression. Videos compressed before 8.1.0 carry no marks: compress the
original again to get them.

### Images and sound

```bash
mfpp photo.png
mfpp photo.jpg --crf 30                       # lower = better and larger
mfpv voice.wav                                # speech, 24k, unless Settings say otherwise
mfpv podcast.mp3 --bitrate 32k --app audio
```

## 3. How it works

See [ALGORITHMS.md](ALGORITHMS.md): the steps, the engines, the scene marks, the painter, and what was measured.

## 4. For developers

- `manifest_pressure/`: `focus.py` (what stays clear, and how small a film is made), `settings.py` (every setting in one table), `video.py` (compression and the menus), `gpu.py` (what the graphics processor can do and gets to do),
  `ui.py` (everything the terminal shows), `scenes.py` (scenes and cutting), `gaps.py` (which frames to drop, and
  the numbers in their place), `painter.py` (redraws them),
  `player.py`, `image.py`, `audio.py`, `bootstrap.py` (the needed tools), `cli.py` (the commands).
- `tests/`: `python -m pytest -q tests` (needs `pytest`, `numpy`, `opencv-python` and `ffmpeg`).
- `الفيديو/mfpc.py` is a copy of `manifest_pressure/video.py`. The other files in `الفيديو/`, `الصور/` and `الصوت/`
  are the first versions, kept for reference.

## 5. License

Manifest Pressure is free software under the **GNU General Public License, version 3** (`GPL-3.0-only`):
you may use, study, share and change it, and every version you distribute must also be open source
under the same license. The full text is in [LICENSE](LICENSE); the copyright notice is in [NOTICE](NOTICE).
