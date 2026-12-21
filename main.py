"""
Better Instant Replay - Decky Loader backend.

Keeps a rolling replay buffer of the screen + game audio (GStreamer, hardware
H.264 encode, 2-second MPEG-TS segments) and stitches the last N seconds into
an .mp4 with ffmpeg when the frontend asks for a clip.

Only the Python standard library and tools that ship with SteamOS are used.
Based on decky-recorder by marissa999 / safijari (BSD-3-Clause).
"""

import asyncio
import base64
import hashlib
import html
import http.server
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import decky

logger = decky.logger

PLUGIN_SLUG = "better-instant-replay"
SEGMENT_SECONDS = 2
# Buffer kept from before each sleep lives in numbered folders here (inside the buffer folder).
PARTS_DIR = "parts"
# The Deck counts as having slept when the clock that keeps running during sleep gets
# this many seconds ahead of the one that stops.
SLEEP_GAP = 2.0
# The panel suggests the Troubleshooting step once the buffer has stayed empty this long
# while recording is switched on (Desktop Mode, where nothing is recorded, doesn't count).
STALL_HINT_SECONDS = 15
# The Share pop-up asks for the share's status every second. If it stops asking for this
# long (Steam's UI went away without closing it), the link is closed anyway.
SHARE_POPUP_GONE_SECONDS = 30
# Engine 2 stamps its audio this much later than it really is, and saving shifts it back.
# ffmpeg keeps its outputs in step: when the video is more than ~0.1 s ahead of an audio
# track it stops reading the video, and the screen grab drops the frames that pile up. Game
# audio and the mic arrive in uneven bursts, so with both on that happened all the time
# (20-45 fps, measured on a Deck). Stamped later, the audio is never behind the video.
AUDIO_LEAD = 0.5
# On a still screen gamescope sends a frame only every few seconds; the screen grab re-sends
# the last picture this often instead, so the buffer keeps regular frames and keyframes.
KEEPALIVE_MS = 100
# The buffer goes in RAM when it's expected to take the user's "Largest RAM buffer"
# (ram_max_gb) or less, whatever its length; bigger ones go on the SSD.
RAM_MAX_OPTIONS = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)  # GB
AUDIO_KBPS = 160  # per audio track (game, mic)

# Video quality: a level's bitrate at the Deck's own screen (1280x800). Bigger captures
# (docked to a TV or monitor) get more, scaled by pixel count to the power 0.75 (each extra
# pixel needs fewer bits: neighbouring pixels are more alike), up to 4K. The setting keeps
# the 1280x800 bitrate (video_bitrate_kbps), so older settings carry over.
QUALITY_LEVELS = {3000: "Low", 5000: "Medium", 8000: "High", 12000: "Very high", 16000: "Maximum"}
BASE_PIXELS = 1280 * 800
MAX_PIXELS = 3840 * 2160
MAX_START_FAILURES = 6
# Memory safe mode. The RAM buffer shares the Deck's 16 GB with the game (and the GPU), and
# its size changes with the picture: busy scenes take more bytes per second than menus. When
# the Deck's available memory drops under MEM_LOW_BYTES, the buffer gives back MEM_TRIM of
# itself (oldest footage first) and then never grows past that size until the user clears it
# in the panel (or the buffer starts afresh). It keeps recording; busy scenes just make the
# replay shorter. MEM_FLOOR_SECONDS of footage (at the bitrate setting) is always allowed.
MEM_LOW_BYTES = 512 * 1024 * 1024
MEM_TRIM = 0.10
MEM_FLOOR_SECONDS = 60
# Buffer on the internal SSD (over 10 minutes): warn when the drive can't hold the whole
# buffer at the bitrate setting, plus this margin (audio, container, bitrate overshoot).
DISK_MARGIN = 1.25

DEFAULTS = {
    "enabled": True,
    "combo": [13, 0],  # any two buttons (bit numbers, BUTTON_NAMES); Steam + R2 by default
    "combo_notice": "",  # shown once as a toast (e.g. a combo that's no longer allowed was replaced)
    "seconds_per_tick": 60,
    "tick_ms": 1000,  # how long each tick of the hold takes
    "buffer_minutes": 10,
    "buffer_on_ssd": False,  # always buffer on the internal SSD, never in RAM
    "ram_max_gb": 1.5,  # largest buffer estimate kept in RAM (RAM_MAX_OPTIONS)
    "save_dir": "",  # "" = internal default folder
    "tick_sound": True,
    "hold_toasts": True,
    "video_bitrate_kbps": 8000,  # High
    "record_audio": True,
    "record_mic": False,
    "mic_source": "",  # "" = default microphone, otherwise a PulseAudio/PipeWire source name
    "quick_save_seconds": 30,  # the panel's [ − 0:30 + ] quick-save length
    "update_check": True,  # look for a newer release about once a day
    "upload_host": "",  # empty = uploads not set up
    "upload_port": 22,
    "upload_user": "",
    "upload_dir": "",  # a folder not starting with / is relative to the login's home
    "upload_game_folders": True,  # one subfolder per game
    "upload_auth": "key",  # "key" or "password"
    "upload_key": "",  # "" = the first key in ~/.ssh
    "upload_password": "",  # stored as plain text; never sent to the page
    "upload_fingerprint": "",  # the trusted server key (base64 SHA-256), set by Test connection
    "upload_auto": False,
    "upload_retry": True,  # keep auto-uploads waiting while the server is out of reach
    "upload_retry_every": 60,  # seconds between checks for the server coming back (15-3600)
    "upload_remove_local": False,  # after a checked auto-upload; favorites are kept
}

# Settings that need the capture pipeline restarted when they change.
RESTART_KEYS = {"enabled", "buffer_minutes", "buffer_on_ssd", "ram_max_gb", "video_bitrate_kbps", "record_audio", "record_mic", "mic_source"}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def scaled_kbps(base_kbps: int, w: int, h: int) -> int:
    """A quality level's video bitrate for a w x h capture (see QUALITY_LEVELS), to the
    nearest Mbps. Never less than at 1280x800, never more than at 4K."""
    px = min(max(w * h, BASE_PIXELS), MAX_PIXELS)
    return int(round(base_kbps * (px / BASE_PIXELS) ** 0.75 / 1000)) * 1000


def ram_max_gb(v) -> float:
    """The RAM_MAX_OPTIONS entry nearest a stored value (default 1.5 GB)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        v = DEFAULTS["ram_max_gb"]
    return min(RAM_MAX_OPTIONS, key=lambda o: (abs(o - v), -o))


def quality_level(kbps) -> int:
    """The QUALITY_LEVELS entry nearest a stored bitrate (0.6.6 offered 4 to 16 Mbps); halfway
    between two, the higher."""
    try:
        kbps = int(kbps)
    except (TypeError, ValueError):
        kbps = DEFAULTS["video_bitrate_kbps"]
    return min(QUALITY_LEVELS, key=lambda k: (abs(k - kbps), -k))


def deck_home() -> str:
    return getattr(decky, "DECKY_USER_HOME", None) or "/home/deck"


def default_save_dir() -> str:
    return str(Path(deck_home()) / "Videos" / "Better Instant Replay")


def settings_file() -> Path:
    return Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "settings.json"


def child_log_file() -> Path:
    return Path(decky.DECKY_PLUGIN_LOG_DIR) / "capture.log"


def clean_env(extra: dict | None = None) -> dict:
    """Environment for SteamOS binaries.

    Decky's backend runs inside a PyInstaller bundle whose LD_LIBRARY_PATH would
    make system tools load the wrong libraries, so we build a fresh environment.
    """
    env = {}
    for key in ("PATH", "LANG", "LC_ALL"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    path = env.get("PATH", "")
    if "/usr/bin" not in path.split(":"):
        env["PATH"] = "/usr/local/bin:/usr/bin:/bin" + (":" + path if path else "")
    uid = os.getuid()
    run_dir = f"/run/user/{uid if uid != 0 else 1000}"
    env["HOME"] = deck_home()
    env["XDG_RUNTIME_DIR"] = run_dir
    env["XDG_SESSION_TYPE"] = "wayland"
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={run_dir}/bus"
    env["PULSE_SERVER"] = f"unix:{run_dir}/pulse/native"
    if extra:
        env.update(extra)
    return env


async def run_cmd(args: list[str], env: dict, timeout: float = 15.0) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except FileNotFoundError:
        return 127, f"{args[0]}: not found"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "timed out"
    return proc.returncode, (out or b"").decode(errors="replace")


# --------------------------------------------------------------------------- #
# Update check. Decky only reports updates for plugins from its store, so the
# plugin looks for itself: GitHub's "latest release" page redirects to the
# newest tag (…/releases/tag/v0.6.3), and that redirect is all we read. It's the
# normal website, not GitHub's API, so the API's 60-an-hour limit doesn't apply.
# Nothing is ever downloaded or installed: the user pastes LATEST_ZIP_URL into
# Decky's "Install Plugin from URL" themselves.
# --------------------------------------------------------------------------- #

RELEASES_URL = "https://github.com/TheAntVenom/BetterInstantReplay/releases"
LATEST_ZIP_URL = RELEASES_URL + "/latest/download/better-instant-replay.zip"
UPDATE_EVERY = 24 * 3600  # automatic checks
UPDATE_COOLDOWN = 60  # a manual check this soon after the last one reuses its result
TAG_RE = re.compile(r"/releases/tag/v?(\d+\.\d+\.\d+[0-9A-Za-z.\-]*)/?$")


def installed_version() -> str:
    try:
        return json.loads((Path(__file__).resolve().parent / "package.json").read_text())["version"]
    except Exception:
        return str(getattr(decky, "DECKY_PLUGIN_VERSION", "") or "?")


VERSION_PARTS = 6  # parts compared: 1.2.3.4.5.6


def version_key(v: str) -> tuple:
    """Orders versions: 0.6.7-b2 < 0.6.7-c1 < 0.6.7 < 0.6.7.1 < 0.6.10. A test build is
    -<letter><number> (a: alpha, b: beta, c and on: other lines of test builds), ordered by
    letter, then number, and before its release. Any number of parts (from 0.6.7 on; older
    versions read only three, so 0.6.6 sees 0.6.6.1 as itself). Missing parts count as 0, so
    0.6.6 and 0.6.6.0 are equal. Unreadable ones sort lowest."""
    m = re.match(r"v?(\d+(?:\.\d+)+)(?:-(?:(beta)|([a-z]))(\d+))?", (v or "").strip().lower())
    if not m:
        return (-1,)
    nums = [int(x) for x in m.group(1).split(".")][:VERSION_PARTS]
    nums += [0] * (VERSION_PARTS - len(nums))
    if m.group(4) is None:
        return (*nums, 1, 0, 0)  # a release beats its test builds
    letter = "b" if m.group(2) else m.group(3)
    return (*nums, 0, ord(letter), int(m.group(4)))


def tag_from_redirect(url: str) -> str:
    m = TAG_RE.search((url or "").strip())
    return m.group(1) if m else ""


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def safe_filename(name: str) -> str:
    name = re.sub(r"[^\w .\-]", "", name or "", flags=re.UNICODE).strip(" .")
    return name[:60] or "Replay"


async def list_mic_sources() -> tuple[list[dict], str]:
    """([{"name", "label"}], default source name). Monitors of outputs are left out."""
    env = clean_env({"LC_ALL": "C"})  # pactl translates its field names
    rc, out = await run_cmd(["pactl", "list", "sources"], env, timeout=5)
    mics = []
    if rc == 0:
        cur = None
        for line in out.splitlines():
            s = line.strip()
            if line.startswith("Source #"):
                cur = {"name": "", "label": "", "monitor": False}
                mics.append(cur)
            elif cur is None:
                continue
            elif s.startswith("Name:"):
                cur["name"] = s.split(":", 1)[1].strip()
            elif s.startswith("Description:"):
                cur["label"] = s.split(":", 1)[1].strip()
            elif s.startswith("Monitor of Sink:") and s.split(":", 1)[1].strip() not in ("", "n/a"):
                cur["monitor"] = True
        mics = [{"name": m["name"], "label": m["label"] or m["name"]} for m in mics
                if m["name"] and not m["monitor"] and not m["name"].endswith(".monitor")]
    rc, out = await run_cmd(["pactl", "get-default-source"], env, timeout=5)
    default = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
    if default.endswith(".monitor"):
        default = ""
    return mics, default


def removable_mounts() -> list[dict]:
    """Mounted SD cards / USB drives under /run/media."""
    found = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                dev, mnt = parts[0], parts[1].replace("\\040", " ")
                if not mnt.startswith("/run/media/"):
                    continue
                kind = "SD card" if "mmcblk" in dev else "Drive"
                # A card with a name is mounted under it; one without, under its long ID.
                # Show "SD card" or "SD card (NAME)", never the ID (diagnostics shows the path).
                name = Path(mnt).name
                is_id = re.fullmatch(r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}|[0-9A-Fa-f-]{16,}", name) is not None
                found.append({"label": kind if is_id else f"{kind} ({name})", "mount": mnt})
    except Exception:
        logger.exception("Could not read /proc/mounts")
    # Two unnamed cards / drives: number them so they can be told apart.
    for lab in {m["label"] for m in found}:
        same = [m for m in found if m["label"] == lab]
        if len(same) > 1:
            for n, m in enumerate(same, 1):
                m["label"] = f"{lab} {n}"
    return found


# --------------------------------------------------------------------------- #
# Capture engines
# --------------------------------------------------------------------------- #

AAC_ENCODERS = ["avenc_aac", "fdkaacenc", "voaacenc", "faac"]


def legacy_lib_dirs() -> list[Path]:
    """GStreamer libraries bundled by an old Decky Recorder install, if any."""
    out = []
    plugins_dir = Path(getattr(decky, "DECKY_HOME", str(Path(deck_home()) / "homebrew"))) / "plugins"
    try:
        for p in plugins_dir.iterdir():
            for sub in ("bin", "backend/out"):
                d = p / sub
                if (d / "gstreamer-1.0").is_dir():
                    out.append(d)
    except Exception:
        pass
    return out


class Engine:
    """One way of running the capture pipeline."""

    def __init__(self, name: str, env: dict, postproc: str, encoders: list[str], kind: str = "gst"):
        self.kind = kind  # "gst": all-GStreamer pipeline, "ffmpeg": GStreamer capture piped into ffmpeg
        self.name = name
        self.env = env
        self.postproc = postproc
        self.encoders = encoders  # candidate encoder strings, best first
        self.audio_encoder: str | None = None  # gst fragment, e.g. "avenc_aac bitrate=160000"
        self.audio_codec: str | None = None  # "aac" / "opus"


def encoder_variants(element: str, kbps: int) -> list[str]:
    if element in ("vah264enc", "vah264lpenc"):
        return [
            f"{element} bitrate={kbps} key-int-max=60 rate-control=cbr",
            f"{element} bitrate={kbps} key-int-max=60",
            f"{element}",
        ]
    if element == "vaapih264enc":
        return [
            f"vaapih264enc bitrate={kbps} keyframe-period=60 rate-control=cbr",
            f"vaapih264enc bitrate={kbps} keyframe-period=60",
            "vaapih264enc",
        ]
    return [element]


# --------------------------------------------------------------------------- #
# Capture components downloaded from Valve's SteamOS package server
# --------------------------------------------------------------------------- #
#
# If SteamOS lacks some GStreamer pieces, we fetch a complete, self-consistent
# GStreamer stack from the same repositories the Deck itself uses (read from
# /etc/pacman.conf), unpack it into the plugin's data folder and run it from
# there. Nothing is installed system-wide and no root is needed.

GST_STACK = [
    "gstreamer",
    "gst-plugins-base-libs",
    "gst-plugins-base",
    "gst-plugins-good",
    "gst-plugins-bad-libs",
    "gst-plugins-bad",
    "gst-libav",
    "gst-plugin-pipewire",
]


def components_dir() -> Path:
    return Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "gst"


def components_env(root: Path) -> dict:
    lib = root / "usr" / "lib"
    try:
        mode = json.loads((root / "manifest.json").read_text()).get("mode", "full")
    except Exception:
        mode = "full"
    if mode == "fillin":
        # Same GStreamer version as SteamOS: just add our plugins to the search path.
        return clean_env({
            "GST_PLUGIN_PATH": str(lib / "gstreamer-1.0"),
            "LD_LIBRARY_PATH": str(lib),
            "GST_REGISTRY": str(root / "registry.bin"),
        })
    return clean_env({
        "PATH": f"{root / 'usr' / 'bin'}:/usr/local/bin:/usr/bin:/bin",
        "LD_LIBRARY_PATH": str(lib),
        "GST_PLUGIN_SYSTEM_PATH": str(lib / "gstreamer-1.0"),
        "GST_PLUGIN_SCANNER": str(lib / "gstreamer-1.0" / "gst-plugin-scanner"),
        "GST_REGISTRY": str(root / "registry.bin"),
    })


def components_ready(root: Path) -> bool:
    try:
        mode = json.loads((root / "manifest.json").read_text()).get("mode", "full")
    except Exception:
        return False
    return mode == "fillin" or (root / "usr" / "bin" / "gst-launch-1.0").exists()


def installed_packages() -> dict[str, str]:
    """{name: version} from pacman's local database (readable without root)."""
    out = {}
    for desc in Path(PACMAN_LOCAL).glob("*/desc"):
        try:
            lines = desc.read_text(encoding="utf-8", errors="replace").splitlines()
            name = lines[lines.index("%NAME%") + 1]
            ver = lines[lines.index("%VERSION%") + 1]
            out[name] = ver
        except Exception:
            pass
    return out


def upstream_minor(version: str) -> str:
    """'1:1.28.5-2' -> '1.28'"""
    v = version.split(":", 1)[-1].split("-", 1)[0]
    return ".".join(v.split(".")[:2])


PACMAN_CONF = "/etc/pacman.conf"
PACMAN_LOCAL = "/var/lib/pacman/local"


def pacman_repos() -> list[tuple[str, list[str]]]:
    """[(repo, [server urls])] from the Deck's own pacman.conf, in priority order."""
    def read(path: str) -> list[str]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read().splitlines()
        except Exception:
            return []

    repos: list[tuple[str, list[str]]] = []
    current = None
    for raw in read(PACMAN_CONF):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1]
            current = None if name == "options" else (name, [])
            if current:
                repos.append(current)
            continue
        if not current or "=" not in line:
            continue
        key, val = (s.strip() for s in line.split("=", 1))
        if key == "Server":
            current[1].append(val)
        elif key == "Include":
            for inc in read(val):
                inc = inc.split("#", 1)[0].strip()
                if inc.startswith("Server") and "=" in inc:
                    current[1].append(inc.split("=", 1)[1].strip())
    out = []
    for name, servers in repos:
        urls = [s.replace("$repo", name).replace("$arch", "x86_64") for s in servers]
        if urls:
            out.append((name, urls))
    return out


async def curl(url: str, dest: Path, timeout: float = 300) -> bool:
    rc, out = await run_cmd(
        ["curl", "-fsSL", "--retry", "2", "--connect-timeout", "15", "-o", str(dest), url],
        clean_env(), timeout=timeout,
    )
    if rc != 0:
        logger.warning(f"download failed {url}: {out.strip()}")
    return rc == 0 and dest.exists() and dest.stat().st_size > 0


async def untar(archive: Path, dest: Path, members: list[str] | None = None) -> bool:
    dest.mkdir(parents=True, exist_ok=True)
    for tool in (["bsdtar"], ["tar", "--wildcards"]):
        rc, out = await run_cmd(tool + ["-xf", str(archive), "-C", str(dest)] + (members or []),
                                clean_env(), timeout=300)
        if rc == 0:
            return True
        logger.warning(f"{tool[0]} failed on {archive.name}: {out.strip()[-300:]}")
    return False


def parse_repo_db(db_dir: Path) -> dict[str, dict]:
    """Read the 'desc' files of an extracted pacman repo database."""
    pkgs = {}
    for desc in db_dir.glob("*/desc"):
        fields, key = {}, None
        for line in desc.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("%") and line.endswith("%"):
                key = line.strip("%")
                fields[key] = []
            elif line and key:
                fields[key].append(line)
        if "NAME" in fields and "FILENAME" in fields:
            pkgs[fields["NAME"][0]] = {
                "filename": fields["FILENAME"][0],
                "version": fields.get("VERSION", ["?"])[0],
                "sha256": (fields.get("SHA256SUM") or [""])[0],
            }
    return pkgs


async def download_components(progress) -> tuple[bool, str]:
    """Fetch GST_STACK from the Deck's repos into components_dir(). Returns (ok, message)."""
    import hashlib
    import shutil

    repos = pacman_repos()
    if not repos:
        return False, "Could not read /etc/pacman.conf"
    work = Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "download"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    # 1. Find which repo has each package (first repo wins, like pacman).
    found: dict[str, tuple[dict, list[str]]] = {}
    for i, (repo, urls) in enumerate(repos):
        if all(p in found for p in GST_STACK):
            break
        await progress(f"Reading package list ({repo})…")
        db = work / f"{repo}.db"
        ok = False
        for base in urls:
            if await curl(f"{base}/{repo}.db", db, timeout=120):
                ok = True
                break
        if not ok:
            continue
        db_dir = work / f"db-{i}"
        if not await untar(db, db_dir):
            continue
        for name, info in parse_repo_db(db_dir).items():
            if name in GST_STACK and name not in found:
                found[name] = (info, urls)
    # Prefer "fill-in": only fetch the gst packages SteamOS doesn't have, if they're
    # the same GStreamer release as the installed core. Otherwise fetch the whole stack.
    installed = installed_packages()
    core = installed.get("gstreamer")
    wanted = [p for p in GST_STACK if p not in installed]
    mode = "fillin"
    if not core or not wanted or any(
            p in found and upstream_minor(found[p][0]["version"]) != upstream_minor(core) for p in wanted):
        mode, wanted = "full", list(GST_STACK)
    logger.info(f"download mode={mode} core={core} wanted={wanted}")
    missing = [p for p in wanted if p not in found]
    if missing:
        return False, f"Packages not found on the SteamOS server: {', '.join(missing)}"

    # 2. Download, verify and unpack into a fresh folder, then swap it in.
    stage = Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "gst-new"
    shutil.rmtree(stage, ignore_errors=True)
    manifest = {"mode": mode, "packages": {}}
    for n, name in enumerate(wanted, 1):
        info, urls = found[name]
        await progress(f"Downloading {name} ({n}/{len(wanted)})…")
        pkg = work / info["filename"]
        ok = False
        for base in urls[:3]:
            if await curl(f"{base}/{info['filename']}", pkg):
                ok = True
                break
        if not ok:
            return False, f"Download failed: {info['filename']}"
        if info["sha256"]:
            digest = hashlib.sha256(pkg.read_bytes()).hexdigest()
            if digest != info["sha256"]:
                return False, f"Checksum mismatch for {info['filename']}"
        if not await untar(pkg, stage, ["usr/lib/*"] + (["usr/bin/gst-*"] if name == "gstreamer" else [])):
            return False, f"Could not unpack {info['filename']}"
        manifest["packages"][name] = info["version"]
        pkg.unlink()
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    old = components_dir()
    shutil.rmtree(old, ignore_errors=True)
    stage.rename(old)
    shutil.rmtree(work, ignore_errors=True)
    pk = manifest["packages"]
    return True, "Installed " + ", ".join(f"{k} {v}" for k, v in pk.items())


# --------------------------------------------------------------------------- #
# Button reader: the Deck's built-in controller, read straight from hidraw
# --------------------------------------------------------------------------- #
#
# Steam removed SteamClient.Input.RegisterForControllerStateChanges, and the
# replacement only reports buttons while Steam's own UI has focus. Linux lets
# several programs read a hidraw device at once, so we read the controller's
# state reports ourselves (as the deck user, via SteamOS's uaccess rule).
# Report layout (from the kernel's hid-steam driver): byte 2 == 0x09 is a Deck
# state report, bytes 8..15 are the button bits, the same numbering Steam uses.

DECK_VENDOR = 0x28DE
DECK_PRODUCTS = {0x1205}  # Steam Deck (LCD and OLED) built-in controller

# The buttons a combo can use, by bit (stick and trackpad touches left out: resting a thumb
# would count as a press).
BUTTON_NAMES = {
    0: "R2", 1: "L2", 2: "R1", 3: "L1", 4: "Y", 5: "B", 6: "X", 7: "A",
    8: "D-pad up", 9: "D-pad right", 10: "D-pad left", 11: "D-pad down",
    12: "View (⧉)", 13: "Steam", 14: "Start (☰)", 15: "L5", 16: "R5",
    17: "Left trackpad click", 18: "Right trackpad click", 22: "L3", 26: "R3",
    41: "L4", 42: "R4", 50: "Quick Access",
}
STEAM_BIT = 13
BACK_BITS = {15, 16, 41, 42}
DEFAULT_COMBO = [13, 0]
# 0.6.6 stored a combo by name.
OLD_COMBOS = {"steam_r2": [13, 0], "steam_r1": [13, 2], "steam_l1": [13, 3], "steam_start": [13, 14],
              "l5_r5": [15, 16], "l4_r4": [41, 42]}
# Steam chords a combo can't use, and ones it may use with a note (Steam does them too).
STEAM_CHORD_BLOCKED = {14: "opens a Steam menu", 5: "force-quits the game when held", 6: "opens the on-screen keyboard"}
STEAM_CHORD_ALSO = {2: "also takes a screenshot", 3: "also zooms in (the magnifier) while you hold it",
                    9: "also presses Enter", 11: "also presses Tab", 10: "also presses Esc"}


def combo_order(bits) -> list[int]:
    """Steam first, then by bit."""
    return sorted(set(bits), key=lambda b: (b != STEAM_BIT, b))


def combo_name(bits) -> str:
    return " + ".join(BUTTON_NAMES.get(b, f"button {b}") for b in combo_order(bits))


def combo_check(bits) -> tuple[str | None, str | None]:
    """(why the combo can't be used, or None; a note about it, or None)."""
    bits = combo_order(bits)
    if len(bits) != 2:
        return "Use exactly two buttons, held at the same time.", None
    if any(b not in BUTTON_NAMES for b in bits):
        return "That button can't be used.", None
    if 50 in bits:
        return "Quick Access opens Steam's menu, so it can't be part of the combo.", None
    if bits[0] == STEAM_BIT:
        other = bits[1]
        if other in STEAM_CHORD_BLOCKED:
            return f"{combo_name(bits)} {STEAM_CHORD_BLOCKED[other]}, so it can't be used.", None
        return None, (f"Steam {STEAM_CHORD_ALSO[other]}." if other in STEAM_CHORD_ALSO else None)
    if set(bits) <= BACK_BITS:
        return None, None
    return None, "The game sees these presses too."


def combo_bits(v) -> list[int]:
    """The stored combo as bits: 0.6.6's names carried over; anything unusable gives the default."""
    if isinstance(v, str):
        v = OLD_COMBOS.get(v, DEFAULT_COMBO)
    try:
        bits = combo_order(int(b) for b in v)
    except (TypeError, ValueError):
        return list(DEFAULT_COMBO)
    return bits if combo_check(bits)[0] is None else list(DEFAULT_COMBO)


def find_deck_hidraw() -> list[str]:
    out = []
    for d in sorted(Path("/sys/class/hidraw").glob("hidraw*")):
        try:
            uevent = (d / "device" / "uevent").read_text()
        except Exception:
            continue
        m = re.search(r"HID_ID=[0-9A-Fa-f]+:0*([0-9A-Fa-f]{1,4}):0*([0-9A-Fa-f]{1,4})", uevent)
        if m and int(m.group(1), 16) == DECK_VENDOR and int(m.group(2), 16) in DECK_PRODUCTS:
            out.append(f"/dev/{d.name}")
    return out


