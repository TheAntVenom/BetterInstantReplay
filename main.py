"""
Better Instant Replay - Decky Loader backend.

Keeps a rolling replay buffer of the screen + game audio (GStreamer, hardware
H.264 encode, 2-second MPEG-TS segments) and stitches the last N seconds into
an .mp4 with ffmpeg when the frontend asks for a clip.

Only the Python standard library and tools that ship with SteamOS are used.
Based on decky-recorder by marissa999 / safijari (BSD-3-Clause).
"""

import asyncio
import json
import math
import os
import re
import signal
import time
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
    "debug_buttons": False,
}

# Settings that need the capture pipeline restarted when they change.
RESTART_KEYS = {"enabled", "buffer_minutes", "video_bitrate_kbps", "record_audio"}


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

    def __init__(self, name: str, env: dict, postproc: str, encoders: list[str]):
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

        for label, env in candidates:
            needed = ["pipewiresrc", "h264parse", "mpegtsmux", "splitmuxsink"]
            have = {e: await self._has_element(e, env) for e in needed}
            missing = [e for e, ok in have.items() if not ok]
            if missing:
                report.append(f"[{label}] missing: {', '.join(missing)}")
                continue

            audio_enc = None
            audio_codec = None
            if await self._has_element("pulsesrc", env):
                for a in AAC_ENCODERS:
                    if await self._has_element(a, env):
                        audio_enc = f"{a} bitrate=160000" if a in ("avenc_aac", "faac", "voaacenc") else a
                        audio_codec = "aac"
                        break
                if not audio_enc and await self._has_element("opusenc", env):
                    audio_enc, audio_codec = "opusenc bitrate=128000", "opus"
            report.append(f"[{label}] audio: {audio_enc.split()[0] if audio_enc else 'NONE (video only)'}")

            # New "va" plugin (gst-plugins-bad), then old gstreamer-vaapi.
            options = []
            if await self._has_element("vapostproc", env):
                for enc in ("vah264enc", "vah264lpenc"):
                    if await self._has_element(enc, env):
                        options.append((f"{label} / {enc}", "vapostproc", enc))
            if await self._has_element("vaapipostproc", env) and await self._has_element("vaapih264enc", env):
                options.append((f"{label} / vaapih264enc", "vaapipostproc", "vaapih264enc"))
            if not options:
                report.append(f"[{label}] no hardware H.264 encoder (vah264enc / vaapih264enc)")
            for name, post, enc in options:
                kbps = int(Plugin.settings.get("video_bitrate_kbps", 8000))
                e = Engine(name, env, post, encoder_variants(enc, kbps))
                e.audio_encoder, e.audio_codec = audio_enc, audio_codec
                engines.append(e)
                report.append(f"[{label}] usable encoder: {enc}")

        Plugin.engines = engines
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

        pipeline = (
            f"pipewiresrc do-timestamp=true ! queue max-size-buffers=8 leaky=downstream ! "
            f"{engine.postproc} ! {enc} ! h264parse config-interval=-1 ! queue ! "
            f"splitmuxsink name=mux muxer=mpegtsmux send-keyframe-requests=true "
            f"max-size-time={seg_ns} max-files={max_files} location={bdir}/seg_%05d.ts"
        )
        use_audio = bool(Plugin.settings.get("record_audio", True)) and engine.audio_encoder
        if use_audio:
            monitor = await self._audio_monitor(engine.env)
            parse = " ! aacparse" if engine.audio_codec == "aac" else ""
            pipeline += (
                f" pulsesrc device={monitor} do-timestamp=true ! audio/x-raw,channels=2 ! queue ! "
                f"audioconvert ! audioresample ! {engine.audio_encoder}{parse} ! queue ! mux.audio_0"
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
        Plugin.engine_desc = f"{engine.name} ({enc.split()[0]}{', ' + engine.audio_codec if use_audio else ', no audio'})"
        Plugin.audio_codec = engine.audio_codec if use_audio else None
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
            segs = self._segments()
            # Drop segments written after the press (rounded to whole segments).
            drop = int(end_offset // SEGMENT_SECONDS)
            if drop and len(segs) > drop:
                segs = segs[:-drop]
            if not segs:
                return {"ok": False, "error": "Replay buffer is empty, try again in a few seconds"}
            count = min(len(segs), max(1, math.ceil(seconds / SEGMENT_SECONDS)))
            chosen = segs[-count:]

            out_dir, note = self._resolve_save_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
            label = fmt_duration(count * SEGMENT_SECONDS).replace(":", "m") + "s"
            out = out_dir / f"{safe_filename(app_name)} {stamp} ({label}).mp4"

            list_file = Plugin.buffer_dir / f"concat-{os.getpid()}.txt"
            list_file.write_text("".join(f"file '{p}'\n" for p in chosen), encoding="utf-8")
            args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy"]
            if Plugin.audio_codec == "aac":
                args += ["-bsf:a", "aac_adtstoasc"]
            args += ["-movflags", "+faststart", str(out)]
            rc, log = await run_cmd(args, clean_env(), timeout=300)
            if rc != 0 or not out.exists():
                logger.error(f"ffmpeg failed ({rc}): {log}")
                return {"ok": False, "error": f"ffmpeg failed: {log.strip()[-200:]}"}

            duration = count * SEGMENT_SECONDS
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
                    "requested": seconds, "short": duration + SEGMENT_SECONDS < seconds}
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
        segs = self._segments() if Plugin.status == "running" else []
        locations = [{"label": "Internal: Videos/Better Instant Replay", "path": ""}]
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
            "buffered_seconds": len(segs) * SEGMENT_SECONDS,
            "buffer_location": "RAM" if Plugin.buffer_dir and str(Plugin.buffer_dir).startswith("/dev/shm") else "disk",
            "save_locations": locations,
            "default_save_dir": default_save_dir(),
            "saving": Plugin.saving,
        }

    async def set_settings(self, patch: dict):
        changed = {k for k, v in (patch or {}).items() if k in DEFAULTS and Plugin.settings.get(k) != v}
        for k in changed:
            Plugin.settings[k] = patch[k]
        await self._save_settings()
        if "video_bitrate_kbps" in changed:
            await self._probe()
        if changed & RESTART_KEYS:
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

    async def diagnostics(self):
        await self._probe()
        lines = list(Plugin.probe_report)
        lines.append(f"Running as uid {os.getuid()}, Decky {getattr(decky, 'DECKY_VERSION', '?')}")
        lines.append(f"Status: {Plugin.status} {Plugin.error}".strip())
        if getattr(Plugin, "engine_desc", ""):
            lines.append(f"Engine: {Plugin.engine_desc}")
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
        Plugin.watchdog_task = asyncio.get_event_loop().create_task(self._watchdog())

    async def _unload(self):
        if Plugin.watchdog_task:
            Plugin.watchdog_task.cancel()
        await self._stop()

    async def _uninstall(self):
        for d in (Path("/dev/shm") / PLUGIN_SLUG, Path(deck_home()) / ".cache" / PLUGIN_SLUG):
            try:
                for f in d.rglob("*"):
                    if f.is_file():
                        f.unlink()
            except Exception:
                pass
