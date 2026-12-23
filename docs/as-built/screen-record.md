# Screen recording (`/screen_record`)

## What it is

`/screen_record` records one X11 window on Linux to a short MP4 clip.
Select the window by a substring of its title.
Specify a duration of at most 60 s.
An outer `timeout` stops a recording that runs too long.
`config/screen_record.conf` sets the file cap, the directory limit and the scan thresholds.
The shipped limits are 500 MB per clip and 2 GiB for the directory.
Before recording, the command deletes clips older than 7 days.
It then deletes the oldest clips until the directory is below the configured limit.
The caller launches and shuts down the app.

## How it works

### Files

| File | Role |
| --- | --- |
| `commands/screen_record.md` | The `/screen_record` skill: arguments, the caller's launch and shutdown duties, the Hana recipe, how to check a clip, cleanup duties. |
| `scripts/screen_record/screen_record.py` | Checks prerequisites, prunes clips, finds the window, and records it under `timeout`. |
| `scripts/screen_record/test_screen_record.py` | Command tests with stubs and a scan test with FFmpeg. |
| `config/screen_record.conf` | Sets the file cap, the directory limit and the scan thresholds. |
| `~/.cache/screen-record/` | The clip directory, outside the repository (mode 0700). |

### Command line

```
~/.claude/scripts/lib/py ~/.claude/scripts/screen_record/screen_record.py --window <title substring> --seconds <N> [--name <label>]
```

- `--seconds` is required with no default: a whole number from 1 to 60. Leading zeros are accepted (`007` is 7).
- `--window` is a non-empty, case-sensitive substring of the window's `WM_NAME`.
- `--name` defaults to `clip` and must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`.
- Arguments are parsed into `ScreenRecordArguments(argparse.Namespace)`, the typed pattern that keeps basedpyright free of `Any`.

The skill takes `'<window title substring>' <seconds> [name]` and runs the line above. It names the script by its live path under `~/.claude`.

### One run

```
main()
  refuse (exit 2) on: not Linux, --seconds missing / not 1–60, empty --window, bad --name
  missing xprop / timeout / ffmpeg (named together)      → exit 1
  DISPLAY unset                                          → exit 1
  read size limits and scan thresholds                                  → exit 1 if unusable
  directory = $SCREEN_RECORD_DIR (when non-empty) or ~/.cache/screen-record; mkdir 0700
  prune(directory, max_directory_bytes)
  find_window(substring) → FoundWindow(window_id, title)  or WindowLookupFailure → exit 1
  clip_path(directory, name) → reserved path
  record(window_id, title, seconds, display, path, max_bytes=max_bytes) → exit 0, 1 or 3
```

Every external tool runs from an argument list, never through a shell. Stdout carries one line, the clip's absolute path, and only when a clip is kept. Everything else goes to stderr, prefixed `screen_record:`.

### Prune

`prune()` runs before the window lookup.

1. Collect the regular `*.mp4` files directly in the directory. Symlinks, subdirectories and other names are neither counted nor deleted.
2. Delete each one whose mtime is more than 7 days old (`MAX_AGE_SECONDS = 604_800`).
3. Sort the remaining clips by mtime, then by name.
4. Delete the oldest clips until the total falls below `retention.max_directory_bytes`.
5. If the command deletes clips, report the count, reclaimed space, and configured limit.

A file that cannot be inspected or deleted is reported on stderr and skipped. The run goes on.

### Window lookup

`find_window(substring) -> FoundWindow` reads `xprop -root _NET_CLIENT_LIST` for window ids.
It reads each title with `xprop -id <id> WM_NAME`.
It accepts `STRING` and `UTF8_STRING` titles and decodes escaped quotes and backslashes.
It skips a window without a title.

A missing property or empty list selects `xwininfo -root -tree`.
`TREE_WINDOW` reads each window id and title from that output.
Tree titles retain literal quotes and backslashes because xwininfo does not escape them.
The title ends at the last `": (` on its line.
This path alone requires xwininfo.
A missing binary gives `screen_record: missing on PATH: xwininfo`.

The lookup has a 10-second limit and polls every 25 milliseconds.
Each command receives the remaining time as its timeout.
Exactly one match returns.
Several matches fail before ffmpeg starts and list the matching titles.
No match at the limit reports the titles seen.

### Recording

Xwayland can return dark bands when the recorder reads the window before the GPU finishes the copy.

