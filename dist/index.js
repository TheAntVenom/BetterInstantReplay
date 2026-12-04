// Better Instant Replay - Decky Loader frontend.
//
// Hand-written ES module (no build step). It uses the same globals that
// @decky/rollup wires up for normal plugins: window.SP_REACT (React) and
// window.DFL (@decky/ui), and connects to the loader the way @decky/api does.

const PLUGIN_NAME = "Better Instant Replay";

const React = window.SP_REACT;
const h = React.createElement;
const { useState, useEffect, useRef } = React;
const DFL = window.DFL;
const { PanelSection, PanelSectionRow, ButtonItem, ToggleField, DropdownItem, Field, Router, staticClasses,
  Focusable, DialogButton, ConfirmModal, showModal, Navigation } = DFL;

const CLIPS_ROUTE = "/better-instant-replay/clips";

const api = window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit.connect(1, PLUGIN_NAME);
const call = (method, ...args) => api.call(method, ...args);

// ------------------------------------------------------------------------- //
// Button combos. Bits of ulButtons in Steam's controller state.
// ------------------------------------------------------------------------- //

const COMBOS = {
  steam_r1: { label: "Steam + R1", bits: [13, 2] },
  steam_l1: { label: "Steam + L1", bits: [13, 3] },
  steam_start: { label: "Steam + Start (☰)", bits: [13, 14] },
  l5_r5: { label: "L5 + R5 (lower back)", bits: [15, 16] },
  l4_r4: { label: "L4 + R4 (upper back)", bits: [41, 42] },
};

const PER_TICK_OPTIONS = [10, 15, 30, 60, 90, 120];
const BUFFER_OPTIONS = [5, 10, 15, 20, 30];
const BITRATE_OPTIONS = [4000, 6000, 8000, 12000, 16000];

function toBig(v) {
  try {
    if (typeof v === "bigint") return v;
    const n = Number(v);
    return Number.isFinite(n) ? BigInt(Math.trunc(n)) : 0n;
  } catch (e) {
    return 0n;
  }
}

function hasBits(buttons, bits) {
  const b = toBig(buttons);
  return bits.every((i) => ((b >> BigInt(i)) & 1n) === 1n);
}

function fmt(seconds) {
  seconds = Math.round(seconds);
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  if (m === 0) return `${s}s`;
  return s === 0 ? `${m} min` : `${m}:${String(s).padStart(2, "0")}`;
}

// ------------------------------------------------------------------------- //
// Shared state (settings cache, status)
// ------------------------------------------------------------------------- //

let state = null; // last get_state() result
const stateListeners = new Set();

function setState(s) {
  state = s;
  for (const l of stateListeners) {
    try { l(s); } catch (e) { /* ignore */ }
  }
}

async function refreshState() {
  try {
    setState(await call("get_state"));
  } catch (e) {
    console.error("[BIR] get_state failed", e);
  }
  return state;
}

function S(key, fallback) {
  return state && state.settings && key in state.settings ? state.settings[key] : fallback;
}

function toast(title, body, duration) {
  try {
    api.toaster.toast({ title, body, duration: duration || 3500 });
  } catch (e) {
    console.error("[BIR] toast failed", e);
  }
}

// ------------------------------------------------------------------------- //
// Tick sound. Plays dist/assets/tick.ogg if present, otherwise a short beep.
// ------------------------------------------------------------------------- //

let audioCtx = null;
let tickAudio = null;
let tickFileOk = null; // null = unknown, true/false after first try
const TICK_URL = `http://127.0.0.1:1337/plugins/${encodeURIComponent(PLUGIN_NAME)}/assets/tick.ogg`;

function beep() {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === "suspended") audioCtx.resume();
    const t = audioCtx.currentTime;
    const o = audioCtx.createOscillator();
    const g = audioCtx.createGain();
    o.type = "sine";
    o.frequency.value = 880;
    g.gain.setValueAtTime(0.2, t);
    g.gain.exponentialRampToValueAtTime(0.001, t + 0.12);
    o.connect(g);
    g.connect(audioCtx.destination);
    o.start(t);
    o.stop(t + 0.13);
  } catch (e) {
    console.error("[BIR] beep failed", e);
  }
}

