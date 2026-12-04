# Better Instant Replay (ReplaySlice)

A Decky Loader plugin for the Steam Deck. It keeps a rolling replay buffer
running in the background. When something good happens, **hold the shortcut
(Steam + R1 by default)**: every second you hold adds more replay to the clip.

- Hold 1 second → last 1 minute, hold 6 seconds → last 6 minutes (the amount
  per second is adjustable: 10 s to 2 min).
- A tick plays every second while you hold. Drop a 1-second `tick.ogg` into
  `dist/assets/` to replace the built-in beep.
- When you let go, a Steam toast tells you how long the saved clip is.
- The clip ends when you **started** holding, so the hold itself isn't in it.
- Save to internal storage (`~/Videos/Better Instant Replay`) or the SD card.

## Install (no store needed)

1. Download `better-instant-replay.zip` from Releases (or run `./build.sh`).
2. On the Deck: Decky → Settings → Developer → **Install plugin from ZIP file**
   (enable Developer mode in Decky's General settings first).

## How it works

- **Backend (`main.py`)**: runs `gst-launch-1.0` with SteamOS's own GStreamer:
  `pipewiresrc` (gamescope's screen) → `vapostproc` → `vah264enc` (hardware
  H.264), plus game audio from the default output's monitor. The output goes to
  2-second MPEG-TS segments in RAM (`/dev/shm`), or on internal storage for
  buffers over 10 minutes. Saving stitches the last N segments into an
  `.mp4` with `ffmpeg -c copy` (no re-encode). If one pipeline fails, it falls
  back automatically to the next encoder or setting.
- **Frontend (`dist/index.js`)**: a hand-written ES module with no build step.
  It listens to `SteamClient.Input.RegisterForControllerStateChanges`, times
  the hold, plays the tick, and calls `save_clip` on the backend.

Troubleshooting is in the plugin panel: **Run diagnostics** shows which
capture parts SteamOS has and the last lines of the capture log, and **Show
button codes** toasts the raw button bits.

## Credits

Based on [decky-recorder](https://github.com/marissa999/decky-recorder) by
marissa999 and [safijari's fork](https://github.com/safijari/decky-recorder-fork)
(BSD-3-Clause), which built on Avery's Recapture plugin.