1. `clip_path` reserves `<label>-<UTC YYYYmmddTHHMMSSZ>.mp4` with `O_CREAT | O_EXCL | O_WRONLY` and mode 0600.
   It adds a numeric suffix on a collision.
2. FFmpeg captures the window with `x11grab`, the decimal window ID, 60 fps and `-draw_mouse 0`.
   It writes lossless FFV1 video in `bgr0` to a hidden MKV in the clip directory.
3. The scan and the encoder both sample the capture at 60 fps.
   FFmpeg compares each gray pixel with the same pixel in both adjacent frames.
   The first and last frames use their only neighbor. The scan keeps a single frame.
   A lost pixel has a value below `scan.dark_level`.
   Its value must decrease by at least `scan.min_drop` from each neighbor.
4. FFmpeg marks each lost pixel with 255 and all other pixels with zero.
   It pads each row with zeros to a multiple of 32 pixels, with a minimum width of 128.
   It averages each group of 32 pixels and sends the result in binary PGM format.
   The recorder reads one mask at a time and converts the averages to lost pixel counts.
   `torn_frames` marks a frame if any row loses at least `scan.min_lost_pixels` pixels.
5. For torn frames, `select` removes the frames and `fps=60:start_time=0` repeats the previous intact frame.
   A leading gap uses the first intact frame.
   `tpad` extends the last frame and `-frames:v` limits the output to the original frame count.
   Clean clips skip these repair filters.
6. FFmpeg crops odd dimensions to even values and writes the MP4 with `libx264`, `veryfast`, `zerolatency`, CRF 18 and `yuv420p`.
   `-fs` limits the MP4 only.
   The recorder deletes the MKV on success, failure or timeout.
   SIGKILL can leave a hidden `.capture-*.mkv` in the clip directory.
   The recorder prunes only `*.mp4` files.

The recorder lists every replaced frame number on one stderr line. Frame numbers start at zero.
A clean clip shows `0 torn frames replaced`.
If the file cap stops encoding, the list covers the original capture. Some frames can fall beyond the shorter clip.

Capture and scan each have a separate limit of the requested duration plus 15 s.
The encode limit is twice the requested duration plus 15 s.
Each command uses `timeout --kill-after=5`.

| Exit | Cause | Clip | Stderr |
| --- | --- | --- | --- |
| 0 | ffmpeg exited 0 and the clip is below the configured cap | kept, path printed | `recorded <s> s of '<title>' (<KB> KB, <N> torn frames replaced: <numbers>)` |
| 1 | Scan or encode failed or exceeded its limit | deleted | The diagnostic names the stage. |
| 3 | Capture `timeout` returned 124 or 137, or was killed by SIGKILL (−9) | deleted, stdout empty | `stopped by the outer timeout at <d> s (<s> s + 15 s): ffmpeg did not stop at -t; partial clip deleted` |
| 3 | ffmpeg exited 0 and the clip reached the configured cap | kept, path printed | The file cap, the requested duration and the torn frames in the capture. |
| 1 | A setting is unusable | none reserved | The config diagnostic names the key. |
| 1 | any other nonzero exit, unreadable clip, `OSError` | deleted | `ffmpeg exited <rc>; partial clip deleted`, or `could not record: <error>` |
| 2 | refused before anything ran | none | one line naming the limit, values shown with `repr` |

Cleanup touches only files that this run created.

### The skill doc

`commands/screen_record.md` tells the caller to:

