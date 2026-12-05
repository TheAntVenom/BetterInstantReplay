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
- Optional microphone recording, saved as its own audio track (game audio is
  track 1, the mic is track 2), so you can mute or edit it separately. Pick
  which mic in Settings › Audio.
- The quick menu panel holds the replay switch, a quick-save button and
  **View clips** / **⚙ Settings**. Settings is a full-screen page (Audio,
  Recording, Shortcut, Troubleshooting). Hold − or + to change the quick-save
  length faster.
- **View clips** opens a full-screen Clips page in Gaming Mode: thumbnails of
  every clip (internal and SD card), a preview player with Game / Mic / Both
  audio and full screen, favorites and a Recycle Bin. Favoriting moves a clip into a `Favorites`
  subfolder of its clip folder, and unfavoriting moves it back, so you can
  manage them in any file manager. **Trim** cuts a clip without re-encoding
  (a stream copy, every audio track kept, seconds even for long clips): the
  start snaps to the keyframe before it so the cut is clean, the end can be any
  frame. The trim is saved as `<name> (trim).mp4`, or replaces the original if
  you tick "Discard original" (the original then goes to the Recycle Bin, or is
  deleted, your choice). **Edit** renames a clip and picks its thumbnail from
  any frame (remembered in the plugin's `thumbnails.json`, never written into
  the clip).
- **Recycle** moves a clip into a `Recycle Bin` subfolder of its clip folder
  (one per drive). **Showing: Recycle Bin** lists them, with **Restore** (back
  where it came from, favorites back into `Favorites`), **Delete** for good,
  and **Delete all**. Clips are only ever deleted from there, and the plugin
  never empties the bin by itself. The backend serves clips to the page from a small web server on
  `127.0.0.1` (random port and token, clip folders only).
- **Sleep:** the replay buffer survives putting the Deck to sleep. On waking,
  recording carries on and a saved clip can reach back past the sleep: the
  part before it and the part after are joined (the sleep itself isn't in the
  clip or counted in the buffer length). A Deck that runs completely out of
  battery loses the buffer, since it lives in RAM.

## Install (no store needed)

1. Download `better-instant-replay.zip` from Releases (or run `./build.sh`).
2. On the Deck: Decky → Settings → Developer → **Install plugin from ZIP file**
   (enable Developer mode in Decky's General settings first).

## How it works

The backend (`main.py`) keeps a rolling buffer of 2-second MPEG-TS segments in
RAM (`/dev/shm`), or on internal storage for buffers over 10 minutes. Saving
stitches the last N segments into an `.mp4` with `ffmpeg -c copy` (no
re-encode). It picks the best capture method that works, in this order:

1. **All GStreamer**: `pipewiresrc` (gamescope's screen) → `vapostproc` →
   `vah264enc` (hardware H.264) → `splitmuxsink`, plus game audio.
2. **GStreamer + ffmpeg**: GStreamer only grabs the screen, and ffmpeg
   encodes it on the GPU (`h264_vaapi`) with AAC audio. This works with what
   stock SteamOS 3.9 ships.

Stock SteamOS 3.9 doesn't include `gst-plugins-bad` (which has the hardware
encoder) or `gst-libav` (AAC). On first run the plugin starts with method 2,
then downloads those two packages from the same SteamOS repositories your
Deck uses (read from `/etc/pacman.conf`). It checks them against the
repository's SHA-256 sums, unpacks them into the plugin's data folder, and
switches to method 1. Nothing is installed system-wide and no root is needed.
If the server's version doesn't match your installed GStreamer, it downloads
the full matching GStreamer stack instead. **Settings › Troubleshooting ›
Capture parts** re-runs this.

Buttons: Steam removed `SteamClient.Input.RegisterForControllerStateChanges`
(the reason the old Decky Recorder broke), and its replacement only reports
input while Steam's own UI has focus. So the backend reads the Deck's built-in
controller directly from `/dev/hidraw*` (Valve 28de:1205, state report 0x09,
button bits at bytes 8–15) as the deck user, alongside Steam, and sends
press/release events to the frontend.

The frontend (`dist/index.js`) is a hand-written ES module with no build step.
It times the hold, plays the tick, shows toasts, and calls `save_clip`.

Troubleshooting is in **Settings › Troubleshooting**: **Diagnostics** shows which
capture parts SteamOS has, whether the controller is being read, the frame
timing and colour of your newest clip, and the last lines of the capture log.
If the button combo isn't detected, the panel says so at the top.

## Credits

Based on [decky-recorder](https://github.com/marissa999/decky-recorder) by
marissa999 and [safijari's fork](https://github.com/safijari/decky-recorder-fork)
(BSD-3-Clause), which built on Avery's Recapture plugin.