function playTick() {
  if (tickFileOk === false) return beep();
  try {
    if (!tickAudio) {
      tickAudio = new Audio(TICK_URL);
      tickAudio.addEventListener("error", () => { tickFileOk = false; });
      tickAudio.addEventListener("canplaythrough", () => { tickFileOk = true; });
    }
    if (tickFileOk === null) return beep();
    tickAudio.currentTime = 0;
    const p = tickAudio.play();
    if (p && p.catch) p.catch(() => beep());
  } catch (e) {
    beep();
  }
}

// ------------------------------------------------------------------------- //
// Hold-to-save logic
// ------------------------------------------------------------------------- //

let hold = null; // { start, ctrl, ticks, timer }
let lastDebugButtons = null;

function maxSeconds() {
  return S("buffer_minutes", 10) * 60;
}

function setHomeButtons(enabled) {
  try {
    if (enabled) Router.EnableHomeAndQuickAccessButtons && Router.EnableHomeAndQuickAccessButtons();
    else Router.DisableHomeAndQuickAccessButtons && Router.DisableHomeAndQuickAccessButtons();
  } catch (e) { /* not available on this Steam version */ }
}

function onComboDown(ctrl) {
  hold = { start: Date.now(), ctrl, ticks: 0, timer: null };
  setHomeButtons(false);
  hold.timer = setInterval(onTick, 1000);
}

function onTick() {
  if (!hold) return;
  hold.ticks += 1;
  const secs = Math.min(hold.ticks * S("seconds_per_tick", 60), maxSeconds());
  if (S("tick_sound", true)) playTick();
}

async function onComboUp() {
  const h0 = hold;
  hold = null;
  if (!h0) return;
  clearInterval(h0.timer);
  setTimeout(() => setHomeButtons(true), 600);
  if (h0.ticks < 1) return; // short tap: ignore, Steam does its normal thing

  const requested = Math.min(h0.ticks * S("seconds_per_tick", 60), maxSeconds());
  const heldFor = (Date.now() - h0.start) / 1000;
  let appName = "";
  try { appName = (Router.MainRunningApp && Router.MainRunningApp.display_name) || ""; } catch (e) { /* ignore */ }

  try {
    const res = await call("save_clip", requested, appName, heldFor);
    if (res && res.ok) {
      let body = appName || "Better Instant Replay";
      if (res.short) body += " · that's everything in the buffer";
      if (res.note) body += ` · ${res.note}`;
      toast(`Saved ${res.label} clip`, body, 4000);
    } else {
      toast("Replay not saved", (res && res.error) || "Unknown error", 5000);
    }
  } catch (e) {
    toast("Replay not saved", String(e), 5000);
  }
}

function onControllerState(states) {
  if (!states) return;
  const combo = COMBOS[S("combo", "steam_r1")] || COMBOS.steam_r1;
  for (const st of states) {
    const buttons = st.ulButtons;
    const ctrl = st.unControllerIndex !== undefined ? st.unControllerIndex : 0;

    if (false) {
      const key = String(toBig(buttons));
      if (key !== lastDebugButtons) {
        lastDebugButtons = key;
        if (key !== "0") {
          const on = [];
          const b = toBig(buttons);
          for (let i = 0; i < 64; i++) if ((b >> BigInt(i)) & 1n) on.push(i);
          toast("Buttons", `bits: ${on.join(", ")}`, 1500);
        }
      }
    }

    const down = hasBits(buttons, combo.bits);
    if (!hold && down) onComboDown(ctrl);
    else if (hold && hold.ctrl === ctrl && !down) onComboUp();
  }
}

// ------------------------------------------------------------------------- //
// Quick Access panel
// ------------------------------------------------------------------------- //