- Launch the app first, as an X11 client with `env -u WAYLAND_DISPLAY` on natedev's Wayland session, and start the recorder right after, since the window must appear within 10 s.
- For Hana: build the binary first so launch does not compile, pick a port per launch (never the user's 15702), match the title `debug <port>`, and shut it down afterward with a BRP `brp_extras/shutdown` call. The doc gives the whole sequence as one Bash call.
- Check a clip without watching it: `ffprobe … format=duration` for its length, `signalstats` `lavfi.signalstats.YAVG` per frame for brightness (16 is black). Stills for a design review go to the caller's own scratchpad, never the clip directory, and a fresh helper judges them.
- Delete the clip (`rm <path>`) as soon as it is sent or reviewed.

### Disk: the prune

The clip directory is on `/`.
No job deletes files on `/` on a schedule: nixos 03c7c81 removed the disk-floor job on 2026-11-21.
The recorder prunes its own clips.
The temporary lossless capture needs additional disk space beyond the MP4 limit.
The 30 s capture `win30.mkv` used 236 MB at 1280×720, about 8 MB per second.

## Invariants

- Capture has a 60 s ceiling and a 15 s timeout margin. `recording.max_bytes` sets the file cap.
- A refusal (exit 2) has no side effects: no directory created, nothing pruned, no tool run.
- Stdout holds only the kept clip's path, on one line; callers capture it with `clip=$(…)`.
- A failure leaves other clips intact.
- The prune touches only regular `*.mp4` files directly in the clip directory, and runs before the window lookup.
- Tools run from argument lists, never a shell.
- Linux only: on any other platform the script refuses with exit 2.
- Command tests use a temporary home directory and executable stubs. They do not open a window.
- The table test calls `torn_frames` directly.
- The scan test uses FFmpeg to create a temporary FFV1 clip with a sustained dark scene and a single dark band.
  It runs on natedev, where the recorder runs, and skips on the AWS gate, which has no FFmpeg.
  It skips the test only when FFmpeg is absent from `PATH`.
- Python is typed throughout with no `Any` and no file-level type ignores; basedpyright reports 0 errors and 0 warnings.

## Calibration and gotchas

- **Wayland.** ffmpeg has no PipeWire input, so a native Wayland window cannot be recorded. Launch the app with `env -u WAYLAND_DISPLAY` so it opens under Xwayland (`DISPLAY=:0` on natedev). An ffplay test window also needs `SDL_VIDEODRIVER=x11`, or SDL opens a native Wayland window that is absent from Xwayland's client list.
- **Clip size.** 7 s of a 1280×720 window at 60 fps came to 330 KB, recorded at real speed. A busy window costs far more, but a 60 s clip rarely reaches the 500 MB cap.
- **The file cap.** ffmpeg exits 0 when `-fs` stops it. The recorder marks a clip as capped when its size reaches `recording.max_bytes`.
- **The outer timeout's kill path.** `timeout` returns 124 when ffmpeg stops on the TERM. If ffmpeg ignores the TERM for 5 s, `--kill-after` sends SIGKILL to `timeout`'s whole process group, `timeout` itself included, so Python reads a return code of −9, not 137. `screen_record.py` treats −9 like 124 and 137: exit 3, clip deleted. A test drives the real `timeout` against a stub ffmpeg that ignores TERM and checks the run matches the 137 case.
- **Odd window sizes.** libx264 refuses yuv420p at an odd width or height (`width not divisible by 2 (401x301)`, ffmpeg exit 187). The crop trims one column or row: 401×301 records as 400×300.
- **Prune timing.** The prune runs only when a recording run gets past its refusals and its tool and `DISPLAY` checks. Nothing expires clips between runs, so the 7-day limit takes effect at the next run, and the caller's `rm` is what keeps the directory empty.
- **Lookup time.** A failed lookup takes the full 10 s; the no-match test waits it by design. A substring that matches more than one title fails at once; pass a longer one.
- **Window id.** `xprop` reports hex ids; ffmpeg gets the decimal form.
- **Non-clip files.** The directory limit and pruning apply only to regular `*.mp4` files. Keep stills in the caller's scratchpad.

## Why

- **Required duration, hard ceiling, two more bounds.** A default duration would let a forgotten argument record anyway, and an override flag would let a recording run long. `-t` stops a normal run; the outer `timeout` stops ffmpeg when `-t` fails; `-fs` limits the final MP4 size.
- **Prune at the start of every run.** The cleanup needs no separate job: whoever records next leaves the directory under its bound. Age goes first, so a clip within 7 days is deleted only for size.
- **The recorder prunes for itself.** No other job deletes clips, so without the prune nothing would bound the clip directory.
- **Records an existing window; the caller launches and shuts down.** Each app launches and stops its own way (Hana under Xwayland on a chosen port, stopped over BRP), so the recorder stays generic and the skill doc carries the Hana recipe.
- **`O_EXCL` reservation, not `-n` with an `exists()` check.** Two runs with one label in one second could otherwise each write and then delete the other's clip.
- **Not Bevy 0.19's `EasyScreenRecordPlugin`.** It needs libx264 in the app, toggles on Space, and steps `Time<Virtual>`.
- **Linux only.** The Mac (`screencapture -v` or avfoundation) waits for a real consumer there.