class ButtonReader:
    def __init__(self, on_buttons):
        self.on_buttons = on_buttons  # called with the 64-bit button mask on every change
        self.fds: dict[str, int] = {}
        self.buttons = 0
        self.active: str | None = None
        self.errors: list[str] = []
        self.reports = 0

    def scan(self):
        loop = asyncio.get_event_loop()
        self.errors = []
        paths = find_deck_hidraw()
        for path in paths:
            if path in self.fds:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as e:
                self.errors.append(f"{path}: {e.strerror}")
                continue
            self.fds[path] = fd
            loop.add_reader(fd, self._read, path, fd)
        if not paths:
            self.errors.append("Steam Deck controller not found in /sys/class/hidraw")

    def _read(self, path: str, fd: int):
        try:
            data = os.read(fd, 64)
        except BlockingIOError:
            return
        except OSError:
            self._close(path)
            return
        if not data:
            self._close(path)
            return
        if len(data) >= 16 and data[2] == 0x09:
            self.reports += 1
            self.active = path
            b = int.from_bytes(data[8:16], "little")
            if b != self.buttons:
                self.buttons = b
                try:
                    self.on_buttons(b)
                except Exception:
                    logger.exception("button handler")

    def _close(self, path: str):
        fd = self.fds.pop(path, None)
        if fd is not None:
            try:
                asyncio.get_event_loop().remove_reader(fd)
            except Exception:
                pass
            try:
                os.close(fd)
            except Exception:
                pass
        if self.active == path:
            self.active = None

    def close(self):
        for path in list(self.fds):
            self._close(path)

    def describe(self) -> str:
        if self.active:
            return f"OK ({self.active}, {self.reports} reports)"
        if self.fds:
            return f"opened {', '.join(self.fds)} but no controller reports yet"
        return "NOT WORKING: " + ("; ".join(self.errors) or "not started")


# --------------------------------------------------------------------------- #
# Clip server: lets the Clips page play saved clips
# --------------------------------------------------------------------------- #
#
# A tiny HTTP server on 127.0.0.1 (random port, random token in every URL) that
# serves clip files with Range support (seeking), JPEG thumbnails, and single
# audio tracks for the player's Game / Mic switch. It only serves .mp4 files
# inside the clip folders. Runs in its own thread so a slow SD card or ffmpeg
# never blocks the plugin's event loop.

FAVORITES = "Favorites"  # subfolder of each clip folder
RECYCLE = "Recycle Bin"  # subfolder of each clip folder; only clips in it can be deleted


def cache_dir(kind: str) -> Path:
    d = Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "cache" / kind
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_key(path: Path) -> str:
    st = path.stat()
    return hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:20]


def drop_cached(path: Path):
    """Forget thumbnails / audio tracks made for this clip (any version of it)."""
    tag = hashlib.sha1(str(path).encode()).hexdigest()[:12]
    for kind in ("thumbs", "audio"):
        for f in cache_dir(kind).glob(f"{tag}-*"):
            try:
                f.unlink()
            except Exception:
                pass


CACHE_UNUSED_DAYS = 30  # cache files of clips we can't see are deleted after this long unused
TIDY_EVERY = 600  # seconds between tidy-ups (they run after the Clips page lists clips)


def cached_name(path: Path, ext: str) -> str:
    # Prefix with a hash of the path alone so drop_cached can find every version.
    return f"{hashlib.sha1(str(path).encode()).hexdigest()[:12]}-{cache_key(path)}{ext}"


class ClipServer:
    def __init__(self, allowed_roots, thumb_time=lambda clip: None):
        self.allowed_roots = allowed_roots  # callable -> list[Path]
        self.thumb_time = thumb_time  # callable(clip) -> chosen thumbnail time in seconds, or None
        self.token = secrets.token_urlsafe(16)
        self.httpd: http.server.ThreadingHTTPServer | None = None
        self.gen_lock = threading.Semaphore(2)  # at most two ffmpeg jobs at once
        self.port = 0

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}/{self.token}"

    def start(self):
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                try:
                    server.handle(self)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception:
                    logger.exception("clip server")
                    try:
                        self.send_error(500)
                    except Exception:
                        pass

            do_HEAD = do_GET

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, name="clip-server", daemon=True).start()
        logger.info(f"Clip server on 127.0.0.1:{self.port}")

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    def resolve(self, p: str) -> Path | None:
        """The clip at p, only if it's an .mp4 inside one of the clip folders."""
        if not p or not p.lower().endswith(".mp4"):
            return None
        real = os.path.realpath(p)
        for root in self.allowed_roots():
            r = os.path.realpath(str(root))
            try:
                if os.path.commonpath([real, r]) == r and os.path.isfile(real):
                    return Path(real)
            except ValueError:
                continue
        return None

    def handle(self, req):
        url = urllib.parse.urlsplit(req.path)
        parts = url.path.strip("/").split("/")
        if len(parts) != 2 or not secrets.compare_digest(parts[0], self.token):
            return req.send_error(404)
        q = urllib.parse.parse_qs(url.query)
        clip = self.resolve((q.get("p") or [""])[0])
        if not clip:
            return req.send_error(404)
        what = parts[1]
        if what == "clip":
            return self.send_file(req, clip, "video/mp4")
        if what == "thumb":
            out = self.make_thumb(clip)
            return self.send_file(req, out, "image/jpeg") if out else req.send_error(404)
        if what == "audio":
            try:
                track = int((q.get("t") or ["1"])[0])
            except ValueError:
                return req.send_error(400)
            out = self.make_audio(clip, track)
            return self.send_file(req, out, "audio/mp4") if out else req.send_error(404)
        return req.send_error(404)

    def ffmpeg(self, args: list[str], out: Path, timeout: float) -> Path | None:
        if out.exists() and out.stat().st_size > 0:
            try:
                os.utime(out)  # last used: the cache tidy-up keeps what's still in use
            except OSError:
                pass
            return out
        tmp = out.with_name(out.stem + ".part" + out.suffix)
        with self.gen_lock:
            if out.exists() and out.stat().st_size > 0:
                return out
            try:
                r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"] + args + [str(tmp)],
                                   env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   timeout=timeout)
            except Exception as e:
                logger.warning(f"ffmpeg for {out.name} failed: {e}")
                return None
            if r.returncode != 0 or not tmp.exists():
                logger.warning(f"ffmpeg for {out.name} failed: {r.stdout.decode(errors='replace')[-300:]}")
                try:
                    tmp.unlink()
                except Exception:
                    pass
                return None
            os.replace(tmp, out)
            return out

    def make_thumb(self, clip: Path) -> Path | None:
        t = self.thumb_time(clip)
        if t is not None:  # a frame picked in the Edit pane
            out = cache_dir("thumbs") / cached_name(clip, f".t{t:.2f}.jpg")
            made = self.ffmpeg(["-ss", f"{t:.3f}", "-i", str(clip), "-frames:v", "1",
                                "-vf", "scale=384:-2", "-q:v", "5", "-update", "1"], out, 30)
            if made:
                return made
        out = cache_dir("thumbs") / cached_name(clip, ".jpg")
        made = self.ffmpeg(["-ss", "1", "-i", str(clip), "-frames:v", "1",
                            "-vf", "scale=384:-2", "-q:v", "5", "-update", "1"], out, 30)
        # Clips shorter than a second: take the first frame instead.
        return made or self.ffmpeg(["-i", str(clip), "-frames:v", "1", "-vf", "scale=384:-2", "-q:v", "5", "-update", "1"], out, 30)

    def make_audio(self, clip: Path, track: int) -> Path | None:
        out = cache_dir("audio") / cached_name(clip, f".a{track}.m4a")
        return self.ffmpeg(["-i", str(clip), "-map", f"0:a:{track}", "-c", "copy", "-vn", "-f", "mp4"], out, 120)

    @staticmethod
    def send_file(req, path: Path, ctype: str, headers: dict | None = None, on_chunk=None):
        """Send a file, honouring Range. on_chunk(start, sent_so_far) runs after each chunk;
        if it returns False the transfer stops (the share was closed)."""
        size = path.stat().st_size
        start, end = 0, size - 1
        rng = req.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
        partial = bool(m and (m.group(1) or m.group(2)))
        if partial:
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:  # "bytes=-N": the last N bytes
                start = max(0, size - int(m.group(2)))
            if start >= size or start > end:
                req.send_response(416)
                req.send_header("Content-Range", f"bytes */{size}")
                req.end_headers()
                return
        length = end - start + 1
        req.send_response(206 if partial else 200)
        req.send_header("Content-Type", ctype)
        req.send_header("Accept-Ranges", "bytes")
        req.send_header("Content-Length", str(length))
        req.send_header("Cache-Control", "no-store")
        if partial:
            req.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        for k, val in (headers or {}).items():
            req.send_header(k, val)
        req.end_headers()
        if req.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                req.wfile.write(chunk)
                left -= len(chunk)
                if on_chunk and on_chunk(start, length - left) is False:
                    break


# --------------------------------------------------------------------------- #
# QR codes, for sharing a clip to a phone
# --------------------------------------------------------------------------- #
# A small QR encoder (ISO/IEC 18004): byte mode, error correction level M, versions 1-6,
# so up to 106 bytes, plenty for a link like http://192.168.1.20:41234/<token>/.

QR_M_BLOCKS = {  # version: (blocks, data codewords per block, error correction codewords per block)
    1: (1, 16, 10), 2: (1, 28, 16), 3: (1, 44, 26), 4: (2, 32, 18), 5: (2, 43, 24), 6: (4, 27, 16),
}
QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34]}
QR_MASKS = [
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
]

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i], _GF_LOG[_x] = _x, _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def qr_rs_ecc(data: list[int], n: int) -> list[int]:
    """Reed-Solomon error correction codewords for one block."""
    gen = [1]  # highest power first
    for i in range(n):
        nxt = [0] * (len(gen) + 1)
        for j, c in enumerate(gen):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, _GF_EXP[i])
        gen = nxt
    rem = [0] * n
    for d in data:
        f = d ^ rem[0]
        rem = rem[1:] + [0]
        for j in range(n):
            rem[j] ^= _gf_mul(gen[j + 1], f)
    return rem


