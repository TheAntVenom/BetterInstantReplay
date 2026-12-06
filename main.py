"""
Better Instant Replay - Decky Loader backend.

Keeps a rolling replay buffer of the screen + game audio (GStreamer, hardware
H.264 encode, 2-second MPEG-TS segments) and stitches the last N seconds into
an .mp4 with ffmpeg when the frontend asks for a clip.

Only the Python standard library and tools that ship with SteamOS are used.
Based on decky-recorder by marissa999 / safijari (BSD-3-Clause).
"""

import asyncio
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
RAM_BUFFER_MAX_MINUTES = 10
MAX_START_FAILURES = 6

DEFAULTS = {
    "enabled": True,
    "combo": "steam_r2",  # Steam + R1 is also Steam's screenshot chord
    "seconds_per_tick": 60,
    "tick_ms": 1000,  # how long each tick of the hold takes
    "buffer_minutes": 10,
    "save_dir": "",  # "" = internal default folder
    "tick_sound": True,
    "hold_toasts": True,
    "video_bitrate_kbps": 12000,
    "record_audio": True,
    "record_mic": False,
    "mic_source": "",  # "" = default microphone, otherwise a PulseAudio/PipeWire source name
    "quick_save_seconds": 30,  # the panel's [ − 0:30 + ] quick-save length
    "update_check": True,  # look for a newer release about once a day
}

# Settings that need the capture pipeline restarted when they change.
RESTART_KEYS = {"enabled", "buffer_minutes", "video_bitrate_kbps", "record_audio", "record_mic", "mic_source"}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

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


def version_key(v: str) -> tuple:
    """Orders versions: 0.6.3-b2 < 0.6.3 < 0.6.10. Unreadable ones sort lowest."""
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)(?:-b(?:eta)?(\d+))?", (v or "").strip())
    if not m:
        return (-1,)
    beta = int(m.group(4)) if m.group(4) else math.inf  # a release beats its betas
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), beta)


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

