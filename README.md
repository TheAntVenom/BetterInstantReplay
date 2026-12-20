<div align="center">

# Better Instant Replay

**Instant Replay for the Steam Deck via Decky Loader. Better than Valve's Game Recording.**

![Steam Deck](https://img.shields.io/badge/Steam%20Deck-Gaming%20Mode-1a9fff?style=flat-square)
![Decky Loader](https://img.shields.io/badge/Decky%20Loader-plugin-6c47ff?style=flat-square)
![License](https://img.shields.io/badge/license-BSD--3--Clause-4c1?style=flat-square)

<img src="docs/panel.png" width="340" alt="The Better Instant Replay panel: the Replay buffer switch, a quick-save length with minus and plus buttons, and View clips and Settings buttons">

</div>

## Looking for a better way to record on the Steam Deck?

If Steam's built-in Game Recording isn't working well for you, Better Instant
Replay is an alternative. It records in the background while you're in Gaming
Mode, and it works with non-Steam games too. When something good happens, save it
with a button combo, or pick an exact length in the quick access menu. Clips are
saved as MP4 files. You can trim them on the Deck and send them to your phone or
computer over WiFi.

<img src="docs/clips-library.jpg" alt="The Clips page: a grid of saved clips with thumbnails, names, lengths and favorites">

## Two ways to save

**Hold a button combo.** Hold **Steam + R2** in any game. Each tick reaches
further back, and letting go saves the clip. Hold for three ticks and you get
the last three minutes. The tick speed and length are up to you.

**Tap quick save.** Open the quick access menu, set a length with **−** and
**+**, and press it. Handy when the moment has passed and you want an exact length.

## After you save

<table>
<tr>
<td width="50%"><img src="docs/trim-editor.jpg" alt="Trimming a GoldenEye clip on the Deck, with start and end points set"></td>
<td width="50%"><img src="docs/share-over-wifi.jpg" alt="The Share over WiFi pop-up with a QR code and a link"></td>
</tr>
<tr>
<td><b>Trim it on the Deck.</b> Set a start and an end, then save. No re-encoding, so no quality lost.</td>
<td><b>Send it to your phone.</b> Scan the code and it downloads. No cables, accounts or uploads.</td>
</tr>
</table>

## What you get

- **Smooth, full-quality clips.** Recorded on the Deck's GPU, with game audio
  and an optional separate mic track. Works docked on a monitor too.
- **A proper clips library.** Thumbnails, a full-screen player, favorites, and a
  Recycle Bin, so nothing is lost by accident.
- **Quick edits.** Trim instantly without losing quality, rename, and pick your
  own thumbnail.
- **Share over WiFi.** Scan a QR code, or open the link on any device on your
  WiFi, and the clip downloads. Or share a screenshot of the frame you paused
  on. No cables, accounts or uploads.
- **Upload to your own server.** Send clips over SFTP to a NAS, a router share or
  any home box, with a button in the player or automatically after every save.
  Uploads that can't reach the server are retried, and the local copy is only
  removed once the server's copy is checked.
- **Survives sleep.** Close the Deck mid-session and your replay is still there
  when you wake it.
- **Ready to share.** Normal `.mp4` files named after the game, like
  `Elden Ring 2026-12-04 19-59-32 (1m30s).mp4`.

## Install

1. In Decky Loader, open **Settings › General** and turn on **Developer mode**.
2. In **Settings › Developer**, paste this into **Install Plugin from URL** and
   press **Install**:
   ```
   https://github.com/TheAntVenom/BetterInstantReplay/releases/latest/download/better-instant-replay.zip
   ```

That's it. Recording starts on its own in Gaming Mode. Tested on SteamOS 3.9
(the October 2026 update) and newer.

**Updating:** the plugin tells you when a new version is out, and
**Settings › Update** has the link ready to paste. Your clips and settings are
always kept.

## Settings

| Setting | Options | Default |
|---|---|---|
| Button combo | Any two buttons (Set button combo: hold them, then let go), back buttons included | Steam + R2 |
| Tick every / Each tick adds | 0.25 to 1 second / 10 s to 2 min | 1 second / 1 min |
| Longest replay | 5 to 60 minutes | 10 min |
| RAM limit for the buffer | 0.5 to 4 GB: a bigger buffer goes on the internal SSD | 1.5 GB |
| Always buffer on internal SSD | On / off | Off |
| Video quality | Low to Maximum (3 to 16 Mbps on the Deck's screen, more when docked, up to 4K) | High (8 Mbps) |
| Save clips to | Internal storage or SD card | Internal |
| Game audio / Microphone | On or off / any connected mic | On / Off |
| Upload: server, port, user, folder | Where clips go over SFTP. Test connection shows the server's fingerprint so you can trust it | Not set up |
| Upload: sign in with | SSH key (without a passphrase) or password, which is stored as plain text in the plugin's settings file | SSH key |
| Subfolder per game | On / off | On |
| Upload every new clip | On / off, with Retry when back online (and how often to check, 15–3600 s, default 60) and Remove the local copy after upload (favorites are always kept) | Off |

## Good to know

- **Gaming Mode only.** In Desktop Mode it waits, and picks up again when you
  switch back.
- **Power off clears the buffer**, since it usually lives in memory. Sleep
  doesn't.
- **Something wrong?** **Settings › Troubleshooting** has a capture test and a
  diagnostics report you can copy or share over WiFi.

<details>
<summary><b>Technical details</b></summary>

The backend (`main.py`) keeps a rolling buffer of 2-second MPEG-TS segments in
RAM (`/dev/shm`), or on internal storage when its estimated size is over the
RAM limit. Saving
joins the segments into an `.mp4` with `ffmpeg -c copy`, without re-encoding.

Capture uses gamescope's PipeWire screen node, encoded on the GPU: either all
GStreamer (`vah264enc`), or GStreamer feeding ffmpeg (`h264_vaapi`). Stock
SteamOS lacks two GStreamer packages, so on first run the plugin fetches them
from SteamOS's own repositories, checks their SHA-256 sums, and keeps them in
its own folder. Nothing is installed system-wide and no root is needed.

Buttons are read straight from the Deck's controller (`/dev/hidraw*`), because
Steam no longer passes controller input to plugins outside its own menus. Clips
are served to the Clips page by a small local web server (`127.0.0.1`, random
port and token). Sharing runs a second one on your WiFi address only while the
Share pop-up is open. Update checks read where GitHub's `releases/latest` page
redirects to, and nothing is downloaded.

**Building:** `./build.sh` makes `out/better-instant-replay.zip`. Pushing a `v*`
tag builds it on GitHub and attaches it to a release.

</details>

## Credits

Based on [decky-recorder](https://github.com/marissa999/decky-recorder) by
marissa999 and [safijari's fork](https://github.com/safijari/decky-recorder-fork)
(BSD-3-Clause), which built on Avery's Recapture plugin.
