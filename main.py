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
import http.server
import json
import math
import os
import re
import secrets
import shlex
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
RAM_BUFFER_MAX_MINUTES = 10
MAX_START_FAILURES = 6

DEFAULTS = {
    "enabled": True,
    "combo": "steam_r1",
    "seconds_per_tick": 60,
    "buffer_minutes": 10,
    "save_dir": "",  # "" = internal default folder
    "tick_sound": True,
    "hold_toasts": True,
    "video_bitrate_kbps": 8000,
    "record_audio": True,
    "record_mic": False,
    "mic_source": "",  # "" = default microphone, otherwise a PulseAudio/PipeWire source name
    "debug_buttons": False,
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
                found.append({"label": f"{kind}: {Path(mnt).name}", "mount": mnt})
    except Exception:
        logger.exception("Could not read /proc/mounts")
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


def cached_name(path: Path, ext: str) -> str:
    # Prefix with a hash of the path alone so drop_cached can find every version.
    return f"{hashlib.sha1(str(path).encode()).hexdigest()[:12]}-{cache_key(path)}{ext}"


class ClipServer:
    def __init__(self, allowed_roots):
        self.allowed_roots = allowed_roots  # callable -> list[Path]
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
        out = cache_dir("thumbs") / cached_name(clip, ".jpg")
        made = self.ffmpeg(["-ss", "1", "-i", str(clip), "-frames:v", "1",
                            "-vf", "scale=384:-2", "-q:v", "5", "-update", "1"], out, 30)
        # Clips shorter than a second: take the first frame instead.
        return made or self.ffmpeg(["-i", str(clip), "-frames:v", "1", "-vf", "scale=384:-2", "-q:v", "5", "-update", "1"], out, 30)

    def make_audio(self, clip: Path, track: int) -> Path | None:
        out = cache_dir("audio") / cached_name(clip, f".a{track}.m4a")
        return self.ffmpeg(["-i", str(clip), "-map", f"0:a:{track}", "-c", "copy", "-vn", "-f", "mp4"], out, 120)

    @staticmethod
    def send_file(req, path: Path, ctype: str):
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


# --------------------------------------------------------------------------- #
# Plugin
# --------------------------------------------------------------------------- #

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
    buffer_dir: Path | None = None
    saving: bool = False
    watchdog_task: asyncio.Task | None = None
    probe_report: list[str] = []
    engine_desc: str = ""
    audio_codec: str | None = None
    audio_tracks: list[str] = []  # audio tracks in the buffer, in order: "game", "mic"
    mic_note: str = ""
    clip_server: "ClipServer | None" = None
    probe_cache: dict = {}  # clip path -> (cache_key, {"duration", "audio_tracks"})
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
                    kbps = int(Plugin.settings.get("video_bitrate_kbps", 8000))
                    e = Engine(name, env, post, encoder_variants(enc, kbps))
                    e.audio_encoder, e.audio_codec = audio_enc, audio_codec
                    engines.append(e)
                    report.append(f"[{label}] all-GStreamer: OK ({enc}, audio {audio_codec or 'none'})")

            # Engine 2: GStreamer only grabs the screen, ffmpeg encodes.
            if ff_vaapi and await self._has_element("videoconvert", env) and await self._has_element("fdsink", env):
                fe = Engine(f"{label} capture + ffmpeg", env, "", ["hwupload", "swconvert"], kind="ffmpeg")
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

    async def _start(self):
        if Plugin.proc and Plugin.proc.returncode is None:
            return
        variants = self._variants()
        if not variants:
            Plugin.status, Plugin.error = "error", "No working capture engine found. Open Diagnostics."
            await self._emit_status()
            return
        if Plugin.variant_index >= len(variants):
            Plugin.variant_index = 0
        engine, enc = variants[Plugin.variant_index]

        bdir = self._choose_buffer_dir()
        # Clear any old buffer (ours only).
        for old in (Path("/dev/shm") / PLUGIN_SLUG, Path(deck_home()) / ".cache" / PLUGIN_SLUG / "buffer"):
            try:
                for f in old.glob("seg_*.ts"):
                    f.unlink()
            except Exception:
                pass
        bdir.mkdir(parents=True, exist_ok=True)
        Plugin.buffer_dir = bdir

        minutes = int(Plugin.settings.get("buffer_minutes", 10))
        max_files = math.ceil(minutes * 60 / SEGMENT_SECONDS) + 3
        seg_ns = SEGMENT_SECONDS * 1_000_000_000

        if engine.kind == "ffmpeg":
            await self._start_ffmpeg(engine, enc, bdir, max_files)
            return

        pipeline = (
            f"pipewiresrc do-timestamp=true ! queue max-size-buffers=8 leaky=downstream ! "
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

        args = ["gst-launch-1.0", "-e"] + pipeline.split(" ")
        logger.info(f"Starting capture [{engine.name}]: {' '.join(args)}")
        try:
            log = open(child_log_file(), "ab")
            log.write(f"\n==== {datetime.now()} {engine.name}\n{' '.join(args)}\n".encode())
            log.flush()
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
        Plugin.engine_desc = (f"{engine.name} ({enc.split()[0]}, "
                              f"{engine.audio_codec + ' ' + '+'.join(tracks) if tracks else 'no audio'})")
        Plugin.audio_codec = engine.audio_codec if tracks else None
        Plugin.started_at = time.time()
        Plugin.status, Plugin.error = "running", ""
        await self._emit_status()

    async def _screen_caps(self, env: dict) -> tuple[int, int]:
        """Ask pipewiresrc once for the current screen size."""
        rc, out = await run_cmd(
            ["gst-launch-1.0", "-v", "pipewiresrc", "num-buffers=2", "!", "videoconvert", "!",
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
        kbps = int(Plugin.settings.get("video_bitrate_kbps", 8000))
        use_audio = bool(Plugin.settings.get("record_audio", True)) and engine.audio_encoder
        vf = "hwupload,scale_vaapi=format=nv12" if variant == "hwupload" else "format=nv12,hwupload"
        gst = (
            "gst-launch-1.0 -q pipewiresrc do-timestamp=true ! videoconvert ! "
            f"video/x-raw,format=BGRx,width={w},height={h} ! "
            "queue max-size-buffers=4 leaky=downstream ! fdsink fd=1 sync=false"
        )
        ff = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-vaapi_device", "/dev/dri/renderD128",
            "-thread_queue_size", "64", "-use_wallclock_as_timestamps", "1",
            "-f", "rawvideo", "-pix_fmt", "bgr0", "-video_size", f"{w}x{h}", "-i", "pipe:0",
        ]
        mic = await self._mic_device() if engine.audio_encoder else None
        audio_maps = []  # game audio first, then the mic, each its own track
        if use_audio:
            monitor = await self._audio_monitor(engine.env)
            ff += ["-thread_queue_size", "1024", "-f", "pulse", "-i", monitor]
            audio_maps.append(f"{len(audio_maps) + 1}:a")
        if mic:
            ff += ["-thread_queue_size", "1024", "-f", "pulse", "-i", mic]
            audio_maps.append(f"{len(audio_maps) + 1}:a")
        ff += [
            "-map", "0:v",
            "-vf", vf, "-c:v", "h264_vaapi", "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k",
            "-g", "120", "-bf", "0",
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
            "-fps_mode", "passthrough",
        ]
        for m in audio_maps:
            ff += ["-map", m]
        if audio_maps:
            ff += ["-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000"]
        ff += [
            "-f", "segment", "-segment_time", str(SEGMENT_SECONDS), "-segment_format", "mpegts",
            "-segment_wrap", str(max_files), f"{bdir}/seg_%05d.ts",
        ]
        cmd = f"{gst} | exec {' '.join(shlex.quote(a) for a in ff)}"
        logger.info(f"Starting capture [{engine.name} / {variant}]: {cmd}")
        try:
            log = open(child_log_file(), "ab")
            log.write(f"\n==== {datetime.now()} {engine.name} / {variant}\n{cmd}\n".encode())
            log.flush()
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
        Plugin.started_at = time.time()
        Plugin.status, Plugin.error = "running", ""
        await self._emit_status()

    async def _stop(self):
        proc = Plugin.proc
        Plugin.proc = None
        if proc and proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGINT)
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        Plugin.status = "stopped"
        await self._emit_status()

    async def _restart(self):
        await self._stop()
        Plugin.failures = 0
        if Plugin.settings.get("enabled", True):
            await self._start()

    async def _watchdog(self):
        while True:
            await asyncio.sleep(3)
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
                            Plugin.error = "Capture keeps failing to start. Open Diagnostics and send me the log."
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
        bits = COMBOS.get(Plugin.settings.get("combo", "steam_r1"), COMBOS["steam_r1"])
        down = all((buttons >> b) & 1 for b in bits)
        if down != Plugin.combo_down:
            Plugin.combo_down = down
            asyncio.ensure_future(decky.emit("combo", down))
        if Plugin.settings.get("debug_buttons") and buttons:
            on = [i for i in range(64) if (buttons >> i) & 1]
            asyncio.ensure_future(decky.emit("buttons", on))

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
        for p in Plugin.buffer_dir.glob("seg_*.ts"):
            try:
                st = p.stat()
                if st.st_size > 0:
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
        list_file = None
        try:
            seconds = max(1.0, float(seconds))
            end_offset = max(0.0, float(end_offset))
            # The clip is the wall-clock window [press - seconds, press].
            end_t = time.time() - end_offset
            start_t = end_t - seconds
            timed = [t for t in self._timed_segments() if t[1] > start_t and t[0] < end_t]
            if not timed:
                return {"ok": False, "error": "Replay buffer is empty, try again in a few seconds"}
            chosen = [p for _, _, p in timed]
            clip_start = max(start_t, timed[0][0])
            skip = max(0.0, clip_start - timed[0][0])   # trim the front of the first segment
            length = max(1.0, end_t - clip_start)       # and cut the tail at the press
            short = timed[0][0] > start_t + 1.5         # buffer didn't reach back far enough

            out_dir, note = self._resolve_save_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
            label = fmt_duration(length).replace(":", "m") + "s"
            out = out_dir / f"{safe_filename(app_name)} {stamp} ({label}).mp4"

            list_file = Plugin.buffer_dir / f"concat-{os.getpid()}.txt"
            list_file.write_text("".join(f"file '{p}'\n" for p in chosen), encoding="utf-8")
            args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "concat", "-safe", "0"]
            if skip > 0.5:
                args += ["-ss", f"{skip:.2f}"]
            # Map every stream so the mic track (audio 2) survives; ffmpeg keeps one audio by default.
            args += ["-i", str(list_file), "-t", f"{length:.2f}", "-map", "0:v", "-map", "0:a?", "-c", "copy"]
            titles = {"game": "Game audio", "mic": "Microphone"}
            for i, t in enumerate(Plugin.audio_tracks):
                args += [f"-metadata:s:a:{i}", f"title={titles[t]}",
                         f"-metadata:s:a:{i}", f"handler_name={titles[t]}",
                         f"-disposition:a:{i}", "default" if i == 0 else "0"]
            if Plugin.audio_codec == "aac":
                args += ["-bsf:a", "aac_adtstoasc"]
            args += ["-movflags", "+faststart", str(out)]
            rc, log = await run_cmd(args, clean_env(), timeout=300)
            if rc != 0 or not out.exists():
                logger.error(f"ffmpeg failed ({rc}): {log}")
                return {"ok": False, "error": f"ffmpeg failed: {log.strip()[-200:]}"}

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
            if list_file:
                try:
                    list_file.unlink()
                except Exception:
                    pass

    # ----------------------------- frontend API ------------------------- #

    async def get_state(self):
        timed = self._timed_segments() if Plugin.status == "running" else []
        buffered = (timed[-1][1] - timed[0][0]) if timed else 0
        locations = [{"label": "Internal storage", "path": ""}]
        for m in removable_mounts():
            locations.append({"label": m["label"], "path": str(Path(m["mount"]) / "Better Instant Replay")})
        current = Plugin.settings.get("save_dir") or ""
        if current and not any(l["path"] == current for l in locations):
            locations.append({"label": f"(not mounted) {current}", "path": current})
        return {
            "settings": Plugin.settings,
            "status": Plugin.status,
            "error": Plugin.error,
            "engine": getattr(Plugin, "engine_desc", ""),
            "buffered_seconds": round(buffered),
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
        return info

    async def list_clips(self):
        """Saved clips, newest first, with URLs for the Clips page."""
        mounts = removable_mounts()
        clips = []
        for root in self._clip_roots():
            if not root.is_dir():
                continue
            mount = next((m for m in mounts if str(root).startswith(m["mount"])), None)
            where = mount["label"] if mount else "Internal storage"
            # Clips in the root folder, and favorites in its "Favorites" subfolder.
            for fav, folder in ((False, root), (True, root / FAVORITES)):
                if not folder.is_dir():
                    continue
                for f in folder.glob("*.mp4"):
                    try:
                        st = f.stat()
                    except OSError:
                        continue  # removed while listing
                    if st.st_size == 0 or any(c["path"] == str(f) for c in clips):
                        continue
                    clips.append({"path": str(f), "name": f.stem, "mtime": st.st_mtime,
                                  "size": st.st_size, "location": where, "favorite": fav})
        clips.sort(key=lambda c: c["mtime"], reverse=True)
        sem = asyncio.Semaphore(4)

        async def fill(c):
            async with sem:
                try:
                    c.update(await self._probe_clip(Path(c["path"])))
                except Exception:
                    c.update({"duration": 0.0, "audio_tracks": 0})

        await asyncio.gather(*(fill(c) for c in clips))
        server = Plugin.clip_server
        return {"base": server.base if server and server.httpd else "", "clips": clips}

    async def favorite_clip(self, path: str, favorite: bool = True):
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
        except Exception as e:
            logger.exception("favorite_clip")
            return {"ok": False, "error": str(e)}
        drop_cached(clip)
        Plugin.probe_cache.pop(str(clip), None)
        logger.info(f"{'Favorited' if favorite else 'Unfavorited'} {clip} -> {dest}")
        return {"ok": True, "path": str(dest), "name": dest.stem, "favorite": bool(favorite)}

    async def delete_clip(self, path: str):
        """Delete one clip (the Clips page asks for confirmation first)."""
        server = Plugin.clip_server
        clip = server.resolve(path) if server else None
        if not clip:
            return {"ok": False, "error": "Clip not found"}
        try:
            clip.unlink()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        drop_cached(clip)
        Plugin.probe_cache.pop(str(clip), None)
        logger.info(f"Deleted clip {clip}")
        return {"ok": True}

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

    async def diagnostics(self):
        await self._probe()
        lines = list(Plugin.probe_report)
        lines.append("Buttons: " + (Plugin.reader.describe() if Plugin.reader else "not started"))
        lines.append(f"Running as uid {os.getuid()}, Decky {getattr(decky, 'DECKY_VERSION', '?')}")
        lines.append(f"Status: {Plugin.status} {Plugin.error}".strip())
        if getattr(Plugin, "engine_desc", ""):
            lines.append(f"Engine: {Plugin.engine_desc}")
        try:
            man = json.loads((components_dir() / "manifest.json").read_text())
            lines.append(f"Downloaded ({man.get('mode')}): " + ", ".join(f"{k} {v}" for k, v in man.get("packages", {}).items()))
        except Exception:
            lines.append("Downloaded GStreamer: none")
        mics, default_mic = await list_mic_sources()
        lines.append(f"Microphones: {', '.join(m['name'] for m in mics) or 'none found'} (default: {default_mic or '?'})")
        if Plugin.mic_note:
            lines.append(f"Mic: {Plugin.mic_note}")
        mounts = removable_mounts()
        lines.append("Removable storage: " + (", ".join(m["mount"] for m in mounts) or "none found"))
        try:
            tail = child_log_file().read_bytes()[-1500:].decode(errors="replace")
            lines.append("--- capture log (last lines) ---")
            lines += [l for l in tail.splitlines() if l.strip()][-12:]
        except Exception:
            lines.append("No capture log yet")
        return "\n".join(lines)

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
        try:
            Plugin.clip_server = ClipServer(self._clip_roots)
            Plugin.clip_server.start()
        except Exception:
            logger.exception("clip server")
            Plugin.clip_server = None

    async def _unload(self):
        if Plugin.clip_server:
            try:
                Plugin.clip_server.stop()
            except Exception:
                logger.exception("clip server stop")
            Plugin.clip_server = None
        if Plugin.watchdog_task:
            Plugin.watchdog_task.cancel()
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
