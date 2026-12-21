---
description: Record an X11 window as MP4.
---

1. `$ARGUMENTS` is `'<window title substring>' <seconds> [name]`; quote a substring that holds spaces. This command runs on Linux (natedev). The Mac (`screencapture -v` or avfoundation) waits for a real consumer there.
2. Launch the app before recording and shut it down afterward. The window must exist or appear within 10 s. On natedev's Wayland session, launch it as an X11 client with `env -u WAYLAND_DISPLAY`, then start the recorder right after launch.
3. Run `~/.claude/scripts/lib/py ~/.claude/scripts/screen_record/screen_record.py --window '<substring>' --seconds <N> [--name <label>]`. Stdout contains the clip path on one line when a clip is kept. Exit 0 means recorded; 1 means it could not record; 2 means the request was refused; 3 means a limit stopped the recording.
4. Specify a duration from 1 to 60 s. Ask the user when the task needs a longer clip. Capture and scan each have the requested duration plus 15 s. Encoding has twice the requested duration plus 15 s. `recording.max_bytes` in `config/screen_record.conf` sets the file cap. It ships at 500 MB. A refusal or stop names the limit it reached.

   Xwayland can return dark bands when the recorder reads the window before the GPU finishes the copy.
   The recorder scans a temporary lossless MKV in the clip directory.
   A lost pixel has a gray value below `scan.dark_level`.
   The value must decrease by at least `scan.min_drop` from each adjacent frame.
   The recorder marks a frame when one row has at least `scan.min_lost_pixels` lost pixels.
   It repeats intact frames over the bands.
   The stderr line gives the count and every replaced frame number, starting at zero.
   A clean clip shows `0 torn frames replaced`.
   If the file cap stops encoding, the line lists all torn frames in the original capture.
   The size cap applies to the MP4 only.
   The recorder deletes the MKV on success or failure. SIGKILL can leave the MKV in the clip directory.

5. For Hana, choose a port for this launch, never the user's 15702. Build the binary first so launch does not compile. Its debug window title contains `debug <port>`. Run this as one Bash call:

   ```bash
   env -u WAYLAND_DISPLAY BRP_EXTRAS_PORT=<port> RUST_LOG=info <worktree>/target/debug/hana > <scratchpad>/hana.log 2>&1 &
   pid=$!
   clip=$(~/.claude/scripts/lib/py ~/.claude/scripts/screen_record/screen_record.py --window "debug <port>" --seconds 7 --name startup)
   curl -s -m 10 -X POST http://localhost:<port> -H 'content-type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"brp_extras/shutdown"}' > /dev/null
   wait "$pid"
   echo "$clip"
   ```

6. Check a clip without watching it: `ffprobe -v error -show_entries format=duration -of csv=p=0 <clip>` reports its length. `ffmpeg -v error -i <clip> -vf signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=- -f null -` reports per-frame brightness (16 is black). For a design review, extract stills with `ffmpeg -v error -i <clip> -vf fps=2 <scratchpad>/frame-%03d.png` into your own scratchpad, never the clip directory, and give them to a fresh helper to judge. Bevy 0.19's `EasyScreenRecordPlugin` is no substitute: it needs libx264 in the app, toggles on Space, and steps `Time<Virtual>`.
7. Clips live in `~/.cache/screen-record/`. Each run deletes clips older than 7 days. It then deletes the oldest clips until the directory falls below `retention.max_directory_bytes` in `config/screen_record.conf`. The limit ships at 2 GiB. Delete your clip (`rm <path>`) after you send or review it. The disk-floor job skips the clip directory.
