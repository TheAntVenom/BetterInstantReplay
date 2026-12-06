<div align="center">

# Better Instant Replay

**Save the last few minutes of gameplay on your Steam Deck, with one held button combo.**

![Steam Deck](https://img.shields.io/badge/Steam%20Deck-Gaming%20Mode-1a9fff?style=flat-square)
![Decky Loader](https://img.shields.io/badge/Decky%20Loader-plugin-6c47ff?style=flat-square)
![License](https://img.shields.io/badge/license-BSD--3--Clause-4c1?style=flat-square)

</div>

Better Instant Replay quietly records your game in the background, keeping only
the most recent stretch. When something worth keeping happens, hold
**Steam + R2**. Each second you hold reaches one more minute back. Let go, and
the clip is saved.

No recording to start beforehand, no editing afterwards, and nothing to stop
when you're done.

## How it works

| | |
|---|---|
| **1. Play** | Recording runs in the background from the moment the Deck is in Gaming Mode. Only the last 10 minutes are kept, in memory, so nothing fills up your storage. |
| **2. Hold** | Hold **Steam + R2**. A tick plays every second you hold (or every half or quarter second, if you choose), and each tick adds another minute to the clip. |
| **3. Release** | Let go, and a notification confirms the clip and its length. It ends the moment you *started* holding, so the button press isn't in it. |

> **Example:** hold for 3 ticks and you get the last 3 minutes before you
> pressed. A quick tap does nothing, and Steam behaves as usual.

## Features

- **Hold to save.** The length of the hold sets the length of the clip, up to
  the whole buffer. How fast the ticks come, and how much each one adds, are up
  to you.
- **Hardware-encoded capture.** Recording runs on the Deck's GPU, so it has no
  noticeable effect on game performance.
- **Game audio and microphone.** Your mic can be recorded as its own audio
  track, so you can mute or edit it separately later.
- **Clips page.** Browse every clip from internal storage and the SD card, with
  thumbnails and a full-screen player.
- **Trim, rename and favorite.** Cuts are instant and lossless. Favorites move
  into their own folder, which any file manager can see.
- **Share to your phone.** Press Share on a clip and scan the QR code with your
  phone's camera to download it straight over WiFi. No cables, no accounts, no
  uploads.
- **Recycle Bin.** Removed clips go to the bin first, so they can be restored.
  Nothing is deleted until you empty it.
- **Survives sleep.** Put the Deck to sleep mid-session and the buffer is
  still there when you wake it. Clips can reach back across the sleep, in sync.
- **Ready-to-share files.** Standard `.mp4` files named after the game, with
  the date and length, for example `Elden Ring 2026-12-04 19-59-32 (1m30s).mp4`.

## Install

1. In Decky Loader, open **Settings › General** and turn on **Developer mode**.
2. Open **Settings › Developer**. In the **Install Plugin from URL** box, under
   **Install Plugin from ZIP File**, paste this link and press **Install**:
   ```
   https://github.com/TheAntVenom/BetterInstantReplay/releases/latest/download/better-instant-replay.zip
   ```
   The link always points to the newest release, so it updates the plugin too.

Or install from a file: download `better-instant-replay.zip` from the
[latest release](../../releases/latest), copy it to your Deck, then use
**Install Plugin from ZIP File** and pick the zip.

**Updating:** Decky can't see updates for plugins installed this way, so the
plugin checks for itself. **Settings › Update** shows your version and the
newest one, and the panel tells you when an update is out. **Copy link** copies
the link above, ready to paste into **Install Plugin from URL**. Your clips and
settings are kept. The plugin never downloads or installs an update by itself.

The first time it runs, the plugin downloads two missing GStreamer packages
from SteamOS's own repositories so it can use the best capture method. Nothing
is installed system-wide, and no password or root access is needed.

## Using it

**The quick access panel** (the **···** button, then the Decky tab) has the
replay on/off switch, a quick-save control (**−** / **+** set the length,
pressing the time saves that much right away), and links to **View clips**
and **Settings**.

**The Clips page** shows every clip as a grid of thumbnails.

| Button | On a clip | In the Recycle Bin |
|---|---|---|
| **A** | Play | Play |
| **X** | Recycle | Delete for good |
| **☰** | Favorite / unfavorite | Restore |

The view button at the top switches between **All clips**, **★ Favorites** and
the **Recycle Bin**. In the player you can skip around, switch between game,
mic or both audio tracks, and **✂ Trim** or **✎ Edit** (rename and choose a
thumbnail) the clip. **X** recycles it. Press down past the buttons to see the
clip's file info (A copies it).

**Sharing:** press the **share** button in the player. A QR code appears; scan
it with your phone's camera and tap **Download** on the page that opens. The
pop-up shows the download's progress. Keep it open until the download
finishes: the link only works while it's showing, and stops when you close it
or the Deck sleeps. Your phone needs to be on the same WiFi as the Deck. Some
networks, like public, school or guest WiFi, don't let devices reach each
other.

## Settings

| Setting | Options | Default |
|---|---|---|
| Button combo | Steam + R2, Steam + R1, Steam + L1, Steam + Start, L4 + R4, L5 + R5 | Steam + R2 |
| Tick every | 1, 0.5 or 0.25 seconds | 1 second |
| Each tick adds | 10 s, 15 s, 30 s, 1 min, 1.5 min, 2 min of replay | 1 min |
| Longest replay | 5, 10, 15, 20 or 30 minutes | 10 min |
| Video quality | 4 to 16 Mbps | 12 Mbps |
| Save clips to | Internal storage or SD card | `~/Videos/Better Instant Replay` |
| Game audio | On / off | On |
| Microphone | Off, or any connected mic | Off |
| Tick sound | On / off | On |
| Check once a day (for updates) | On / off | On |

Buffers of 10 minutes or less are kept in RAM. Longer ones are kept on the
internal drive instead.

## Good to know

- **Gaming Mode only.** In Desktop Mode, the plugin waits and resumes when you
  return to Gaming Mode.
- **External displays work.** Docked or plugged into a monitor, it records what's
  on the monitor. If you plug in or unplug a display while recording, the video
  can freeze or get squeezed: the plugin warns you, and turning **Replay buffer**
  off and on fixes it. What was recorded before the change can still be saved.
- **Power off or a flat battery** clears the buffer, since it lives in memory.
  Sleep doesn't.
- **Something not working?** **Settings › Troubleshooting › Diagnostics**
  shows what the plugin sees. Every section can be copied with the controller.
  If the button combo isn't being detected, the panel says so at the top.
- **Custom tick sound:** put a 1-second `tick.ogg` in `dist/assets/` inside
  the plugin's folder.

---

## Technical details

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
switches to method 1. If the server's version doesn't match your installed
GStreamer, it downloads the full matching GStreamer stack instead.
**Settings › Troubleshooting › Capture parts** re-runs this.

**Buttons:** Steam removed `SteamClient.Input.RegisterForControllerStateChanges`
(the reason the old Decky Recorder broke), and its replacement only reports
input while Steam's own UI has focus. So the backend reads the Deck's built-in
controller directly from `/dev/hidraw*` (Valve 28de:1205, state report 0x09,
button bits at bytes 8–15) as the deck user, alongside Steam, and sends
press/release events to the frontend.

**Clips page:** the backend serves clips to the page from a small web server
on `127.0.0.1` (random port and token, clip folders only). Trims are stream
copies: the start snaps to the keyframe before it, the end can be any frame,
and every audio track is kept. Chosen thumbnails are remembered in the
plugin's `thumbnails.json` and never written into the clip.

**Sleep:** on waking, the recording from before the sleep is kept as its own
part and capture restarts. A clip that spans the sleep is cut from each part
and joined, so the sleep itself isn't in the clip or counted in the buffer.

**Sharing:** while the Share pop-up is open, a second small web server listens
on the Deck's own network address only (not every interface), on a random port,
behind a random token, and serves just that clip: a page with a preview and a
Download link, and the file with Range support. It closes when the pop-up
closes (or stops checking in for 30 s), when the Deck sleeps, or when the plugin
unloads; closing also ends a download in progress. The QR code comes from a
small encoder in `main.py` (byte mode, error correction level M, versions 1-6).

**Updates:** the plugin reads where GitHub's `releases/latest` page redirects to
(`…/releases/tag/vX.Y.Z`) with one `curl` request: about once a day, and when you
press **Check now** (at most once a minute). That's GitHub's normal website, not its
API, so there's no API rate limit. Nothing is downloaded.

**Frontend:** `dist/index.js` is a hand-written ES module with no build step.
It times the hold, plays the tick, shows toasts, and calls `save_clip`.

**Building:** `./build.sh` produces `out/better-instant-replay.zip`. Pushing a
`v*` tag builds the zip on GitHub and attaches it to a release.

## Credits

Based on [decky-recorder](https://github.com/marissa999/decky-recorder) by
marissa999 and [safijari's fork](https://github.com/safijari/decky-recorder-fork)
(BSD-3-Clause), which built on Avery's Recapture plugin.