COMBOS = {
    "steam_r2": (13, 0),
    "steam_r1": (13, 2),
    "steam_l1": (13, 3),
    "steam_start": (13, 14),
    "l5_r5": (15, 16),
    "l4_r4": (41, 42),
}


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
video {{ width: 100%; border-radius: 8px; background: #000; }}
a.dl {{ display: block; margin-top: 16px; padding: 14px; border-radius: 8px; background: #1a9fff;
  color: #fff; text-align: center; font-weight: 600; text-decoration: none; }}
footer {{ margin-top: 20px; color: #5d6670; font-size: 12px; text-align: center; }}
</style></head>
<body><main>
<h1>{name}</h1>
<p>{size}</p>
<video src="/{token}/clip.mp4" controls playsinline preload="metadata"></video>
<a class="dl" href="/{token}/download/{quoted}" download="{name}">Download</a>
<footer>Shared from a Steam Deck with Better Instant Replay. The link stops working when sharing ends.</footer>
</main></body></html>
"""


# The share link's code: short, so the link is easy to read off the screen and type, but still
# random, so finding the port alone (a network scan) isn't enough. 7 characters of lowercase
# letters and digits, minus the look-alikes l, o, 0 and 1: 32^7, about 34 billion codes, for a
# link that only works on the Deck's own network while the Share pop-up is open.
SHARE_CODE_LETTERS = "abcdefghijkmnpqrstuvwxyz23456789"
SHARE_CODE_LEN = 7


def share_code() -> str:
    return "".join(secrets.choice(SHARE_CODE_LETTERS) for _ in range(SHARE_CODE_LEN))


class ShareServer:
    """Serves one clip to the local network while the Share pop-up is open. Bound to the
    Deck's own network address only, behind a random token, and only that clip: a small
    page (preview + Download) and the file. Open for as long as the Share pop-up is; closed
    when it closes (or stops checking in, see SHARE_POPUP_GONE_SECONDS) or the Deck sleeps. Closing also ends a download that is
    still running."""

    def __init__(self, clip: Path, ip: str):
        self.clip = clip
        self.ip = ip
        self.size = clip.stat().st_size
        self.token = share_code()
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
        logger.info(f"Sharing {self.clip.name} on {self.ip}:{self.port}")

    def stop(self, reason: str = "stopped"):
        with self.lock:
            if self.closed:
                return
            self.closed, self.reason = True, reason
        httpd, self.httpd = self.httpd, None
        logger.info(f"Share of {self.clip.name} closed ({reason})")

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
        if rest == "":
            with self.lock:
                self.opened = True
            mb = self.size / 1024 ** 2
            body = SHARE_PAGE.format(
                token=self.token,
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
        download = rest.startswith("download/")
        if rest != "clip.mp4" and not download:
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
            ClipServer.send_file(req, self.clip, "video/mp4", headers, on_chunk)
        finally:
            with self.lock:
                self.transfers -= 1
                self.last = time.time()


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


def cut_args(files: list[Path], lead: float, length: float, tracks: list[str], codec: str | None,
             out: Path, start: tuple[float, list[float]] | None = None) -> list[str]:
    """ffmpeg command that cuts the buffer files (oldest first) into the clip out."""
    # The buffer files are pieces of one continuous recording, so they're read back to back
    # as a single stream and keep their own timestamps. (Up to 0.5.0-b15 ffmpeg's concat list
    # re-timed each file from its probed length, placing every file ~30-100 ms too early:
    # the clip's timeline came out shorter than the sound in it, so the sound slowly fell
    # behind in normal playback, ~2.5 s over 2.5 min of still screen.)
    stream = "concat:" + "|".join(str(p) for p in files)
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


CAPS_RE = re.compile(r"pipewiresrc\d*\.GstPad:src: caps = video/x-raw.*?width=\(int\)(\d+), height=\(int\)(\d+)")
SCREEN_NAG_SECONDS = 60  # toast again this often while the warning stands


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
    status: str = "stopped"
    error: str = ""
    started_at: float = 0.0
    capture_lock: asyncio.Lock | None = None  # one start / stop at a time
    sleep_mark: float | None = None  # last (sleep-counting clock - monotonic clock)
    strays_stopped: int = 0  # leftover captures stopped since the plugin started
    empty_since: float | None = None  # when the buffer was last seen empty while recording is on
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
    last_debug_emit: float = 0.0

    # ----------------------------- settings ----------------------------- #

    async def _load_settings(self):
        s = dict(DEFAULTS)
        try:
            if settings_file().exists():
                s.update(json.loads(settings_file().read_text(encoding="utf-8")))
        except Exception:
            logger.exception("Could not read settings, using defaults")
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
                    kbps = int(Plugin.settings.get("video_bitrate_kbps", 12000))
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

    def _choose_buffer_dir(self) -> Path:
        minutes = int(Plugin.settings.get("buffer_minutes", 10))
        if minutes <= RAM_BUFFER_MAX_MINUTES and Path("/dev/shm").is_dir():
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

        minutes = int(Plugin.settings.get("buffer_minutes", 10))
        max_files = math.ceil(minutes * 60 / SEGMENT_SECONDS) + 3
        seg_ns = SEGMENT_SECONDS * 1_000_000_000

        await self._find_screen(engine.env)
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
        Plugin.screen_changed, Plugin.screen_why = False, ""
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
                await self._screen_changed(f"{Plugin.caps_first[0]}x{Plugin.caps_first[1]} -> {other[-1][0]}x{other[-1][1]}")
                return
        # 2. What PipeWire says gamescope's screen is.
        if Plugin.screen_node_id is None or time.time() - Plugin.started_at < 5:
            return
        rc, out = await run_cmd(["pw-dump"], Plugin.engine.env if Plugin.engine else clean_env(), timeout=10)
        if rc != 0:
            return
        sizes = screen_sizes(out, Plugin.screen_node_id)
        Plugin.screen_now = sizes
        if Plugin.screen_base is None:
            if sizes:
                Plugin.screen_base = sizes
            return
        if sizes is None or (sizes and sizes != Plugin.screen_base):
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
        w, h = await self._screen_caps(engine.env)
        kbps = int(Plugin.settings.get("video_bitrate_kbps", 12000))
        use_audio = bool(Plugin.settings.get("record_audio", True)) and engine.audio_encoder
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
        vf = {
            "hwupload": f"{dejitter},hwupload,scale_vaapi=format=nv12:{bt709}"
                        f":out_color_primaries=bt709:out_color_transfer=bt709,{label}",
            "hwupload_basic": f"{dejitter},hwupload,scale_vaapi=format=nv12,{label}",  # older ffmpeg
            "swconvert": f"{dejitter},scale={bt709},format=nv12,{label},hwupload",
        }.get(variant, f"{dejitter},hwupload,scale_vaapi=format=nv12,{label}")
        gst = (
            f"gst-launch-1.0 -v {Plugin.screen_src} do-timestamp=true keepalive-time={KEEPALIVE_MS} ! "
            f"videoconvert ! videoscale add-borders=true ! "
            f"video/x-raw,format=BGRx,width={w},height={h},pixel-aspect-ratio=1/1 ! "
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
            "-map", "0:v",
            "-vf", vf, "-c:v", "h264_vaapi", "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k",
            "-g", "120", "-bf", "0",
            "-force_key_frames", f"expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+{SEGMENT_SECONDS}))",
            "-fps_mode", "passthrough",
            # Fine encoder clock: otherwise timestamps are rounded to the input's nominal rate
            # (25 fps for a raw pipe), which lands neighbouring frames on the same tick.
            "-enc_time_base:v", "1:90000",
            "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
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
                try:
                    await self._after_sleep(slept)
                except Exception:
                    logger.exception("after sleep")
                continue
            try:
                self._prune_parts()
            except Exception:
                logger.exception("prune parts")
            try:
                self._track_empty_buffer()
            except Exception:
                logger.exception("empty buffer check")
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
                if not Plugin.settings.get("enabled", True) or Plugin.status == "error":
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
        bits = COMBOS.get(Plugin.settings.get("combo", "steam_r2"), COMBOS["steam_r2"])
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
                    rc, log = await run_cmd(cut_args(files, lead, max(0.3, n), Plugin.audio_tracks,
                                                     Plugin.audio_codec, dest, start), clean_env(), timeout=300)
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
                                                             Plugin.audio_codec, dest, start), clean_env(), timeout=300)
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
                                                clean_env(), timeout=300)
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
            return {"ok": True, "seconds": duration, "label": fmt_duration(duration),
                    "path": str(out), "folder": str(out_dir), "note": note,
                    "requested": seconds, "short": short}
        except Exception as e:
            logger.exception("save_clip failed")
            return {"ok": False, "error": str(e)}
        finally:
            Plugin.saving = False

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
            "settings": Plugin.settings,
            "status": Plugin.status,
            "error": Plugin.error,
            "engine": getattr(Plugin, "engine_desc", ""),
            "buffered_seconds": round(buffered),
            "buffer_bytes": self._buffer_bytes(),
            "screen_changed": Plugin.screen_changed,
            "buffer_stalled": Plugin.empty_since is not None and time.time() - Plugin.empty_since >= STALL_HINT_SECONDS,
            "buffer_location": "RAM" if Plugin.buffer_dir and str(Plugin.buffer_dir).startswith("/dev/shm") else "disk",
            "save_locations": locations,
            "default_save_dir": default_save_dir(),
            "saving": Plugin.saving,
            "downloading": Plugin.download_msg,
            "buttons": Plugin.reader.describe() if Plugin.reader else "not started",
            "buttons_ok": bool(Plugin.reader and Plugin.reader.active),
            "last_download": Plugin.last_download,
            "audio_tracks": Plugin.audio_tracks,
            "mic_note": Plugin.mic_note,
            "update": self._update_state(),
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
                                  "recycled": kind == "bin", "thumb": self._thumb_time(f)})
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
        os.rename(clip, dest)
        self._move_thumb(clip, dest)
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

    async def set_settings(self, patch: dict):
        changed = {k for k, v in (patch or {}).items() if k in DEFAULTS and Plugin.settings.get(k) != v}
        for k in changed:
            Plugin.settings[k] = patch[k]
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
        parts = self._old_parts()
        if parts:
            rec.append(f"Kept from before sleep: {len(parts)} part(s), {sum(len(x) for x in parts) * SEGMENT_SECONDS} s")
        sections.append(("Recording", rec))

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
        audio = [f"Microphones: {', '.join(m['name'] for m in mics) or 'none found'}",
                 f"Default mic: {default_mic or '?'}"]
        if Plugin.mic_note:
            audio.append(f"Mic: {Plugin.mic_note}")
        sections.append(("Audio", audio))

        mounts = removable_mounts()
        sections.append(("System", [
            "Buttons: " + (Plugin.reader.describe() if Plugin.reader else "not started"),
            f"Removable storage: {', '.join(m['mount'] for m in mounts) or 'none found'}",
            f"Running as uid {os.getuid()}, Decky {getattr(decky, 'DECKY_VERSION', '?')}",
        ]))

        try:
            tail = child_log_file().read_bytes()[-1500:].decode(errors="replace")
            log = [l for l in tail.splitlines() if l.strip()][-12:] or ["(empty)"]
        except Exception:
            log = ["No capture log yet"]
        sections.append(("Capture log (last lines)", log))

        return "\n\n".join(f"{title}\n" + "\n".join(lines) for title, lines in sections)

    # ----------------------------- lifecycle ---------------------------- #

    async def _main(self):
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