def qr_format_bits(mask: int) -> int:
    """The 15 format bits for level M (00) and this mask."""
    data = mask  # level M is 00
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def qr_codewords(data: bytes) -> tuple[int, list[int]]:
    """(version, final interleaved codewords) for data in byte mode at level M."""
    for ver, (nb, dc, ec) in QR_M_BLOCKS.items():
        if len(data) <= nb * dc - 2:
            break
    else:
        raise ValueError(f"too long for a QR code here ({len(data)} bytes)")
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(7, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    cap = nb * dc * 8
    bits += [0] * min(4, cap - len(bits))  # terminator
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < nb * dc:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    blocks = [words[i * dc:(i + 1) * dc] for i in range(nb)]
    eccs = [qr_rs_ecc(b, ec) for b in blocks]
    return ver, [b[i] for i in range(dc) for b in blocks] + [e[i] for i in range(ec) for e in eccs]


def qr_function_map(ver: int) -> tuple[list[list[bool]], list[list[bool]]]:
    """(modules, is_function) with finders, timing, alignment and the dark module drawn,
    and the format areas reserved (drawn by qr_draw_format)."""
    size = 17 + 4 * ver
    m = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def put(x, y, dark):
        m[y][x], fn[y][x] = dark, True

    for i in range(size):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    put(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    al = QR_ALIGN[ver]
    last = len(al) - 1
    for i, ax in enumerate(al):
        for j, ay in enumerate(al):
            if (i, j) in ((0, 0), (0, last), (last, 0)):
                continue  # these would sit on the finder patterns
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    put(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)
    qr_draw_format(m, fn, 0)
    return m, fn


def qr_draw_format(m, fn, mask: int):
    size = len(m)
    bits = qr_format_bits(mask)

    def put(x, y, i):
        m[y][x], fn[y][x] = (bits >> i) & 1 == 1, True

    for i in range(6):
        put(8, i, i)
    put(8, 7, 6)
    put(8, 8, 7)
    put(7, 8, 8)
    for i in range(9, 15):
        put(14 - i, 8, i)
    for i in range(8):
        put(size - 1 - i, 8, i)
    for i in range(8, 15):
        put(8, size - 15 + i, i)
    m[size - 8][8], fn[size - 8][8] = True, True  # the dark module


def qr_zigzag(size: int, fn) -> list[tuple[int, int]]:
    """Data module positions (x, y) in placement order."""
    out = []
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5  # skip the vertical timing column
        upward = ((right + 1) & 2) == 0
        for vert in range(size):
            y = size - 1 - vert if upward else vert
            for j in range(2):
                x = right - j
                if not fn[y][x]:
                    out.append((x, y))
        right -= 2
    return out


def _qr_penalty(m) -> int:
    size = len(m)
    score = 0
    lines = [row for row in m] + [[m[y][x] for y in range(size)] for x in range(size)]
    finder = [True, False, True, True, True, False, True]
    for line in lines:
        run = 1
        for i in range(1, size + 1):
            if i < size and line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + run - 5
                run = 1
        for i in range(size - 6):
            if line[i:i + 7] == finder:
                before = line[max(0, i - 4):i]
                after = line[i + 7:i + 11]
                if (len(before) == 4 and not any(before)) or (len(after) == 4 and not any(after)) \
                        or i < 4 or i + 11 > size:
                    score += 40
    for y in range(size - 1):
        for x in range(size - 1):
            if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                score += 3
    dark = sum(sum(row) for row in m)
    score += 10 * (abs(dark * 100 // (size * size) - 50) // 5)
    return score


def qr_matrix(text: str) -> list[list[bool]]:
    """The QR code for text, as rows of booleans (True = dark), without the quiet zone."""
    ver, words = qr_codewords(text.encode("utf-8"))
    best = None
    for mask in range(8):
        m, fn = qr_function_map(ver)
        size = len(m)
        cells = qr_zigzag(size, fn)
        for i, (x, y) in enumerate(cells):
            bit = (words[i >> 3] >> (7 - (i & 7))) & 1 == 1 if i < len(words) * 8 else False
            m[y][x] = bit != QR_MASKS[mask](x, y)
        qr_draw_format(m, fn, mask)
        score = _qr_penalty(m)
        if best is None or score < best[0]:
            best = (score, m)
    return best[1]


# --------------------------------------------------------------------------- #
# Sharing a clip to a phone on the same network
# --------------------------------------------------------------------------- #

def lan_address() -> str | None:
    """The Deck's address on its network (the one its default route uses), or None when
    it isn't connected. A UDP connect only looks up the route: nothing is sent."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # TEST-NET-1: never reached, only routed
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if not ip or ip.startswith("127.") or ip == "0.0.0.0" else ip


SHARE_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name}</title>
<style>
body {{ margin: 0; background: #0e141b; color: #dcdedf; font: 16px/1.4 system-ui, -apple-system, sans-serif; }}
main {{ max-width: 720px; margin: 0 auto; padding: 20px; }}
h1 {{ font-size: 18px; margin: 0 0 4px; word-break: break-word; }}
p {{ margin: 0 0 16px; color: #8b929a; font-size: 14px; }}
video, img {{ display: block; width: 100%; border-radius: 8px; background: #000; }}
p.hint {{ margin: 12px 0 0; }}
a.dl {{ display: block; margin-top: 16px; padding: 14px; border-radius: 8px; background: #1a9fff;
  color: #fff; text-align: center; font-weight: 600; text-decoration: none; }}
a.dl.off {{ opacity: 0.4; pointer-events: none; }}
#gone {{ display: none; margin-top: 16px; padding: 10px 12px; border-radius: 6px; background: #3a2a14; color: #f0c674; font-size: 14px; }}
footer {{ margin-top: 20px; color: #5d6670; font-size: 12px; text-align: center; }}
</style></head>
<body><main>
<h1>{name}</h1>
<p>{size}</p>
{media}
<a class="dl" id="dl" href="/{token}/download/{quoted}" download="{name}">Download</a>
<p class="hint">{hint}</p>
<div id="gone" data-lost="Can't reach the Deck. Sharing may have stopped, or the WiFi dropped. If sharing stopped, press Share on the Deck again for a new link." data-unstable="The connection to the Deck is unstable, so the download may fail. If it does, try again."></div>
<footer>Shared from a Steam Deck with Better Instant Replay. The link stops working when sharing ends.</footer>
</main>
<script src="/{token}/live.js"></script>
</body></html>
"""

# The diagnostics report, shared the same way: one block per section, plus Copy all and a
# text-file download. The copy script is a file of its own (the page's security policy
# allows no inline script).
REPORT_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Better Instant Replay diagnostics</title>
<style>
body {{ margin: 0; background: #0e141b; color: #dcdedf; font: 16px/1.4 system-ui, -apple-system, sans-serif; }}
main {{ max-width: 900px; margin: 0 auto; padding: 20px; }}
h1 {{ font-size: 18px; margin: 0 0 4px; }}
p {{ margin: 0 0 16px; color: #8b929a; font-size: 14px; }}
.bar {{ display: flex; gap: 10px; margin-bottom: 16px; }}
.bar > * {{ flex: 1; padding: 12px; border: 0; border-radius: 8px; background: #1a9fff; color: #fff;
  font: 600 16px system-ui, -apple-system, sans-serif; text-align: center; text-decoration: none; cursor: pointer; }}
.bar > a {{ background: #3d4450; }}
.bar > a.off {{ opacity: 0.4; pointer-events: none; }}
#gone {{ display: none; margin-bottom: 16px; padding: 10px 12px; border-radius: 6px; background: #3a2a14; color: #f0c674; font-size: 14px; }}
section {{ background: #1b1f26; border-radius: 6px; padding: 10px 12px; margin-bottom: 10px; }}
h2 {{ font-size: 14px; margin: 0 0 6px; }}
pre {{ margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 12px; line-height: 1.4; }}
textarea {{ position: fixed; left: -9999px; top: 0; }}
footer {{ margin-top: 20px; color: #5d6670; font-size: 12px; text-align: center; }}
</style></head>
<body><main>
<h1>Better Instant Replay diagnostics</h1>
<p>{when}</p>
<div class="bar"><button id="copy" type="button">Copy all</button><a id="dl" href="/{token}/download/{file}" download="{file}">Download .txt</a></div>
<div id="gone" data-lost="Can't reach the Deck. Sharing may have stopped, or the WiFi dropped. Copy all still works: the report is already on this page." data-unstable="The connection to the Deck is unstable, so the download may fail. Copy all always works."></div>
{sections}
<textarea id="all" readonly aria-hidden="true" tabindex="-1">{text}</textarea>
<footer>Shared from a Steam Deck with Better Instant Replay. The link stops working when sharing ends.</footer>
</main>
<script src="/{token}/live.js"></script>
<script src="/{token}/copy.js"></script>
</body></html>
"""

# Both share pages: every few seconds, ask the Deck whether sharing is still on. Once it's
# off, grey out the download and show the page's own "sharing has stopped" note.
LIVE_SCRIPT = """(function () {
  var dl = document.getElementById("dl"), gone = document.getElementById("gone");
  var href = dl.getAttribute("href"), alive = href.split("/download/")[0] + "/alive";
  var down = false;
  // The Deck didn't answer: grey out the download. Sharing may have ended or the WiFi
  // dropped; the page can't tell which, so it keeps asking and undoes this if it answers.
  function lost() {
    if (down) return;
    down = true;
    dl.classList.add("off");
    dl.removeAttribute("href");
    gone.textContent = gone.getAttribute("data-lost");
    gone.style.display = "block";
  }
  function back() {
    if (!down) return;
    down = false;
    dl.classList.remove("off");
    dl.setAttribute("href", href);
    gone.textContent = gone.getAttribute("data-unstable");  // stays up: it dropped once
  }
  function check() {
    fetch(alive, { cache: "no-store" }).then(function (r) { if (r.ok) back(); else lost(); }, lost);
  }
  // Checked every 3 s and whenever the page comes back into view (a phone that was locked).
  setInterval(check, 3000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) check(); });
})();
"""

# Copy all: the clipboard API only works on https pages, and this page is plain http on the
# home network, so fall back to selecting the hidden text and the browser's copy command.
REPORT_SCRIPT = """(function () {
  var btn = document.getElementById("copy"), all = document.getElementById("all");
  function done(ok) {
    btn.textContent = ok ? "Copied" : "Couldn't copy: select the text instead";
    setTimeout(function () { btn.textContent = "Copy all"; }, 2500);
  }
  function fallback() {
    try {
      all.focus();
      all.select();
      all.setSelectionRange(0, all.value.length);
      var ok = document.execCommand("copy");
      all.blur();
      done(ok);
    } catch (e) { done(false); }
  }
  btn.addEventListener("click", function () {
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(all.value).then(function () { done(true); }, fallback);
    } else {
      fallback();
    }
  });
})();
"""


# The share link's code: short, so the link is easy to read off the screen and type, but still
# random, so finding the port alone (a network scan) isn't enough. 7 characters of lowercase
# letters and digits, minus the look-alikes l, o, 0 and 1: 32^7, about 34 billion codes, for a
# link that only works on the Deck's own network while the Share pop-up is open.
SHARE_CODE_LETTERS = "abcdefghijkmnpqrstuvwxyz23456789"
SHARE_CODE_LEN = 7


def screenshot_dir() -> Path:
    """Where the screenshot being shared is kept (only while it's shared, or until the next)."""
    return Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "screenshots"


def share_code() -> str:
    return "".join(secrets.choice(SHARE_CODE_LETTERS) for _ in range(SHARE_CODE_LEN))


# Upload to your own server (SFTP)

# Changing where or as whom we connect means the trusted server fingerprint no longer applies.
UPLOAD_IDENTITY_KEYS = {"upload_host", "upload_port", "upload_user"}


def retry_every(v) -> int:
    """The server-back check interval, clamped to 15-3600 s (60 if not a number)."""
    try:
        return min(3600, max(15, int(v)))
    except (TypeError, ValueError, OverflowError):
        return 60


def upload_game(stem: str) -> str:
    """The game part of '<game> YYYY-MM-DD HH-MM-SS (<len>)', or 'Other' for any other name."""
    m = re.match(r"^(.+?) \d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2} \([^)]*\)$", stem)
    return m.group(1) if m else "Other"


def remote_folder(settings: dict, game: str) -> str:
    """Where a clip goes on the server. A folder not starting with / is relative to the login's home."""
    raw = settings.get("upload_dir") or ""
    base = raw.rstrip("/")
    if not settings.get("upload_game_folders"):
        return base or ("/" if raw.startswith("/") else "")
    if not base and not raw.startswith("/"):
        return safe_filename(game)
    return f"{base}/{safe_filename(game)}"


def sftp_url(settings: dict, path: str, folder: bool = False) -> str:
    """curl's URL for a server path: each segment percent-encoded, '/~/' for the login's home."""
    segments = [urllib.parse.quote(seg, safe="") for seg in path.split("/") if seg]
    if not path.startswith("/"):
        segments.insert(0, "~")
    url = f"sftp://{settings.get('upload_host', '')}:{settings.get('upload_port', 22)}/" + "/".join(segments)
    return url + "/" if folder and not url.endswith("/") else url


def listing_sizes(text: str) -> dict:
    """name -> size from curl's 'ls -l' style SFTP listing. Names may contain spaces."""
    sizes = {}
    for line in text.splitlines():
        parts = line.split(None, 8)
        if len(parts) < 9 or not parts[4].isdigit() or parts[8] in (".", ".."):
            continue
        sizes[parts[8]] = int(parts[4])
    return sizes


def fingerprint_from_error(text: str) -> str | None:
    """The server's real fingerprint, which curl prints when a pinned one doesn't match."""
    m = re.search(r"Remote (\S+) is not equal to", text or "")
    return m.group(1) if m else None


def free_remote_name(names: set, name: str) -> str:
    """Same rule as Plugin._free_name, against names already on the server."""
    stem, suffix = Path(name).stem, Path(name).suffix
    out, n = name, 2
    while out in names:
        out = f"{stem} ({n}){suffix}"
        n += 1
    return out


def curl_config(settings: dict) -> str:
    """curl -K config text, fed on stdin so the password never reaches a command line."""
    def esc(v):
        return str(v).replace("\\", "\\\\").replace('"', '\\"')
    password = settings.get("upload_password", "") if settings.get("upload_auth") == "password" else ""
    return f'user = "{esc(settings.get("upload_user", ""))}:{esc(password)}"\n'


def upload_key_path(settings: dict, home: str) -> str | None:
    """The chosen key file, else the first of the usual ones in ~/.ssh."""
    if settings.get("upload_key"):
        return settings["upload_key"]
    for name in ("id_ed25519", "id_ecdsa", "id_rsa"):
        p = Path(home) / ".ssh" / name
        if p.exists():
            return str(p)
    return None


def classify_upload_error(rc: int, out: str) -> str:
    """Sort a curl failure into what the queue should do: offline, dropped, auth, identity or failed."""
    low = (out or "").lower()
    if rc == 60 or "mismatch sha256 fingerprint" in low:
        return "identity"
    if rc in (58, 67) or "private key" in low or "passphrase" in low:
        return "auth"
    if rc in (6, 7) or (rc == 28 and "operation timed out" not in low):
        return "offline"  # a timeout before any data moved: no session was established
    if rc in (18, 28, 55, 56):
        return "dropped"
    return "failed"


def upload_error(kind: str, out: str) -> str:
    """Plain-English text for a failure class; 'failed' shows curl's own last line."""
    if kind == "offline":
        return "Can't reach the server."
    if kind == "auth":
        extra = " Use a key without a passphrase." if "passphrase" in (out or "").lower() else ""
        return "The server didn't accept the sign-in." + extra
    if kind == "identity":
        return "The server's identity changed. If you expected this, run Test connection again."
    lines = [l.strip() for l in (out or "").splitlines() if l.strip() and "%" not in l and "#" not in l]
    return lines[-1] if lines else "The upload didn't finish."


async def sftp_curl(settings: dict, args: list, timeout: float, on_progress=None) -> tuple:
    """Run curl against the server at low priority; the sign-in goes in on stdin, not argv.
    Returns (rc, output). on_progress(percent) is fed from curl's progress bar."""
    cmd = ["nice", "-n", "19", "ionice", "-c", "3", "curl", "-S" if on_progress else "-sS", "--connect-timeout", "15",
           "--hostpubsha256", settings.get("upload_fingerprint", "")]
    if on_progress:
        cmd.append("--progress-bar")
    if settings.get("upload_auth") != "password":
        key = upload_key_path(settings, deck_home())
        if not key:
            return 58, "No private key found in ~/.ssh"
        cmd += ["--key", key]
    cmd += ["-K", "-"] + list(args)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=clean_env())
    except FileNotFoundError as e:
        return 127, f"{e.filename or cmd[0]}: not found"
    proc.stdin.write(curl_config(settings).encode())
    try:
        await proc.stdin.drain()
    except ConnectionError:
        pass  # curl already quit; its output says why
    proc.stdin.close()

    async def read() -> bytes:
        if not on_progress:
            return (await proc.communicate())[0] or b""
        buf, last = b"", -1
        while chunk := await proc.stdout.read(256):
            buf += chunk
            # curl pads the figure with a space before it, so a window cut mid-number can't match
            m = re.findall(rb"\s(\d+)(?:\.\d)?%", buf[-24:])
            if m and int(m[-1]) != last:
                last = int(m[-1])
                on_progress(min(last, 100))
        await proc.wait()
        return buf

    try:
        out = await asyncio.wait_for(read(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 28, "curl: (28) Operation timed out"
    except asyncio.CancelledError:
        proc.kill()  # the clip was recycled: stop sending it
        raise
    return proc.returncode, out.decode(errors="replace")


async def sftp_fetch_fingerprint(settings: dict) -> tuple:
    """Connect with a pin that can't match: curl's mismatch error names the server's real key."""
    rc, out = await sftp_curl(dict(settings, upload_fingerprint="A" * 43 + "="),
                              [sftp_url(settings, "/", folder=True)], 30)
    fp = fingerprint_from_error(out)
    if fp:
        return fp, ""
    return None, upload_error(classify_upload_error(rc, out), out)


def _quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def sftp_upload_file(settings: dict, local: Path, folder: str, name: str, replaces: str | None,
                           on_progress=None) -> tuple:
    """Put one file on the server as .<name>.part, check its size in the listing, then rename it
    into place. Returns (outcome, remote_path, error); outcome is 'uploaded' or a failure class."""
    def join(n):
        return folder.rstrip("/") + "/" + n if folder else n

    async def curl(args, timeout, progress=None):
        rc, out = await sftp_curl(settings, args, timeout, progress)
        if rc == 0:
            return None, out
        kind = classify_upload_error(rc, out)
        return (kind, "", upload_error(kind, out)), out

    part, size = join(f".{name}.part"), local.stat().st_size
    fail, _ = await curl(["-T", str(local), "--ftp-create-dirs", sftp_url(settings, part)],
                         60 + size / 20000, on_progress)
    if fail:
        return fail
    fail, listing = await curl([sftp_url(settings, folder, folder=True)], 60)
    if fail:
        return fail
    sizes = listing_sizes(listing)
    folder_url = sftp_url(settings, folder, folder=True)
    if sizes.get(f".{name}.part") != size:
        await curl(["-Q", f"rm {_quote(part)}", folder_url], 60)  # a short copy must not linger
        return "failed", "", "The server's copy is incomplete."
    quotes = []
    if replaces and join(replaces.rsplit("/", 1)[-1]) == replaces:  # earlier clip is in this folder
        final = replaces.rsplit("/", 1)[-1]
        if final in sizes:
            quotes.append(f"rm {_quote(join(final))}")
    else:
        final = free_remote_name(set(sizes), name)
    quotes.append(f"rename {_quote(part)} {_quote(join(final))}")
    fail, _ = await curl([x for q in quotes for x in ("-Q", q)] + [folder_url], 60)
    return fail or ("uploaded", join(final), "")


class ShareServer:
    """Serves one clip to the local network while the Share pop-up is open. Bound to the
    Deck's own network address only, behind a random token, and only that clip: a small
    page (preview + Download) and the file. Open for as long as the Share pop-up is; closed
    when it closes (or stops checking in, see SHARE_POPUP_GONE_SECONDS) or the Deck sleeps. Closing also ends a download that is
    still running."""

    def __init__(self, clip: Path | None, ip: str, report: str | None = None, image: bool = False):
        self.clip = clip  # the clip, or with image=True a screenshot (PNG) taken from one
        self.image = image
        self.ip = ip
        # A report is the diagnostics text, shared as a page instead of a clip.
        self.report = report.encode("utf-8") if report is not None else None
        if self.report is not None:
            self.name = time.strftime("diagnostics %Y-%m-%d %H-%M-%S.txt")
            self.size = len(self.report)
        else:
            self.name = clip.name
            self.size = clip.stat().st_size
        self.token = share_code()
        self.created = time.time()
        self.lock = threading.Lock()
        self.last = time.time()  # last request or chunk sent
        self.seen = time.time()  # last time the Share pop-up asked for the status
        self.transfers = 0  # requests sending data right now
        self.opened = False  # the page was loaded
        self.progress = 0.0  # furthest point a download has reached, 0..1
        self.done = False  # a download reached the end
        self.closed = False
        self.reason = ""  # why it closed
        self.httpd: http.server.ThreadingHTTPServer | None = None
        self.port = 0

    @property
    def media_name(self) -> str:
        return "shot.png" if self.image else "clip.mp4"

    @property
    def url(self) -> str:
        return f"http://{self.ip}:{self.port}/{self.token}"  # no trailing slash: less to type

    def start(self):
        share = self

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 20  # a phone that stops reading (or a Deck that slept) frees the thread

            def log_message(self, *a):
                pass

            def do_GET(self):
                try:
                    share.handle(self)
                except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
                    pass
                except Exception:
                    logger.exception("share server")
                    try:
                        self.send_error(500)
                    except Exception:
                        pass

            do_HEAD = do_GET

        self.httpd = http.server.ThreadingHTTPServer((self.ip, 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, name="share-server", daemon=True).start()
        logger.info(f"Sharing {self.name} on {self.ip}:{self.port}")

    def stop(self, reason: str = "stopped"):
        with self.lock:
            if self.closed:
                return
            self.closed, self.reason = True, reason
        httpd, self.httpd = self.httpd, None
        logger.info(f"Share of {self.name} closed ({reason})")

        def close():
            try:
                if httpd:
                    httpd.shutdown()
                    httpd.server_close()
            except Exception:
                logger.exception("closing the share server")
        threading.Thread(target=close, name="share-close", daemon=True).start()  # never blocks the caller

    def popup_gone(self) -> bool:
        with self.lock:
            return time.time() - self.seen > SHARE_POPUP_GONE_SECONDS

    def status(self) -> dict:
        with self.lock:
            self.seen = time.time()
            if self.closed:
                state = "closed"
            elif self.done:
                state = "done"
            elif self.transfers and self.progress > 0:
                state = "downloading"
            elif self.opened:
                state = "opened"
            else:
                state = "waiting"
            return {"state": state, "progress": round(self.progress, 3), "reason": self.reason}

    def handle(self, req):
        if self.closed:
            return req.send_error(404)
        path = urllib.parse.urlsplit(req.path).path
        parts = path.split("/")
        # "/<code>" and "/<code>/" both open the page (its links are absolute, so either works).
        if len(parts) < 2 or parts[0] != "" or not secrets.compare_digest(parts[1], self.token):
            return req.send_error(404)
        rest = "/".join(parts[2:])
        with self.lock:
            self.last = time.time()
        if self.report is not None:
            return self.handle_report(req, rest)
        if rest == "":
            with self.lock:
                self.opened = True
            mb = self.size / 1024 ** 2
            media = (f'<img src="/{self.token}/{self.media_name}" alt="">' if self.image else
                     f'<video src="/{self.token}/{self.media_name}" controls playsinline preload="metadata"></video>')
            hint = ("Press and hold the picture to save it to your photos, or tap Download." if self.image else
                    "On an iPhone, Download puts the video in the Files app: open it there and tap "
                    "Share, then Save Video, to add it to Photos.")
            body = SHARE_PAGE.format(
                token=self.token,
                media=media,
                hint=html.escape(hint),
                name=html.escape(self.clip.name),
                quoted=urllib.parse.quote(self.clip.name),
                size=html.escape(f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{max(1, round(mb))} MB"),
            ).encode("utf-8")
            req.send_response(200)
            req.send_header("Content-Type", "text/html; charset=utf-8")
            req.send_header("Content-Length", str(len(body)))
            req.send_header("Cache-Control", "no-store")
            req.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'")
            req.end_headers()
            if req.command != "HEAD":
                req.wfile.write(body)
            return
        if self.handle_live(req, rest):
            return
        download = rest.startswith("download/")
        if rest != self.media_name and not download:
            return req.send_error(404)
        headers = {}
        if download:
            headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + urllib.parse.quote(self.clip.name)

        def on_chunk(start, sent):
            with self.lock:
                self.last = time.time()
                if download:
                    self.progress = max(self.progress, min(1.0, (start + sent) / self.size))
                    if start + sent >= self.size:
                        self.done = True
                return not self.closed

        with self.lock:
            self.transfers += 1
        try:
            ClipServer.send_file(req, self.clip, "image/png" if self.image else "video/mp4", headers, on_chunk)
        finally:
            with self.lock:
                self.transfers -= 1
                self.last = time.time()

    @staticmethod
    def send_bytes(req, body: bytes, ctype: str, headers: dict | None = None):
        req.send_response(200)
        req.send_header("Content-Type", ctype)
        req.send_header("Content-Length", str(len(body)))
        req.send_header("Cache-Control", "no-store")
        req.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'")
        for k, v in (headers or {}).items():
            req.send_header(k, v)
        req.end_headers()
        if req.command != "HEAD":
            req.wfile.write(body)

    def handle_live(self, req, rest: str) -> bool:
        """The pages' check that sharing is still on (a tiny answer while it is; once sharing
        stops the server is gone and the page greys out its download), and its script."""
        if rest == "alive":
            req.send_response(204)
            req.send_header("Cache-Control", "no-store")
            req.end_headers()
            return True
        if rest == "live.js":
            self.send_bytes(req, LIVE_SCRIPT.encode("utf-8"), "text/javascript; charset=utf-8")
            return True
        return False

    def handle_report(self, req, rest: str):
        """The diagnostics page (one block per section), its copy script, and the text file."""
        text = self.report.decode("utf-8")
        if rest == "":
            with self.lock:
                self.opened = True
            sections = []
            for sec in text.strip().split("\n\n"):
                title, _, body = sec.partition("\n")
                pre = f"<pre>{html.escape(body)}</pre>" if body else ""
                sections.append(f"<section><h2>{html.escape(title)}</h2>{pre}</section>")
            page = REPORT_PAGE.format(
                token=self.token,
                file=urllib.parse.quote(self.name),
                when=html.escape(self._when()),
                sections="\n".join(sections),
                text=html.escape(text),
            ).encode("utf-8")
            return self.send_bytes(req, page, "text/html; charset=utf-8")
        if self.handle_live(req, rest):
            return
        if rest == "copy.js":
            return self.send_bytes(req, REPORT_SCRIPT.encode("utf-8"), "text/javascript; charset=utf-8")
        if rest.startswith("download/"):
            self.send_bytes(req, self.report, "text/plain; charset=utf-8", {
                "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(self.name)})
            with self.lock:
                self.progress, self.done = 1.0, True
            return
        return req.send_error(404)

    def _when(self) -> str:
        """When the report was shared, for the page's subtitle."""
        return "Report from " + time.strftime("%Y-%m-%d %H:%M", time.localtime(self.created))


# --------------------------------------------------------------------------- #
# Plugin
# --------------------------------------------------------------------------- #

def track_names(tracks: list[str]) -> list[str]:
    """ffmpeg options naming each audio track (Game audio, Microphone); the first is the default."""
    titles = {"game": "Game audio", "mic": "Microphone"}
    args = []
    for i, t in enumerate(tracks):
        args += [f"-metadata:s:a:{i}", f"title={titles[t]}",
                 f"-metadata:s:a:{i}", f"handler_name={titles[t]}",
                 f"-disposition:a:{i}", "default" if i == 0 else "0"]
    return args


# Saving reads every buffer file of a piece at once, once per input (the picture, plus one
# per audio track): 60 minutes is about 1800 files, so up to ~5400 open at a time. Linux
# allows 1024 per program by default; the plugin raises that at start (raise_open_files).
OPEN_FILES_WANTED = 65536


def raise_open_files() -> int:
    """Raise this process's open-file limit (inherited by ffmpeg) towards OPEN_FILES_WANTED,
    within what the system allows. Returns the limit now, or 0 if it can't be read."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = OPEN_FILES_WANTED if hard == resource.RLIM_INFINITY else min(hard, OPEN_FILES_WANTED)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        return OPEN_FILES_WANTED if soft == resource.RLIM_INFINITY else int(soft)
    except Exception:  # no resource module (not Linux), or not allowed
        return 0


def cut_args(files: list[Path], lead: float, length: float, tracks: list[str], codec: str | None,
             out: Path, start: tuple[float, list[float]] | None = None,
             listing: Path | None = None) -> list[str]:
    """ffmpeg command that cuts the buffer files (oldest first) into the clip out. With
    listing (a text file with the files' paths, one per line), ffmpeg reads the list from it
    instead of the command line, which has a length limit long buffers can reach."""
    # The buffer files are pieces of one continuous recording, so they're read back to back
    # as a single stream and keep their own timestamps. (Up to 0.5.0-b15 ffmpeg's concat list
    # re-timed each file from its probed length, placing every file ~30-100 ms too early:
    # the clip's timeline came out shorter than the sound in it, so the sound slowly fell
    # behind in normal playback, ~2.5 s over 2.5 min of still screen.)
    stream = f"concatf:{listing.as_posix()}" if listing else "concat:" + "|".join(str(p) for p in files)
    src = ["-probesize", "50M", "-analyzeduration", "30M", "-f", "mpegts"]
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if lead and start:
        # The buffer's audio is stamped `lead` s late. Stamp the picture late by the same
        # amount and start the clip at its first frame: everything before is dropped, so the
        # MP4 needs no edit list. (Up to 0.5.0-b13 only the audio input seeked `lead` s in.
        # A stream copy can't start mid-way, so ffmpeg kept 0.1-0.5 s of earlier audio and
        # wrote "skip it" into the MP4. Steam's player follows that from the start but loses
        # it after a skip, and the sound then ran that much late.)
        # start = (first frame, [first audio packet, per track]) in stream time. Audio can
        # only start on a packet (21 ms of sound), and decoders hold back one packet's worth
        # at the start, so each track starts with the packet nearest to one packet before the
        # frame: the sound is then within ±11 ms of the picture, the closest possible without
        # an edit list. Each track has its own input so its packet can be placed exactly.
        frame, packets = start
        t0 = frame + lead
        args += src + ["-itsoffset", f"{lead:.6f}", "-i", stream]
        # The cut is half a millisecond before the first frame, so rounding never drops it.
        # Each track's chosen packet is put 1 ms before the frame: it then starts just
        # before the cut (a copy keeps the one packet that runs across the cut, so the
        # packet before it, which ends there, is dropped) and is the track's first.
        for at in packets:
            args += src + ["-itsoffset", f"{t0 - 0.001 - at:.6f}", "-i", stream]
        args += ["-ss", f"{max(0.0, t0 - 0.0005):.6f}", "-t", f"{length:.2f}"]
    elif lead:
        # Start unknown: cut at the lead and accept up to one audio packet (21 ms) early.
        args += src + ["-itsoffset", f"{lead:.3f}", "-i", stream] + src + ["-i", stream]
        args += ["-ss", f"{lead:.3f}", "-t", f"{length:.2f}"]
    else:
        args += src + ["-i", stream, "-t", f"{length:.2f}"]
    # Map every stream so the mic track (audio 2) survives; ffmpeg keeps one audio by default.
    args += ["-map", "0:v"]
    if lead and start:
        args += [x for i in range(len(start[1])) for x in ("-map", f"{i + 1}:a:{i}")]
    else:
        args += ["-map", "1:a?" if lead else "0:a?"]
    args += ["-c", "copy"]
    args += track_names(tracks)
    if codec == "aac":
        args += ["-bsf:a", "aac_adtstoasc"]
    if lead:
        args += ["-use_editlist", "0"]
    args += ["-movflags", "+faststart", str(out)]
    return args


def screen_nodes(dump: str) -> list[dict]:
    """Video sources in `pw-dump` output: id, serial, name, description."""
    try:
        objs = json.loads(dump)
    except Exception:
        return []
    nodes = []
    for o in objs if isinstance(objs, list) else []:
        if not isinstance(o, dict) or o.get("type") != "PipeWire:Interface:Node":
            continue
        props = ((o.get("info") or {}).get("props")) or {}
        if not str(props.get("media.class", "")).startswith("Video/Source"):
            continue
        nodes.append({"id": o.get("id"), "serial": props.get("object.serial"),
                      "name": str(props.get("node.name", "")),
                      "desc": str(props.get("node.description", "") or props.get("media.name", ""))})
    return nodes


def screen_sizes(dump: str, node_id) -> set | None:
    """Sizes in a node's Format / EnumFormat params, or None if the node is gone."""
    try:
        objs = json.loads(dump)
    except Exception:
        return set()
    for o in objs if isinstance(objs, list) else []:
        if isinstance(o, dict) and o.get("id") == node_id and o.get("type") == "PipeWire:Interface:Node":
            sizes = set()
            params = ((o.get("info") or {}).get("params")) or {}
            for key in ("Format", "EnumFormat"):
                for f in params.get(key) or []:
                    size = f.get("size") if isinstance(f, dict) else None
                    if isinstance(size, dict) and "default" in size:
                        size = size["default"]  # a choice: the preferred one
                    if isinstance(size, dict) and isinstance(size.get("width"), int) and isinstance(size.get("height"), int):
                        sizes.add((size["width"], size["height"]))
            return sizes
    return None


def screen_readers(dump: str, node_id) -> list[str]:
    """Names of the programs reading a node (PipeWire links out of it), e.g. our own capture
    (gst-launch-1.0) and Steam's Game Recording, if it's recording."""
    try:
        objs = json.loads(dump)
    except Exception:
        return []
    objs = [o for o in objs if isinstance(o, dict)] if isinstance(objs, list) else []
    nodes = {o.get("id"): (o.get("info") or {}).get("props") or {}
             for o in objs if o.get("type") == "PipeWire:Interface:Node"}
    names = []
    for o in objs:
        info = o.get("info") or {}
        if o.get("type") == "PipeWire:Interface:Link" and info.get("output-node-id") == node_id:
            props = nodes.get(info.get("input-node-id")) or {}
            name = (props.get("application.process.binary") or props.get("application.name")
                    or props.get("node.name") or f"node {info.get('input-node-id')}")
            state = info.get("state")
            names.append(f"{name} ({state})" if state and state != "active" else str(name))
    return names


def other_screen_readers(dump: str, node_id) -> list[str]:
    """Readers of the screen other than our own capture (and its size checks): both are
    gst-launch-1.0. Anything else is another recorder, most likely Steam's Game Recording."""
    return [r for r in screen_readers(dump, node_id) if not r.startswith("gst-launch")]


# Bluetooth addresses (in Bluetooth speaker and headset names) are masked in the report.
MAC_RE = re.compile(r"([0-9A-Fa-f]{2})[_:]([0-9A-Fa-f]{2})[_:]([0-9A-Fa-f]{2})[_:][0-9A-Fa-f]{2}[_:][0-9A-Fa-f]{2}[_:][0-9A-Fa-f]{2}")


# A drive's partition ID (in an SD card's mount path) is shortened to its first 8 characters:
# enough to tell drives apart in a report, not the whole ID.
UUID_RE = re.compile(r"(?<![0-9A-Fa-f-])([0-9A-Fa-f]{8})-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f-])")


def mask_ids(text: str) -> str:
    return UUID_RE.sub(r"\1…", MAC_RE.sub("XX_XX_XX_XX_XX_XX", text))


def os_release(path: str = "/etc/os-release") -> dict:
    out = {}
    try:
        for line in Path(path).read_text(errors="replace").splitlines():
            k, sep, v = line.partition("=")
            if sep:
                out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


# Oldest SteamOS the capture is known to work on. On 3.7 (gamescope 3.16.14) the screen
# stream stops handing out frames (in games especially) and nothing on our side gets them
# back; 3.9 (the October 2026 update) works. 3.8 is untested, so it gets the note too.
MIN_STEAMOS = (3, 9)
MIN_STEAMOS_TEXT = "SteamOS 3.9 (the October 2026 update)"


def steamos_too_old(osr: dict) -> str | None:
    """SteamOS's version if it's older than MIN_STEAMOS, else None (also on other systems)."""
    if osr.get("ID") != "steamos":
        return None
    m = re.match(r"(\d+)\.(\d+)", osr.get("VERSION_ID", ""))
    if not m or (int(m.group(1)), int(m.group(2))) >= MIN_STEAMOS:
        return None
    return osr["VERSION_ID"]


def deck_model() -> str:
    """Jupiter is the LCD Steam Deck, Galileo the OLED (the model name, not a serial)."""
    try:
        name = Path("/sys/class/dmi/id/product_name").read_text().strip()
    except OSError:
        return "?"
    return {"Jupiter": "Steam Deck LCD (Jupiter)", "Galileo": "Steam Deck OLED (Galileo)"}.get(name, name)


def steam_client_build(home: str) -> str:
    """Steam client branch and build, from its package manifest (e.g. steamdeck_stable 1764025200)."""
    found = []
    for base in (Path(home) / ".local/share/Steam/package", Path(home) / ".steam/steam/package"):
        for m in base.glob("steam_client_*.manifest") if base.is_dir() else []:
            try:
                v = re.search(r'"version"\s+"(\d+)"', m.read_text(errors="replace"))
            except OSError:
                continue
            branch = m.name[len("steam_client_"):-len(".manifest")]
            if v:
                found.append((m.stat().st_mtime, f"{branch} {v.group(1)}"))
        if found:
            break
    return max(found)[1] if found else "?"


def capture_log_view(tail: str, keep: int = 40) -> list[str]:
    """The end of capture.log, tidied for the report (the file itself keeps everything):
    - each start's full command line is left out; its "==== time engine" header stays
    - of GStreamer's format lines, only the screen source's own (what gamescope gave) stays
    - ffmpeg's "Non-monotonic DTS" notes (a frame's time moved by 1/90000 s, harmless; they
      can fill the whole log while capture runs fine) are counted instead of shown
    - a line repeated back to back is shown once with a count"""
    lines = [l.rstrip() for l in tail.splitlines() if l.strip()][1:]  # the first may be cut off
    out, dts, skip_cmd = [], 0, False
    for l in lines:
        if skip_cmd:
            skip_cmd = False
            if l.startswith(("{ gst-launch", "gst-launch")):
                continue
        if l.startswith("==== "):
            skip_cmd = True
        elif "Non-monotonic DTS" in l:
            dts += 1
            continue
        elif l.startswith("/GstPipeline:") and " caps = " in l and "GstPipeWireSrc" not in l:
            continue
        if out and (out[-1][0] == l):
            out[-1][1] += 1
        else:
            out.append([l, 1])
    view = [l if n == 1 else f"{l}  (×{n})" for l, n in out][-keep:] or ["(empty)"]
    if dts:
        view.append(f"({dts} \"Non-monotonic DTS\" notes from ffmpeg left out: harmless one-tick timestamp nudges)")
    return view


CAPS_RE = re.compile(r"pipewiresrc\d*\.GstPad:src: caps = video/x-raw.*?width=\(int\)(\d+), height=\(int\)(\d+)")
SCREEN_NAG_SECONDS = 60  # toast again this often while the warning stands


TEST_SECONDS = 10  # how long each capture test variant may take
TEST_MIN_SHOW = 0.5  # and the least it takes, so the panel's "Trying way N" can be read
TEST_LOG_RE = re.compile(r"^\S+\s+\d+\s+\S+\s+(\w+)\s+pipewiresrc\s+\S+?:\d+:(\S+?):(?:<[^>]*>)?\s*(.*)$")
TEST_LOG_KEEP = re.compile(r"negotiat|format|caps|state|error|fail|param|modifier|dmabuf|memfd|timeout|connect|stream", re.I)


def test_verdict(out: str, rc: int) -> tuple[str, str, list[str]]:
    """From one capture test run's output (gst-launch -v, GST_DEBUG=pipewiresrc:5): a
    verdict, the format pipewiresrc settled on, and its notable debug lines (latest last)."""
    frames = out.count("last-message = chain")
    m = re.findall(r"pipewiresrc\d*\.GstPad:src: caps = (.*)", out)
    caps = m[-1].strip() if m else ""
    notes = []
    closing = False  # after "Setting pipeline to NULL": only errors, not the routine shutdown
    for line in out.splitlines():
        if line.startswith("Setting pipeline to NULL"):
            closing = True
            continue
        t = TEST_LOG_RE.match(line.strip())
        if closing:
            bad = t and (t.group(1) in ("ERROR", "WARN") or re.search(r"error|fail", t.group(3), re.I))
            if not bad and not line.startswith(("ERROR:", "WARNING:")):
                continue
        if t and TEST_LOG_KEEP.search(t.group(3)):
            notes.append(f"{t.group(1)} {t.group(2)}: {t.group(3)[:220]}")
        elif line.startswith(("ERROR:", "WARNING:", "Setting pipeline to", "Pipeline is", "Got EOS")) or "erroneous pipeline" in line:
            notes.append(line.strip()[:220])
    collapsed = []
    for n in notes:  # the same line over and over (a wait loop): once, with a count
        if collapsed and collapsed[-1][0] == n:
            collapsed[-1][1] += 1
        else:
            collapsed.append([n, 1])
    notes = [n if c == 1 else f"{n} (x{c})" for n, c in collapsed]
    if frames:
        verdict = f"got frames ({frames})"
    elif caps:
        verdict = "agreed on a format, but no frames came"
    elif rc == 124:
        verdict = f"no format agreed (gave up after {TEST_SECONDS} s)"
    else:
        verdict = f"failed (exit {rc})"
    return verdict, caps, notes


def ffmpeg_vf(variant: str) -> str:
    """ffmpeg's video filters for the capture + ffmpeg engine, per encoder variant."""
    # Frame timing: ffmpeg can only stamp raw frames with the time it reads them from the
    # pipe, and they arrive in bunches (several with the same time, then a gap), which
    # plays back choppy. Re-space them at the running average frame rate, never more than
    # 0.1 s behind or 0.05 s ahead of arrival, so they stay locked to real time (and the
    # audio) while bunches get spread back out. Adapts to 60 / 40 / 30 fps by itself.
    # (at least 2 ms apart, or the 90 kHz recording clock rounds two frames together)
    dejitter = ("setpts='if(eq(N,0),PTS,max(PREV_OUTPTS+0.002/TB,"
                "clip(PREV_OUTPTS+(PTS-STARTPTS)/N,PTS-0.1/TB,PTS+0.05/TB)))'")
    # Colour: the screen is full-range RGB; convert to standard video colour (BT.709,
    # limited range) and label it so, instead of leaving the RGB labels on YUV video.
    bt709 = "out_color_matrix=bt709:out_range=tv"
    label = "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"
    return {
        "hwupload": f"{dejitter},hwupload,scale_vaapi=format=nv12:{bt709}"
                    f":out_color_primaries=bt709:out_color_transfer=bt709,{label}",
        "hwupload_basic": f"{dejitter},hwupload,scale_vaapi=format=nv12,{label}",  # older ffmpeg
        "swconvert": f"{dejitter},scale={bt709},format=nv12,{label},hwupload",
    }.get(variant, f"{dejitter},hwupload,scale_vaapi=format=nv12,{label}")


def screen_grab(src: str, w: int, h: int, extra: str = "", scale: bool = True) -> str:
    """The capture + ffmpeg engine's screen grab: gamescope's picture as BGRx at w x h.
    scale=True (the buffer's way) fits any picture into w x h with videoscale, borders added,
    so a display change doesn't break the stream. scale=False (a capture test way) leaves
    videoscale out. Any raw format is accepted, so whatever the first reader of gamescope's
    screen chose (Steam's recording picks NV12) gets converted."""
    head = f"{src}{extra} do-timestamp=true keepalive-time={KEEPALIVE_MS}"
    if not scale:
        return f"{head} ! videoconvert ! video/x-raw,format=BGRx,width={w},height={h}"
    return (f"{head} ! videoconvert ! videoscale add-borders=true ! "
            f"video/x-raw,format=BGRx,width={w},height={h},pixel-aspect-ratio=1/1")


ENCODE_TEST_SECONDS = 4  # video each whole-chain test way records


def ffmpeg_video_args(vf: str, kbps: int) -> list[str]:
    """ffmpeg's video encoding options for the capture + ffmpeg engine (h264_vaapi), shared
    by the buffer and the capture test."""
    return [
        "-vf", vf, "-c:v", "h264_vaapi",
        "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k",
        "-g", "120", "-bf", "0",
        "-force_key_frames", f"expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+{SEGMENT_SECONDS}))",
        "-fps_mode", "passthrough",
        # Fine encoder clock: otherwise timestamps are rounded to the input's nominal rate
        # (25 fps for a raw pipe), which lands neighbouring frames on the same tick.
        "-enc_time_base:v", "1:90000",
        "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
    ]


def encode_test_cmd(src: str, w: int, h: int, variant: str | None, kbps: int, out_file: str) -> str:
    """Shell line for a whole-chain test way: the buffer's screen grab piped into ffmpeg,
    ENCODE_TEST_SECONDS of video into out_file with the buffer's GPU encoder settings
    (variant, see ffmpeg_vf), or with variant None only counting frames (no file)."""
    gst = (f"gst-launch-1.0 -q {screen_grab(src, w, h)} ! queue max-size-buffers=4 leaky=downstream ! "
           "fdsink fd=3 sync=false 3>&1 1>&2")
    ff = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostats", "-progress", "pipe:2"]
    if variant is not None:
        ff += ["-vaapi_device", "/dev/dri/renderD128"]
    ff += ["-thread_queue_size", "64", "-use_wallclock_as_timestamps", "1", "-framerate", "60",
           "-f", "rawvideo", "-pix_fmt", "bgr0", "-video_size", f"{w}x{h}", "-i", "pipe:0", "-map", "0:v"]
    if variant is None:
        ff += ["-t", str(ENCODE_TEST_SECONDS), "-f", "null", "-"]
    else:
        ff += [*ffmpeg_video_args(ffmpeg_vf(variant), kbps), "-t", str(ENCODE_TEST_SECONDS), "-f", "mpegts", "-y", out_file]
    return f"{{ {gst}; }} | exec {' '.join(shlex.quote(a) for a in ff)}"


def encode_verdict(out: str, rc: int, size: int, count_only: bool, kbps: int = 0) -> tuple[str, list[str]]:
    """From one whole-chain test way: a verdict and ffmpeg's notable lines."""
    frames = max([int(x) for x in re.findall(r"^frame=(\d+)", out, re.M)] or [0])
    ended = "progress=end" in out
    if count_only:
        verdict = (f"frames reached ffmpeg ({frames})" if frames
                   else ("no frames reached ffmpeg" + (f" (gave up after {ENCODE_TEST_SECONDS + 10} s)" if rc == 124 else "")))
    elif size and frames:
        got = size * 8 / ENCODE_TEST_SECONDS / 1000
        verdict = (f"made video ({frames} frames, {max(1, size // 1024)} KB, about {got:.0f} kbps"
                   + (f" of {kbps} asked" if kbps else "") + ")"
                   + ("  ← far below the bitrate asked for: blocky picture" if kbps and got < kbps / 5 else ""))
    elif frames:
        verdict = f"encoded {frames} frames but wrote nothing"
    else:
        verdict = "no video made" + (f" (gave up after {ENCODE_TEST_SECONDS + 10} s)" if rc == 124 and not ended else f" (exit {rc})")
    keep = [l.strip() for l in out.splitlines()
            if l.strip() and not re.match(r"^[a-z_0-9]+=", l.strip()) and "Guessed Channel Layout" not in l]
    notes = []
    for l in keep:
        if not notes or notes[-1] != l[:220]:
            notes.append(l[:220])
    return verdict, notes[-6:]


def mem_available() -> int | None:
    """The kernel's estimate of memory programs can still get, in bytes (it counts caches it
    can drop). One small read of /proc/meminfo."""
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def mb_text(n: int) -> str:
    return f"{n / 1024 ** 3:.1f} GB" if n >= 1024 ** 3 else f"{round(n / 1024 ** 2)} MB"


def caps_sizes(text: str) -> list[tuple[int, int]]:
    """Picture sizes pipewiresrc got, in order, from gst-launch -v output."""
    return [(int(w), int(h)) for w, h in CAPS_RE.findall(text)]


def pick_screen_node(nodes: list[dict]) -> dict | None:
    """Gamescope's own node. Left to itself, PipeWire may pick no source at all (seen docked
    to an external display: "target not found"), or a camera."""
    for exact in (True, False):
        for n in nodes:
            name = n["name"].lower()
            if (name == "gamescope") if exact else ("gamescope" in name):
                return n
    return None


def gamescope_running(proc_root: str = "/proc") -> bool:
    """Gaming Mode's compositor. Its screen is what we record; Desktop Mode has none."""
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return True  # can't tell: try anyway
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, "comm"), "rb") as fh:
                if fh.read().startswith(b"gamescope"):
                    return True
        except OSError:
            continue
    return False


def group_alive(pgid: int) -> bool:
    """Whether any process of a process group is still running."""
    try:
        os.killpg(pgid, 0)
        return True
    except OSError:  # none left (or not ours)
        return False


def _capture_scan(proc_root: str = "/proc") -> list[int]:
    """PIDs of capture processes writing our replay buffer (gst-launch or ffmpeg with our
    seg_%05d.ts path), whoever started them: a capture that lost track of itself keeps
    the GPU busy and writes into the buffer, so the clips stutter."""
    found = []
    me = os.getpid()
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return found
    for name in entries:
        if not name.isdigit() or int(name) == me:
            continue
        try:
            with open(os.path.join(proc_root, name, "cmdline"), "rb") as fh:
                cmd = fh.read()
        except OSError:
            continue
        if PLUGIN_SLUG.encode() in cmd and b"seg_%05d.ts" in cmd:
            found.append(int(name))
    return found


class Plugin:
    settings: dict = dict(DEFAULTS)
    proc: asyncio.subprocess.Process | None = None
    engine: Engine | None = None
    engines: list[Engine] = []
    variant_index: int = 0
    failures: int = 0
    upload_paused: str = ""  # why uploads are on hold (sign-in or identity); "" = running
    upload_data: dict | None = None  # uploads.json: {"clips": {path: record}, "order": [path, ...]}
    upload_offline: bool = False  # the server didn't answer: waiting auto-uploads hold until the watchdog sees it
    upload_probe_at: float = 0.0  # monotonic time of the next reachability check
    upload_current: Path | None = None  # the clip being uploaded (follows renames)
    upload_job: asyncio.Task | None = None  # its sftp_upload_file, so a recycle can cancel it
    upload_percent: int = 0
    upload_wake: asyncio.Event | None = None
    upload_task: asyncio.Task | None = None
    status: str = "stopped"
    error: str = ""
    started_at: float = 0.0
    capture_lock: asyncio.Lock | None = None  # one start / stop at a time
    sleep_mark: float | None = None  # last (sleep-counting clock - monotonic clock)
    strays_stopped: int = 0  # leftover captures stopped since the plugin started
    empty_since: float | None = None  # when the buffer was last seen empty while recording is on
    # Memory safe mode (see MEM_LOW_BYTES). All reset when the buffer starts afresh.
    mem_cap: int | None = None  # bytes the RAM buffer may hold while locked; None: not locked
    mem_locked_at: float = 0.0
    mem_toasted: bool = False  # the low-memory toast went out for this buffer
    mem_lowest: int | None = None  # lowest available memory seen while recording to RAM
    mem_lowest_at: float = 0.0
    mem_trimmed: int = 0  # bytes of old footage given back by the lock
    open_files: int = 0  # this process's open-file limit (see raise_open_files)
    capture_size: tuple[int, int] = (1280, 800)  # the screen's size at the last capture start
    last_save: list[str] = []  # how the last save was cut, for Diagnostics (see _note_save)
    # Capture test (Settings › Troubleshooting): its report lines, for Diagnostics.
    testing: bool = False
    test_report: list[str] = []
    # Low disk space for a buffer on the SSD (only warned about).
    disk_short: bool = False
    disk_toasted: bool = False
    disk_need: int = 0
    disk_room: int = 0
    share: "ShareServer | None" = None  # the clip being shared to a phone, if any
    buffer_dir: Path | None = None
    saving: bool = False
    watchdog_task: asyncio.Task | None = None
    update_task: asyncio.Task | None = None
    # Last update check: {"latest", "checked_at", "error"}, kept in update.json.
    update: dict = {}
    update_checking: bool = False
    probe_report: list[str] = []
    engine_desc: str = ""
    screen_src: str = ""  # "pipewiresrc" plus its target, for the capture in use
    screen_note: str = ""  # what was found, for Diagnostics
    screen_node_id = None  # gamescope's node for the capture in use
    screen_base = None  # its sizes once the capture is going; a change means a new display
    screen_now = None
    screen_changed: bool = False  # the display changed: the picture froze or got squeezed
    screen_new = None  # the new display's size (w, h), when known
    other_readers: list = []  # other programs reading gamescope's screen (Steam's Game Recording, most likely)
    other_first: bool = False  # one was already reading it when this capture started
    screen_why: str = ""
    screen_nagged: float = 0.0  # when the last toast went out
    caps_log_pos: int = 0  # where this capture's lines start in capture.log
    caps_first = None  # the first picture size this capture got
    audio_codec: str | None = None
    audio_lead: float = 0.0  # seconds the buffer's audio is stamped late (see AUDIO_LEAD)
    audio_tracks: list[str] = []  # audio tracks in the buffer, in order: "game", "mic"
    mic_note: str = ""
    clip_server: "ClipServer | None" = None
    probe_cache: dict = {}  # clip path -> (cache_key, {"duration", "audio_tracks"})
    tidy_at: float = 0.0  # when thumbnails / cache were last tidied
    probe_cache_loaded: bool = False  # read from probe.json once, so a reboot doesn't re-probe every clip
    probe_cache_dirty: bool = False
    busy_clips: set = set()  # clips being trimmed / deleted / moved right now
    thumb_times: dict | None = None  # clip path -> chosen thumbnail time (thumbnails.json)
    download_msg: str = ""
    last_download: dict | None = None
    reader: ButtonReader | None = None
    combo_down: bool = False
    combo_recording: float = 0.0  # until when Settings is recording a new combo (presses go there)
    combo_live: tuple = ()
    last_debug_emit: float = 0.0

    # ----------------------------- settings ----------------------------- #

    async def _load_settings(self):
        s = dict(DEFAULTS)
        try:
            if settings_file().exists():
                s.update(json.loads(settings_file().read_text(encoding="utf-8")))
        except Exception:
            logger.exception("Could not read settings, using defaults")
        s["video_bitrate_kbps"] = quality_level(s.get("video_bitrate_kbps"))
        old = s.get("combo")
        s["combo"] = combo_bits(old)
        wanted = OLD_COMBOS.get(old) if isinstance(old, str) else old
        try:
            same = combo_order(int(b) for b in wanted) == s["combo"]
        except (TypeError, ValueError):
            same = False
        if not same:  # e.g. 0.6.6's Steam + Start, which opens a Steam menu
            was = combo_name(wanted) if wanted and isinstance(wanted, list) else "Your button combo"
            s["combo_notice"] = (f"{was} can't be used any more, so the combo is {combo_name(s['combo'])} now. "
                                 "You can set your own in Settings › Shortcut.")
        s["ram_max_gb"] = ram_max_gb(s.get("ram_max_gb"))
        Plugin.settings = s

    async def _save_settings(self):
        try:
            settings_file().parent.mkdir(parents=True, exist_ok=True)
            settings_file().write_text(json.dumps(Plugin.settings, indent=2), encoding="utf-8")
        except Exception:
            logger.exception("Could not save settings")

    # ----------------------------- probing ------------------------------ #

    async def _has_element(self, element: str, env: dict) -> bool:
        rc, _ = await run_cmd(["gst-inspect-1.0", element], env, timeout=20)
        return rc == 0

    async def _probe(self):
        """Find out which capture engines can work on this system."""
        report = []
        engines: list[Engine] = []

        candidates = [("system", clean_env())]
        if components_ready(components_dir()):
            candidates.append(("downloaded", components_env(components_dir())))
        for d in legacy_lib_dirs():
            candidates.append((
                f"legacy libs ({d.parent.name})",
                clean_env({
                    "GST_PLUGIN_PATH": str(d / "gstreamer-1.0"),
                    "LD_LIBRARY_PATH": str(d),
                    "GST_VAAPI_ALL_DRIVERS": "1",
                    "GST_REGISTRY": str(Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "legacy-registry.bin"),
                }),
            ))

        rc, _ = await run_cmd(["gst-launch-1.0", "--version"], clean_env())
        report.append(f"gst-launch-1.0: {'found' if rc == 0 else 'MISSING'}")
        rc, _ = await run_cmd(["ffmpeg", "-version"], clean_env())
        report.append(f"ffmpeg: {'found' if rc == 0 else 'MISSING (needed to save clips)'}")
        _, encs = await run_cmd(["ffmpeg", "-hide_banner", "-encoders"], clean_env())
        _, fmts = await run_cmd(["ffmpeg", "-hide_banner", "-formats"], clean_env())
        ff_vaapi = " h264_vaapi " in encs
        ff_pulse = re.search(r"^\s*D\S*\s+pulse\s", fmts, re.M) is not None
        report.append(f"ffmpeg h264_vaapi: {'yes' if ff_vaapi else 'no'}, pulse input: {'yes' if ff_pulse else 'no'}")
        ffmpeg_engines: list[Engine] = []

        for label, env in candidates:
            if not await self._has_element("pipewiresrc", env):
                report.append(f"[{label}] missing: pipewiresrc (screen capture)")
                continue

            # Engine 1: everything in GStreamer (needs gst-plugins-bad).
            needed = ["h264parse", "mpegtsmux", "splitmuxsink"]
            missing = [e for e in needed if not await self._has_element(e, env)]
            options = []
            if await self._has_element("vapostproc", env):
                for enc in ("vah264enc", "vah264lpenc"):
                    if await self._has_element(enc, env):
                        options.append((f"{label} / {enc}", "vapostproc", enc))
            if await self._has_element("vaapipostproc", env) and await self._has_element("vaapih264enc", env):
                options.append((f"{label} / vaapih264enc", "vaapipostproc", "vaapih264enc"))
            if not options:
                missing.append("vah264enc (hardware encoder)")
                # Why: the va plugin's own report, plus its warnings (driver / device errors).
                rc, out = await run_cmd(["gst-inspect-1.0", "va"], {**env, "GST_DEBUG": "va*:2,GST_PLUGIN_LOADING:2"},
                                        timeout=30)
                keep = [l.strip() for l in out.splitlines()
                        if re.search(r"Filename|features|Could not|No such|rror|WARN|vah264|vapostproc|libva", l)]
                report.append(f"[{label}]   va plugin: " + (" | ".join(keep)[:500] or f"no output (rc {rc})"))
            if missing:
                report.append(f"[{label}] all-GStreamer: missing {', '.join(missing)}")
            else:
                audio_enc = audio_codec = None
                if await self._has_element("pulsesrc", env):
                    for a in AAC_ENCODERS:
                        if await self._has_element(a, env):
                            audio_enc = f"{a} bitrate=160000" if a in ("avenc_aac", "faac", "voaacenc") else a
                            audio_codec = "aac"
                            break
                    if not audio_enc and await self._has_element("opusenc", env):
                        audio_enc, audio_codec = "opusenc bitrate=128000", "opus"
                for name, post, enc in options:
                    kbps = self._video_kbps()
                    e = Engine(name, env, post, encoder_variants(enc, kbps))
                    e.audio_encoder, e.audio_codec = audio_enc, audio_codec
                    engines.append(e)
                    report.append(f"[{label}] all-GStreamer: OK ({enc}, audio {audio_codec or 'none'})")

            # Engine 2: GStreamer only grabs the screen, ffmpeg encodes.
            if ff_vaapi and await self._has_element("videoconvert", env) and await self._has_element("fdsink", env):
                fe = Engine(f"{label} capture + ffmpeg", env, "", ["hwupload", "hwupload_basic", "swconvert"],
                            kind="ffmpeg")
                fe.audio_encoder, fe.audio_codec = ("aac", "aac") if ff_pulse else (None, None)
                ffmpeg_engines.append(fe)
                report.append(f"[{label}] capture + ffmpeg h264_vaapi: OK")

        Plugin.engines = engines + ffmpeg_engines  # all-GStreamer engines first
        Plugin.probe_report = report
        for line in report:
            logger.info("probe: " + line)

    # ----------------------------- capture ------------------------------ #

    def _variants(self) -> list[tuple[Engine, str]]:
        return [(e, enc) for e in Plugin.engines for enc in e.encoders]

    async def _audio_monitor(self, env: dict) -> str:
        rc, out = await run_cmd(["pactl", "get-default-sink"], env, timeout=5)
        sink = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
        return f"{sink}.monitor" if sink else "@DEFAULT_MONITOR@"

    async def _mic_device(self) -> str | None:
        """The mic source to record, or None. Sets Plugin.mic_note when it can't use the chosen one."""
        Plugin.mic_note = ""
        if not Plugin.settings.get("record_mic", False):
            return None
        mics, default = await list_mic_sources()
        names = [m["name"] for m in mics]
        chosen = (Plugin.settings.get("mic_source") or "").strip()
        if chosen and chosen in names:
            return chosen
        if chosen:
            Plugin.mic_note = "Chosen microphone not found, using the default one"
        if default:
            return default
        if names:
            return names[0]
        Plugin.mic_note = "No microphone found, recording without it"
        return None

    @staticmethod
    def _video_kbps(size: tuple[int, int] | None = None) -> int:
        """The video bitrate a capture uses now (or would at `size`): the quality level at
        the capture's size."""
        w, h = size or Plugin.capture_size
        return scaled_kbps(int(Plugin.settings.get("video_bitrate_kbps", 8000)), w, h)

    @staticmethod
    def _audio_tracks_planned() -> int:
        st = Plugin.settings
        return int(bool(st.get("record_audio", True))) + int(bool(st.get("record_mic", False)))

    def _buffer_plan(self, size: tuple[int, int] | None = None) -> dict:
        """Where the buffer goes and why: RAM, unless the user chose the SSD, or it's expected
        to take more than the user's RAM limit (ram_max_gb) at this length, quality and size
        (the capture's, or `size`)."""
        size = size or Plugin.capture_size
        ram_max = int(ram_max_gb(Plugin.settings.get("ram_max_gb")) * 1024 ** 3)
        minutes = int(Plugin.settings.get("buffer_minutes", 10))
        kbps = self._video_kbps(size)
        total = (kbps + AUDIO_KBPS * self._audio_tracks_planned()) * 1000 / 8 * minutes * 60
        why = ("forced" if Plugin.settings.get("buffer_on_ssd", False)
               else "size" if total > ram_max
               else "" if Path("/dev/shm").is_dir() else "no_ram")
        return {"minutes": minutes, "kbps": kbps, "bytes": int(total), "ram": not why, "why": why,
                "size": "x".join(map(str, size)), "ram_max": ram_max}

    def _screen_move(self) -> dict | None:
        """After the display changed: where the buffer would go once restarted at the new
        size, if that's not where it is now (the panel says so under the display hint).
        None when the new size isn't known or nothing would move."""
        if not Plugin.screen_changed or not Plugin.screen_new or not Plugin.buffer_dir:
            return None
        plan = self._buffer_plan(Plugin.screen_new)
        if plan["ram"] == self._ram_buffer() or plan["why"] == "no_ram":
            return None
        return {"to": "ram" if plan["ram"] else "ssd", "size": plan["size"], "bytes": plan["bytes"], "ram_max": plan["ram_max"]}

    def _choose_buffer_dir(self) -> Path:
        if self._buffer_plan()["ram"]:
            return Path("/dev/shm") / PLUGIN_SLUG
        return Path(deck_home()) / ".cache" / PLUGIN_SLUG / "buffer"

    # Starting takes a moment (measuring the screen, finding the mic). Without the lock, the
    # watchdog could start a second capture meanwhile; only one would be tracked, and the
    # other kept running for good, fighting the first for the GPU and the buffer.
    def _lock(self) -> asyncio.Lock:
        if Plugin.capture_lock is None:
            Plugin.capture_lock = asyncio.Lock()
        return Plugin.capture_lock

    async def _start(self):
        async with self._lock():
            await self._start_now()

    async def _kill_strays(self) -> int:
        """Stop every capture of ours except the one we're tracking. Returns how many."""
        keep = Plugin.proc.pid if Plugin.proc and Plugin.proc.returncode is None else None
        groups = set()
        for pid in _capture_scan():
            try:
                pg = os.getpgid(pid)
            except OSError:
                continue
            if pg == keep or pid == keep:
                continue
            if pg <= 1 or pg == os.getpgrp():
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                continue
            groups.add(pg)
        for pg in groups:
            try:
                os.killpg(pg, signal.SIGTERM)
            except OSError:
                pass
        if groups:
            await asyncio.sleep(1.0)
            for pg in groups:
                try:
                    os.killpg(pg, signal.SIGKILL)
                except OSError:
                    pass
            Plugin.strays_stopped += len(groups)
            logger.warning(f"Stopped {len(groups)} leftover capture(s): {sorted(groups)}")
        return len(groups)

    async def _start_now(self, keep_parts: bool = False):
        if Plugin.proc and Plugin.proc.returncode is None:
            return
        if not Plugin.settings.get("enabled", True):
            return  # turned off while this start was waiting its turn
        await self._kill_strays()
        if not gamescope_running():
            # Desktop Mode: nothing to record. The watchdog checks again every few seconds
            # and starts recording once Gaming Mode is back.
            if Plugin.status != "waiting":
                Plugin.status, Plugin.error = "waiting", "Recording works in Gaming Mode only"
                await self._emit_status()
            return
        variants = self._variants()
        if not variants:
            Plugin.status, Plugin.error = "error", "No working capture engine found. See Settings › Troubleshooting."
            await self._emit_status()
            return
        if Plugin.variant_index >= len(variants):
            Plugin.variant_index = 0
        engine, enc = variants[Plugin.variant_index]

        # The screen first: its size sets the bitrate, and with it where the buffer goes.
        await self._find_screen(engine.env)
        if engine.kind == "ffmpeg":
            Plugin.capture_size = await self._screen_caps(engine.env)
        bdir = self._choose_buffer_dir()
        # Clear any old buffer (ours only). After a sleep, what was recorded before it stays
        # (moved into PARTS_DIR by _after_sleep).
        for old in (Path("/dev/shm") / PLUGIN_SLUG, Path(deck_home()) / ".cache" / PLUGIN_SLUG / "buffer"):
            try:
                for f in old.glob("seg_*.ts"):
                    f.unlink()
                if not keep_parts and (old / PARTS_DIR).is_dir():
                    shutil.rmtree(old / PARTS_DIR, ignore_errors=True)
            except Exception:
                pass
        bdir.mkdir(parents=True, exist_ok=True)
        Plugin.buffer_dir = bdir
        if not keep_parts:  # a fresh buffer: memory safe mode and the space warning start over
            Plugin.mem_cap, Plugin.mem_toasted, Plugin.mem_trimmed = None, False, 0
            Plugin.mem_lowest = None
            Plugin.disk_short, Plugin.disk_toasted = False, False

        minutes = int(Plugin.settings.get("buffer_minutes", 10))
        max_files = math.ceil(minutes * 60 / SEGMENT_SECONDS) + 3
        seg_ns = SEGMENT_SECONDS * 1_000_000_000

        if engine.kind == "ffmpeg":
            await self._start_ffmpeg(engine, enc, bdir, max_files)
            return

        pipeline = (
            f"{Plugin.screen_src} do-timestamp=true keepalive-time={KEEPALIVE_MS} ! queue max-size-buffers=8 leaky=downstream ! "
            f"{engine.postproc} ! {enc} ! h264parse config-interval=-1 ! queue ! "
            f"splitmuxsink name=mux muxer=mpegtsmux send-keyframe-requests=true "
            f"max-size-time={seg_ns} max-files={max_files} location={bdir}/seg_%05d.ts"
        )
        use_audio = bool(Plugin.settings.get("record_audio", True)) and engine.audio_encoder
        mic = await self._mic_device() if engine.audio_encoder else None
        parse = " ! aacparse" if engine.audio_codec == "aac" else ""
        pad = 0
        if use_audio:  # game audio is always the first audio track
            monitor = await self._audio_monitor(engine.env)
            pipeline += (
                f" pulsesrc device={monitor} do-timestamp=true ! audio/x-raw,channels=2 ! queue ! "
                f"audioconvert ! audioresample ! {engine.audio_encoder}{parse} ! queue ! mux.audio_{pad}"
            )
            pad += 1
        if mic:  # microphone is its own track, after game audio
            pipeline += (
                f" pulsesrc device={mic} do-timestamp=true ! queue ! audioconvert ! audioresample ! "
                f"audio/x-raw,rate=48000,channels=2 ! {engine.audio_encoder}{parse} ! queue ! mux.audio_{pad}"
            )

        args = ["gst-launch-1.0", "-e", "-v"] + pipeline.split(" ")
        logger.info(f"Starting capture [{engine.name}]: {' '.join(args)}")
        try:
            log = open(child_log_file(), "ab")
            log.write(f"\n==== {datetime.now()} {engine.name}\n{' '.join(args)}\n".encode())
            log.flush()
            Plugin.caps_log_pos = log.tell()
            Plugin.proc = await asyncio.create_subprocess_exec(
                *args, stdout=log, stderr=log, env=engine.env, start_new_session=True,
            )
            log.close()
        except Exception as e:
            logger.exception("Failed to launch gst-launch-1.0")
            Plugin.status, Plugin.error = "error", f"Could not start gst-launch-1.0: {e}"
            await self._emit_status()
            return
        Plugin.engine = engine
        tracks = (["game"] if use_audio else []) + (["mic"] if mic else [])
        Plugin.audio_tracks = tracks
        Plugin.audio_lead = 0.0
        Plugin.engine_desc = (f"{engine.name} ({enc.split()[0]}, "
                              f"{engine.audio_codec + ' ' + '+'.join(tracks) if tracks else 'no audio'})")
        Plugin.audio_codec = engine.audio_codec if tracks else None
        Plugin.started_at = time.time()
        Plugin.status, Plugin.error = "running", ""
        await self._emit_status()

    async def _find_screen(self, env: dict):
        """Point pipewiresrc at gamescope's node, by serial (target-object) or by id (path,
        older pipewiresrc). Nothing found: leave the choice to PipeWire, as before."""
        Plugin.screen_src = "pipewiresrc"
        Plugin.screen_node_id = Plugin.screen_base = Plugin.screen_now = Plugin.caps_first = None
        Plugin.screen_changed, Plugin.screen_why, Plugin.screen_new = False, "", None
        Plugin.other_readers, Plugin.other_first = [], False
        rc, out = await run_cmd(["pw-dump"], env, timeout=10)
        nodes = screen_nodes(out) if rc == 0 else []
        node = pick_screen_node(nodes)
        listed = ", ".join(f"{n['name'] or '?'} (#{n['id']})" for n in nodes) or "none"
        if not node:
            Plugin.screen_note = (f"gamescope's node not found; video sources: {listed}"
                                  if rc == 0 else f"pw-dump failed: {out.strip()[-120:]}")
            logger.warning("Screen source: " + Plugin.screen_note)
            return
        Plugin.screen_node_id = node["id"]
        # Something else already recording the screen when this capture starts? Then the
        # capture may get that recording's picture (Steam's leaves out its own menus).
        Plugin.other_readers = other_screen_readers(out, node["id"])
        Plugin.other_first = bool(Plugin.other_readers)
        if Plugin.other_readers:
            logger.info(f"Screen already being read by: {', '.join(Plugin.other_readers)}")
        _, info = await run_cmd(["gst-inspect-1.0", "pipewiresrc"], env, timeout=20)
        if "target-object" in info and node["serial"] is not None:
            Plugin.screen_src = f"pipewiresrc target-object={node['serial']}"
        else:
            Plugin.screen_src = f"pipewiresrc path={node['id']}"
        Plugin.screen_note = f"{node['name']} (#{node['id']}), via {Plugin.screen_src.split(' ')[1].split('=')[0]}"
        if len(nodes) > 1:
            Plugin.screen_note += f"; all video sources: {listed}"

    async def _check_screen(self):
        """Plugging in or out a display changes gamescope's screen size, and the capture's
        picture freezes on its last frame (sound goes on). Say so once, so the user can
        turn recording off and on."""
        if not Plugin.proc or Plugin.proc.returncode is not None:
            Plugin.other_readers = []
            return
        if Plugin.screen_changed:
            if time.time() - Plugin.screen_nagged >= SCREEN_NAG_SECONDS:
                Plugin.screen_nagged = time.time()
                await decky.emit("screen_changed")
            return
        # 1. What the capture itself got: every picture size, from its log.
        try:
            with open(child_log_file(), "rb") as fh:
                fh.seek(Plugin.caps_log_pos)
                sizes_seen = caps_sizes(fh.read(4 * 1024 * 1024).decode(errors="replace"))
        except OSError:
            sizes_seen = []
        if sizes_seen:
            Plugin.caps_first = Plugin.caps_first or sizes_seen[0]
            other = [z for z in sizes_seen if z != Plugin.caps_first]
            if other:
                Plugin.screen_new = other[-1]
                await self._screen_changed(f"{Plugin.caps_first[0]}x{Plugin.caps_first[1]} -> {other[-1][0]}x{other[-1][1]}")
                return
        # 2. What PipeWire says gamescope's screen is.
        if Plugin.screen_node_id is None or time.time() - Plugin.started_at < 5:
            return
        rc, out = await run_cmd(["pw-dump"], Plugin.engine.env if Plugin.engine else clean_env(), timeout=10)
        if rc != 0:
            return
        others = other_screen_readers(out, Plugin.screen_node_id)
        if others != Plugin.other_readers:
            logger.info(f"Other screen readers: {', '.join(others) or 'none'}")
            Plugin.other_readers = others
            await self._emit_status()
        sizes = screen_sizes(out, Plugin.screen_node_id)
        Plugin.screen_now = sizes
        if Plugin.screen_base is None:
            if sizes:
                Plugin.screen_base = sizes
            return
        if sizes is None or (sizes and sizes != Plugin.screen_base):
            new = sizes - Plugin.screen_base if sizes else set()
            Plugin.screen_new = next(iter(new)) if len(new) == 1 else None
            await self._screen_changed(f"PipeWire: {Plugin.screen_base} -> {sizes}")

    async def _screen_changed(self, why: str):
        Plugin.screen_changed, Plugin.screen_why = True, why
        Plugin.screen_nagged = time.time()
        logger.warning(f"Screen changed while recording: {why}")
        await decky.emit("screen_changed")
        await self._emit_status()

    async def _screen_caps(self, env: dict) -> tuple[int, int]:
        """Ask pipewiresrc once for the current screen size."""
        rc, out = await run_cmd(
            ["gst-launch-1.0", "-v", *(Plugin.screen_src or "pipewiresrc").split(" "), "num-buffers=2", "!", "videoconvert", "!",
             "video/x-raw,format=BGRx", "!", "fakesink"], env, timeout=15)
        sizes = re.findall(r"width=\(int\)(\d+), height=\(int\)(\d+)", out)
        if sizes:
            w, h = sizes[-1]
            return int(w), int(h)
        logger.warning("Could not read screen size from pipewiresrc, assuming 1280x800: " + out[-300:])
        return 1280, 800

    async def _start_ffmpeg(self, engine: Engine, variant: str, bdir: Path, max_files: int):
        """GStreamer grabs gamescope's screen (raw frames), ffmpeg encodes on the GPU."""
        w, h = Plugin.capture_size
        kbps = self._video_kbps()
        use_audio = bool(Plugin.settings.get("record_audio", True)) and engine.audio_encoder
        vf = ffmpeg_vf(variant)
        gst = (
            f"gst-launch-1.0 -v {screen_grab(Plugin.screen_src, w, h)} ! "
            "queue max-size-buffers=4 leaky=downstream ! fdsink fd=3 sync=false 3>&1 1>&2"
        )
        ff = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-vaapi_device", "/dev/dri/renderD128",
            "-thread_queue_size", "64", "-use_wallclock_as_timestamps", "1",
            # Nominal rate for the encoder's bit budget (without it ffmpeg assumes 25 fps and
            # clips come out ~2.4x the chosen bitrate). Real timing still comes from the clock.
            "-framerate", "60",
            "-f", "rawvideo", "-pix_fmt", "bgr0", "-video_size", f"{w}x{h}", "-i", "pipe:0",
        ]
        mic = await self._mic_device() if engine.audio_encoder else None
        audio_maps = []  # game audio first, then the mic, each its own track
        # Audio keeps PulseAudio's own timestamps (clock time minus the audio delay, run
        # through a smoothing filter: even, and they don't drift), stamped AUDIO_LEAD late so
        # ffmpeg never holds the video back for it. (Arrival-time stamps plus aresample
        # stretching, tried in b6-b9, made the pitch wobble.)
        pulse_in = ["-thread_queue_size", "1024", "-itsoffset", str(AUDIO_LEAD), "-f", "pulse", "-i"]
        if use_audio:
            monitor = await self._audio_monitor(engine.env)
            ff += pulse_in + [monitor]
            audio_maps.append(f"{len(audio_maps) + 1}:a")
        if mic:
            ff += pulse_in + [mic]
            audio_maps.append(f"{len(audio_maps) + 1}:a")
        ff += [
            "-map", "0:v", *ffmpeg_video_args(vf, kbps),
        ]
        for m in audio_maps:
            ff += ["-map", m]
        if audio_maps:
            ff += ["-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000"]
        ff += [
            "-f", "segment", "-segment_time", str(SEGMENT_SECONDS), "-segment_format", "mpegts",
            "-segment_wrap", str(max_files), f"{bdir}/seg_%05d.ts",
        ]
        # If the picture stops (leaving Gaming Mode ends gamescope's screen), stop ffmpeg
        # too, so the watchdog restarts capture instead of recording sound alone. "kill 0"
        # ends this capture's own process group (it runs in a session of its own), ffmpeg
        # included. Not ffmpeg's -shortest: that holds back everything while the screen is
        # still and no frames come.
        cmd = f"{{ {gst}; kill -TERM 0; }} | exec {' '.join(shlex.quote(a) for a in ff)}"
        logger.info(f"Starting capture [{engine.name} / {variant}]: {cmd}")
        try:
            log = open(child_log_file(), "ab")
            log.write(f"\n==== {datetime.now()} {engine.name} / {variant}\n{cmd}\n".encode())
            log.flush()
            Plugin.caps_log_pos = log.tell()
            Plugin.proc = await asyncio.create_subprocess_shell(
                cmd, stdout=log, stderr=log, env=engine.env, start_new_session=True,
            )
            log.close()
        except Exception as e:
            logger.exception("Failed to launch capture")
            Plugin.status, Plugin.error = "error", f"Could not start capture: {e}"
            await self._emit_status()
            return
        Plugin.engine = engine
        tracks = (["game"] if use_audio else []) + (["mic"] if mic else [])
        Plugin.audio_tracks = tracks
        Plugin.engine_desc = f"{engine.name} ({w}x{h}, {variant}, {'aac ' + '+'.join(tracks) if tracks else 'no audio'})"
        Plugin.audio_codec = "aac" if tracks else None
        Plugin.audio_lead = AUDIO_LEAD if tracks else 0.0
        Plugin.started_at = time.time()
        Plugin.status, Plugin.error = "running", ""
        await self._emit_status()

    async def _stop(self):
        async with self._lock():
            await self._stop_now()

    async def _stop_now(self):
        proc = Plugin.proc
        Plugin.proc = None
        Plugin.screen_changed = False
        if proc and proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGINT)
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        if proc:
            # ffmpeg exiting doesn't end the whole capture: gst-launch takes a moment to shut
            # down after it. Give the rest of its process group that moment, then end what's
            # left, so _kill_strays doesn't count our own capture as a leftover one.
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and group_alive(proc.pid):
                await asyncio.sleep(0.1)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        await self._kill_strays()
        Plugin.status = "stopped"
        await self._emit_status()

    async def _restart(self):
        async with self._lock():
            await self._stop_now()
            Plugin.failures = 0
            if Plugin.settings.get("enabled", True):
                await self._start_now()

    async def _watchdog(self):
        self._slept()  # start counting from now
        while True:
            await asyncio.sleep(3)
            slept = self._slept()
            try:
                if Plugin.share and not Plugin.share.closed:
                    if slept > SLEEP_GAP:
                        Plugin.share.stop("the Deck slept")
                    elif Plugin.share.popup_gone():
                        Plugin.share.stop("the Share pop-up went away")
            except Exception:
                logger.exception("share check")
            if slept > SLEEP_GAP:
                Plugin.upload_probe_at = 0.0  # look for the server right after a wake
                try:
                    await self._after_sleep(slept)
                except Exception:
                    logger.exception("after sleep")
                continue
            try:
                await self._check_upload_server()
            except Exception:
                logger.exception("upload server check")
            try:
                self._prune_parts()
            except Exception:
                logger.exception("prune parts")
            try:
                self._track_empty_buffer()
            except Exception:
                logger.exception("empty buffer check")
            try:
                await self._check_memory()
            except Exception:
                logger.exception("memory check")
            try:
                await self._check_disk()
            except Exception:
                logger.exception("disk space check")
            try:
                await self._check_screen()
            except Exception:
                logger.exception("screen check")
            try:
                if Plugin.reader and not Plugin.reader.active:
                    Plugin.reader.scan()  # controller reappears after sleep/resume
            except Exception:
                logger.exception("button reader rescan")
            try:
                if not Plugin.settings.get("enabled", True) or Plugin.status == "error" or Plugin.testing:
                    continue
                proc = Plugin.proc
                if proc is None:
                    await self._start()
                    continue
                if proc.returncode is not None:
                    ran_for = time.time() - Plugin.started_at
                    logger.warning(f"Capture exited with {proc.returncode} after {ran_for:.0f}s")
                    Plugin.proc = None
                    if ran_for < 10:
                        # Failed fast: try the next encoder variant / engine.
                        Plugin.failures += 1
                        Plugin.variant_index += 1
                        if Plugin.failures >= MAX_START_FAILURES or Plugin.failures >= len(self._variants()):
                            Plugin.status = "error"
                            Plugin.error = "Capture keeps failing to start. See Settings › Troubleshooting."
                            await self._emit_status()
                            continue
                    else:
                        Plugin.failures = 0
                    await self._start()
                elif time.time() - Plugin.started_at > 10:
                    Plugin.failures = 0
            except Exception:
                logger.exception("watchdog")

    def _on_buttons(self, buttons: int):
        if Plugin.combo_recording > time.monotonic():
            # Setting a new combo: report what's held, and save nothing meanwhile.
            live = tuple(b for b in BUTTON_NAMES if (buttons >> b) & 1)
            if live != Plugin.combo_live:
                Plugin.combo_live = live
                asyncio.ensure_future(decky.emit("combo_live", list(live), combo_name(live) if live else ""))
            down = False
        else:
            bits = combo_bits(Plugin.settings.get("combo"))
            down = all((buttons >> b) & 1 for b in bits)
        if down != Plugin.combo_down:
            Plugin.combo_down = down
            asyncio.ensure_future(decky.emit("combo", down))

    async def _emit_status(self):
        try:
            await decky.emit("status", await self.get_state())
        except Exception:
            pass

    # ----------------------------- save clip ---------------------------- #

    def _segments(self) -> list[Path]:
        if not Plugin.buffer_dir:
            return []
        segs = []
        since = Plugin.started_at - 2  # files from before this capture started aren't its own
        for p in Plugin.buffer_dir.glob("seg_*.ts"):
            try:
                st = p.stat()
                if st.st_size > 0 and st.st_mtime >= since:
                    segs.append((st.st_mtime, p))
            except FileNotFoundError:
                pass
        segs.sort()
        return [p for _, p in segs]

    def _timed_segments(self) -> list[tuple[float, float, Path]]:
        """(start, end, path) in wall-clock time. A segment's file is last written when
        it ends, so its end is its mtime and its start is the previous segment's end."""
        out = []
        prev = None
        for p in self._segments():
            try:
                end = p.stat().st_mtime
            except FileNotFoundError:
                continue
            # After a gap (capture restarted) we don't know the start; assume a full segment.
            start = prev if prev is not None and end - prev < SEGMENT_SECONDS * 3 else end - SEGMENT_SECONDS
            out.append((start, end, p))
            prev = end
        return out

    # ---- Sleep: keep what was recorded before it ---- #
    #
    # When the Deck wakes, the clock jumps by the time it slept and PulseAudio's audio
    # timestamps go wrong for a while (they even run backwards), so the sound after a wake
    # was lost from clips. On waking, the capture is restarted with fresh timestamps, and
    # the files recorded before the sleep are kept as an earlier "part". Saving joins the
    # parts on one line of recorded time (sleeps left out); the length limit counts them all.

    @staticmethod
    def _sleep_clock() -> float | None:
        boot = getattr(time, "CLOCK_BOOTTIME", None)  # Linux: keeps counting during sleep
        if boot is None:
            return None
        try:
            return time.clock_gettime(boot) - time.monotonic()  # grows by each sleep
        except OSError:
            return None

    def _slept(self) -> float:
        """Seconds the Deck slept since the last call (0: it didn't, or can't tell)."""
        mark = self._sleep_clock()
        if mark is None:
            return 0.0
        prev, Plugin.sleep_mark = Plugin.sleep_mark, mark
        return 0.0 if prev is None else max(0.0, mark - prev)

    async def _after_sleep(self, slept: float):
        """Restart the capture after a sleep, keeping what was recorded before it."""
        async with self._lock():
            if Plugin.status != "running" or not Plugin.buffer_dir:
                return
            asleep_at = time.time() - slept  # the sleep began no later than this
            logger.info(f"Woke after {slept:.0f}s asleep: restarting the capture, keeping the buffer")
            await self._stop_now()
            bdir = Plugin.buffer_dir
            keep = []
            # Files finished before the sleep are kept. The one being written when the Deck
            # slept, and anything after the wake, have broken timestamps: dropped.
            for f in bdir.glob("seg_*.ts"):
                try:
                    st = f.stat()
                except FileNotFoundError:
                    continue
                if st.st_size > 0 and Plugin.started_at - 2 <= st.st_mtime < asleep_at:
                    keep.append(f)
                else:
                    f.unlink()
            if keep:
                pdir = bdir / PARTS_DIR
                pdir.mkdir(parents=True, exist_ok=True)
                n = 1 + max([int(x.name) for x in pdir.iterdir() if x.is_dir() and x.name.isdigit()] or [0])
                (pdir / str(n)).mkdir()
                for f in keep:
                    os.rename(f, pdir / str(n) / f.name)  # same folder tree: keeps the file's time
            Plugin.failures = 0
            await self._start_now(keep_parts=True)

    def _old_parts(self) -> list[list[Path]]:
        """Buffer kept from before each sleep, oldest part first, each part's files in order."""
        d = Plugin.buffer_dir / PARTS_DIR if Plugin.buffer_dir else None
        parts = []
        if not d or not d.is_dir():
            return parts
        for pd in sorted((x for x in d.iterdir() if x.is_dir() and x.name.isdigit()), key=lambda x: int(x.name)):
            files = []
            for f in pd.glob("seg_*.ts"):
                try:
                    st = f.stat()
                except FileNotFoundError:
                    continue
                if st.st_size > 0:
                    files.append((st.st_mtime, f))
            files.sort()
            if files:
                parts.append([f for _, f in files])
        return parts

    def _prune_parts(self):
        """Keep the whole buffer, sleep parts included, within the length limit: the
        oldest files go first."""
        parts = self._old_parts()
        if not parts:
            return
        minutes = int(Plugin.settings.get("buffer_minutes", 10))
        extra = sum(len(p) for p in parts) + len(self._segments()) - (math.ceil(minutes * 60 / SEGMENT_SECONDS) + 3)
        for files in parts:
            for f in files:
                if extra <= 0:
                    break
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass
                extra -= 1
        for pd in (Plugin.buffer_dir / PARTS_DIR).iterdir():
            try:
                pd.rmdir()  # only if empty
            except OSError:
                pass

    def _all_timed(self) -> list[tuple[float, float, Path, int]]:
        """Every buffer file as (start, end, path, part) on one line of recorded time: the
        current part on the clock, each earlier part moved up to end where the next begins
        (sleeps left out). An earlier part ends `lead` s before its last file does: the
        sound for those last moments was still on its way when the Deck slept."""
        lead = Plugin.audio_lead if Plugin.audio_codec else 0.0
        parts = []
        for files in self._old_parts():
            timed, prev = [], None
            for f in files:
                try:
                    end = f.stat().st_mtime
                except FileNotFoundError:
                    continue
                start = prev if prev is not None and end - prev < SEGMENT_SECONDS * 3 else end - SEGMENT_SECONDS
                timed.append((start, end, f))
                prev = end
            if timed:
                parts.append(timed)
        parts.append(self._timed_segments())
        out = []
        next_start = None if parts[-1] else Plugin.started_at
        for i in range(len(parts) - 1, -1, -1):
            p = parts[i]
            if not p:
                continue
            shift = 0.0 if next_start is None else next_start - (p[-1][1] - lead)
            out = [(a + shift, b + shift, f, i) for a, b, f in p] + out
            next_start = p[0][0] + shift
        return out

    def _resolve_save_dir(self) -> tuple[Path, str]:
        """Returns (folder, note). Falls back to internal storage if the SD card is gone."""
        chosen = (Plugin.settings.get("save_dir") or "").strip()
        if chosen:
            p = Path(chosen)
            mount = next((m["mount"] for m in removable_mounts() if chosen.startswith(m["mount"])), None)
            if chosen.startswith("/run/media/") and not mount:
                return Path(default_save_dir()), "SD card not found, saved to internal storage"
            try:
                p.mkdir(parents=True, exist_ok=True)
                if os.access(p, os.W_OK):
                    return p, ""
            except Exception:
                pass
            return Path(default_save_dir()), "Save folder not writable, saved to internal storage"
        return Path(default_save_dir()), ""

    async def _track_lengths(self, clip: Path) -> list[float]:
        """Each track's length in seconds (empty if unreadable)."""
        rc, out = await run_cmd(["ffprobe", "-v", "quiet", "-show_entries", "stream=duration",
                                 "-of", "csv=p=0", str(clip)], clean_env(), timeout=30)
        lens = []
        for line in out.split():
            try:
                lens.append(float(line.strip(",")))
            except ValueError:
                pass
        return lens if rc == 0 else []

    async def _start_points(self, first: Path, lead: float) -> tuple[float, list[float]] | None:
        """(0, per audio track the packet to start that track with), see cut_args. Each input
        of the cut uses one stream, and ffmpeg counts an input's time from the first packet
        of the stream it uses: the picture from its first frame, each audio track from its
        own first packet (in a capture's first file that is ~0.5 s after the first frame,
        the audio being stamped `lead` late). None if the file can't be read."""
        rc, out = await run_cmd(["ffprobe", "-v", "quiet", "-probesize", "50M", "-analyzeduration", "30M",
                                 "-show_entries", "format=start_time:stream=index,codec_type",
                                 "-show_entries", "packet=stream_index,pts_time",
                                 "-read_intervals", f"%+{lead + 1.5:.1f}", "-of", "json", str(first)],
                                clean_env(), timeout=30)
        try:
            j = json.loads(out)
            kinds = {st["index"]: st["codec_type"] for st in j["streams"]}
            audio = sorted(i for i, k in kinds.items() if k == "audio")
            pk = [(p["stream_index"], float(p["pts_time"])) for p in j["packets"] if "pts_time" in p]
            frame = min(t for i, t in pk if kinds.get(i) == "video")
            want = frame + lead - 1024 / 48000  # one AAC packet before the frame
            packets = []
            for a in audio:
                times = [t for i, t in pk if i == a]
                at = min(times, key=lambda t: abs(t - want))
                if abs(at - want) > 0.05:
                    return None
                packets.append(at - min(times))  # from this track's own first packet
            if len(packets) != len(audio):
                return None
            return 0.0, packets
        except Exception:
            return None

    async def save_clip(self, seconds: float = 60, app_name: str = "", end_offset: float = 0):
        """Save the last `seconds` of the buffer, ending `end_offset` seconds ago.

        end_offset lets the clip end when the button combo was first pressed, so the
        hold itself (tick sounds, screenshot flash) is not in the clip.
        """
        if Plugin.saving:
            return {"ok": False, "error": "Still saving the previous clip"}
        if Plugin.status != "running":
            return {"ok": False, "error": Plugin.error or "Replay buffer is not running"}
        Plugin.saving = True
        try:
            seconds = max(1.0, float(seconds))
            end_offset = max(0.0, float(end_offset))
            # The clip is the wall-clock window [press - seconds, press].
            end_t = time.time() - end_offset
            start_t = end_t - seconds
            lead = Plugin.audio_lead if Plugin.audio_codec else 0.0
            if lead:
                # The last moments' audio is written into the buffer `lead` seconds late
                # (with the video it's interleaved with): wait for it before cutting.
                await asyncio.sleep(max(0.0, end_t + lead + 1.0 - time.time()))
            # On one line of recorded time: a clip that reaches back past a sleep carries on
            # from before it.
            timed = [t for t in self._all_timed() if t[1] > start_t and t[0] < end_t + lead]
            if not timed:
                return {"ok": False, "error": "Replay buffer is empty, try again in a few seconds"}
            # The clip starts where its first buffer file starts: always a keyframe, so the
            # picture and the sound start together. (Cutting mid-file made the video begin at
            # the next keyframe, up to 2 s after the sound, and Steam's player then showed
            # picture and sound out of step after every seek.) Up to 2 s longer than asked.
            short = timed[0][0] > start_t + 1.5         # buffer didn't reach back far enough
            # One piece per part (normally just one), each cut on its own timestamps.
            pieces = []
            last_part = max(t[3] for t in self._all_timed())
            for part in sorted({t[3] for t in timed}):
                group = [t for t in timed if t[3] == part]
                end = end_t if part == last_part else min(end_t, group[-1][1] - lead)
                if end - group[0][0] >= 0.3:
                    pieces.append(([f for _, _, f, _ in group], end - group[0][0]))
            if not pieces:
                return {"ok": False, "error": "Replay buffer is empty, try again in a few seconds"}
            length = max(1.0, sum(n for _, n in pieces))
            save_note = self._note_save(seconds, end_offset, start_t, end_t, lead, timed, pieces)

            out_dir, note = self._resolve_save_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
            label = fmt_duration(length).replace(":", "m") + "s"
            out = out_dir / f"{safe_filename(app_name)} {stamp} ({label}).mp4"

            token = secrets.token_hex(4)
            made = []  # hidden piece files, removed at the end
            try:
                for i, (files, n) in enumerate(pieces):
                    dest = out if len(pieces) == 1 else out_dir / f".{out.stem}.piece{i}-{token}.mp4"
                    start = await self._start_points(files[0], lead) if lead else None
                    if lead and start is None:
                        logger.warning(f"Couldn't read where {files[0].name} starts; the sound may be up to 21 ms early")
                    if dest != out:
                        made.append(dest)
                    # The files' paths go in a list file: 60 minutes of them is too long for
                    # one command-line argument.
                    listing = out_dir / f".{out.stem}.files{i}-{token}.txt"
                    listing.write_text("".join(f"{f.as_posix()}\n" for f in files), encoding="utf-8")
                    made.append(listing)
                    args = cut_args(files, lead, max(0.3, n), Plugin.audio_tracks, Plugin.audio_codec, dest, start, listing)
                    need = len(files) * (1 + (len(start[1]) if start else 1)) + 32
                    if Plugin.open_files and need > Plugin.open_files:
                        save_note.append(f"Needs about {need} open files, the limit is {Plugin.open_files}: may fail")
                    save_note.append(f"Piece {i + 1}: start points {start}, cut: "
                                     + " ".join(f"{a} {args[j + 1]}" for j, a in enumerate(args)
                                                if a in ("-ss", "-t", "-itsoffset")))
                    rc, log = await run_cmd(args, clean_env(), timeout=max(300, n))
                    if rc != 0 or not dest.exists() or dest.stat().st_size == 0:
                        break
                    if i < len(pieces) - 1:
                        # A piece that another follows must end where its shortest track ends:
                        # without edit lists the next piece's sound plays right after this
                        # piece's sound, so a picture longer than its sound (the sound for the
                        # last moments before a sleep never arrived) would put the rest early.
                        lens = await self._track_lengths(dest)
                        if lens and max(lens) - min(lens) > 0.03:
                            rc, log = await run_cmd(cut_args(files, lead, min(lens), Plugin.audio_tracks,
                                                             Plugin.audio_codec, dest, start, listing), clean_env(), timeout=max(300, n))
                            if rc != 0 or not dest.exists() or dest.stat().st_size == 0:
                                break
                else:
                    if len(pieces) > 1:
                        # Join the pieces (all MP4s made the same way) one after another.
                        lst = out_dir / f".{out.stem}.pieces-{token}.txt"
                        made.append(lst)
                        lst.write_text("".join("file '" + str(m).replace("'", "'" + chr(92) + "''") + "'" + chr(10)
                                               for m in made if m.suffix == ".mp4"), encoding="utf-8")
                        rc, log = await run_cmd(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                                 "-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0", "-c", "copy"]
                                                + track_names(Plugin.audio_tracks)
                                                + ["-use_editlist", "0", "-movflags", "+faststart", str(out)],
                                                clean_env(), timeout=max(300, length))
            finally:
                for m in made:
                    try:
                        m.unlink()
                    except FileNotFoundError:
                        pass
            if rc != 0 or not out.exists() or out.stat().st_size == 0:
                try:
                    out.unlink()
                except FileNotFoundError:
                    pass
                save_note.append(f"Result: ffmpeg failed ({rc}): {log.strip()[-200:]}")
                logger.error(f"ffmpeg failed ({rc}): {log}")
                return {"ok": False, "error": f"ffmpeg failed: {log.strip()[-200:]}"}
            if len(pieces) > 1:
                logger.info(f"Clip joined from {len(pieces)} parts (the Deck slept in between)")

            duration = length
            rc, probe = await run_cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                       "-of", "csv=p=0", str(out)], clean_env(), timeout=30)
            try:
                if rc == 0:
                    duration = float(probe.strip())
            except ValueError:
                pass
            logger.info(f"Saved clip {out} ({duration:.1f}s)")
            save_note.append(f"Result: {out.name}, {duration:.2f} s long (asked {seconds:.0f} s, window {length:.2f} s)")
            save_note += await self._stream_starts(out)
            if Plugin.settings.get("upload_auto"):
                self._enqueue(out, True, game=app_name or "Replay")
            return {"ok": True, "seconds": duration, "label": fmt_duration(duration),
                    "path": str(out), "folder": str(out_dir), "note": note,
                    "requested": seconds, "short": short}
        except Exception as e:
            logger.exception("save_clip failed")
            return {"ok": False, "error": str(e)}
        finally:
            Plugin.saving = False

    # ---- Diagnostics: how the buffer's files line up, and how the last save was cut ---- #

    def _note_save(self, seconds, end_offset, start_t, end_t, lead, timed, pieces) -> list[str]:
        """Start Plugin.last_save for this save (save_clip adds the cut and the result). The
        list is shared, so what's added later shows up in Diagnostics too."""
        now = time.time()
        ago = lambda t: f"{now - t:.1f} s ago"
        note = [f"Saved at {datetime.now().strftime('%H:%M:%S')}: asked {seconds:.0f} s, ending {end_offset:.1f} s "
                f"before the press; window {ago(start_t)} to {ago(end_t)}, audio lead {lead:.2f} s",
                f"Buffer files in the window: {len(timed)}, first {timed[0][2].name} (part {timed[0][3]}, "
                f"{ago(timed[0][0])} to {ago(timed[0][1])}), last {timed[-1][2].name} (part {timed[-1][3]}, "
                f"{ago(timed[-1][0])} to {ago(timed[-1][1])})",
                f"Pieces: {len(pieces)}, lengths " + ", ".join(f"{n:.2f} s ({len(f)} files)" for f, n in pieces)]
        Plugin.last_save = note
        return note

    async def _stream_starts(self, path: Path) -> list[str]:
        """Each stream's start and length inside a file, by its own timestamps."""
        rc, out = await run_cmd(["ffprobe", "-v", "error", "-show_entries",
                                 "format=start_time,duration:stream=codec_type,start_time,duration",
                                 "-of", "json", str(path)], clean_env(), timeout=10)
        try:
            j = json.loads(out) if rc == 0 else {}
        except ValueError:
            j = {}
        if not j:
            return [f"   (couldn't read {path.name}: {out.strip()[-120:]})"]
        num = lambda v: f"{float(v):.3f}" if v not in (None, "N/A") else "?"
        f = j.get("format", {})
        streams = ", ".join(f"{st.get('codec_type')} from {num(st.get('start_time'))}"
                            + (f" for {num(st.get('duration'))}" if st.get("duration") not in (None, "N/A") else "")
                            for st in j.get("streams", []))
        return [f"   timestamps: starts {num(f.get('start_time'))}, lasts {num(f.get('duration'))}; {streams}"]

    async def _buffer_files_report(self) -> list[str]:
        """The buffer's files in the order they were written (sleep parts first): when each
        was written, its size, and where its own timestamps put it. Shows whether new files
        keep arriving, and whether their timestamps run with the clock (a jump or a slow
        timeline makes saves cut the wrong stretch)."""
        files = [(f, f"part {i}") for i, part in enumerate(self._old_parts(), 1) for f in part]
        files += [(f, "now") for f in self._segments()]
        if not files:
            return ["No buffer files"]
        now = time.time()
        pick = files if len(files) <= 18 else files[:3] + [None] + files[-15:]
        lines = [f"{len(files)} files; showing {'all' if len(files) <= 18 else 'the oldest 3 and newest 15'}"]
        rows = []
        for item in pick:
            if item is None:
                lines.append("   …")
                rows.append(None)
                continue
            f, part = item
            try:
                st = f.stat()
            except FileNotFoundError:
                continue
            rc, out = await run_cmd(["ffprobe", "-v", "error", "-show_entries", "format=start_time,duration",
                                     "-of", "csv=p=0", str(f)], clean_env(), timeout=5)
            try:
                start, dur = (float(x) for x in out.strip().split(",")[:2])
            except ValueError:
                start = dur = None
            rows.append((st.st_mtime, start, dur))
            prev = rows[-2] if len(rows) > 1 else None  # None after the "…" gap
            jump = ""
            if prev and prev[1] is not None and start is not None:
                gap = start - (prev[1] + prev[2])
                wall = st.st_mtime - prev[0]
                if abs(gap) > 0.05:
                    jump = f"  ← timestamps jump {gap:+.3f} s"
                if abs(wall - dur) > 0.5:
                    jump += f"  ← written {wall:.2f} s after the one before"
            lines.append(f"   {f.name} ({part}): written {now - st.st_mtime:.1f} s ago, {st.st_size // 1024} KB, "
                         + (f"timestamps {start:.3f} to {start + dur:.3f}" if start is not None else f"unreadable ({out.strip()[-80:]})")
                         + jump)
        good = [r for r in rows if r and r[1] is not None]
        if len(good) >= 2:
            tail = good[-min(15, len(good)):]
            wall = tail[-1][0] - tail[0][0]
            stamps = (tail[-1][1] + tail[-1][2]) - (tail[0][1] + tail[0][2])
            lines.insert(1, f"Newest files: written over {wall:.2f} s, their timestamps cover {stamps:.2f} s"
                         + (f"  ← timestamps run {'slow' if stamps < wall else 'fast'} by {abs(1 - stamps / wall) * 100:.0f}%"
                            if wall > 1 and abs(stamps - wall) > 0.5 else ""))
        return lines

    # ----------------------------- frontend API ------------------------- #

    def _buffer_bytes(self) -> int:
        """Space the buffer takes right now (RAM, or the SSD for long buffers): every file in
        its folder, earlier parts from before a sleep included."""
        total = 0
        if not Plugin.buffer_dir:
            return 0
        for dirpath, _, files in os.walk(Plugin.buffer_dir):
            for name in files:
                try:
                    total += os.stat(os.path.join(dirpath, name)).st_size
                except OSError:
                    pass
        return total

    def _buffered_seconds(self) -> float:
        timed = self._all_timed() if Plugin.status == "running" else []
        return (timed[-1][1] - timed[0][0]) if timed else 0  # recorded time, sleeps left out

    def _track_empty_buffer(self):
        """Note how long recording has been switched on with nothing in the buffer. Only
        noted, nothing is done about it: the panel shows a hint (see get_state)."""
        trying = Plugin.settings.get("enabled", True) and Plugin.status != "waiting"
        if not trying or round(self._buffered_seconds()) > 0:
            Plugin.empty_since = None
        elif Plugin.empty_since is None:
            Plugin.empty_since = time.time()

    async def _run_test(self, pipeline: str, env: dict, timeout: float = TEST_SECONDS) -> tuple[int, str]:
        return await self._run_proc(["gst-launch-1.0", "-v"] + pipeline.split(" "), env, timeout)

    async def _run_proc(self, args: list[str] | str, env: dict, timeout: float) -> tuple[int, str]:
        """Run a command (a list) or a shell line (a str) in a session of its own, up to timeout
        seconds, killed after that. Returns (exit code, 124 if it timed out; output)."""
        try:
            if isinstance(args, str):
                proc = await asyncio.create_subprocess_shell(
                    args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
                    start_new_session=True)
            else:
                proc = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
                    start_new_session=True)
        except FileNotFoundError:
            return 127, f"{args if isinstance(args, str) else args[0]}: not found"
        chunks = []

        async def read():
            while True:
                b = await proc.stdout.read(65536)
                if not b:
                    break
                chunks.append(b)
                if sum(len(c) for c in chunks) > 4 * 1024 * 1024:
                    break
        rc = None
        try:
            await asyncio.wait_for(read(), timeout=timeout)
            rc = await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            rc = 124
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass
        return rc, b"".join(chunks).decode(errors="replace")

    async def capture_test(self):
        if Plugin.testing:
            return {"ok": False, "busy": True}
        Plugin.testing = True
        lines = [f"Run at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}, {TEST_SECONDS} s per way"]
        got = tried = 0
        try:
            async with self._lock():
                await self._stop_now()
            engine = Plugin.engine or (Plugin.engines[0] if Plugin.engines else None)
            env = dict(engine.env if engine else clean_env())
            env.update({"GST_DEBUG": "pipewiresrc:5", "GST_DEBUG_NO_COLOR": "1"})
            if engine:
                lines.append(f"Engine: {engine.name}")
            _, ver = await run_cmd(["gst-launch-1.0", "--version"], env, timeout=10)
            gv = re.search(r"^GStreamer\s+(\S+)", ver, re.M)  # (the last line is the packager's web address)
            lines.append(f"GStreamer: {gv.group(1) if gv else '?'}")
            _, info = await run_cmd(["gst-inspect-1.0", "pipewiresrc"], env, timeout=20)
            v = re.search(r"^\s*Version\s+(\S+)", info, re.M)
            lines.append(f"pipewiresrc: {v.group(1) if v else '?'}")
            w, h = Plugin.caps_first or (1280, 800)  # the buffer's last picture size (_find_screen clears it)
            await self._find_screen(env)
            lines.append(f"Screen source: {Plugin.screen_note or '?'}")
            if not gamescope_running():
                lines.append("Not tested: Gaming Mode isn't running")
                return {"ok": False, "summary": "Gaming Mode isn't running"}
            src = Plugin.screen_src
            fmt = "videoconvert ! video/x-raw,format=BGRx"
            ways = [
                ("As the buffer does it", screen_grab(src, w, h, " num-buffers=3")),
                ("Without scaling", screen_grab(src, w, h, " num-buffers=3", scale=False)),
                ("Without keepalive", f"{src} num-buffers=3 ! {fmt}"),
                ("Any raw video format", f"{src} num-buffers=3 ! video/x-raw"),
            ]
            if "target-object" in src and Plugin.screen_node_id is not None:
                ways.append(("By node id", f"pipewiresrc path={Plugin.screen_node_id} num-buffers=3 ! {fmt}"))
            # Then the whole chain the buffer runs: the screen grab piped into ffmpeg, once
            # only counting frames, once encoded as the buffer does it, for
            # ENCODE_TEST_SECONDS. Shows whether frames reach ffmpeg, and whether they become
            # video at about the bitrate asked for.
            kbps = self._video_kbps()
            enc_ways = [
                ("Frames reach ffmpeg (no encoding)", None),
                ("GPU encoder as the buffer does it", "hwupload"),
            ]
            total = len(ways) + len(enc_ways)
            raw = []
            for i, (name, pipe) in enumerate(ways, 1):
                await decky.emit("capture_test_progress", i, total, name)
                began = time.monotonic()
                pipeline = f"{pipe} ! fakesink sync=false silent=false"
                rc, out = await self._run_test(pipeline, env)
                # Each way stays on screen at least TEST_MIN_SHOW s, so its name can be read.
                await asyncio.sleep(max(0.0, TEST_MIN_SHOW - (time.monotonic() - began)))
                verdict, caps, notes = test_verdict(out, rc)
                tried += 1
                got += verdict.startswith("got frames")
                lines.append(f"{i}. {name}: {verdict}")
                if caps:
                    lines.append(f"   format: {caps[:300]}")
                if len(notes) > 10:  # how it started and how it ended
                    notes = notes[:4] + ["…"] + notes[-6:]
                for n in notes:
                    lines.append(f"   {n}")
                raw.append(f"==== {i}. {name} (exit {rc})\n{pipeline}\n{out}")
                logger.info(f"Capture test {i} ({name}): {verdict}")
            lines.append(f"Whole chain (screen into ffmpeg, {ENCODE_TEST_SECONDS} s of video each, {kbps} kbps):")
            plain_env = {k: v for k, v in env.items() if not k.startswith("GST_DEBUG")}
            tmp = Path("/dev/shm" if Path("/dev/shm").is_dir() else tempfile.gettempdir()) / f"{PLUGIN_SLUG}-enctest"
            tmp.mkdir(parents=True, exist_ok=True)
            enc_ok = 0
            for k, (name, variant) in enumerate(enc_ways, len(ways) + 1):
                await decky.emit("capture_test_progress", k, total, name)
                began = time.monotonic()
                out_file = tmp / f"{k}.ts"
                cmd = encode_test_cmd(src, w, h, variant, kbps, str(out_file))
                rc, out = await self._run_proc(cmd, plain_env, ENCODE_TEST_SECONDS + 10)
                await asyncio.sleep(max(0.0, TEST_MIN_SHOW - (time.monotonic() - began)))
                size = out_file.stat().st_size if out_file.exists() else 0
                verdict, notes = encode_verdict(out, rc, size, variant is None, 0 if variant is None else kbps)
                enc_ok += verdict.startswith(("made video", "frames reached"))
                lines.append(f"{k}. {name}: {verdict}")
                for n in notes:
                    lines.append(f"   {n}")
                raw.append(f"==== {k}. {name} (exit {rc})\n{cmd}\n{out}")
                logger.info(f"Capture test {k} ({name}): {verdict}")
                try:
                    out_file.unlink()
                except OSError:
                    pass
            shutil.rmtree(tmp, ignore_errors=True)
            try:
                (Path(decky.DECKY_PLUGIN_LOG_DIR) / "capture-test.log").write_text("\n".join(raw))
                lines.append("Full output: capture-test.log in the plugin's log folder")
            except OSError:
                pass
            return {"ok": True, "summary": f"{got} of {tried} ways got frames, {enc_ok} of {len(enc_ways)} made video"}
        except Exception as e:
            logger.exception("capture test")
            lines.append(f"Test stopped: {e}")
            return {"ok": False, "summary": str(e)}
        finally:
            Plugin.test_report = [mask_ids(l) for l in lines]
            Plugin.testing = False
            try:
                if Plugin.settings.get("enabled", True):
                    await self._restart()
            except Exception:
                logger.exception("restart after capture test")

    # ---- Memory safe mode and disk space ---- #

    @staticmethod
    def _bytes_per_second() -> float:
        return (Plugin._video_kbps() + AUDIO_KBPS * Plugin._audio_tracks_planned()) * 1000 / 8

    @staticmethod
    def _recording() -> bool:
        return Plugin.status == "running" and bool(Plugin.proc) and Plugin.proc.returncode is None

    @staticmethod
    def _ram_buffer() -> bool:
        return bool(Plugin.buffer_dir) and str(Plugin.buffer_dir).startswith("/dev/shm")

    async def _check_memory(self):
        """Every watchdog tick while recording to RAM: note the lowest available memory (for
        Diagnostics), lock the buffer's size the first time it's under MEM_LOW_BYTES, and keep
        a locked buffer within its size. Nothing unlocks it but the user (or a fresh start)."""
        if not self._recording() or not self._ram_buffer():
            return
        avail = mem_available()
        if avail is not None and (Plugin.mem_lowest is None or avail < Plugin.mem_lowest):
            Plugin.mem_lowest, Plugin.mem_lowest_at = avail, time.time()
        if Plugin.mem_cap is None:
            if avail is not None and avail < MEM_LOW_BYTES:
                await self._lock_memory(avail, trim=True)
        else:
            self._hold_mem_cap()

    async def _lock_memory(self, avail: int, trim: bool):
        size = self._buffer_bytes()
        cap = int(size * (1 - MEM_TRIM)) if trim else size
        Plugin.mem_cap = max(cap, int(self._bytes_per_second() * MEM_FLOOR_SECONDS))
        Plugin.mem_locked_at = time.time()
        Plugin.mem_trimmed += self._hold_mem_cap()
        logger.warning(f"Low memory ({mb_text(avail)} available): buffer held to {mb_text(Plugin.mem_cap)}"
                       f" (was {mb_text(size)})")
        if not Plugin.mem_toasted:
            Plugin.mem_toasted = True
            await decky.emit("low_memory")
        await self._emit_status()

    def _hold_mem_cap(self) -> int:
        """Delete the oldest buffer files (sleep parts first) until the buffer fits its locked
        size. The newest two files stay: one of them is being written. Returns bytes freed."""
        if Plugin.mem_cap is None:
            return 0
        total = self._buffer_bytes()
        if total <= Plugin.mem_cap:
            return 0
        files = [f for part in self._old_parts() for f in part] + self._segments()[:-2]
        freed = 0
        for f in files:
            if total - freed <= Plugin.mem_cap:
                break
            try:
                size = f.stat().st_size
                f.unlink()
                freed += size
            except FileNotFoundError:
                pass
        pdir = Plugin.buffer_dir / PARTS_DIR if Plugin.buffer_dir else None
        if pdir and pdir.is_dir():
            for pd in pdir.iterdir():
                try:
                    pd.rmdir()  # only if empty
                except OSError:
                    pass
        return freed

    async def clear_memory_lock(self):
        """The panel's Clear: let the RAM buffer grow back to its full length. If memory is
        still low it locks again at its current size, without another toast."""
        if Plugin.mem_cap is not None:
            logger.info("Memory safe mode cleared by the user")
        Plugin.mem_cap = None
        avail = mem_available()
        if self._recording() and self._ram_buffer() and avail is not None and avail < MEM_LOW_BYTES:
            await self._lock_memory(avail, trim=False)
        return await self.get_state()

    def _disk_numbers(self) -> tuple[int, int]:
        """(bytes the SSD buffer needs at the current settings, bytes it has room for): free
        space plus what the buffer already holds there, since it reuses that space."""
        minutes = int(Plugin.settings.get("buffer_minutes", 10))
        need = int(self._bytes_per_second() * minutes * 60 * DISK_MARGIN)
        try:
            room = shutil.disk_usage(deck_home()).free
        except OSError:
            return need, need  # can't tell: don't warn
        if Plugin.buffer_dir and not self._ram_buffer():
            room += self._buffer_bytes()
        return need, room

    async def _check_disk(self):
        """Every watchdog tick while recording to the SSD: warn (toast once, panel line while
        it lasts) when the drive can't hold the whole buffer. Only a warning."""
        if not self._recording() or self._ram_buffer() or not Plugin.buffer_dir:
            short = False
        else:
            Plugin.disk_need, Plugin.disk_room = self._disk_numbers()
            short = Plugin.disk_room < Plugin.disk_need
        if short != Plugin.disk_short:
            Plugin.disk_short = short
            if short:
                logger.warning(f"Low disk space for the buffer: needs about {mb_text(Plugin.disk_need)},"
                               f" room for {mb_text(Plugin.disk_room)}")
                if not Plugin.disk_toasted:
                    Plugin.disk_toasted = True
                    await decky.emit("low_disk", mb_text(Plugin.disk_need), mb_text(Plugin.disk_room))
            await self._emit_status()

    # ----------------------------- sharing ------------------------------ #

    async def share_clip(self, path: str):
        """Start sharing one clip: returns the link and its QR code (rows of 0/1)."""
        clip = Plugin.clip_server.resolve(path) if Plugin.clip_server else None
        if not clip:
            return {"ok": False, "error": "That clip couldn't be found."}
        if Plugin.share:
            Plugin.share.stop("another clip was shared")
            Plugin.share = None
        ip = lan_address()
        if not ip:
            return {"ok": False, "error": "no_network"}
        try:
            share = ShareServer(clip, ip)
            share.start()
        except Exception as e:
            logger.exception("share_clip")
            return {"ok": False, "error": f"Couldn't start sharing: {e}"}
        Plugin.share = share
        rows = ["".join("1" if d else "0" for d in row) for row in qr_matrix(share.url)]
        return {"ok": True, "url": share.url, "qr": rows, "name": clip.name, "size": share.size}

    async def upload_fingerprint(self):
        """Ask the server for its host key (as curl sees it) so the page can offer to trust it."""
        if not Plugin.settings.get("upload_host"):
            return {"ok": False, "error": "Enter the server address first."}
        fp, error = await sftp_fetch_fingerprint(Plugin.settings)
        return {"ok": True, "fingerprint": "SHA256:" + fp} if fp else {"ok": False, "error": error}

    async def trust_fingerprint(self, fingerprint: str):
        Plugin.settings["upload_fingerprint"] = fingerprint.removeprefix("SHA256:").strip()
        await self._save_settings()
        Plugin.upload_paused = ""
        self._wake_uploads()
        return await self.get_state()

    async def test_upload(self):
        """Write a tiny file to the server's folder and remove it again."""
        s = Plugin.settings
        if not s.get("upload_fingerprint"):
            return {"ok": False, "error": "Trust the server first."}
        folder = remote_folder(dict(s, upload_game_folders=False), "")
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / ".better-instant-replay-test"
            probe.write_text("Better Instant Replay connection test\n")
            outcome, remote, error = await sftp_upload_file(s, probe, folder, probe.name, None)
        if outcome != "uploaded":
            return {"ok": False, "error": error}
        await sftp_curl(s, ["-Q", f"rm {_quote(remote)}", sftp_url(s, folder, folder=True)], 60)
        Plugin.upload_paused = ""
        self._wake_uploads()
        return {"ok": True, "message": f"Connected. Clips will go to {folder or 'your home folder'}."}

    async def share_screenshot(self, path: str, at: float = 0.0):
        """Share one frame of a clip (the one at `at` seconds, where the player was paused) as
        a PNG, the same way as a clip. Also returns a small JPEG of it for the pop-up."""
        clip = Plugin.clip_server.resolve(path) if Plugin.clip_server else None
        if not clip:
            return {"ok": False, "error": "That clip couldn't be found."}
        if Plugin.share:
            Plugin.share.stop("something else was shared")
            Plugin.share = None
        ip = lan_address()
        if not ip:
            return {"ok": False, "error": "no_network"}
        at = max(0.0, float(at or 0))
        shots = screenshot_dir()
        shutil.rmtree(shots, ignore_errors=True)  # only the one being shared is kept
        shots.mkdir(parents=True, exist_ok=True)
        stamp = fmt_duration(at).replace(":", "m") + "s"
        out = shots / f"{clip.stem} at {stamp}.png"
        # -ss before -i: seeks to the keyframe before, then decodes up to the exact frame. Paused
        # at the very end there may be no frame left at that time: then the last one before it.
        for t in (at, max(0.0, at - 1.0)):
            rc, log = await run_cmd(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.3f}",
                                     "-i", str(clip), "-frames:v", "1", "-update", "1", str(out)], clean_env(), timeout=30)
            if rc == 0 and out.exists() and out.stat().st_size > 0:
                break
        if rc != 0 or not out.exists() or out.stat().st_size == 0:
            logger.error(f"screenshot failed ({rc}): {log}")
            return {"ok": False, "error": "Couldn't take a screenshot from that clip."}
        preview = shots / "preview.jpg"
        rc, _ = await run_cmd(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(out),
                               "-vf", "scale=480:-2", "-q:v", "4", str(preview)], clean_env(), timeout=30)
        try:
            data = "data:image/jpeg;base64," + base64.b64encode(preview.read_bytes()).decode() if rc == 0 else ""
        except OSError:
            data = ""
        try:
            share = ShareServer(out, ip, image=True)
            share.start()
        except Exception as e:
            logger.exception("share_screenshot")
            return {"ok": False, "error": f"Couldn't start sharing: {e}"}
        Plugin.share = share
        rows = ["".join("1" if d else "0" for d in row) for row in qr_matrix(share.url)]
        return {"ok": True, "url": share.url, "qr": rows, "name": out.name, "size": share.size, "preview": data}

    async def share_report(self, text: str):
        """Share the diagnostics report (the text the panel shows) as a page another device
        can open to copy or download it. Same server, link and QR code as a clip."""
        if Plugin.share:
            Plugin.share.stop("something else was shared")
            Plugin.share = None
        ip = lan_address()
        if not ip:
            return {"ok": False, "error": "no_network"}
        try:
            share = ShareServer(None, ip, report=str(text or ""))
            share.start()
        except Exception as e:
            logger.exception("share_report")
            return {"ok": False, "error": f"Couldn't start sharing: {e}"}
        Plugin.share = share
        rows = ["".join("1" if d else "0" for d in row) for row in qr_matrix(share.url)]
        return {"ok": True, "url": share.url, "qr": rows, "name": "Diagnostics report", "size": share.size}

    async def share_status(self):
        if not Plugin.share:
            return {"state": "closed", "progress": 0, "reason": ""}
        return Plugin.share.status()

    async def stop_share(self):
        if Plugin.share:
            Plugin.share.stop("closed")
            Plugin.share = None
        return {"ok": True}

    # ------------------------------ updates ----------------------------- #

    def _update_file(self) -> Path:
        return Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "update.json"

    def _update_state(self) -> dict:
        u = Plugin.update or {}
        installed = installed_version()
        latest = u.get("latest") or ""
        return {
            "installed": installed,
            "latest": latest,
            "available": bool(latest) and version_key(latest) > version_key(installed),
            "checked_at": u.get("checked_at") or 0,
            "error": u.get("error") or "",
            "checking": Plugin.update_checking,
            "zip_url": LATEST_ZIP_URL,
        }

    async def _check_update(self) -> None:
        if Plugin.update_checking:
            return
        Plugin.update_checking = True
        try:
            # -w prints where the page redirects to without following it.
            rc, out = await run_cmd(
                ["curl", "-sS", "-o", "/dev/null", "--connect-timeout", "10", "--max-time", "20",
                 "-w", "%{redirect_url}", RELEASES_URL + "/latest"],
                clean_env(), timeout=30,
            )
            tag = tag_from_redirect(out) if rc == 0 else ""
            u = dict(Plugin.update or {})
            u["checked_at"] = time.time()
            if tag:
                u["latest"], u["error"] = tag, ""
            else:
                logger.warning(f"update check failed (rc {rc}): {out.strip()[-200:]}")
                u["error"] = ("Couldn't reach GitHub. Check the Deck is online." if rc != 0
                              else "GitHub didn't say which release is newest.")
            Plugin.update = u
            try:
                self._update_file().write_text(json.dumps(u))
            except Exception:
                logger.exception("saving update.json")
        finally:
            Plugin.update_checking = False

    async def _update_loop(self) -> None:
        try:
            Plugin.update = json.loads(self._update_file().read_text())
        except Exception:
            Plugin.update = {}
        await asyncio.sleep(30)  # let capture start and the network come up first
        while True:
            try:
                due = time.time() - (Plugin.update.get("checked_at") or 0) >= UPDATE_EVERY
                if Plugin.settings.get("update_check", True) and due:
                    await self._check_update()
            except Exception:
                logger.exception("update check")
            await asyncio.sleep(600)

    async def check_for_update(self):
        """The Check now button. Within UPDATE_COOLDOWN of the last check, reuse that result."""
        last = (Plugin.update or {}).get("checked_at") or 0
        if time.time() - last >= UPDATE_COOLDOWN:
            await self._check_update()
        return await self.get_state()

    async def get_state(self):
        buffered = self._buffered_seconds()
        locations = [{"label": "Internal storage", "path": ""}]
        for m in removable_mounts():
            locations.append({"label": m["label"], "path": str(Path(m["mount"]) / "Better Instant Replay")})
        current = Plugin.settings.get("save_dir") or ""
        if current and not any(l["path"] == current for l in locations):
            locations.append({"label": "SD card (not inserted)", "path": current, "missing": True})
        return {
            "settings": {**Plugin.settings, "upload_password": "", "upload_password_set": bool(Plugin.settings.get("upload_password"))},
            "status": Plugin.status,
            "error": Plugin.error,
            "engine": getattr(Plugin, "engine_desc", ""),
            "buffered_seconds": round(buffered),
            "buffer_bytes": self._buffer_bytes(),
            "screen_changed": Plugin.screen_changed,
            "screen_move": self._screen_move(),
            "other_recorder": bool(Plugin.other_readers),
            "other_first": bool(Plugin.other_readers) and Plugin.other_first,
            "buffer_stalled": Plugin.empty_since is not None and time.time() - Plugin.empty_since >= STALL_HINT_SECONDS,
            "steamos_old": steamos_too_old(os_release()),
            "buffer_location": "RAM" if Plugin.buffer_dir and str(Plugin.buffer_dir).startswith("/dev/shm") else "disk",
            "mem_locked": Plugin.mem_cap is not None,
            "disk_short": Plugin.disk_short,
            # For the Longest replay setting: what an SSD buffer would need, and the room for it.
            **dict(zip(("disk_need", "disk_room"), self._disk_numbers())),
            "plan": self._buffer_plan(),
            # The chosen quality level at the sizes a docked Deck may record (Settings shows them).
            "quality_at": {name: scaled_kbps(int(Plugin.settings.get("video_bitrate_kbps", 8000)), w, h)
                           for name, (w, h) in (("1080p", (1920, 1080)), ("1440p", (2560, 1440)), ("4K", (3840, 2160)))},
            "save_locations": locations,
            "default_save_dir": default_save_dir(),
            "saving": Plugin.saving,
            "downloading": Plugin.download_msg,
            "buttons": Plugin.reader.describe() if Plugin.reader else "not started",
            "buttons_ok": bool(Plugin.reader and Plugin.reader.active),
            "combo_name": combo_name(combo_bits(Plugin.settings.get("combo"))),
            "combo_note": combo_check(combo_bits(Plugin.settings.get("combo")))[1] or "",
            "last_download": Plugin.last_download,
            "audio_tracks": Plugin.audio_tracks,
            "mic_note": Plugin.mic_note,
            "update": self._update_state(),
            "uploads": {"waiting": sum(r.get("state") == "waiting" for r in self._uploads()["clips"].values()),
                        "paused": Plugin.upload_paused,
                        "current": str(Plugin.upload_current) if Plugin.upload_current else None},
        }

    # ----------------------------- clips page --------------------------- #

    def _clip_roots(self) -> list[Path]:
        """Every folder clips can be in: internal, each SD card / drive, and the chosen folder."""
        roots = [Path(default_save_dir())]
        roots += [Path(m["mount"]) / "Better Instant Replay" for m in removable_mounts()]
        chosen = (Plugin.settings.get("save_dir") or "").strip()
        if chosen:
            roots.append(Path(chosen))
        out = []
        for r in roots:
            if r not in out:
                out.append(r)
        return out

    # Chosen thumbnail frames: {clip path: seconds} in the plugin's settings folder.
    # Moves done by the plugin (favorite, rename, trim) carry the entry along; a file
    # moved by hand just falls back to the default frame.

    def _thumbs(self) -> dict:
        if Plugin.thumb_times is None:
            try:
                Plugin.thumb_times = json.loads((Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "thumbnails.json")
                                                .read_text(encoding="utf-8"))
            except Exception:
                Plugin.thumb_times = {}
        return Plugin.thumb_times

    def _save_thumbs(self):
        try:
            f = Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "thumbnails.json"
            f.parent.mkdir(parents=True, exist_ok=True)
            # Saving never forgets anything. A clip that's missing may be on an SD card that
            # isn't in (or another card with the same name is in), and each entry is a few
            # bytes, so frames of missing clips are kept: the clip gets its frame back if it returns.
            f.write_text(json.dumps(self._thumbs(), indent=1), encoding="utf-8")
        except Exception:
            logger.exception("Could not save thumbnails.json")

    def _thumb_time(self, clip: Path) -> float | None:
        t = self._thumbs().get(str(clip))
        return float(t) if isinstance(t, (int, float)) else None

    def _move_thumb(self, old: Path, new: Path | None, shift: float = 0.0, length: float | None = None):
        """Carry a chosen thumbnail to a clip's new path (None = forget it). For a trim,
        shift is where the trim starts; a frame outside the trim is forgotten."""
        t = self._thumbs().pop(str(old), None)
        if t is not None and new is not None:
            t -= shift
            if t >= 0 and (length is None or t < length):
                self._thumbs()[str(new)] = round(t, 3)
        self._save_thumbs()

    # ---- Uploads: uploads.json {"clips": {path: record}, "order": [path, ...]} ---- #
    #
    # Beside thumbnails.json, and carried along the same way. A record is {state, remote, error,
    # auto, replaces, game, attempts, next_try}; state is waiting / uploading / uploaded / failed,
    # or "" for a trimmed clip that only remembers the remote file it will replace.

    def _uploads(self) -> dict:
        if Plugin.upload_data is None:
            try:
                data = json.loads((Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "uploads.json").read_text(encoding="utf-8"))
                clips = {p: r for p, r in data["clips"].items() if isinstance(r, dict)}
            except Exception:
                data, clips = {}, {}
            for rec in clips.values():
                if rec.get("state") == "uploading":
                    rec["state"] = "waiting"  # the Deck slept or restarted mid-upload; a stale .part is overwritten
            order = [p for p in data.get("order", []) if clips.get(p, {}).get("state") == "waiting"]
            order += [p for p, r in clips.items() if r.get("state") == "waiting" and p not in order]
            Plugin.upload_data = {"clips": clips, "order": order}
        return Plugin.upload_data

    def _save_uploads(self):
        try:
            f = Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "uploads.json"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(self._uploads(), indent=1), encoding="utf-8")
        except Exception:
            logger.exception("Could not save uploads.json")

    def _move_upload(self, old: Path, new: Path | None):
        """Carry a clip's upload record to its new path (None = forget it)."""
        d = self._uploads()
        rec = d["clips"].pop(str(old), None)
        if rec is not None and new is not None:
            d["clips"][str(new)] = rec
        if str(old) in d["order"]:
            if new is None:
                d["order"].remove(str(old))
            else:
                d["order"][d["order"].index(str(old))] = str(new)
        if Plugin.upload_current == old:
            Plugin.upload_current = new  # the worker finds the clip again through this
        self._save_uploads()

    def _cancel_upload(self, clip: Path):
        """A recycled clip is not uploaded: leave the queue, and stop a transfer already running."""
        rec = self._uploads()["clips"].get(str(clip))
        if rec and rec["state"] in ("waiting", "uploading"):
            self._move_upload(clip, None)
            if rec["state"] == "uploading" and Plugin.upload_job:
                Plugin.upload_job.cancel()

    def _emit_upload(self, clip: Path, state: str, percent: int = 0, error: str = ""):
        try:
            asyncio.get_running_loop().create_task(decky.emit("upload", str(clip), state, percent, error))
        except RuntimeError:
            pass

    def _pause_uploads(self, reason: str):
        was, Plugin.upload_paused = Plugin.upload_paused, reason
        if reason and not was:  # one toast per running-to-paused change
            try:
                asyncio.get_running_loop().create_task(decky.emit("upload_paused", reason))
            except RuntimeError:
                pass

    def _wake_uploads(self):
        if Plugin.upload_wake:
            Plugin.upload_wake.set()

    def _upload_info(self, clip: Path) -> dict | None:
        rec = self._uploads()["clips"].get(str(clip))
        if not rec or not rec.get("state"):
            return None
        percent = Plugin.upload_percent if rec["state"] == "uploading" else 100 if rec["state"] == "uploaded" else 0
        return {"state": rec["state"], "error": rec.get("error", ""), "percent": percent}

    def _enqueue(self, clip: Path, auto: bool, game: str | None = None, replaces: str | None = None):
        d, key = self._uploads(), str(clip)
        old = d["clips"].get(key) or {}
        if old.get("state") == "uploading":
            return
        if replaces is None and old.get("state") == "":
            replaces = old.get("replaces")  # a trim that is to take an uploaded clip's place
        d["clips"][key] = {"state": "waiting", "remote": old.get("remote", ""), "error": "", "auto": auto,
                           "replaces": replaces, "game": game or old.get("game") or upload_game(clip.stem),
                           "attempts": 0, "next_try": 0}
        if key in d["order"]:
            d["order"].remove(key)
        d["order"].insert(0 if not auto else len(d["order"]), key)  # a manual upload goes first
        self._save_uploads()
        self._emit_upload(clip, "waiting")
        self._wake_uploads()

    async def upload_clip(self, path: str):
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        self._enqueue(clip, False)
        return {"ok": True}

    def _next_upload(self) -> tuple:
        """(the clip to upload now, or None; seconds until a waiting clip is due, or None)."""
        if Plugin.upload_paused:
            return None, None
        d, soon = self._uploads(), None
        for p in d["order"]:
            rec = d["clips"].get(p, {})
            if rec.get("state") != "waiting" or (Plugin.upload_offline and rec.get("auto")):
                continue
            due = rec.get("next_try", 0) - time.time()
            if due <= 0:
                return p, None
            soon = due if soon is None else min(soon, due)
        return None, soon

    async def _upload_next(self):
        """Upload the oldest waiting clip that's due. True if one ran, else how long to wait."""
        path, soon = self._next_upload()
        if path is None:
            return soon
        s, clip = dict(Plugin.settings), Path(path)
        rec = self._uploads()["clips"][path]
        if not s.get("upload_fingerprint"):
            self._pause_uploads("Trust the server in Settings › Upload first.")
            return True
        rec.update(state="uploading", error="")
        Plugin.upload_current, Plugin.upload_percent = clip, 0
        self._save_uploads()
        self._emit_upload(clip, "uploading")
        folder, shown = remote_folder(s, rec.get("game") or "Other"), [0.0]

        def progress(percent: int):
            Plugin.upload_percent = percent
            if time.monotonic() - shown[0] >= 1:  # about once a second
                shown[0] = time.monotonic()
                self._emit_upload(Plugin.upload_current or clip, "uploading", percent)
        try:
            job = Plugin.upload_job = asyncio.ensure_future(
                sftp_upload_file(s, clip, folder, clip.name, rec.get("replaces"), progress))
            try:
                await asyncio.wait([job])
            except asyncio.CancelledError:
                job.cancel()  # the plugin is unloading
                raise
            if job.cancelled():  # recycled: the record is gone, the half-sent copy shouldn't stay
                part = f"{folder.rstrip('/')}/.{clip.name}.part"
                await sftp_curl(s, ["-Q", f"rm {_quote(part)}", sftp_url(s, folder, folder=True)], 60)
                return True
            result = job.result()
        except Exception as e:
            logger.exception("upload")
            result = ("failed", "", "Clip not found (moved or deleted?)" if isinstance(e, FileNotFoundError) else str(e))
        finally:
            Plugin.upload_job = None
        clip, Plugin.upload_current = Plugin.upload_current, None
        rec = self._uploads()["clips"].get(str(clip)) if clip else None
        if rec is not None:
            self._finish_upload(clip, rec, *result)
        return True

    def _finish_upload(self, clip: Path, rec: dict, outcome: str, remote: str, error: str):
        """Apply the outcome rules to a clip's record (clip is where it is now, after any rename)."""
        state = "failed"
        if outcome == "uploaded":
            state = "uploaded"
            rec.update(remote=remote, error="", replaces=None, attempts=0)
        elif outcome == "offline" and rec["auto"] and Plugin.settings.get("upload_retry", True):
            state, Plugin.upload_offline = "waiting", True  # the watchdog says when the server is back
        elif outcome == "dropped" and rec["auto"]:
            rec["attempts"] += 1
            if rec["attempts"] < 3:
                state, rec["next_try"] = "waiting", time.time() + (60, 300, 900)[rec["attempts"] - 1]
        elif outcome in ("auth", "identity"):
            state = "waiting"
            self._pause_uploads(error)
        if state == "failed":
            rec["error"] = error
        rec["state"] = state
        if state != "waiting":
            self._uploads()["order"][:] = [p for p in self._uploads()["order"] if p != str(clip)]
        self._save_uploads()
        self._emit_upload(clip, state, 100 if state == "uploaded" else 0, rec["error"])
        # Only a verified, automatic upload of a clip that isn't a favorite (now) frees the space.
        if state == "uploaded" and rec["auto"] and Plugin.settings.get("upload_remove_local") \
                and clip.parent.name != FAVORITES:
            try:
                clip.unlink()
                self._forget(clip)
                logger.info(f"Uploaded {clip.name}; local copy removed")
            except OSError:
                logger.exception("removing the local copy")

    async def _upload_worker(self):
        Plugin.upload_wake = asyncio.Event()
        while True:
            try:
                wait = await self._upload_next()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("upload worker")
                wait = 30
            if wait is True:
                continue
            Plugin.upload_wake.clear()  # nothing awaited since the check above, so no wake-up is lost
            try:
                await asyncio.wait_for(Plugin.upload_wake.wait(), wait)
            except asyncio.TimeoutError:
                pass

    async def _check_upload_server(self):
        """While auto-uploads wait for an unreachable server: try the port every upload_retry_every s (and after a wake)."""
        if not Plugin.upload_offline or time.monotonic() < Plugin.upload_probe_at:
            return
        Plugin.upload_probe_at = time.monotonic() + retry_every(Plugin.settings.get("upload_retry_every"))
        host, port = Plugin.settings.get("upload_host", ""), int(Plugin.settings.get("upload_port", 22))
        try:
            await asyncio.get_running_loop().run_in_executor(None, lambda: socket.create_connection((host, port), 5).close())
        except OSError:
            return
        Plugin.upload_offline = False
        self._wake_uploads()

    async def set_thumbnail(self, path: str, seconds=None):
        """Use the frame at `seconds` as the clip's thumbnail; None goes back to the default."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        if seconds is None:
            self._thumbs().pop(str(clip), None)
        else:
            self._thumbs()[str(clip)] = round(max(0.0, float(seconds)), 3)
        self._save_thumbs()
        return {"ok": True, "thumb": self._thumb_time(clip)}

    async def rename_clip(self, path: str, name: str):
        return await self._locked(path, lambda: self._rename_clip(path, name))

    async def _rename_clip(self, path: str, name: str):
        """Rename a clip in its folder. The name is cleaned for the file system; a name
        another clip already has is refused."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        name = (name or "").strip()
        if name.lower().endswith(".mp4"):
            name = name[:-4]
        # Characters SD cards (exFAT) and Linux can't hold, then no leading dots (hidden files).
        name = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "", name).strip().lstrip(".").strip()
        name = name[:150].rstrip(" .")
        if not name:
            return {"ok": False, "error": "Type a name first"}
        dest = clip.with_name(name + clip.suffix)
        if dest == clip:
            return {"ok": True, "path": str(clip), "name": clip.stem}
        try:
            if dest.exists():
                if os.path.samefile(dest, clip):  # only the letter case changed (exFAT ignores case)
                    tmp = clip.with_name(f".{clip.stem}.renaming-{secrets.token_hex(4)}{clip.suffix}")
                    os.rename(clip, tmp)
                    os.rename(tmp, dest)
                else:
                    return {"ok": False, "error": "Another clip already has that name"}
            else:
                os.rename(clip, dest)
        except Exception as e:
            logger.exception("rename_clip")
            return {"ok": False, "error": str(e)}
        drop_cached(clip)
        Plugin.probe_cache.pop(str(clip), None)
        self._move_thumb(clip, dest)
        self._move_upload(clip, dest)
        logger.info(f"Renamed {clip} -> {dest}")
        return {"ok": True, "path": str(dest), "name": dest.stem}

    def _remove_trim_leftovers(self):
        """Delete hidden temp files a trim left behind if it was interrupted (originals are never touched)."""
        for root in self._clip_roots():
            for folder in (root, root / FAVORITES):
                try:
                    for f in folder.glob(".*.trimming*.mp4"):
                        f.unlink()
                        logger.info(f"Removed leftover {f}")
                except Exception:
                    pass

    async def _probe_clip(self, path: Path) -> dict:
        key = cache_key(path)
        hit = Plugin.probe_cache.get(str(path))
        if hit and hit[0] == key:
            return hit[1]
        rc, out = await run_cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                                 "-of", "json", str(path)], clean_env(), timeout=20)
        info = {"duration": 0.0, "audio_tracks": 0}
        try:
            j = json.loads(out) if rc == 0 else {}
            info["duration"] = float(j.get("format", {}).get("duration") or 0)
            info["audio_tracks"] = sum(1 for s in j.get("streams", []) if s.get("codec_type") == "audio")
        except Exception:
            pass
        Plugin.probe_cache[str(path)] = (key, info)
        Plugin.probe_cache_dirty = True
        return info

    # Lengths and track counts survive a reboot in probe.json, so the Clips page doesn't
    # have to run ffprobe on every clip again (slow with a hundred clips).
    def _probe_file(self) -> Path:
        return Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "cache" / "probe.json"

    def _load_probe_cache(self):
        if Plugin.probe_cache_loaded:
            return
        Plugin.probe_cache_loaded = True
        try:
            saved = json.loads(self._probe_file().read_text())
            for path, (key, info) in saved.items():
                Plugin.probe_cache.setdefault(path, (key, info))
        except FileNotFoundError:
            pass
        except Exception:
            logger.exception("reading probe.json")

    def _save_probe_cache(self):
        if not Plugin.probe_cache_dirty:
            return
        Plugin.probe_cache_dirty = False
        try:
            f = self._probe_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            keep = {p: v for p, v in Plugin.probe_cache.items() if os.path.exists(p)}
            tmp = f.with_name(".probe.json.tmp")
            tmp.write_text(json.dumps(keep))
            os.replace(tmp, f)
        except Exception:
            logger.exception("saving probe.json")

    def _cached_probe(self, path: Path) -> dict | None:
        hit = Plugin.probe_cache.get(str(path))
        try:
            return hit[1] if hit and hit[0] == cache_key(path) else None
        except OSError:
            return None

    async def list_clips(self):
        """Saved clips, newest first, with URLs for the Clips page."""
        mounts = removable_mounts()
        clips = []
        for root in self._clip_roots():
            if not root.is_dir():
                continue
            mount = next((m for m in mounts if str(root).startswith(m["mount"])), None)
            where = mount["label"] if mount else "Internal storage"
            # Clips in the root folder, favorites in "Favorites", recycled ones in "Recycle Bin".
            for kind, folder in (("clip", root), ("fav", root / FAVORITES), ("bin", root / RECYCLE)):
                if not folder.is_dir():
                    continue
                for f in folder.glob("*.mp4"):
                    if f.name.startswith("."):
                        continue  # a trim being written
                    try:
                        st = f.stat()
                    except OSError:
                        continue  # removed while listing
                    if st.st_size == 0 or any(c["path"] == str(f) for c in clips):
                        continue
                    clips.append({"path": str(f), "name": f.stem, "mtime": st.st_mtime,
                                  "size": st.st_size, "location": where, "favorite": kind == "fav",
                                  "recycled": kind == "bin", "thumb": self._thumb_time(f),
                                  "upload": self._upload_info(f)})
        clips.sort(key=lambda c: c["mtime"], reverse=True)
        # Only what's already known: the page shows the list at once and asks
        # probe_clips for the rest a few at a time ("duration": None until then).
        self._load_probe_cache()
        for c in clips:
            c.update(self._cached_probe(Path(c["path"])) or {"duration": None, "audio_tracks": 0})
        if time.time() - Plugin.tidy_at >= TIDY_EVERY:
            Plugin.tidy_at = time.time()
            found = [c["path"] for c in clips]
            asyncio.get_event_loop().run_in_executor(None, self._tidy_thumbnails, found)
        server = Plugin.clip_server
        return {"base": server.base if server and server.httpd else "", "clips": clips}

    # ------------------------- thumbnail tidy-up ------------------------- #

    def _tidy_thumbnails(self, found: list[str]):
        """Delete cached thumbnails and mic tracks that are no longer needed. Runs after the
        Clips page has listed every clip folder, so `found` is every clip that exists now.

        A clip that exists loses only out-of-date versions (from before a trim, say) and frames
        no longer chosen. Files of clips we can't see (deleted elsewhere, or on an SD card that
        isn't in) go only after CACHE_UNUSED_DAYS unused; they're remade if the clip returns.
        Chosen frames (thumbnails.json) are never touched here, and clips never are."""
        try:
            # Cache file names: <hash of the clip's path>-<hash of path+mtime+size><ext>.
            live = {}
            for path in found:
                try:
                    real = Path(os.path.realpath(path))
                    live[hashlib.sha1(str(real).encode()).hexdigest()[:12]] = (real, cache_key(real))
                except OSError:
                    continue
            now = time.time()
            removed = 0
            for kind in ("thumbs", "audio"):
                for f in cache_dir(kind).iterdir():
                    try:
                        name = f.name
                        age = now - f.stat().st_mtime  # last used: cache hits touch the file
                        if ".part" in name and age < 86400:
                            continue  # being made right now
                        tag, _, rest = name.partition("-")
                        if tag in live:
                            real, key = live[tag]
                            stale = not rest.startswith(key)
                            if not stale and kind == "thumbs" and ".t" in rest:
                                t = self._thumb_time(real)
                                stale = t is None or not rest.endswith(f".t{t:.2f}.jpg")
                            if not stale:
                                continue
                        elif age < CACHE_UNUSED_DAYS * 86400:
                            continue
                        f.unlink()
                        removed += 1
                    except OSError:
                        continue
            if removed:
                logger.info(f"cache tidy-up: {removed} unused thumbnail / audio files removed")
        except Exception:
            logger.exception("cache tidy-up")

    async def probe_clips(self, paths: list):
        """Length and audio tracks for clips the list didn't know yet: {path: info}."""
        self._load_probe_cache()
        server = Plugin.clip_server
        sem = asyncio.Semaphore(4)
        out = {}

        async def one(p):
            clip = server.resolve(p) if server else None
            if not clip:
                return
            async with sem:
                try:
                    out[p] = await self._probe_clip(Path(p))  # keyed as the list names it
                except Exception:
                    out[p] = {"duration": 0.0, "audio_tracks": 0}

        await asyncio.gather(*(one(p) for p in (paths or [])[:16]))
        self._save_probe_cache()
        return out

    async def clip_info(self, path: str):
        """Details for the player's hidden info panel."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found"}
        rc, out = await run_cmd(["ffprobe", "-v", "error", "-show_entries",
                                 "format=duration,bit_rate:stream=codec_type,codec_name,width,height,"
                                 "avg_frame_rate,sample_rate,channels,bit_rate",
                                 "-of", "json", str(clip)], clean_env(), timeout=20)
        try:
            j = json.loads(out) if rc == 0 else {}
        except Exception:
            j = {}
        st = clip.stat()
        return {"ok": True, "path": str(clip), "size": st.st_size, "mtime": st.st_mtime,
                "format": j.get("format", {}), "streams": j.get("streams", [])}

    async def _locked(self, path: str, work):
        """Run work() only if nothing else is changing this clip. A second request
        (a double-pressed button, say) is refused instead of racing the first."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        key = str(clip) if clip else os.path.realpath(path or "")
        if key in Plugin.busy_clips:
            return {"ok": False, "error": "Still working on this clip", "busy": True}
        Plugin.busy_clips.add(key)
        try:
            return await work()
        finally:
            Plugin.busy_clips.discard(key)

    async def favorite_clip(self, path: str, favorite: bool = True):
        return await self._locked(path, lambda: self._favorite_clip(path, favorite))

    async def trim_clip(self, path: str, start: float, end: float, discard_original: bool = False):
        return await self._locked(path, lambda: self._trim_clip(path, start, end, discard_original))

    async def delete_clip(self, path: str):
        return await self._locked(path, lambda: self._delete_clip(path))

    async def recycle_clip(self, path: str):
        return await self._locked(path, lambda: self._recycle_clip(path))

    async def restore_clip(self, path: str):
        return await self._locked(path, lambda: self._restore_clip(path))

    async def _favorite_clip(self, path: str, favorite: bool = True):
        """Favorite: move the clip into its folder's "Favorites" subfolder. Unfavorite: move it back."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        roots = {os.path.realpath(str(r)) for r in self._clip_roots()}
        in_favs = clip.parent.name == FAVORITES and os.path.realpath(str(clip.parent.parent)) in roots
        if bool(favorite) == in_favs:
            return {"ok": True, "path": str(clip), "favorite": in_favs}
        dest_dir = clip.parent / FAVORITES if favorite else clip.parent.parent
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / clip.name
            n = 2
            while dest.exists():  # never overwrite a clip with the same name
                dest = dest_dir / f"{clip.stem} ({n}){clip.suffix}"
                n += 1
            os.rename(clip, dest)  # same folder tree, same drive: an instant rename
            self._move_thumb(clip, dest)
            self._move_upload(clip, dest)
        except Exception as e:
            logger.exception("favorite_clip")
            return {"ok": False, "error": str(e)}
        drop_cached(clip)
        Plugin.probe_cache.pop(str(clip), None)
        logger.info(f"{'Favorited' if favorite else 'Unfavorited'} {clip} -> {dest}")
        return {"ok": True, "path": str(dest), "name": dest.stem, "favorite": bool(favorite)}

    # ----------------------------- trimming ----------------------------- #
    #
    # Trims are stream copies (no re-encode, every track kept). A copied clip must
    # start on a keyframe, so the Trim mode snaps its start to one. Measured with
    # ffmpeg 8: `-ss K -i clip -c copy` starts exactly on keyframe K for -ss at K
    # or just after, but half a millisecond before K it starts on the previous
    # keyframe. So the seek is K + 0.5 ms, never rounded down. Our encoders write
    # no B-frames, so the end can be any frame.

    async def _keyframes(self, clip: Path) -> tuple[list[float], bool]:
        """(keyframe times in seconds from the clip's start, has B-frames)."""
        env = clean_env()
        rc, out = await run_cmd(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                 "packet=pts_time,flags", "-of", "csv=p=0", str(clip)], env, timeout=60)
        if rc != 0:
            raise RuntimeError(f"ffprobe failed: {out.strip()[-200:]}")
        # Times are measured from the file's start (ffmpeg's -ss and the player use that
        # timeline), not the video stream's: the video can start a few ms after the audio,
        # and a seek that lands those ms before a keyframe starts at the previous one.
        rc2, st = await run_cmd(["ffprobe", "-v", "error", "-show_entries",
                                 "format=start_time", "-of", "csv=p=0", str(clip)], env, timeout=20)
        try:
            start = float(st.strip().splitlines()[0]) if rc2 == 0 else 0.0
        except (ValueError, IndexError):
            start = 0.0
        keys, pts, bframes = [], [], False
        for line in out.splitlines():
            parts = line.split(",")
            if len(parts) < 2:
                continue
            try:
                t = float(parts[0])
            except ValueError:
                continue
            if pts and t < pts[-1]:
                bframes = True  # stored out of display order
            pts.append(t)
            if "K" in parts[1]:
                keys.append(round(t - start, 6))
        return sorted(set(keys)), bframes

    async def _check_clip_file(self, path: Path, want: float) -> str:
        """"" if the MP4 is whole, else what's wrong. The length in the header isn't
        enough: a file cut short still claims its full length (its index is at the
        front), so also read its video packets and check they really reach the end."""
        # -v quiet: only the JSON on stdout (run_cmd merges stderr into it).
        rc, pj = await run_cmd(["ffprobe", "-v", "quiet", "-show_entries",
                                "stream=codec_type:format=duration:packet=pts_time", "-select_streams", "v:0",
                                "-of", "json", str(path)], clean_env(), timeout=120)
        if rc != 0:
            return f"ffprobe failed: {pj.strip()[-200:]}"
        try:
            pj = json.loads(pj)
            got = float(pj.get("format", {}).get("duration") or 0)
            kinds = [st.get("codec_type") for st in pj.get("streams", [])]
            last_video = max((float(pk["pts_time"]) for pk in pj.get("packets", [])
                              if pk.get("pts_time") not in (None, "N/A")), default=0.0)
        except Exception as e:
            return f"unreadable probe: {e}"
        if "video" not in kinds:
            return f"no video stream ({kinds})"
        if abs(got - want) > max(1.0, want * 0.05):
            return f"length {got:.2f}s, expected {want:.2f}s"
        if last_video < want - max(1.0, want * 0.05):
            return f"video stops at {last_video:.2f}s of {want:.2f}s (file cut short)"
        return ""

    async def clip_keyframes(self, path: str):
        """Keyframe times for the Trim mode's start snapping."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        try:
            keys, bframes = await self._keyframes(clip)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        info = await self._probe_clip(clip)
        return {"ok": True, "keyframes": keys or [0.0], "b_frames": bframes, "duration": info["duration"]}

    async def _trim_clip(self, path: str, start: float, end: float, discard_original=False):
        """Save [start, end] of a clip as a stream copy. The start snaps back to a keyframe.

        discard_original: False keeps the original; "recycle" moves it to the Recycle Bin and
        "delete" (or True) deletes it. Either way the trimmed clip then takes its name and
        place (only after the trim has been written and checked).
        """
        recycle = discard_original == "recycle"
        discard_original = bool(discard_original)
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        tmp = None
        try:
            start, end = float(start), float(end)
            rec = self._uploads()["clips"].get(str(clip)) or {}
            if rec.get("state") == "uploading":
                return {"ok": False, "error": "Still uploading this clip. Try again when it's done."}
            keys, _ = await self._keyframes(clip)
            info = await self._probe_clip(clip)
            dur = info["duration"] or end
            end = min(end, dur)
            key = max([k for k in keys if k <= start + 0.001] or [0.0])
            if end - key < 0.5:
                return {"ok": False, "error": "Selection is too short"}
            orig_stat = clip.stat()
            if discard_original:
                final = clip
            else:
                final = clip.with_name(f"{clip.stem} (trim){clip.suffix}")
                n = 2
                while final.exists():
                    final = clip.with_name(f"{clip.stem} (trim {n}){clip.suffix}")
                    n += 1
            # Hidden, unique temp file: never shown in the list, never shared with another save.
            tmp = clip.with_name(f".{clip.stem}.trimming-{secrets.token_hex(4)}{clip.suffix}")
            args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", f"{key + 0.0005:.4f}", "-i", str(clip), "-t", f"{end - key:.3f}",
                    "-map", "0", "-c", "copy", "-map_metadata", "0",
                    "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(tmp)]
            rc, log = await run_cmd(args, clean_env(), timeout=600)
            if rc != 0 or not tmp.exists() or tmp.stat().st_size == 0:
                logger.error(f"trim failed ({rc}): {log}")
                return {"ok": False, "error": f"ffmpeg failed: {log.strip()[-200:]}"}
            # Check the result before it can replace anything.
            problem = await self._check_clip_file(tmp, end - key)
            if problem:
                logger.error(f"trim check failed for {tmp}: {problem}")
                return {"ok": False, "error": "The trimmed clip didn't come out right, so nothing was changed"}
            # The trimmed clip keeps the original's date, so it sorts next to it.
            os.utime(tmp, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
            thumb = self._thumbs().get(str(clip))
            recycled = None
            if recycle:
                recycled = self._move_to_bin(clip)  # its thumbnail goes with it
            if discard_original:
                drop_cached(clip)
                Plugin.probe_cache.pop(str(clip), None)
            os.replace(tmp, final)
            tmp = None
            if recycled:  # the trimmed clip gets the chosen frame too, if it's in the cut
                if thumb is not None and key <= thumb < end:
                    self._thumbs()[str(final)] = round(thumb - key, 3)
                    self._save_thumbs()
            elif discard_original:  # the chosen frame moves with the cut, if it's still in it
                self._move_thumb(clip, final, shift=key, length=end - key)
            game = rec.get("game") or upload_game(clip.stem)
            replaces = None
            if discard_original:  # the cut takes the original's place: it isn't uploaded, but replaces its remote file
                replaces = rec.get("remote") if rec.get("state") == "uploaded" else rec.get("replaces")
                self._move_upload(clip, None)  # (a recycled original's record already went to the bin with it)
            if replaces:
                self._uploads()["clips"][str(final)] = {"state": "", "remote": "", "error": "", "auto": False,
                                                        "replaces": replaces, "game": game, "attempts": 0, "next_try": 0}
                self._save_uploads()
            if Plugin.settings.get("upload_auto"):
                self._enqueue(final, True, game)  # picks up `replaces` from the record above
            logger.info(f"Trimmed {clip} [{key:.3f}-{end:.3f}] -> {final}"
                        f"{' (original replaced)' if discard_original else ''}")
            st = final.stat()
            out = {"path": str(final), "name": final.stem, "mtime": st.st_mtime, "size": st.st_size,
                   "favorite": final.parent.name == FAVORITES}
            out.update(await self._probe_clip(final))
            return {"ok": True, "clip": out, "start": key, "end": end, "replaced": bool(discard_original),
                    "recycled": bool(recycled)}
        except Exception as e:
            logger.exception("trim_clip")
            return {"ok": False, "error": str(e)}
        finally:
            if tmp is not None:
                try:
                    tmp.unlink()
                except Exception:
                    pass

    async def _delete_clip(self, path: str):
        """Delete one clip for good. Only clips in a Recycle Bin (the Clips page asks first)."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found"}
        if not self._in_bin(clip):
            return {"ok": False, "error": "Only clips in the Recycle Bin can be deleted"}
        try:
            clip.unlink()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        self._forget(clip)
        logger.info(f"Deleted clip {clip}")
        return {"ok": True}

    # ----------------------------- Recycle Bin -------------------------- #
    #
    # Recycling moves a clip into the "Recycle Bin" folder of its own clip folder (same
    # drive: an instant rename). Where it came from (the main folder or Favorites) is noted
    # in recycle.json, so Restore puts it back; without a note it goes to the main folder.
    # The plugin never empties the bin by itself.

    def _bin_record_file(self) -> Path:
        return Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "recycle.json"

    def _bin_record(self) -> dict:
        try:
            data = json.loads(self._bin_record_file().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_bin_record(self, data: dict):
        try:
            f = self._bin_record_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(data, indent=1), encoding="utf-8")
        except Exception:
            logger.exception("recycle.json")

    def _root_of(self, clip: Path) -> Path | None:
        """The clip folder a clip belongs to (it sits in it, or in its Favorites / Recycle Bin)."""
        for r in self._clip_roots():
            rr = os.path.realpath(str(r))
            if os.path.realpath(str(clip.parent)) == rr:
                return r
            if clip.parent.name in (FAVORITES, RECYCLE) and os.path.realpath(str(clip.parent.parent)) == rr:
                return r
        return None

    def _in_bin(self, clip: Path) -> bool:
        return clip.parent.name == RECYCLE and self._root_of(clip) is not None

    def _forget(self, clip: Path):
        """A clip is gone for good: drop its cached thumbnail / audio, chosen frame and bin note."""
        drop_cached(clip)
        Plugin.probe_cache.pop(str(clip), None)
        self._move_thumb(clip, None)
        self._move_upload(clip, None)
        rec = self._bin_record()
        if rec.pop(str(clip), None) is not None:
            self._save_bin_record(rec)

    @staticmethod
    def _free_name(folder: Path, name: str) -> Path:
        dest = folder / name
        stem, suffix = Path(name).stem, Path(name).suffix
        n = 2
        while dest.exists():  # never overwrite a clip with the same name
            dest = folder / f"{stem} ({n}){suffix}"
            n += 1
        return dest

    def _move_to_bin(self, clip: Path) -> Path:
        """Move a clip into its folder's Recycle Bin, noting where it came from."""
        root = self._root_of(clip)
        if root is None:
            raise RuntimeError("The clip isn't in a clip folder")
        bin_dir = root / RECYCLE
        bin_dir.mkdir(parents=True, exist_ok=True)
        dest = self._free_name(bin_dir, clip.name)
        self._cancel_upload(clip)
        os.rename(clip, dest)
        self._move_thumb(clip, dest)
        self._move_upload(clip, dest)
        drop_cached(clip)
        Plugin.probe_cache.pop(str(clip), None)
        rec = self._bin_record()
        rec[str(dest)] = str(clip)
        self._save_bin_record(rec)
        logger.info(f"Recycled {clip} -> {dest}")
        return dest

    async def _recycle_clip(self, path: str):
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        if self._in_bin(clip):
            return {"ok": True, "path": str(clip)}
        try:
            dest = self._move_to_bin(clip)
        except Exception as e:
            logger.exception("recycle_clip")
            return {"ok": False, "error": str(e)}
        return {"ok": True, "path": str(dest), "name": dest.stem}

    async def _restore_clip(self, path: str):
        """Put a recycled clip back where it came from (Favorites stays Favorites)."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found (moved or deleted?)"}
        if not self._in_bin(clip):
            return {"ok": True, "path": str(clip)}
        root = self._root_of(clip)
        rec = self._bin_record()
        origin = rec.get(str(clip))
        dest_dir = root
        name = clip.name
        if origin:
            o = Path(origin)
            # Back to the main folder or its Favorites, never anywhere else.
            if self._root_of(o) is not None and o.parent.name != RECYCLE:
                dest_dir = o.parent
            name = o.name
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = self._free_name(dest_dir, name)
            os.rename(clip, dest)
            self._move_thumb(clip, dest)
            self._move_upload(clip, dest)
        except Exception as e:
            logger.exception("restore_clip")
            return {"ok": False, "error": str(e)}
        drop_cached(clip)
        Plugin.probe_cache.pop(str(clip), None)
        rec.pop(str(clip), None)
        self._save_bin_record(rec)
        logger.info(f"Restored {clip} -> {dest}")
        return {"ok": True, "path": str(dest), "name": dest.stem, "favorite": dest.parent.name == FAVORITES}

    async def empty_recycle_bin(self):
        """Delete every clip in every Recycle Bin for good (the Clips page asks first)."""
        count, size, failed = 0, 0, 0
        for root in self._clip_roots():
            for f in sorted((root / RECYCLE).glob("*.mp4")) if (root / RECYCLE).is_dir() else []:
                key = os.path.realpath(str(f))
                if key in Plugin.busy_clips:
                    failed += 1
                    continue
                try:
                    n = f.stat().st_size
                    f.unlink()
                except FileNotFoundError:
                    continue
                except Exception:
                    failed += 1
                    continue
                self._forget(f)
                count += 1
                size += n
        logger.info(f"Emptied the Recycle Bin: {count} clip(s), {size // (1024 * 1024)} MB")
        return {"ok": True, "count": count, "size": size, "failed": failed}

    async def list_mics(self):
        """Microphones for the picker: [{"name", "label"}], plus the default's name."""
        mics, default = await list_mic_sources()
        return {"mics": mics, "default": default}

    async def record_combo(self, on: bool):
        """Settings' "Set button combo" pop-up: while on (up to 2 minutes), button presses are
        sent to it as combo_live events instead of saving replays."""
        Plugin.combo_recording = time.monotonic() + 120 if on else 0.0
        Plugin.combo_live = ()
        return True

    async def set_combo(self, bits: list):
        """Saves a recorded combo, or says why it can't be used."""
        try:
            bits = combo_order(int(b) for b in bits)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Use exactly two buttons, held at the same time."}
        bad, note = combo_check(bits)
        if bad:
            return {"ok": False, "error": bad, "name": combo_name(bits)}
        Plugin.settings["combo"] = bits
        Plugin.settings["combo_notice"] = ""
        await self._save_settings()
        Plugin.combo_recording = 0.0
        return {"ok": True, "name": combo_name(bits), "note": note or "", "state": await self.get_state()}

    async def set_settings(self, patch: dict):
        patch = dict(patch or {})
        if "video_bitrate_kbps" in patch:
            patch["video_bitrate_kbps"] = quality_level(patch["video_bitrate_kbps"])
        if "ram_max_gb" in patch:
            patch["ram_max_gb"] = ram_max_gb(patch["ram_max_gb"])
        v = patch.get("upload_retry_every")
        if "upload_retry_every" in patch and not (type(v) is int and retry_every(v) == v):
            del patch["upload_retry_every"]  # out of range: keep the saved value
        # The page sends upload_password only when the user typed one: an empty value from an
        # untouched field would otherwise wipe the saved password.
        changed = {k for k, v in patch.items() if k in DEFAULTS and Plugin.settings.get(k) != v}
        for k in changed:
            Plugin.settings[k] = patch[k]
        if changed & UPLOAD_IDENTITY_KEYS:
            Plugin.settings["upload_fingerprint"] = ""  # a different server must be trusted again
        if any(k.startswith("upload_") for k in changed):  # waiting uploads get a fresh start
            Plugin.upload_offline = False
            if changed & (UPLOAD_IDENTITY_KEYS | {"upload_auth", "upload_key", "upload_password"}):
                Plugin.upload_paused = ""
            self._wake_uploads()
        await self._save_settings()
        if "video_bitrate_kbps" in changed:
            await self._probe()
        restart = changed & RESTART_KEYS
        if not Plugin.settings.get("record_mic", False):
            restart.discard("mic_source")  # picking a mic while it's off changes nothing yet
        if restart:
            Plugin.variant_index = 0
            Plugin.status, Plugin.error = "stopped", ""
            if Plugin.settings.get("enabled", True):
                await self._restart()
            else:
                await self._stop()
        return await self.get_state()

    async def retry(self):
        Plugin.variant_index, Plugin.failures = 0, 0
        Plugin.status, Plugin.error = "stopped", ""
        await self._probe()
        await self._restart()
        return await self.get_state()

    async def download_gstreamer(self):
        """Fetch missing GStreamer parts from the Deck's SteamOS repos, then switch to them.

        Recording keeps running on the current engine while this downloads.
        """
        if Plugin.download_msg:
            return await self.get_state()

        async def progress(msg):
            Plugin.download_msg = msg
            await self._emit_status()

        await progress("Starting download…")
        try:
            ok, msg = await download_components(progress)
        except Exception as e:
            logger.exception("download_components")
            ok, msg = False, str(e)
        logger.info(f"download_gstreamer: {ok} {msg}")
        Plugin.download_msg = ""
        Plugin.last_download = {"ok": ok, "message": msg}
        if ok:
            await self.retry()
        else:
            await self._emit_status()
        state = await self.get_state()
        state["download_result"] = Plugin.last_download
        return state

    async def _auto_download(self):
        """First run only: if SteamOS lacks the all-GStreamer pieces, fetch them once."""
        if any(e.kind == "gst" for e in Plugin.engines) or Plugin.settings.get("auto_download_done"):
            return
        Plugin.settings["auto_download_done"] = True
        await self._save_settings()
        await asyncio.sleep(5)
        await self.download_gstreamer()

    async def _analyze_clip(self, clip: Path, seconds: float = 30) -> list[str]:
        """Frame pacing and colour labels of a saved clip, to tell why playback looks
        choppy or dark: real frame rate, late frames, longest gap, colour range/matrix."""
        env = clean_env()
        rc, info = await run_cmd(["ffprobe", "-v", "quiet", "-select_streams", "v:0", "-show_entries",
                                  "stream=width,height,pix_fmt,r_frame_rate,avg_frame_rate,color_range,"
                                  "color_space,color_primaries,color_transfer,bit_rate:format=duration",
                                  "-of", "json", str(clip)], env, timeout=30)
        try:
            j = json.loads(info) if rc == 0 else {}
            st = (j.get("streams") or [{}])[0]
            dur = float(j.get("format", {}).get("duration") or 0)
        except Exception:
            return [f"Clip analysis: could not read {clip.name}"]
        rc, pk = await run_cmd(["ffprobe", "-v", "quiet", "-select_streams", "v:0", "-read_intervals",
                                f"%+{int(seconds)}", "-show_entries", "packet=pts_time", "-of", "csv=p=0",
                                str(clip)], env, timeout=60)
        ts = []
        for line in pk.splitlines():
            try:
                ts.append(float(line.split(",")[0]))
            except ValueError:
                pass
        ts.sort()
        lines = [f"Newest clip: {clip.name}",
                 f"  {st.get('width')}x{st.get('height')} {st.get('pix_fmt')}, "
                 f"{int(st.get('bit_rate') or 0) // 1000} kbps, {dur:.1f}s"]
        if len(ts) > 10:
            gaps = [b - a for a, b in zip(ts, ts[1:])]
            span = ts[-1] - ts[0]
            fps = (len(ts) - 1) / span if span > 0 else 0
            mean = span / len(gaps)
            bunched = sum(g < 0.003 for g in gaps)          # stamped almost on top of the previous frame
            late = sum(g > mean * 1.5 for g in gaps)          # noticeably longer than the average gap
            sd = (sum((g - mean) ** 2 for g in gaps) / len(gaps)) ** 0.5
            lines.append(f"  Frame rate: {fps:.1f} fps average (first {span:.0f}s)")
            lines.append(f"  Smoothness: timing spread {1000 * sd:.1f} ms (smooth is under 3),"
                         f" {100 * bunched / len(gaps):.0f}% of frames bunched,"
                         f" {100 * late / len(gaps):.0f}% late, longest gap {1000 * max(gaps):.0f} ms")
        else:
            lines.append("  Frame rate: too few frames to measure")
        tag = lambda k: st.get(k) or "unset"
        lines.append(f"  Colour: range {tag('color_range')}, matrix {tag('color_space')}, "
                     f"primaries {tag('color_primaries')}, transfer {tag('color_transfer')}")
        return lines

    async def diagnostics(self):
        """Readable report: titled sections, a blank line between them."""
        await self._probe()
        sections = []

        rec = [f"Status: {Plugin.status} {Plugin.error}".strip()]
        if getattr(Plugin, "engine_desc", ""):
            rec.append(f"Engine: {Plugin.engine_desc}")
        if Plugin.screen_note:
            rec.append(f"Screen source: {Plugin.screen_note}")
        if Plugin.screen_node_id is not None:
            show = lambda v: "gone" if v is None else (", ".join(f"{w}x{h}" for w, h in sorted(v)) or "unknown")
            rec.append(f"Screen size: started {show(Plugin.screen_base) if Plugin.screen_base else 'not read yet'}, "
                       f"now {show(Plugin.screen_now)}")
        if Plugin.caps_first:
            rec.append(f"Capture picture: started {Plugin.caps_first[0]}x{Plugin.caps_first[1]}")
        if Plugin.screen_changed:
            rec.append(f"Display changed while recording ({Plugin.screen_why}): turn the buffer off and on")
        groups = set()
        for pid in _capture_scan():
            try:
                groups.add(os.getpgid(pid))
            except OSError:
                pass
        want = 1 if Plugin.proc and Plugin.proc.returncode is None else 0
        rec.append(f"Captures running: {len(groups)} (should be {want})"
                   + ("  ← extra ones are stopped when the buffer restarts" if len(groups) > want else ""))
        rec.append(f"Leftover captures stopped since the plugin started: {Plugin.strays_stopped}")
        segs = self._segments()
        if Plugin.status == "running":
            if segs:
                try:
                    age = time.time() - segs[-1].stat().st_mtime
                except OSError:
                    age = 0.0  # replaced just now: it's fresh
                rec.append(f"Newest buffer file: written {age:.0f} s ago"
                           + ("  ← nothing new for a while: frames may not be arriving" if age > 3 * SEGMENT_SECONDS else ""))
            else:
                since = time.time() - Plugin.started_at
                rec.append(f"Newest buffer file: none yet, {since:.0f} s after the capture started")
        if Plugin.screen_node_id is not None:
            rc, dump = await run_cmd(["pw-dump"], Plugin.engine.env if Plugin.engine else clean_env(), timeout=10)
            readers = screen_readers(dump, Plugin.screen_node_id) if rc == 0 else []
            rec.append(f"Reading the screen: {', '.join(readers) or 'nothing'}"
                       if rc == 0 else "Reading the screen: couldn't ask PipeWire")
            rec.append("Another recorder was reading the screen when this capture started: "
                       + ("yes" if Plugin.other_first else "no"))
        avail = mem_available()
        stamp = lambda t: datetime.fromtimestamp(t).strftime("%H:%M:%S")
        if avail is not None:
            line = f"Available memory: {mb_text(avail)} now"
            if Plugin.mem_lowest is not None:
                line += f", lowest while recording to RAM {mb_text(Plugin.mem_lowest)} (at {stamp(Plugin.mem_lowest_at)})"
            rec.append(line + (f"  ← under {mb_text(MEM_LOW_BYTES)}" if avail < MEM_LOW_BYTES else ""))
        if Plugin.mem_cap is not None:
            rec.append(f"Memory safe mode: on since {stamp(Plugin.mem_locked_at)}, buffer held to {mb_text(Plugin.mem_cap)}"
                       f" (gave back {mb_text(Plugin.mem_trimmed)} of old footage)")
        elif Plugin.mem_toasted:
            rec.append("Memory safe mode: was on for this buffer, cleared by the user")
        else:
            rec.append("Memory safe mode: off")
        need, room = self._disk_numbers()
        plan = self._buffer_plan()
        rec.append(f"Video: {plan['kbps'] // 1000} Mbps at {plan['size']} "
                   f"({QUALITY_LEVELS.get(int(Plugin.settings.get('video_bitrate_kbps', 8000)), '?')}), "
                   f"buffer estimate {mb_text(plan['bytes'])} in "
                   + ("RAM" if plan["ram"] else {"forced": "the SSD (Always buffer on internal SSD is on)",
                                                  "size": f"the SSD (over the {mb_text(plan['ram_max'])} RAM limit)"}.get(plan["why"], "the SSD")))
        if not plan["ram"]:
            rec.append(f"SSD buffer space: needs about {mb_text(need)}, room for {mb_text(room)}"
                       + ("  ← not enough" if room < need else ""))
        parts = self._old_parts()
        if parts:
            rec.append(f"Kept from before sleep: {len(parts)} part(s), {sum(len(x) for x in parts) * SEGMENT_SECONDS} s")
        sections.append(("Recording", rec))
        try:
            sections.append(("Buffer files", await self._buffer_files_report()))
        except Exception as e:
            sections.append(("Buffer files", [f"couldn't list: {e}"]))
        if Plugin.last_save:
            sections.append(("Last save", list(Plugin.last_save)))
        if Plugin.test_report:
            sections.append(("Capture test", list(Plugin.test_report)))

        check = list(Plugin.probe_report)
        try:
            man = json.loads((components_dir() / "manifest.json").read_text())
            check.append(f"Downloaded ({man.get('mode')}): "
                         + ", ".join(f"{k} {v}" for k, v in man.get("packages", {}).items()))
        except Exception:
            check.append("Downloaded GStreamer: none")
        sections.append(("Capture check", check))

        try:
            newest = [c for c in (await self.list_clips())["clips"] if not c.get("recycled")]
            if newest:
                clip = [l.strip() for l in await self._analyze_clip(Path(newest[0]["path"]))]
                clip = [l.replace("Newest clip: ", "File: ", 1) for l in clip]
            else:
                clip = ["None saved yet"]
        except Exception as e:
            clip = [f"Analysis failed: {e}"]
        sections.append(("Newest clip", clip))

        mics, default_mic = await list_mic_sources()
        env = Plugin.engine.env if Plugin.engine else clean_env()
        rc, sinks = await run_cmd(["pactl", "list", "short", "sinks"], env, timeout=5)
        sinks = [l.split("\t")[1] for l in sinks.splitlines() if rc == 0 and l.count("\t") >= 1]
        audio = [f"Game audio from: {await self._audio_monitor(env)}",
                 f"Speakers and outputs: {', '.join(sinks) or 'none found'}",
                 f"Microphones: {', '.join(m['name'] for m in mics) or 'none found'}",
                 f"Default mic: {default_mic or '?'}"]
        if Plugin.mic_note:
            audio.append(f"Mic: {Plugin.mic_note}")
        sections.append(("Audio", [mask_ids(l) for l in audio]))

        mounts = removable_mounts()
        osr = os_release()
        rc, chan = await run_cmd(["steamos-select-branch", "-c"], clean_env(), timeout=5)
        chan = chan.strip().splitlines()[-1].strip() if rc == 0 and chan.strip() else "?"
        pkgs = ["gamescope", "mesa", "pipewire", "wireplumber", "gstreamer", "gst-plugin-pipewire", "ffmpeg"]
        rc, q = await run_cmd(["pacman", "-Q", *pkgs], clean_env(), timeout=10)
        have = dict(l.split(" ", 1) for l in q.splitlines() if l.count(" ") == 1 and not l.startswith("error"))
        sections.append(("System", [
            f"SteamOS: {osr.get('VERSION_ID', '?')} (build {osr.get('BUILD_ID', '?')}), update channel {chan}"
            + (f"  ← might be too old: Better Instant Replay is tested on {MIN_STEAMOS_TEXT} and newer. "
               "Updating SteamOS should fix capture trouble." if steamos_too_old(osr) else ""),
            f"Model: {deck_model()}, kernel {os.uname().release}",
            f"Steam client: {steam_client_build(deck_home())}",
            "Packages: " + (", ".join(f"{k} {have[k]}" for k in pkgs if k in have) or "couldn't read"),
            "Buttons: " + (Plugin.reader.describe() if Plugin.reader else "not started"),
            mask_ids(f"Removable storage: {', '.join(m['mount'] for m in mounts) or 'none found'}"),
            f"Running as uid {os.getuid()}, Decky {getattr(decky, 'DECKY_VERSION', '?')}",
            f"Open files allowed: {Plugin.open_files or 'unknown'} (a 60 min save needs about 5,500)",
        ]))

        try:
            log = capture_log_view(child_log_file().read_bytes()[-131072:].decode(errors="replace"))
        except Exception:
            log = ["No capture log yet"]
        sections.append(("Capture log (last lines)", log))

        return "\n\n".join(f"{title}\n" + "\n".join(lines) for title, lines in sections)

    # ----------------------------- lifecycle ---------------------------- #

    async def _main(self):
        Plugin.open_files = raise_open_files()
        logger.info(f"Open-file limit: {Plugin.open_files or 'unknown'}")
        await self._load_settings()
        try:
            child_log_file().parent.mkdir(parents=True, exist_ok=True)
            if child_log_file().exists() and child_log_file().stat().st_size > 2_000_000:
                child_log_file().unlink()
        except Exception:
            pass
        await self._probe()
        if Plugin.settings.get("enabled", True):
            await self._start()
        loop = asyncio.get_event_loop()
        Plugin.reader = ButtonReader(self._on_buttons)
        try:
            Plugin.reader.scan()
        except Exception:
            logger.exception("button reader")
        Plugin.watchdog_task = loop.create_task(self._watchdog())
        loop.create_task(self._auto_download())
        Plugin.upload_task = loop.create_task(self._upload_worker())
        Plugin.update_task = loop.create_task(self._update_loop())
        try:
            Plugin.clip_server = ClipServer(self._clip_roots, self._thumb_time)
            Plugin.clip_server.start()
            self._remove_trim_leftovers()
        except Exception:
            logger.exception("clip server")
            Plugin.clip_server = None

    async def _unload(self):
        try:
            if Plugin.share:
                Plugin.share.stop("plugin unloaded")
        except Exception:
            pass
        if Plugin.clip_server:
            try:
                Plugin.clip_server.stop()
            except Exception:
                logger.exception("clip server stop")
            Plugin.clip_server = None
        if Plugin.watchdog_task:
            Plugin.watchdog_task.cancel()
        if Plugin.update_task:
            Plugin.update_task.cancel()
        if Plugin.upload_task:
            Plugin.upload_task.cancel()
        try:
            self._save_probe_cache()
        except Exception:
            pass
        if Plugin.reader:
            Plugin.reader.close()
        await self._stop()

    async def _uninstall(self):
        for d in (Path("/dev/shm") / PLUGIN_SLUG, Path(deck_home()) / ".cache" / PLUGIN_SLUG):
            try:
                for f in d.rglob("*"):
                    if f.is_file():
                        f.unlink()
            except Exception:
                pass
