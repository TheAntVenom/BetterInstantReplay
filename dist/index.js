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
const { PanelSection, PanelSectionRow, ButtonItem, ToggleField, DropdownItem, Field, Router, staticClasses } = DFL;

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
  if (S("hold_toasts", true)) {
    const capped = hold.ticks * S("seconds_per_tick", 60) >= maxSeconds();
    toast(`⏺ ${fmt(secs)}${capped ? " (max)" : ""}`, "Release to save", 900);
  }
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
      let body = res.short
        ? `Only ${res.label} was buffered (asked for ${fmt(requested)})`
        : `${appName || "Replay"} saved`;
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

function Content() {
  const [s, setS] = useState(state);
  const [diag, setDiag] = useState("");
  const [busy, setBusy] = useState(false);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    const l = (ns) => mounted.current && setS(ns);
    stateListeners.add(l);
    refreshState();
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
      row(h(ToggleField, {
        label: "Show length",
        checked: !!st.hold_toasts,
        onChange: (v) => set({ hold_toasts: v }),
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
      row(h(ToggleField, {
        label: "Game audio",
        checked: !!st.record_audio,
        onChange: (v) => set({ record_audio: v }),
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
    titleView: h("div", { className: staticClasses.Title }, PLUGIN_NAME),
    content: h(Content, null),
    icon: h(Icon, null),
    onDismount() {
      try { registration && registration.unregister(); } catch (e) { /* ignore */ }
      api.removeEventListener("status", statusListener);
      api.removeEventListener("combo", comboListener);
      api.removeEventListener("buttons", buttonsListener);
      if (hold) { clearInterval(hold.timer); hold = null; setHomeButtons(true); }
    },
  };
}