function micOptions(mics, current) {
  const list = (mics && mics.mics) || [];
  const def = list.find((m) => mics && m.name === mics.default);
  const opts = [{ data: "", label: def ? `Default (${def.label})` : "Default microphone" }];
  for (const m of list) opts.push({ data: m.name, label: m.label });
  if (current && !list.some((m) => m.name === current)) {
    opts.push({ data: current, label: `(not connected) ${current}` });
  }
  return opts;
}

function Content() {
  const [s, setS] = useState(state);
  const [diag, setDiag] = useState("");
  const [busy, setBusy] = useState(false);
  const [mics, setMics] = useState(null); // { mics: [{name, label}], default }
  const mounted = useRef(true);

  const loadMics = async () => {
    try {
      const m = await call("list_mics");
      if (mounted.current) setMics(m);
    } catch (e) {
      console.error("[BIR] list_mics failed", e);
    }
  };

  useEffect(() => {
    mounted.current = true;
    const l = (ns) => mounted.current && setS(ns);
    stateListeners.add(l);
    refreshState();
    loadMics();
    const iv = setInterval(refreshState, 2000);
    return () => {
      mounted.current = false;
      stateListeners.delete(l);
      clearInterval(iv);
    };
  }, []);

  const set = async (patch) => {
    setBusy(true);
    try {
      setState(await call("set_settings", patch));
    } catch (e) {
      toast("Setting not saved", String(e));
    }
    setBusy(false);
  };

  if (!s) {
    return h(PanelSection, null, h(PanelSectionRow, null, h("div", null, "Loading…")));
  }

  const st = s.settings;
  const combo = COMBOS[st.combo] || COMBOS.steam_r1;
  let statusText;
  if (s.status === "running") statusText = `On · ${fmt(s.buffered_seconds)} buffered`;
  else if (s.status === "error") statusText = `Error: ${s.error}`;
  else statusText = st.enabled ? "Starting…" : "Off";

  const row = (child) => h(PanelSectionRow, null, child);

  return h(React.Fragment, null,
    h(PanelSection, { title: "Replay buffer" },
      row(h(ToggleField, {
        label: "Replay buffer",
        description: statusText,
        checked: !!st.enabled,
        disabled: busy,
        onChange: (v) => set({ enabled: v }),
      })),
      s.status === "error" && row(h(ButtonItem, {
        layout: "below",
        onClick: async () => { setBusy(true); setState(await call("retry")); setBusy(false); },
      }, "Try again")),
      row(h(Field, {
        label: `Hold ${combo.label}`,
        description: s.buttons_ok
          ? `1 sec = ${fmt(st.seconds_per_tick)} · max ${fmt(st.buffer_minutes * 60)}`
          : `Buttons not detected: ${s.buttons}`,
        focusable: false,
      })),
      row(h(ButtonItem, {
        layout: "below",
        disabled: s.status !== "running" || s.saving,
        onClick: async () => {
          const res = await call("save_clip", 60, "", 0);
          if (res && res.ok) toast(`Saved ${res.label} clip`, res.note || "Test clip saved");
          else toast("Replay not saved", (res && res.error) || "Unknown error", 5000);
        },
      }, s.saving ? "Saving…" : "Save last minute")),
      row(h(ButtonItem, {
        layout: "below",
        onClick: () => navigate(CLIPS_ROUTE),
      }, "View clips")),
    ),

    h(PanelSection, { title: "Shortcut" },
      row(h(DropdownItem, {
        label: "Button combo",
        rgOptions: Object.entries(COMBOS).map(([k, c]) => ({ data: k, label: c.label })),
        selectedOption: st.combo,
        onChange: (o) => set({ combo: o.data }),
      })),
      row(h(DropdownItem, {
        label: "1 second held =",
        rgOptions: PER_TICK_OPTIONS.map((v) => ({ data: v, label: fmt(v) })),
        selectedOption: st.seconds_per_tick,
        onChange: (o) => set({ seconds_per_tick: o.data }),
      })),
      row(h(ToggleField, {
        label: "Tick sound",
        checked: !!st.tick_sound,
        onChange: (v) => { set({ tick_sound: v }); if (v) playTick(); },
      })),
    ),

    h(PanelSection, { title: "Storage & quality" },
      row(h(DropdownItem, {
        label: "Save clips to",
        description: (st.save_dir || s.default_save_dir).replace(/^\/home\/deck\//, "~/"),
        rgOptions: s.save_locations.map((l) => ({ data: l.path, label: l.label })),
        selectedOption: st.save_dir || "",
        onChange: (o) => set({ save_dir: o.data }),
      })),
      row(h(DropdownItem, {
        label: "Longest replay",
        description: st.buffer_minutes > 10 ? "Buffer on internal SSD" : "Buffer in RAM",
        rgOptions: BUFFER_OPTIONS.map((v) => ({ data: v, label: `${v} min` })),
        selectedOption: st.buffer_minutes,
        onChange: (o) => set({ buffer_minutes: o.data }),
      })),
      row(h(DropdownItem, {
        label: "Video quality",
        rgOptions: BITRATE_OPTIONS.map((v) => ({ data: v, label: `${v / 1000} Mbps` })),
        selectedOption: st.video_bitrate_kbps,
        onChange: (o) => set({ video_bitrate_kbps: o.data }),
      })),
    ),

    h(PanelSection, { title: "Audio" },
      row(h(ToggleField, {
        label: "Game audio",
        description: "Audio track 1",
        checked: !!st.record_audio,
        onChange: (v) => set({ record_audio: v }),
      })),
      row(h(ToggleField, {
        label: "Microphone",
        description: s.mic_note || (st.record_audio ? "Separate audio track 2" : "Separate audio track"),
        checked: !!st.record_mic,
        onChange: (v) => { set({ record_mic: v }); if (v) loadMics(); },
      })),
      st.record_mic && row(h(DropdownItem, {
        label: "Mic",
        rgOptions: micOptions(mics, st.mic_source),
        selectedOption: st.mic_source || "",
        onChange: (o) => set({ mic_source: o.data }),
      })),
    ),

    h(PanelSection, { title: "Troubleshooting" },
      row(h(ToggleField, {
        label: "Show button codes",
        description: "Toasts raw button numbers",
        checked: !!st.debug_buttons,
        onChange: (v) => set({ debug_buttons: v }),
      })),
      row(h(ButtonItem, {
        layout: "below",
        onClick: async () => { setDiag("Checking…"); setDiag(await call("diagnostics")); },
      }, "Run diagnostics")),
      row(h(ButtonItem, {
        layout: "below",

        disabled: !!s.downloading,
        onClick: async () => {
          const res = await call("download_gstreamer");
          setState(res);
          const r = res && res.download_result;
          if (r) toast(r.ok ? "Capture parts installed" : "Download failed", r.message, 5000);
        },
      }, s.downloading ? "Downloading…" : "Download capture parts")),
      s.downloading && row(h(Field, { label: "Downloading", description: s.downloading, focusable: false })),
      !s.downloading && s.last_download && row(h(Field, {
        label: s.last_download.ok ? "Capture parts installed" : "Download failed",
        description: s.last_download.message,
        focusable: false,
      })),
      diag && row(h("pre", {
        style: { whiteSpace: "pre-wrap", fontSize: "11px", lineHeight: "1.3", margin: 0, overflowX: "hidden" },
      }, diag)),
    ),
  );
}

// ------------------------------------------------------------------------- //
// Clips page (full-screen route): thumbnail grid + preview player
// ------------------------------------------------------------------------- //

function navigate(path) {
  try {
    if (Navigation && Navigation.Navigate) {
      if (Navigation.CloseSideMenus) Navigation.CloseSideMenus();
      Navigation.Navigate(path);
    } else {
      Router.CloseSideMenus();
      Router.Navigate(path);
    }
  } catch (e) {
    console.error("[BIR] navigate failed", e);
    toast("Couldn't open Clips", String(e), 5000);
  }
}

function navigateBack() {
  try {
    if (Navigation && Navigation.NavigateBack) Navigation.NavigateBack();
    else Router.NavigateBackOrOpenMenu();
  } catch (e) { /* ignore */ }
}

function clock(seconds) {
  seconds = Math.max(0, Math.floor(seconds || 0));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

const q = (clip) => `p=${encodeURIComponent(clip.path)}`;

function confirmDelete(clip, after) {
  showModal(h(ConfirmModal, {
    strTitle: "Delete this clip?",
    strDescription: `${clip.name}\n\nThis can't be undone.`,
    strOKButtonText: "Delete",
    strCancelButtonText: "Cancel",
    bDestructiveWarning: true,
    onOK: async () => {
      if (after && after.before) after.before();
      const r = await call("delete_clip", clip.path);
      if (r && r.ok) {
        toast("Clip deleted", clip.name);
        if (after && after.done) after.done();
      } else {
        toast("Clip not deleted", (r && r.error) || "Unknown error", 5000);
      }
    },
  }));
}

// Gaming Mode keeps Steam's top bar (~40px) and bottom button-hint bar (~50px)
// on screen over full-screen pages, so the page leaves room for both.
const CLIPS_CSS = `
.bir-page { margin-top: 40px; height: calc(100% - 40px); overflow-y: auto; padding: 8px 28px 64px; box-sizing: border-box; }
.bir-page.bir-playing { height: calc(100% - 40px - 52px); overflow: hidden; padding: 4px 20px 0; }
.bir-head { display: flex; align-items: center; gap: 12px; margin: 4px 0 12px; }
.bir-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 14px; }
.bir-tile { background: #1b1f26; border-radius: 6px; overflow: hidden; outline: 3px solid transparent; transition: outline-color .1s, transform .1s; }
.bir-tile.gpfocus, .bir-tile:focus-within { outline-color: #fff; transform: scale(1.02); }
.bir-thumb { width: 100%; aspect-ratio: 16 / 10; object-fit: cover; display: block; background: #0d0f12; }
.bir-name { font-size: 14px; padding: 6px 8px 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bir-star { color: #ffc82c; }
.bir-meta { font-size: 12px; color: #8b929a; padding: 2px 8px 8px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bir-player { display: flex; flex-direction: column; height: 100%; }
.bir-video { width: 100%; flex: 1; min-height: 0; background: #000; }
.bir-bar { height: 4px; background: #333; margin: 6px 0; flex: none; }
.bir-bar > div { height: 100%; background: #1a9fff; }
.bir-controls { display: flex; gap: 6px; width: 100%; flex: none; padding-bottom: 6px; }
.bir-time { flex: 1; text-align: center; align-self: center; font-size: 13px; color: #b8bcbf; padding: 0 8px; font-variant-numeric: tabular-nums; white-space: nowrap; }
`;

// Compact buttons: Steam's default DialogButton is too wide for a row of eight.
// Each button is as wide as its label; ones whose label changes get a fixed width so the row never shifts.
const SMALL_BTN = { minWidth: 0, width: "auto", flex: "none", padding: "6px 14px", fontSize: "14px", lineHeight: "22px", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" };
const btn = (props, label) => h(DialogButton, { ...props, style: { ...SMALL_BTN, ...(props.style || {}) } }, label);

async function toggleFavorite(clip) {
  const r = await call("favorite_clip", clip.path, !clip.favorite);
  if (r && r.ok) {
    toast(r.favorite ? "Added to Favorites" : "Removed from Favorites", r.name || clip.name, 2500);
    return { ...clip, path: r.path, name: r.name || clip.name, favorite: r.favorite };
  }
  toast("Favorite not changed", (r && r.error) || "Unknown error", 5000);
  return null;
}

function Player({ clip, base, onClose, onDeleted, onChanged }) {
  const video = useRef(null);
  const mic = useRef(null);
  const closing = useRef(false);   // player is going away: errors from tearing down the audio are expected
  const micRetried = useRef(false);
  const micSrc = useRef("");       // the mic track URL for the clip as it is now (favoriting moves it)
  const lastTime = useRef(0);      // where playback was, so a moved clip resumes in place
  const resume = useRef(null);     // { t, play } to apply after the source changes
  const firstPath = useRef(clip.path);
  const [paused, setPaused] = useState(false);
  const [time, setTime] = useState(0);
  const [dur, setDur] = useState(clip.duration || 0);
  const [mode, setMode] = useState("game"); // "game" | "mic" | "both"
  const [err, setErr] = useState("");
  const hasMic = (clip.audio_tracks || 0) > 1;
  const micUrl = () => `${base}/audio?${q(clip)}&t=1`;

  // A real failure shows a toast. Errors while closing the player, or one-off
  // errors while a favorited clip is being moved, are retried once and otherwise ignored.
  function onMicError() {
    const a = mic.current;
    if (closing.current || !a || !a.getAttribute("src")) return;
    if (!micRetried.current) {
      micRetried.current = true;
      setTimeout(() => {
        const m = mic.current;
        if (closing.current || !m) return;
        m.src = micSrc.current;
        if (video.current) m.currentTime = video.current.currentTime;
      }, 700);
      return;
    }
    toast("Mic track", "Couldn't load the mic track", 4000);
  }

  // Keep the separate mic track in step with the video.
  useEffect(() => {
    const iv = setInterval(() => {
      const v = video.current;
      const a = mic.current;
      if (!v) return;
      setTime(v.currentTime);
      if (!a) return;
      if (mode === "game" || v.paused) {
        if (!a.paused) a.pause();
        return;
      }
      if (Math.abs(a.currentTime - v.currentTime) > 0.25) a.currentTime = v.currentTime;
      if (a.paused) a.play().catch(() => {});
    }, 250);
    return () => clearInterval(iv);
  }, [mode]);

  useEffect(() => {
    if (video.current) video.current.muted = mode === "mic";
    if (mode !== "game" && !mic.current) {
      micSrc.current = micUrl();
      mic.current = new Audio(micSrc.current);
      mic.current.addEventListener("canplay", () => { micRetried.current = false; });
      mic.current.addEventListener("error", onMicError);
    }
  }, [mode]);

  // Favoriting moves the file: the video gets a new URL, so carry on from the same spot.
  useEffect(() => {
    if (clip.path === firstPath.current) return;
    firstPath.current = clip.path;
    if (!resume.current) resume.current = { t: lastTime.current, play: !paused };
    micSrc.current = micUrl();
    if (mic.current) {
      mic.current.pause();
      micRetried.current = false;
      mic.current.src = micSrc.current;
    }
  }, [clip.path]);

  useEffect(() => () => {
    closing.current = true;
    if (mic.current) {
      mic.current.removeEventListener("error", onMicError);
      mic.current.pause();
      mic.current.removeAttribute("src");
      mic.current.load();
    }
    if (video.current) { video.current.pause(); video.current.removeAttribute("src"); video.current.load(); }
  }, []);

  const v = () => video.current;
  const toggle = () => { const x = v(); if (!x) return; if (x.paused) x.play().catch(() => {}); else x.pause(); };
  const seek = (d) => {
    const x = v(); if (!x) return;
    x.currentTime = Math.max(0, Math.min((x.duration || dur) - 0.1, x.currentTime + d));
    if (mic.current) mic.current.currentTime = x.currentTime;
  };
  const nextMode = { game: "mic", mic: "both", both: "game" };
  const modeLabel = { game: "Game", mic: "Mic", both: "Both" };

  return h("div", { className: "bir-player" },
    h("div", { className: "bir-name", style: { padding: "0 0 6px", flex: "none" } },
      clip.favorite && h("span", { className: "bir-star" }, "★ "), clip.name),
    h("video", {
      ref: video,
      className: "bir-video",
      src: `${base}/clip?${q(clip)}`,
      autoPlay: true,
      preload: "auto",
      onPlay: () => setPaused(false),
      onPause: () => setPaused(true),
      onTimeUpdate: (e) => { if (!resume.current) lastTime.current = e.target.currentTime; },
      onLoadedMetadata: (e) => {
        setDur(e.target.duration || clip.duration || 0);
        setErr("");
        const r = resume.current;
        if (r) {
          resume.current = null;
          e.target.currentTime = r.t;
          if (mic.current) mic.current.currentTime = r.t;
          if (r.play) e.target.play().catch(() => {}); else e.target.pause();
        }
      },
      onEnded: () => setPaused(true),
      onError: (e) => {
        const code = e.target.error ? e.target.error.code : "?";
        setErr(`Steam's player can't play this clip (error ${code}).`);
      },
    }),
    err && h("div", { style: { color: "#ff6b6b", fontSize: "13px", padding: "4px 0", flex: "none" } }, err),
    h("div", { className: "bir-bar" }, h("div", { style: { width: `${dur ? Math.min(100, (time / dur) * 100) : 0}%` } })),
    h(Focusable, {
      className: "bir-controls",
      "flow-children": "horizontal",
      onCancel: onClose,
      onCancelActionDescription: "Back to clips",
    },
      btn({ onClick: toggle, autoFocus: true, style: { width: "112px" } }, paused ? "▶ Play" : "❚❚ Pause"),
      btn({ onClick: () => seek(-10) }, "« 10s"),
      btn({ onClick: () => seek(10) }, "10s »"),
      h("div", { className: "bir-time" }, `${clock(time)} / ${clock(dur)}`),
      hasMic && btn({ onClick: () => setMode(nextMode[mode]), style: { width: "128px" } }, `Audio: ${modeLabel[mode]}`),
      btn({
        style: { width: "136px" },
        onClick: async () => {
          const x = v();
          const at = x ? { t: x.currentTime, play: !x.paused } : null;
          const c = await toggleFavorite(clip);
          if (c) { resume.current = at; onChanged(c); }
        },
      }, clip.favorite ? "★ Unfavorite" : "☆ Favorite"),
      btn({
        onClick: () => confirmDelete(clip, {
          before: () => { const x = v(); if (x) { x.pause(); x.removeAttribute("src"); x.load(); } },
          done: onDeleted,
        }),
      }, "Delete"),
      btn({ onClick: onClose }, "Close"),
    ),
  );
}

let openCount = 0; // gives each opened clip its own player instance

function ClipsPage() {
  const [data, setData] = useState(null); // { base, clips }
  const [error, setError] = useState("");
  const [playing, setPlaying] = useState(null); // { clip, id }
  const [favsOnly, setFavsOnly] = useState(false);

  const load = async () => {
    try {
      setData(await call("list_clips"));
      setError("");
    } catch (e) {
      setError(String(e));
    }
  };
  useEffect(() => { load(); }, []);

  const shown = data && data.clips ? data.clips.filter((c) => !favsOnly || c.favorite) : [];
  const nFavs = data && data.clips ? data.clips.filter((c) => c.favorite).length : 0;

  let body;
  if (error) body = h("div", null, `Couldn't list clips: ${error}`);
  else if (!data) body = h("div", null, "Loading clips…");
  else if (!data.base) body = h("div", null, "The clip server isn't running. Run diagnostics in the plugin panel.");
  else if (playing) {
    body = h(Player, {
      key: playing.id,
      clip: playing.clip,
      base: data.base,
      onClose: () => { setPlaying(null); load(); },
      onDeleted: () => { setPlaying(null); load(); },
      onChanged: (c) => setPlaying({ clip: c, id: playing.id }),
    });
  } else if (!shown.length) {
    body = h("div", null, favsOnly
      ? "No favorites yet. Press ☰ on a clip, or ☆ Favorite in the player."
      : "No clips yet. Hold the shortcut in a game to save one.");
  } else {
    body = h(Focusable, { className: "bir-grid", onCancel: navigateBack, onCancelActionDescription: "Back" },
      shown.map((c) => h(Focusable, {
        key: c.path,
        className: "bir-tile",
        onActivate: () => setPlaying({ clip: c, id: ++openCount }),
        onOKActionDescription: "Play",
        onSecondaryButton: () => confirmDelete(c, { done: load }),
        onSecondaryActionDescription: "Delete",
        onOptionsButton: async () => { if (await toggleFavorite(c)) load(); },
        onOptionsActionDescription: c.favorite ? "Unfavorite" : "Favorite",
      },
        h("img", { className: "bir-thumb", loading: "lazy", src: `${data.base}/thumb?${q(c)}` }),
        h("div", { className: "bir-name" }, c.favorite && h("span", { className: "bir-star" }, "★ "), c.name),
        h("div", { className: "bir-meta" },
          [clock(c.duration), new Date(c.mtime * 1000).toLocaleString(), c.location,
            c.audio_tracks > 1 ? "mic track" : ""].filter(Boolean).join(" · ")),
      )),
    );
  }

  return h("div", { className: playing ? "bir-page bir-playing" : "bir-page" },
    h("style", null, CLIPS_CSS),
    !playing && h("div", { className: "bir-head" },
      h("div", { style: { fontSize: "24px", fontWeight: "bold" } }, "Clips"),
      data && data.clips && h("div", { style: { color: "#8b929a" } }, `${data.clips.length} saved · ${nFavs} ★`),
      h(Focusable, { style: { marginLeft: "auto", display: "flex" } },
        btn({ onClick: () => setFavsOnly(!favsOnly), style: { flex: "none", width: "190px" } },
          favsOnly ? "Showing: ★ Favorites" : "Showing: All clips"),
      ),
    ),
    body,
  );
}

// Decky's title style is large for a three-word name: keep its look, 30% smaller
// than whatever size Decky's stylesheet gives it.
const TITLE_SCALE = 0.7;

function TitleView() {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const px = parseFloat(window.getComputedStyle(el).fontSize);
    if (px > 0) el.style.fontSize = `${Math.round(px * TITLE_SCALE * 10) / 10}px`;
  }, []);
  return h("div", { ref, className: staticClasses.Title, style: { whiteSpace: "nowrap" } }, PLUGIN_NAME);
}

function Icon() {
  return h("svg", { viewBox: "0 0 24 24", width: "1em", height: "1em", fill: "currentColor" },
    h("path", { d: "M12 4a8 8 0 1 0 7.75 10h-2.1A6 6 0 1 1 12 6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35A7.96 7.96 0 0 0 12 4z" }),
    h("circle", { cx: 12, cy: 12, r: 2.5 }),
  );
}

// ------------------------------------------------------------------------- //
// Plugin entry
// ------------------------------------------------------------------------- //

export default function () {
  refreshState();
  const statusListener = api.addEventListener("status", (s) => setState(s));
  try {
    api.routerHook.addRoute(CLIPS_ROUTE, ClipsPage, { exact: true });
  } catch (e) {
    console.error("[BIR] addRoute failed", e);
  }

  // Buttons come from the backend, which reads the Deck's controller directly.
  const comboListener = api.addEventListener("combo", (down) => {
    if (down && !hold) onComboDown(0);
    else if (!down && hold) onComboUp();
  });
  const buttonsListener = api.addEventListener("buttons", (bits) => {
    toast("Buttons", `bits: ${bits.join(", ")}`, 1500);
  });

  // Older Steam builds still have this API; use it too if present.
  let registration = null;
  try {
    const input = window.SteamClient && window.SteamClient.Input;
    if (input && typeof input.RegisterForControllerStateChanges === "function") {
      registration = input.RegisterForControllerStateChanges(onControllerState);
    }
  } catch (e) {
    console.error("[BIR] RegisterForControllerStateChanges failed", e);
  }

  return {
    name: PLUGIN_NAME,
    titleView: h(TitleView, null),
    content: h(Content, null),
    icon: h(Icon, null),
    onDismount() {
      try { registration && registration.unregister(); } catch (e) { /* ignore */ }
      try { api.routerHook.removeRoute(CLIPS_ROUTE); } catch (e) { /* ignore */ }
      api.removeEventListener("status", statusListener);
      api.removeEventListener("combo", comboListener);
      api.removeEventListener("buttons", buttonsListener);
      if (hold) { clearInterval(hold.timer); hold = null; setHomeButtons(true); }
    },
  };
}
