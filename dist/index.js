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
  Focusable, DialogButton, ConfirmModal, showModal, Navigation, TextField } = DFL;

const CLIPS_ROUTE = "/better-instant-replay/clips";
const SETTINGS_ROUTE = "/better-instant-replay/settings";

const api = window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit.connect(1, PLUGIN_NAME);
const call = (method, ...args) => api.call(method, ...args);

// ------------------------------------------------------------------------- //
// Button combo: any two buttons, stored as bits of ulButtons in Steam's controller state
// (the backend checks and names them: BUTTON_NAMES in main.py).
// ------------------------------------------------------------------------- //

function comboBits() {
  const c = S("combo", [13, 0]);
  return Array.isArray(c) && c.length === 2 ? c : [13, 0];
}

const PER_TICK_OPTIONS = [10, 15, 30, 60, 90, 120];
const TICK_MS_OPTIONS = [[1000, "1 second"], [500, "0.5 seconds"], [250, "0.25 seconds"]];

function tickMs() {
  const v = S("tick_ms", 1000);
  return TICK_MS_OPTIONS.some(([ms]) => ms === v) ? v : 1000;
}
const BUFFER_OPTIONS = [5, 10, 15, 20, 30, 40, 50, 60];
// Video quality levels, by their bitrate at 1280x800 (QUALITY_LEVELS in main.py).
// Largest buffer estimate kept in RAM, in GB (RAM_MAX_OPTIONS in main.py).
const RAM_MAX_OPTIONS = [0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4];
const QUALITY_OPTIONS = [[3000, "Low"], [5000, "Medium"], [8000, "High"], [12000, "Very high"], [16000, "Maximum"]];

function toBig(v) {
  try {
    if (typeof v === "bigint") return v;
    const n = Number(v);
    return Number.isFinite(n) ? BigInt(Math.trunc(n)) : 0n;
  } catch (e) {
    return 0n;
  }
}

// A panel hint that reports a problem: its first sentence in red, the advice after it grey.
function errText(problem, rest) {
  return h(React.Fragment, null, h("span", { style: { color: "#ff6b6b" } }, problem), rest || "");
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

// Plays one of Steam's own UI sounds (files in steamui/sounds), through Steam's audio store
// so it follows Steam's UI sound volume. Quietly does nothing if it isn't there.
function steamSound(name) {
  try {
    const audio = window.SteamUIStore && window.SteamUIStore.GamepadUIAudio;
    if (audio && audio.PlayAudioURL) audio.PlayAudioURL(`/sounds/${name}.wav`);
  } catch (e) { /* no sound */ }
}

function S(key, fallback) {
  return state && state.settings && key in state.settings ? state.settings[key] : fallback;
}

// Steam keeps every toast in its Notifications tab. Decky's toast() returns a handle whose
// dismiss() takes the entry out of the tab again, so only the newest of ours stays there.
let lastToast = null;
function toast(title, body, duration) {
  try {
    if (lastToast && typeof lastToast.dismiss === "function") lastToast.dismiss();
  } catch (e) { /* already gone */ }
  try {
    // Says whose toast it is: it can pop up over any game.
    lastToast = api.toaster.toast({ title: `Instant Replay - ${title}`, body, duration: duration || 3500 });
  } catch (e) {
    lastToast = null;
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

// Two short notes, one after the other: a quiet confirmation sound.
function blip(freqs) {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === "suspended") audioCtx.resume();
    freqs.forEach((f, i) => {
      const t = audioCtx.currentTime + i * 0.08;
      const o = audioCtx.createOscillator();
      const g = audioCtx.createGain();
      o.type = "sine";
      o.frequency.value = f;
      g.gain.setValueAtTime(0.15, t);
      g.gain.exponentialRampToValueAtTime(0.001, t + 0.09);
      o.connect(g);
      g.connect(audioCtx.destination);
      o.start(t);
      o.stop(t + 0.1);
    });
  } catch (e) {
    console.error("[BIR] blip failed", e);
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
  hold.timer = setInterval(onTick, tickMs());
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
  const bits = comboBits();
  for (const st of states) {
    const buttons = st.ulButtons;
    const ctrl = st.unControllerIndex !== undefined ? st.unControllerIndex : 0;

    const down = hasBits(buttons, bits);
    if (!hold && down) onComboDown(ctrl);
    else if (hold && hold.ctrl === ctrl && !down) onComboUp();
  }
}

// ------------------------------------------------------------------------- //
// Quick Access panel
// ------------------------------------------------------------------------- //

// Quick save: [ − ]  [ 0:30 ]  [ + ]. The arrows change the length in 30 s steps (up to the
// buffer length; at either limit they blip instead of greying out); pressing the time saves
// a clip that long, ending now.
const QUICK_STEP = 30;

function QuickSave({ s }) {
  const st = s.settings;
  const [local, setLocal] = useState(null); // updates at once; the setting is saved in the background
  const max = Math.max(QUICK_STEP, (st.buffer_minutes || 10) * 60);
  const secs = Math.min(max, Math.max(QUICK_STEP, local != null ? local : (st.quick_save_seconds || QUICK_STEP)));
  const ready = s.status === "running" && !s.saving;
  const cur = useRef(secs); // the value right now, for repeats that run between renders
  cur.current = secs;
  const persist = (v) => call("set_settings", { quick_save_seconds: v }).catch(() => {});
  // One step; false at the limit (a low blip, nothing changes).
  const step = (d, save) => {
    const v = Math.min(max, Math.max(QUICK_STEP, cur.current + d));
    if (v === cur.current) { blip([440, 330]); return false; }
    cur.current = v;
    setLocal(v);
    if (save) persist(v);
    return true;
  };
  const change = (d) => step(d, true);

  // Hold − or + to keep stepping: after 0.4 s, a step every 0.15 s until let go or at the
  // limit. Saved once, when the hold ends. A button (onButtonDown/Up) and touch both work.
  const holdTimer = useRef(null);
  const holding = useRef(false);
  const noClickUntil = useRef(0); // the click that ends a hold isn't one more step
  const stopHold = () => {
    if (holdTimer.current) { clearTimeout(holdTimer.current); holdTimer.current = null; }
    if (holding.current) { noClickUntil.current = Date.now() + 300; persist(cur.current); }
    holding.current = false;
  };
  const startHold = (d) => {
    stopHold();
    noClickUntil.current = 0;
    const started = Date.now();
    const tick = () => {
      holdTimer.current = null;
      if (Date.now() - started > 60000) return stopHold();
      holding.current = true;
      if (!step(d, false)) return; // at the limit: stop repeating, keep holding state for the release
      holdTimer.current = setTimeout(tick, 150);
    };
    holdTimer.current = setTimeout(tick, 400);
  };
  useEffect(() => () => stopHold(), []);
  const OK_BUTTON = (DFL.GamepadButton && DFL.GamepadButton.OK) || 1;
  const isOK = (e) => !(e && e.detail && e.detail.button !== undefined) || e.detail.button === OK_BUTTON;
  const holdProps = (d) => ({
    onClick: () => { if (Date.now() < noClickUntil.current) return; change(d); },
    onButtonDown: (e) => { if (isOK(e)) startHold(d); },
    onButtonUp: (e) => { if (isOK(e)) stopHold(); },
    onPointerDown: () => startHold(d),
    onPointerUp: stopHold,
    onPointerLeave: stopHold,
    onPointerCancel: stopHold,
    onBlur: stopHold,
  });
  const save = async () => {
    let appName = "";
    try { appName = (Router.MainRunningApp && Router.MainRunningApp.display_name) || ""; } catch (e) { /* none */ }
    const res = await call("save_clip", secs, appName, 0);
    if (res && res.ok) {
      let body = appName || PLUGIN_NAME;
      if (res.short) body += " · that's everything in the buffer";
      if (res.note) body += ` · ${res.note}`;
      toast(`Saved ${res.label} clip`, body, 4000);
    } else {
      toast("Replay not saved", (res && res.error) || "Unknown error", 5000);
    }
  };
  const side = { minWidth: 0, width: "52px", flex: "none", padding: "6px 0", fontSize: "20px", lineHeight: "22px" };
  return h(Focusable, { style: { display: "flex", gap: "6px", width: "100%", marginTop: "10px" }, "flow-children": "horizontal" },
    h(DialogButton, { style: side, ...holdProps(-QUICK_STEP) }, "−"),
    h(DialogButton, {
      style: { minWidth: 0, flex: 1, padding: "6px 0", fontSize: "18px", lineHeight: "22px", fontVariantNumeric: "tabular-nums" },
      disabled: !ready,
      onClick: save,
    }, s.saving ? "Saving…" : clock(secs)),
    h(DialogButton, { style: side, ...holdProps(QUICK_STEP) }, "+"),
  );
}

// "SD card › Better Instant Replay" instead of /run/media/deck/<long card ID>/…
function saveWhere(st, s) {
  const cur = st.save_dir || "";
  if (!cur) return s.default_save_dir.replace(/^\/home\/deck\//, "~/");
  const loc = (s.save_locations || []).find((l) => l.path === cur);
  const folder = cur.split("/").filter(Boolean).pop() || cur;
  return loc && !loc.missing ? `${loc.label} › ${folder}` : `SD card not inserted › ${folder}`;
}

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

// Live plugin state for a panel or page: follows the backend, polls every 2 s while shown.
function usePluginState() {
  const [s, setS] = useState(state);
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
    if (mounted.current) setBusy(true);
    // Show the new value at once; saving can take a second (a buffer change restarts
    // recording), and the page shouldn't lag behind the choice meanwhile.
    if (state && state.settings) setState({ ...state, settings: { ...state.settings, ...patch } });
    try {
      setState(await call("set_settings", patch));
    } catch (e) {
      toast("Setting not saved", String(e));
      refreshState(); // back to what's really saved
    }
    if (mounted.current) setBusy(false);
  };
  return { s, set, busy, setBusy };
}

// The quick menu panel: only what's used while playing.
function Content() {
  const { s, set, busy, setBusy } = usePluginState();

  if (!s) {
    return h(PanelSection, null, h(PanelSectionRow, null, h("div", null, "Loading…")));
  }

  const st = s.settings;
  let statusText;
  if (s.status === "running") statusText = `Recording · ${clock(s.buffered_seconds)} buffered`;
  else if (s.status === "error") statusText = errText(`Error: ${s.error}`); // red: recording has stopped
  else if (s.status === "waiting") statusText = s.error || "Waiting for Gaming Mode";
  else statusText = st.enabled ? "Starting…" : "Off";

  const row = (child) => h(PanelSectionRow, null, child);
  const plain = { minWidth: 0, flex: 1, padding: "6px 0", lineHeight: "22px" };
  // Plain full-width buttons, like the quick-save row (a ButtonItem lights up its whole row).
  const wide = (label, onClick) => row(h(Focusable, { style: { display: "flex", width: "100%", marginTop: "6px" } },
    h(DialogButton, { style: plain, onClick }, label)));

  // No section title: it only repeated the switch's name. The small caps label sits on the
  // quick-save row instead, which needs explaining more.
  return h(PanelSection, null,
    // Our own row instead of Steam's ToggleField, which lines the switch up with the label's
    // first line: here it's centered on both lines. A (or a tap) anywhere on the row flips it.
    // Falls back to Steam's ToggleField if this Steam build has no stand-alone Toggle.
    DFL.Toggle
      ? row(h(Focusable, {
          className: "bir-bufrow",
          onActivate: () => { if (busy) return; steamSound(st.enabled ? "deck_ui_switch_toggle_off" : "deck_ui_switch_toggle_on"); set({ enabled: !st.enabled }); },
          onOKActionDescription: st.enabled ? "Turn off" : "Turn on",
        },
          h("style", null, `.bir-bufrow { display: flex; align-items: center; gap: 12px; padding: 10px 0 12px; border-bottom: 1px solid rgba(255, 255, 255, .1); }
.bir-buftog { flex: none; display: flex; align-items: center; position: relative; }
.bir-buftog::after { content: ""; position: absolute; top: -5px; bottom: -4.67px; left: -5px; right: -1px; border: 2px solid transparent; border-radius: 18px; pointer-events: none; transition: border-color .1s; }
.bir-bufrow.gpfocus .bir-buftog::after, .bir-bufrow:focus-within .bir-buftog::after { border-color: #fff; }`),
          h("div", { style: { flex: 1, minWidth: 0 } },
            h("div", { style: { fontSize: "16px", lineHeight: "20px" } }, "Replay buffer"),
            h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } }, statusText)),
          // Focus shows as a ring around the switch, not a highlight on the whole row. Steam's
          // switch box is about 4px wider on the right than the switch you see, so the ring's right
          // inset is smaller. The bottom is tuned for the default UI scale (1 CSS px = 1.5 screen px
          // there), from Deck screenshots.
          h("div", { className: "bir-buftog" },
            h(DFL.Toggle, { value: !!st.enabled, disabled: busy, navigable: false, onChange: (v) => set({ enabled: v }) }))))
      : row(h(ToggleField, {
          label: "Replay buffer",
          description: statusText,
          checked: !!st.enabled,
          disabled: busy,
          onChange: (v) => set({ enabled: v }),
        })),
    s.status === "error" && wide("Try again", async () => { setBusy(true); setState(await call("retry")); setBusy(false); }),
    // The shortcut only needs explaining when it isn't working.
    !s.buttons_ok && row(h(Field, {
      label: errText(`${s.combo_name || "Button combo"} not detected`), // red; the reason stays grey below
      description: s.buttons,
      focusable: false,
    })),
    row(h("div", {
      className: staticClasses.PanelSectionTitle,
      style: { padding: 0, margin: "12px 0 0", fontSize: "12px", fontWeight: "bold", letterSpacing: "1px", textTransform: "uppercase", color: "#8b929a" },
    }, "Quick save")),
    row(h(QuickSave, { s })),
    row(h(Focusable, { style: { display: "flex", gap: "6px", width: "100%", marginTop: "6px" }, "flow-children": "horizontal" },
      h(DialogButton, { style: plain, onClick: () => navigate(CLIPS_ROUTE) }, "View clips"),
      h(DialogButton, { style: plain, onClick: () => navigate(SETTINGS_ROUTE) }, "⚙ Settings"))),
    // Uploads on hold (sign-in or server identity: red), or clips queued for the server.
    s.uploads && s.uploads.paused && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      errText("Uploads paused.", ` ${s.uploads.paused}`))),
    s.uploads && !s.uploads.paused && s.uploads.waiting > 0 && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      `${s.uploads.waiting} clip${s.uploads.waiting === 1 ? "" : "s"} waiting to upload`)),
    // Recording is on but nothing has reached the buffer for a while (see STALL_HINT_SECONDS).
    s.screen_changed && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      errText("The display changed, so the recording may be frozen or squeezed.", " You can still save what came before. Turn Replay buffer off and on to record the new display properly."))),
    // Where the buffer will go once restarted at the new size, when that changes (see
    // _screen_move in main.py): to the SSD is a problem (red), back to RAM is good news.
    s.screen_changed && s.screen_move && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      s.screen_move.to === "ssd"
        ? errText(`At ${s.screen_move.size.replace("x", "×")} the buffer needs about ${gbText(s.screen_move.bytes)}, more than your ${gbText(s.screen_move.ram_max)} RAM limit, so it will move to the internal SSD after the restart.`,
            " A shorter replay, lower quality or higher RAM limit keeps it in RAM.")
        : `At ${s.screen_move.size.replace("x", "×")} the buffer needs about ${gbText(s.screen_move.bytes)}, within your ${gbText(s.screen_move.ram_max)} RAM limit, so it will move back to RAM after the restart.`)),
    // Another program is reading gamescope's screen too (Steam's Game Recording, most
    // likely). Worded as a maybe: it's a possible cause of trouble, not a known one.
    s.status === "running" && s.other_recorder && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      s.other_first
        ? errText("Steam's Game Recording (or another recorder) was already recording when the replay buffer started, so Steam's menus may not show up in clips.", " If the buffer has trouble, try turning Steam's recording off.")
        : errText("Steam's Game Recording (or another recorder) is also recording the screen.", " If the replay buffer has trouble, try turning Steam's recording off."))),
    // Memory safe mode (see MEM_LOW_BYTES in main.py): only the user lifts it.
    s.status === "running" && s.mem_locked && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      errText("Memory safe mode: the Deck got low on memory, so the replay won't grow past its current size and may get shorter in busy scenes.", " Save what you need, then clear this once the game has freed memory."))),
    s.status === "running" && s.mem_locked && wide("Clear memory safe mode", async () => { setBusy(true); setState(await call("clear_memory_lock")); setBusy(false); }),
    s.status === "running" && s.disk_short && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      errText(`Low space on the internal SSD: the replay buffer needs about ${sizeText(s.disk_need)}, and there's room for ${sizeText(s.disk_room)}.`, " Free up space, or pick a shorter Longest replay in Settings."))),
    s.update && s.update.available && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      `Update available: ${s.update.latest}. Get it in Settings › Update.`)),
    // Recording is on but nothing reaches the buffer. On SteamOS older than 3.9 that's most
    // likely the system (see MIN_STEAMOS in main.py), so that's what it says.
    (s.buffer_stalled || s.status === "error") && s.steamos_old && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      errText(`Your SteamOS (${s.steamos_old}) might be too old for screen recording to work reliably.`, " Better Instant Replay is tested on SteamOS 3.9 (the October 2026 update) and newer. Updating SteamOS should fix this: Settings › System › Check for updates."))),
    s.buffer_stalled && !s.steamos_old && row(h("div", { style: { fontSize: "12px", lineHeight: "16px", color: "#8b929a", marginTop: "2px" } },
      errText("Replay buffer isn't recording.", " Try Settings › Troubleshooting › Capture parts › Download, then restart your Deck. If that doesn't help, run Diagnostics there, Share the report, and report the bug on GitHub (TheAntVenom/BetterInstantReplay)."))),
  );
}

// ------------------------------------------------------------------------- //
// Settings page (full-screen route): Steam-style sidebar, one section per page
// ------------------------------------------------------------------------- //

// "Set button combo": hold any two buttons, let go, and they become the combo. The backend
// sends what's held (combo_live) and checks the result (set_combo); B cancels.
function recordCombo() {
  call("record_combo", true).catch(() => {});
  showModal(h(ComboRecorder, null)); // showModal passes closeModal
}

function ComboRecorder({ closeModal }) {
  const [live, setLive] = useState("");
  const [msg, setMsg] = useState("");
  const peak = useRef([]);
  const busy = useRef(false);
  const finish = () => { call("record_combo", false).catch(() => {}); if (closeModal) closeModal(); };
  useEffect(() => {
    const l = api.addEventListener("combo_live", async (bits, name) => {
      if (busy.current) return;
      setLive(name || "");
      if (bits.length) {
        if (bits.length >= peak.current.length) peak.current = bits;
        return;
      }
      const got = peak.current;
      peak.current = [];
      if (!got.length) return;
      if (got.length === 1) { setMsg("Hold two buttons at the same time."); return; }
      if (got.length > 2) { setMsg("Only two buttons, please."); return; }
      busy.current = true;
      let r;
      try { r = await call("set_combo", got); } catch (e) { r = { ok: false, error: String(e) }; }
      busy.current = false;
      if (r && r.ok) {
        if (r.state) setState(r.state);
        toast("Button combo set", `${r.name}${r.note ? `. ${r.note}` : ""}`, 6000);
        finish();
      } else {
        setMsg((r && r.error) || "Couldn't set that combo.");
        call("record_combo", true).catch(() => {});
      }
    });
    return () => { api.removeEventListener("combo_live", l); call("record_combo", false).catch(() => {}); };
  }, []);
  const Root = DFL.ModalRoot;
  const body = h("div", { style: { display: "flex", flexDirection: "column", gap: "14px", padding: "8px 4px" } },
    h("div", { style: { fontSize: "20px", fontWeight: "bold" } }, "Set button combo"),
    h("div", null, "Hold the two buttons you want, then let go. Steam + a button, or two back buttons, work best."),
    h("div", { style: { fontSize: "22px", minHeight: "30px", color: "#1a9fff" } }, live || "…"),
    msg && h("div", { style: { color: "#ff8a80" } }, msg),
    h("div", { style: { color: "#8b929a", fontSize: "13px" } }, "B cancels."));
  return Root
    ? h(Root, { onCancel: finish, closeModal: finish }, body)
    : h(ConfirmModal, { strTitle: "Set button combo", bAlertDialog: true, strOKButtonText: "Cancel", onOK: finish, onCancel: finish }, body);
}

function ShortcutSettings({ s, set }) {
  const st = s.settings;
  // The combo's entry gets a new value each time "Set button combo…" is picked, so the
  // dropdown goes back to showing the combo instead of staying on "Set button combo…".
  const [pick, setPick] = useState(0);
  return h(React.Fragment, null,
    // Two choices: the combo in use, and setting a new one (which then takes its place).
    h(DropdownItem, {
      label: "Button combo",
      description: `Hold it in a game to save a replay. The longer you hold, the longer the clip.${s.combo_note ? ` ${s.combo_note}` : ""}`,
      rgOptions: [{ data: `current${pick}`, label: s.combo_name || "Steam + R2" }, { data: "set", label: "Set button combo…" }],
      selectedOption: `current${pick}`,
      onChange: (o) => { if (o.data === "set") { setPick(pick + 1); recordCombo(); } },
    }),
    h(DropdownItem, {
      label: "Tick every",
      description: "How often a tick comes while you hold. Faster ticks reach long clips sooner.",
      rgOptions: TICK_MS_OPTIONS.map(([ms, label]) => ({ data: ms, label })),
      selectedOption: st.tick_ms || 1000,
      onChange: (o) => set({ tick_ms: o.data }),
    }),
    h(DropdownItem, {
      label: "Each tick adds",
      description: "How much replay each tick adds to the clip.",
      rgOptions: PER_TICK_OPTIONS.map((v) => ({ data: v, label: fmt(v) })),
      selectedOption: st.seconds_per_tick,
      onChange: (o) => set({ seconds_per_tick: o.data }),
    }),
    h(ToggleField, {
      label: "Tick sound",
      description: "A sound for each tick, so you can count without looking.",
      checked: !!st.tick_sound,
      onChange: (v) => { set({ tick_sound: v }); if (v) playTick(); },
    }),
  );
}

function RecordingSettings({ s, set }) {
  const st = s.settings;
  return h(React.Fragment, null,
    h(DropdownItem, {
      label: "Save clips to",
      description: saveWhere(st, s),
      rgOptions: s.save_locations.map((l) => ({ data: l.path, label: l.label })),
      selectedOption: st.save_dir || "",
      onChange: (o) => set({ save_dir: o.data }),
    }),
    h(DropdownItem, {
      label: "Video quality",
      description: qualityNote(s),
      rgOptions: QUALITY_OPTIONS.map(([v, label]) => ({ data: v, label })),
      selectedOption: st.video_bitrate_kbps,
      onChange: (o) => set({ video_bitrate_kbps: o.data }),
    }),
    h(DropdownItem, {
      label: "Longest replay",
      description: bufferWhere(s),
      rgOptions: BUFFER_OPTIONS.map((v) => ({ data: v, label: `${v} min` })),
      selectedOption: st.buffer_minutes,
      onChange: (o) => set({ buffer_minutes: o.data }),
    }),
    !st.buffer_on_ssd && h(DropdownItem, {
      label: "RAM limit for the buffer",
      description: "The largest buffer estimate kept in RAM. More leaves less memory for games.",
      rgOptions: RAM_MAX_OPTIONS.map((v) => ({ data: v, label: `${v.toFixed(1)} GB` })),
      selectedOption: st.ram_max_gb ?? 1.5,
      onChange: (o) => set({ ram_max_gb: o.data }),
    }),
    h(ToggleField, {
      label: "Always buffer on internal SSD",
      description: "Frees the RAM for games, but writes to the SSD nonstop. When off, the buffer goes in RAM if its estimate is within the RAM limit above; bigger buffers go on the SSD anyway.",
      checked: !!st.buffer_on_ssd,
      onChange: (v) => set({ buffer_on_ssd: v }),
    }),
  );
}

// Under Longest replay: where the buffer goes (see _buffer_plan in main.py) and why, with
// how much space it takes. On the SSD it's written to nonstop: said in red.
function bufferWhere(s) {
  const p = s.plan || {};
  const gb = gbText;
  const est = `(estimate: ${gb(p.bytes || 0)})`;
  const now = s.buffer_bytes > 0 ? ` (currently ${sizeText(s.buffer_bytes)})` : "";
  const short = s.disk_need > s.disk_room
    ? h("span", { style: { color: "#ff6b6b" } }, ` · not enough space: needs about ${sizeText(s.disk_need)}, room for ${sizeText(s.disk_room)}`)
    : "";
  if (p.ram !== false) return `Buffer in RAM ${est}${now}`;
  // On the SSD, always the warning first, then why it's there.
  const why = p.why === "forced"
    ? " · because Always buffer on internal SSD is on."
    : p.why === "size"
      ? ` · more than the RAM limit (${gb(p.ram_max || 0)}) at this length, quality and screen size (${(p.size || "").replace("x", "×")}). A shorter replay, lower quality or higher RAM limit keeps it in RAM.`
      : "";
  return h("span", null,
    h("span", { style: { color: "#ff6b6b" } }, "Buffer on internal SSD: not recommended, recording to it nonstop wears out the SSD"),
    ` ${est}${now}${why}`, short);
}

// Under Video quality: the bitrate it means here, and on bigger screens (docked).
function qualityNote(s) {
  const p = s.plan || {};
  const at = s.quality_at || {};
  const here = p.kbps ? `${p.kbps / 1000} Mbps at ${(p.size || "1280x800").replace("x", "×")}` : "";
  const docked = ["1080p", "1440p", "4K"].filter((k) => at[k]).map((k) => `${at[k] / 1000} Mbps at ${k}`).join(", ");
  return `${here}${here ? ". " : ""}Bigger screens (docked) get more automatically${docked ? `: ${docked}` : ""}. Higher looks better and makes bigger files.`;
}

function AudioSettings({ s, set }) {
  const st = s.settings;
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
  useEffect(() => { mounted.current = true; loadMics(); return () => { mounted.current = false; }; }, []);
  return h(React.Fragment, null,
    h(ToggleField, {
      label: "Game audio",
      description: "Audio track 1",
      checked: !!st.record_audio,
      onChange: (v) => set({ record_audio: v }),
    }),
    h(ToggleField, {
      label: "Microphone",
      description: s.mic_note || (st.record_audio ? "Separate audio track 2" : "Separate audio track"),
      checked: !!st.record_mic,
      onChange: (v) => { set({ record_mic: v }); if (v) loadMics(); },
    }),
    st.record_mic && h(DropdownItem, {
      label: "Mic",
      rgOptions: micOptions(mics, st.mic_source),
      selectedOption: st.mic_source || "",
      onChange: (o) => set({ mic_source: o.data }),
    }),
  );
}

// Copies text to the clipboard: the async clipboard API, else a hidden text box and the
// browser's copy command. Returns whether it worked.
async function copyText(text, doc) {
  try {
    const nav = (doc && doc.defaultView && doc.defaultView.navigator) || navigator;
    if (nav.clipboard && nav.clipboard.writeText) { await nav.clipboard.writeText(text); return true; }
  } catch (e) { /* try the other way */ }
  try {
    const d = doc || document;
    const ta = d.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    d.body.appendChild(ta);
    ta.select();
    const ok = d.execCommand("copy");
    ta.remove();
    return !!ok;
  } catch (e) {
    return false;
  }
}

const DIAG_TEXT = {
  margin: "0", whiteSpace: "pre-wrap", wordBreak: "break-word", fontSize: "12px", lineHeight: "1.4",
  fontFamily: "monospace", userSelect: "text", WebkitUserSelect: "text", cursor: "text",
};

function TroubleshootingSettings({ s }) {
  const [diag, setDiag] = useState("");
  const diagEl = useRef(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const runDiag = async () => {
    setDiag("Checking…");
    let out;
    try { out = await call("diagnostics"); } catch (e) { out = `Diagnostics failed: ${e}`; }
    if (mounted.current) setDiag(out);
  };
  // Capture test: tries a few ways of reading the screen, then shows the report with the
  // results in it, ready to Share.
  const [testing, setTesting] = useState(false);
  const [prog, setProg] = useState(null); // { i, n, name }: the way being tried
  useEffect(() => {
    const l = api.addEventListener("capture_test_progress", (i, n, name) => {
      if (mounted.current) setProg({ i, n, name });
    });
    return () => api.removeEventListener("capture_test_progress", l);
  }, []);
  const runTest = async () => {
    setTesting(true);
    setProg(null);
    let r;
    try { r = await call("capture_test"); } catch (e) { r = { ok: false, summary: String(e) }; }
    if (!(r && r.busy)) toast("Capture test", (r && r.summary) || "Done", 5000);
    if (!mounted.current) return;
    setTesting(false);
    setProg(null);
    if (!(r && r.busy)) await runDiag();
  };
  const download = async () => {
    const res = await call("download_gstreamer");
    setState(res);
    const r = res && res.download_result;
    if (r) toast(r.ok ? "Capture parts installed" : "Download failed", r.message, 5000);
  };
  return h(React.Fragment, null,
    h(Field, { label: "Diagnostics", description: "Checks the capture engine, encoder, audio and storage." },
      h(DialogButton, { style: { minWidth: "160px", width: "160px" }, onClick: runDiag }, "Run")),
    h(Field, {
      label: "Capture test",
      // While testing, a bar keeps moving: gamescope only sends the screen when something on
      // it changes, so a still screen would leave the test waiting for frames.
      description: testing
        ? h("div", null,
            prog ? `Trying way ${prog.i} of ${prog.n}: ${prog.name}` : "Starting…",
            h("style", null, `@keyframes bir-sweep { from { transform: translateX(-100%); } to { transform: translateX(400%); } }`),
            h("div", { style: { position: "relative", overflow: "hidden", height: "4px", borderRadius: "2px", background: "#2a2f38", marginTop: "6px" } },
              h("div", { style: { position: "absolute", left: 0, top: 0, bottom: 0, width: prog ? `${(100 * prog.i) / prog.n}%` : "0%", background: "#3d4450", transition: "width 0.3s" } }),
              h("div", { style: { position: "absolute", left: 0, top: 0, bottom: 0, width: "25%", background: "#1a9fff", animation: "bir-sweep 1.2s linear infinite" } })))
        : "Tries a few ways of reading the screen, for when the buffer stays empty. Takes up to a minute; the replay buffer stops meanwhile (what it held is lost) and starts again after. The results show up in the report below.",
    },
      h(DialogButton, { style: { minWidth: "160px", width: "160px" }, disabled: testing, onClick: runTest },
        testing ? (prog ? `Testing ${prog.i} of ${prog.n}…` : "Testing…") : "Run")),
    h(Field, {
      label: "Capture parts",
      description: s.downloading
        ? s.downloading
        : s.last_download
          ? `${s.last_download.ok ? "Installed" : "Download failed"}: ${s.last_download.message}`
          : "Downloads the full GStreamer capture engine.",
    },
      h(DialogButton, { style: { minWidth: "160px", width: "160px" }, disabled: !!s.downloading, onClick: download },
        s.downloading ? "Downloading…" : "Download")),
    // The report: one block per section. Each block takes controller focus (up/down moves
    // through them and scrolls the page; A copies that section), and the text can be
    // selected with the touchscreen or trackpad.
    diag && h(Field, {
      label: "Report",
      description: diag === "Checking…" ? "" : "Up/down moves through the sections, A copies one. The text can also be selected and copied by hand.",
    },
      // The two buttons together take exactly the width of the Run and Download buttons
      // above (160px), keeping the normal button height.
      diag !== "Checking…" && h("div", { style: { display: "flex", gap: "6px", width: "160px" } },
        h(DialogButton, {
          style: { flex: "1 1 0", minWidth: 0, paddingLeft: "4px", paddingRight: "4px" },
          onClick: async () => {
            const ok = await copyText(diag, diagEl.current && diagEl.current.ownerDocument);
            toast("Diagnostics", ok ? "Copied the whole report" : "Couldn't copy here: select the text instead", 3000);
          },
        }, "Copy all"),
        h(DialogButton, {
          style: { flex: "1 1 0", minWidth: 0, paddingLeft: "4px", paddingRight: "4px" },
          onClick: () => shareReport(diag),
        }, "Share"))),
    diag && h("div", { ref: diagEl, style: { display: "flex", flexDirection: "column", gap: "10px", margin: "8px 0 16px" } },
      diag.split("\n\n").map((sec, i) => {
        const [title, ...rest] = sec.split("\n");
        return h(Focusable, {
          key: i,
          onActivate: async () => {
            const ok = await copyText(sec, diagEl.current && diagEl.current.ownerDocument);
            toast("Diagnostics", ok ? `Copied "${title}"` : "Couldn't copy here: select the text instead", 2500);
          },
          onOKActionDescription: "Copy section",
          style: { background: "#1b1f26", borderRadius: "6px", padding: "10px 12px" },
        },
          h("div", { style: { fontWeight: "bold", marginBottom: rest.length ? "6px" : 0, ...DIAG_TEXT, fontFamily: "inherit", fontSize: "14px" } }, title),
          rest.length > 0 && h("pre", { style: DIAG_TEXT }, rest.join("\n")));
      })),
  );
}

function ago(t) {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  const d = Math.floor(s / 86400);
  return d === 1 ? "yesterday" : `${d} days ago`;
}

// Settings › Update. Decky can't see updates for plugins installed from a URL, so this
// page checks GitHub and hands over the link to paste into Decky's Install Plugin from URL.
function UpdateSettings({ s, set }) {
  const u = s.update || {};
  const [copied, setCopied] = useState("");
  const [checking, setChecking] = useState(false);
  const linkEl = useRef(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const checkNow = async () => {
    setChecking(true);
    try { setState(await call("check_for_update")); } catch (e) { /* the status line shows the error */ }
    if (mounted.current) setChecking(false);
  };
  const copyLink = async () => {
    const ok = await copyText(u.zip_url, linkEl.current && linkEl.current.ownerDocument);
    setCopied(ok ? "Copied" : "Couldn't copy: select the link instead");
    setTimeout(() => mounted.current && setCopied(""), 2500);
  };
  const busy = checking || u.checking;
  let status;
  if (busy) status = "Checking…";
  else if (u.error) status = u.error;
  else if (!u.latest) status = "Not checked yet.";
  else if (u.available) status = `Version ${u.latest} is out. Copy the link below to update.`;
  else status = "You're up to date.";
  if (!busy && u.checked_at) status += ` Last checked ${ago(u.checked_at)}.`;

  return h(React.Fragment, null,
    h(Field, { label: "Installed version", focusable: false }, u.installed || "?"),
    h(Field, { label: u.available ? `Update available: ${u.latest}` : "Latest version", description: status },
      h(DialogButton, { style: { minWidth: "160px" }, disabled: busy, onClick: checkNow }, busy ? "Checking…" : "Check now")),
    h(ToggleField, {
      label: "Check once a day",
      description: "Looks up the newest release on GitHub. Nothing is downloaded or installed.",
      checked: s.settings.update_check !== false,
      onChange: (v) => set({ update_check: v }),
    }),
    h(Field, {
      label: "Update link",
      description: "Always gets the newest release. In Decky, open Settings › Developer, paste it into Install Plugin from URL and press Install. Your clips and settings are kept.",
    },
      h(DialogButton, { style: { minWidth: "160px" }, onClick: copyLink }, copied || "Copy link")),
    h("div", {
      ref: linkEl,
      style: { ...DIAG_TEXT, background: "#1b1f26", borderRadius: "6px", padding: "10px 12px", margin: "8px 0 16px" },
    }, u.zip_url || ""),
  );
}

// A text box that saves when you leave it (not on every key, which would save a half-typed
// server name). A password box starts empty each time and sends nothing unless you typed one.
function UploadText({ value, onSave, ...props }) {
  const [v, setV] = useState(value);
  useEffect(() => setV(value), [value]);
  return h(TextField, {
    ...props,
    value: v,
    onChange: (e) => setV(e.target.value),
    onBlur: () => { if (v !== value) onSave(v); if (props.bIsPassword) setV(""); },
  });
}

// Settings › Upload: send clips to your own server over SFTP.
function UploadSettings({ s, set }) {
  const st = s.settings;
  const [note, setNote] = useState({ text: "", bad: false });
  const [testing, setTesting] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const say = (text, bad) => { if (mounted.current) { setNote({ text, bad: !!bad }); setTesting(false); } };
  const tryCall = async (method, ...args) => {
    try { return await call(method, ...args); } catch (e) { return { ok: false, error: String(e) }; }
  };
  const runTest = async () => {
    setTesting(true);
    const r = await tryCall("test_upload");
    say(r.ok ? r.message : r.error, !r.ok);
    return r;
  };
  // First use: show the server's fingerprint and ask before trusting it, then test.
  // If a trusted server's fingerprint has changed, offer to trust the new one.
  const testConnection = async () => {
    say("");
    const changed = !!st.upload_fingerprint;
    if (changed) {
      const t = await runTest();
      if (t.ok) return;
    }
    setTesting(true);
    const r = await tryCall("upload_fingerprint");
    if (!r.ok) return changed ? setTesting(false) : say(r.error, true);
    setTesting(false);
    if (changed && r.fingerprint === "SHA256:" + st.upload_fingerprint) return;
    confirmOnce({
      strTitle: changed ? "Server fingerprint changed" : "Trust this server?",
      strDescription: `${changed ? "New server fingerprint" : "Server fingerprint"}\n${r.fingerprint}\n\nOnly trust it if this is your server. Clips are only ever sent to a server with this fingerprint.`,
      strOKButtonText: "Trust",
      strCancelButtonText: "Cancel",
      bDestructiveWarning: false,
    }, async () => {
      try { setState(await call("trust_fingerprint", r.fingerprint)); } catch (e) { return say(String(e), true); }
      runTest();
    });
  };
  const text = (key, label, description, extra) => h(UploadText, {
    label, description, value: st[key] || "", onSave: (v) => set({ [key]: v.trim() }), ...extra,
  });
  const testDescription = note.text ? (note.bad ? errText(note.text) : note.text)
    : st.upload_fingerprint ? `Trusted server: SHA256:${st.upload_fingerprint}` : "Checks the login, and asks you to trust the server the first time.";

  return h(React.Fragment, null,
    text("upload_host", "Server", "Where to send clips over SFTP, like nas.local or 192.168.1.5. Changing it asks you to trust the server again."),
    h(UploadText, {
      label: "Port", mustBeNumeric: true, value: String(st.upload_port || 22),
      onSave: (v) => { const n = parseInt(v, 10); if (n > 0 && n < 65536) set({ upload_port: n }); },
    }),
    text("upload_user", "User"),
    text("upload_dir", "Server folder", "Where clips go on the server. It's created if it doesn't exist. Empty is your home folder."),
    h(ToggleField, {
      label: "Subfolder per game",
      description: "Puts each game's clips in its own folder inside the server folder.",
      checked: st.upload_game_folders !== false,
      onChange: (v) => set({ upload_game_folders: v }),
    }),
    h(DropdownItem, {
      label: "Sign in with",
      rgOptions: [{ data: "key", label: "SSH key" }, { data: "password", label: "Password" }],
      selectedOption: st.upload_auth === "password" ? "password" : "key",
      onChange: (o) => set({ upload_auth: o.data }),
    }),
    st.upload_auth !== "password" && text("upload_key", "Key file", "Leave empty to use your first key in ~/.ssh. Keys with a passphrase aren't supported."),
    st.upload_auth === "password" && h(UploadText, {
      label: s.settings.upload_password_set ? "Password (Saved)" : "Password",
      description: "Stored as plain text in the plugin's settings file.",
      bIsPassword: true, value: "",
      onSave: (v) => { if (v) set({ upload_password: v }); },
    }),
    h(Field, { label: "Test connection", description: testDescription },
      h(DialogButton, { style: { minWidth: "160px" }, disabled: testing || !st.upload_host, onClick: testConnection },
        testing ? "Testing…" : "Test connection")),
    h(ToggleField, {
      label: "Upload every new clip",
      description: "Sends each clip to the server as soon as it's saved.",
      checked: !!st.upload_auto,
      onChange: (v) => set({ upload_auto: v }),
    }),
    st.upload_auto && h(ToggleField, {
      label: "Retry when back online",
      description: "If the server can't be reached, clips wait and go once it can. Off marks them failed; Upload on a clip still works.",
      checked: st.upload_retry !== false,
      onChange: (v) => set({ upload_retry: v }),
    }),
    st.upload_auto && st.upload_retry !== false && h(UploadText, {
      label: "Check every (seconds)",
      description: "How often to check whether the server is back. It's also checked after the Deck wakes.",
      mustBeNumeric: true, value: String(st.upload_retry_every || 60),
      onSave: (v) => { const n = parseInt(v, 10); if (n >= 15 && n <= 3600) set({ upload_retry_every: n }); },
    }),
    st.upload_auto && h(ToggleField, {
      label: "Remove the local copy after upload",
      description: "Only after the server's copy is checked. Favorites are always kept.",
      checked: !!st.upload_remove_local,
      onChange: (v) => set({ upload_remove_local: v }),
    }),
  );
}

const SETTINGS_PAGES = [
  ["Audio", AudioSettings],
  ["Recording", RecordingSettings],
  ["Upload", UploadSettings],
  ["Shortcut", ShortcutSettings],
  ["Troubleshooting", TroubleshootingSettings],
  ["Update", UpdateSettings],
];

function SettingsPage() {
  const { s, set } = usePluginState();
  const [tab, setTab] = useState(0); // only used by the fallback layout
  const frame = { marginTop: "40px", height: "calc(100% - 40px - 52px)", boxSizing: "border-box" };
  if (!s) return h("div", { style: { ...frame, padding: "16px 28px" } }, "Loading…");

  const page = (Comp) => h(Comp, { s, set });
  if (DFL.SidebarNavigation) {
    return h("div", { style: frame },
      h(DFL.SidebarNavigation, {
        title: "Settings",
        showTitle: true,
        pages: SETTINGS_PAGES.map(([title, Comp]) => ({ title, content: page(Comp) })),
      }));
  }
  // Fallback if this Steam build's sidebar isn't available: tabs across the top.
  return h("div", { style: { ...frame, overflowY: "auto", padding: "8px 28px 16px" } },
    h(Focusable, { style: { display: "flex", gap: "6px", marginBottom: "12px" }, "flow-children": "horizontal", onCancel: navigateBack },
      SETTINGS_PAGES.map(([title], i) => h(DialogButton, {
        key: title,
        style: { ...SMALL_BTN, color: i === tab ? "#fff" : "#8b929a" },
        onClick: () => setTab(i),
      }, title))),
    page(SETTINGS_PAGES[tab][1]),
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
    toast("Couldn't open that page", String(e), 5000);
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

// A confirm dialog whose OK runs only once: the dialog closes on the first press and
// further presses are ignored (on the Deck it could stay open and accept several).
// A clip playing in the player pauses while a pop-up is over it, and carries on when the
// pop-up goes (only if it was playing). The open player sets pauseForModal.
let pauseForModal = null; // () => resume function, or null if nothing was playing
function modalPause() {
  const r = pauseForModal ? pauseForModal() : null;
  let done = false;
  return () => { if (done) return; done = true; if (r) r(); };
}
// Runs fn when the pop-up it sits in closes, however it closes.
function OnGone({ fn }) {
  useEffect(() => fn, []);
  return null;
}

function confirmOnce(props, action, children, middle) {
  let used = false;
  let handle = null;
  const resume = modalPause();
  const close = () => { try { if (handle && handle.Close) handle.Close(); } catch (e) { /* already closed */ } };
  const once = (fn) => () => {
    if (used) return;
    used = true;
    close();
    resume(); // before the action, so it sees the clip playing again (a trim save pauses it itself)
    fn();
  };
  handle = showModal(h(ConfirmModal, {
    bDestructiveWarning: true,
    ...props,
    onOK: once(action),
    ...(middle ? { onMiddleButton: once(middle) } : {}),
  }, h(React.Fragment, null, children, h(OnGone, { fn: resume }))));
}

// Rename box: the current name filled in; Steam's keyboard opens on the text field.
// The box starts empty (long names are a chore to delete); OK on an empty box does nothing.
function promptRename(clip, action) {
  let value = "";
  confirmOnce({
    strTitle: "Rename clip",
    strDescription: `Now: ${clip.name}

New name (the .mp4 is added for you):`,
    strOKButtonText: "Rename",
    strCancelButtonText: "Cancel",
    bDestructiveWarning: false,
  }, () => { if (value.trim()) action(value); }, h(TextField, {
    defaultValue: "",
    onChange: (e) => { value = e.target.value; },
  }));
}

function confirmDelete(clip, after) {
  confirmOnce({
    strTitle: "Delete this clip for good?",
    strDescription: `${clip.name}\n\nThis can't be undone.`,
    strOKButtonText: "Delete",
    strCancelButtonText: "Cancel",
  }, async () => {
    if (after && after.before) after.before();
    let r;
    try {
      r = await call("delete_clip", clip.path);
    } catch (e) {
      r = { ok: false, error: String(e) };
    }
    if (r && r.ok) {
      toast("Clip deleted", clip.name);
      if (after && after.done) after.done();
    } else {
      toast("Clip not deleted", (r && r.error) || "Unknown error", 5000);
    }
  });
}

// Recycle: the clip moves into its folder's Recycle Bin (no question, no toast: it can be restored).
async function recycleClip(clip, after) {
  if (after && after.before) after.before();
  let r;
  try {
    r = await call("recycle_clip", clip.path);
  } catch (e) {
    r = { ok: false, error: String(e) };
  }
  if (r && r.ok) {
    blip([660, 440]); // a falling two-tone instead of a toast (like favorites)
    if (after && after.done) after.done();
  } else if (!(r && r.busy)) {
    toast("Clip not recycled", (r && r.error) || "Unknown error", 5000);
  }
}

// Restore: back where it came from (a favorite goes back to Favorites).
async function restoreClip(clip, after) {
  if (after && after.before) after.before();
  let r;
  try {
    r = await call("restore_clip", clip.path);
  } catch (e) {
    r = { ok: false, error: String(e) };
  }
  if (r && r.ok) {
    blip([440, 660]); // a rising two-tone, no toast (like recycling)
    if (after && after.done) after.done();
  } else if (!(r && r.busy)) {
    toast("Clip not restored", (r && r.error) || "Unknown error", 5000);
  }
}

// Sizes in GB with one decimal, like the RAM limit's options ("2.1 GB", "0.8 GB").
function gbText(bytes) {
  return `${Math.max(0.1, bytes / 1024 ** 3).toFixed(1)} GB`;
}

function sizeText(bytes) {
  return bytes >= 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(1)} GB` : `${Math.max(0, Math.round(bytes / 1024 ** 2))} MB`;
}

// Gaming Mode keeps Steam's top bar (~40px) and bottom button-hint bar (~50px)
// on screen over full-screen pages, so the page leaves room for both.
const CLIPS_CSS = `
.bir-page { margin-top: 40px; height: calc(100% - 40px - 52px); overflow-y: auto; padding: 8px 28px 16px; box-sizing: border-box; }
.bir-page.bir-playing { height: calc(100% - 40px - 52px); overflow: hidden; padding: 4px 20px 0; }
.bir-head { display: flex; align-items: center; gap: 12px; margin: 4px 0 12px; }
.bir-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 14px; }
.bir-tile { background: #1b1f26; border-radius: 6px; overflow: hidden; outline: 3px solid transparent; transition: outline-color .1s, transform .1s; }
.bir-tile.gpfocus, .bir-tile:focus-within { outline-color: #fff; transform: scale(1.02); }
.bir-uperr { display: none; font-size: 12px; padding: 0; margin: -6px 8px 8px; overflow: hidden; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.bir-tile.gpfocus .bir-uperr, .bir-tile:focus-within .bir-uperr { display: -webkit-box; }
.bir-thumb { width: 100%; aspect-ratio: 16 / 10; object-fit: cover; display: block; background: #0d0f12; }
.bir-name { font-size: 14px; padding: 6px 8px 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bir-star { color: #ffc82c; }
.bir-meta { font-size: 12px; color: #8b929a; padding: 2px 8px 8px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bir-stack { height: 100%; }
.bir-player { display: flex; flex-direction: column; height: 100%; }
.bir-info { background: #1b1f26; border-radius: 6px; padding: 10px 14px; margin: 10px 0 8px; outline: 3px solid transparent; }
.bir-info.gpfocus, .bir-info:focus-within { outline-color: #fff; }
.bir-info-head { font-weight: bold; font-size: 14px; margin-bottom: 6px; display: flex; gap: 12px; align-items: baseline; }
.bir-info-head .bir-dim, .bir-info-grid .bir-dim { color: #8b929a; font-weight: normal; font-size: 13px; }
.bir-info-grid { display: grid; grid-template-columns: max-content 1fr; gap: 3px 16px; font-size: 13px; line-height: 1.4; }
.bir-info-val { word-break: break-all; user-select: text; -webkit-user-select: text; }
.bir-video { width: 100%; flex: 1; min-height: 0; background: #000; }
.bir-bar { position: relative; height: 4px; background: #333; margin: 6px 0; flex: none; }
.bir-prog { height: 100%; background: #1a9fff; }
.bir-bar.bir-trimbar { height: 10px; border-radius: 3px; background: #2a2f36; margin: 8px 0; }
.bir-sel { position: absolute; top: 0; bottom: 0; background: rgba(26, 159, 255, .45); border-left: 3px solid #fff; border-right: 3px solid #fff; box-sizing: border-box; border-radius: 2px; }
.bir-playhead { position: absolute; top: -4px; bottom: -4px; width: 2px; margin-left: -1px; background: #ffc82c; }
.bir-controls { display: flex; flex-direction: column; gap: 6px; width: 100%; flex: none; padding-bottom: 6px; }
.bir-row { display: flex; flex-wrap: wrap; gap: 6px; width: 100%; align-items: flex-end; }
.bir-side { display: flex; gap: 6px; align-items: flex-end; flex: 0 1 auto; min-width: 0; }
.bir-group { display: flex; flex-direction: column; gap: 3px; flex: none; }
.bir-group > .bir-row { width: auto; }
.bir-caption { font-size: 11px; color: #8b929a; text-align: center; white-space: nowrap; }
.bir-spacer { flex: 1; }
.bir-dock { display: contents; }
.bir-player.bir-full { position: fixed; top: 0; left: 0; width: 100vw; height: 100vh; z-index: 10000; background: #000; padding: 0; margin: 0; }
.bir-full .bir-video { position: absolute; left: 0; right: 0; top: 0; bottom: 0; width: 100%; height: 100%; object-fit: contain; }
.bir-full .bir-name { position: absolute; left: 0; right: 0; top: var(--bir-top, 0px); z-index: 1; padding: 10px 20px 28px !important; background: linear-gradient(rgba(0, 0, 0, .75), transparent); transition: opacity .25s, top .2s; }
.bir-full .bir-dock { display: flex; flex-direction: column; position: absolute; left: 0; right: 0; bottom: var(--bir-bottom, 0px); z-index: 1; padding: 36px 20px 6px; background: linear-gradient(transparent, rgba(0, 0, 0, .85) 45%); transition: opacity .25s, bottom .2s; }
.bir-full.bir-hide .bir-dock, .bir-full.bir-hide .bir-name { opacity: 0; pointer-events: none; }
.bir-full.bir-hide { cursor: none; }
.bir-selinfo { flex: none; font-size: 13px; color: #b8bcbf; padding: 0 0 2px; font-variant-numeric: tabular-nums; display: flex; gap: 14px; }
.bir-selinfo .bir-dim { color: #6b727a; }
.bir-time { flex: 1; text-align: center; align-self: flex-end; line-height: 34px; font-size: 13px; color: #b8bcbf; padding: 0 8px; font-variant-numeric: tabular-nums; white-space: nowrap; }
`;

// Compact buttons: Steam's default DialogButton is too wide for a row of eight.
// Each button is as wide as its label; ones whose label changes get a fixed width so the row
// doesn't shift. All may shrink a little, so a row never runs past the screen edge.
const SMALL_BTN = { minWidth: 0, width: "auto", flex: "0 1 auto", padding: "6px 10px", fontSize: "14px", lineHeight: "22px", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" };
const btn = (props, label) => h(DialogButton, { ...props, style: { ...SMALL_BTN, ...(props.style || {}) } }, label);

const favoriting = new Set(); // clip paths with a favorite change in flight (ignores double presses)

async function toggleFavorite(clip) {
  if (favoriting.has(clip.path)) return null;
  favoriting.add(clip.path);
  let r;
  try {
    r = await call("favorite_clip", clip.path, !clip.favorite);
  } catch (e) {
    r = { ok: false, error: String(e) };
  } finally {
    favoriting.delete(clip.path);
  }
  if (r && r.ok) {
    blip(r.favorite ? [660, 990] : [990, 660]); // rising = favorited, falling = unfavorited
    return { ...clip, path: r.path, name: r.name || clip.name, favorite: r.favorite };
  }
  if (!(r && r.busy)) toast("Favorite not changed", (r && r.error) || "Unknown error", 5000); // busy = a repeat press
  return null;
}

function clockTenths(seconds) {
  seconds = Math.max(0, seconds || 0);
  const m = Math.floor(seconds / 60);
  const s = seconds - m * 60;
  return `${m}:${s.toFixed(1).padStart(4, "0")}`;
}

const MIN_TRIM = 1; // shortest selection, seconds

// A 24-unit icon in a box as tall as a line of button text.
function SvgIcon({ d }) {
  return h("span", { style: { display: "flex", height: "22px", alignItems: "center", justifyContent: "center" } },
    h("svg", { viewBox: "0 0 24 24", width: "20", height: "20", fill: "currentColor" }, h("path", { d })));
}
const ICON_FULL = "M7 14H5v5h5v-2H7v-3zm-2-4h2V7h3V5H5v5zm12 7h-3v2h5v-5h-2v3zM14 5v2h3v3h2V5h-5z";
const ICON_PLAY = "M8 5v14l11-7z";
const ICON_PAUSE = "M8 5h3v14H8zm5 0h3v14h-3z"; // slim bars, close together
const ICON_LOOP = "M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4z";
let loopPref = false; // the Loop button's last state, kept while the plugin runs
const ICON_SPEAKER = "M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02z";
const ICON_UNFULL = "M5 16h3v3h2v-5H5v2zm3-8H5v2h5V5H8v3zm6 11h2v-3h3v-2h-5v5zm2-11V5h-2v5h5V8h-3z";

function ShareIcon() {
  // Three dots joined by two lines.
  return h("span", { style: { display: "flex", height: "22px", alignItems: "center", justifyContent: "center" } },
    h("svg", { viewBox: "0 0 24 24", width: "20", height: "20", fill: "currentColor" },
      h("line", { x1: "6", y1: "12", x2: "17", y2: "5.5", stroke: "currentColor", strokeWidth: "2" }),
      h("line", { x1: "6", y1: "12", x2: "17", y2: "18.5", stroke: "currentColor", strokeWidth: "2" }),
      h("circle", { cx: "6", cy: "12", r: "3" }),
      h("circle", { cx: "17.5", cy: "5", r: "3" }),
      h("circle", { cx: "17.5", cy: "19", r: "3" })));
}

// ---- Share: a QR code (or link) another device opens to download the clip over WiFi ----

function QrCode({ rows, size }) {
  const n = rows.length + 8; // 4-module quiet zone on each side
  let d = "";
  rows.forEach((row, y) => {
    for (let x = 0; x < row.length; x++) if (row[x] === "1") d += `M${x + 4} ${y + 4}h1v1h-1z`;
  });
  return h("svg", { viewBox: `0 0 ${n} ${n}`, width: size, height: size, shapeRendering: "crispEdges",
    style: { display: "block", background: "#fff", borderRadius: "6px" } },
    h("path", { d, fill: "#000" }));
}

function ShareBody({ info, report, shot }) {
  const [st, setSt] = useState({ state: "waiting", progress: 0 });
  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try { const r = await call("share_status"); if (alive) setSt(r); } catch (e) { /* keep the last one */ }
    };
    const iv = setInterval(poll, 1000);
    poll();
    // However the pop-up goes away, the link goes with it.
    return () => { alive = false; clearInterval(iv); call("stop_share").catch(() => {}); };
  }, []);
  const closed = st.state === "closed";
  const line = report ? {
    waiting: "Scan the QR code, or type the link into a browser on a PC or phone. Keep this open while you copy the report.",
    opened: "Link opened. Copy or download the report there.",
    done: "Downloaded. You can close this.",
    closed: `Sharing stopped${st.reason ? `: ${st.reason}` : ""}. Press Share again for a new code.`,
  }[st.state === "downloading" ? "opened" : st.state] || "" : shot ? {
    waiting: "Scan the QR code, or type the link into a browser. Keep this open until the picture is saved.",
    opened: "Link opened. Press and hold the picture there to save it, or tap Download.",
    downloading: "Sending…",
    done: "Sent. You can close this.",
    closed: `Sharing stopped${st.reason ? `: ${st.reason}` : ""}. Press Share again for a new code.`,
  }[st.state] || "" : {
    waiting: "Scan the QR code, or type the link into a browser. Keep this open until the download finishes.",
    opened: "Link opened. Tap Download there.",
    downloading: `Downloading… ${Math.round((st.progress || 0) * 100)}%`,
    done: "Sent. You can close this.",
    closed: `Sharing stopped${st.reason ? `: ${st.reason}` : ""}. Press Share again for a new code.`,
  }[st.state] || "";
  const small = { fontSize: "12px", lineHeight: "16px", color: "#8b929a" };
  return h("div", { style: { display: "flex", gap: "20px", alignItems: "center" } },
    h("div", { style: { flex: "none", opacity: closed ? 0.15 : 1 } }, h(QrCode, { rows: info.qr, size: 220 })),
    h("div", { style: { display: "flex", flexDirection: "column", gap: "10px", minWidth: 0 } },
      // Name and size; for a screenshot, a small preview of it beside them (small, so the
      // pop-up keeps its height: the QR code already sets it).
      h("div", { style: { display: "flex", gap: "12px", alignItems: "center", minWidth: 0 } },
        shot && info.preview && h("img", { src: info.preview, style: { flex: "none", display: "block", width: "128px", height: "80px", objectFit: "contain", borderRadius: "4px", background: "#000" } }),
        h("div", { style: { display: "flex", flexDirection: "column", gap: "4px", minWidth: 0 } },
          h("div", { style: { fontWeight: "bold", wordBreak: "break-word" } }, info.name),
          !report && h("div", { style: small }, sizeText(info.size)))),
      h("div", { style: { color: st.state === "done" ? "#59bf40" : "#dcdedf" } }, line),
      h("div", { style: { ...small, wordBreak: "break-all" } }, info.url),
      h("div", { style: small },
        "The other device needs to be on the same WiFi as your Deck. Some networks, like public, school or guest WiFi, don't let devices reach each other.")));
}

// Upload status for a clip tile or button: what the backend last said (clip.upload from
// list_clips), kept current by the "upload" events.
function uploadLabel(u) {
  return { uploaded: "Uploaded", waiting: "Waiting to upload", uploading: `Uploading ${u.percent || 0}%`, failed: "Upload failed" }[u.state] || "";
}

function useClipUpload(clip) {
  const [up, setUp] = useState(clip.upload || null);
  // Not reset when the path changes: favoriting moves the clip and the backend keeps the record.
  useEffect(() => {
    const l = api.addEventListener("upload", (path, st, percent, error) => {
      if (path === clip.path) setUp({ state: st, percent, error });
    });
    return () => api.removeEventListener("upload", l);
  }, [clip.path]);
  return up;
}

async function uploadClip(clip) {
  let r;
  try { r = await call("upload_clip", clip.path); } catch (e) { r = { ok: false, error: String(e) }; }
  if (!r || !r.ok) toast("Can't upload", (r && r.error) || "Unknown error", 5000);
}

// Share: first asks what to send, the clip (the default) or a screenshot of the frame the
// player is paused on (at t seconds), then shows the QR code for it.
async function shareClip(clip, t) {
  const resume = modalPause();
  const what = await new Promise((done) => {
    let handle = null;
    let used = false;
    const pick = (choice) => () => {
      if (used) return;
      used = true;
      try { if (handle && handle.Close) handle.Close(); } catch (e) { /* already closed */ }
      done(choice);
    };
    handle = showModal(h(ConfirmModal, {
      strTitle: "Share",
      strDescription: `Share the video clip, or a screenshot of the picture it's paused on (at ${fmt(t || 0)})?`,
      strOKButtonText: "Video",
      strMiddleButtonText: "Screenshot",
      strCancelButtonText: "Cancel",
      onOK: pick("video"),
      onMiddleButton: pick("shot"),
      onCancel: pick(null),
    }, h(OnGone, { fn: pick(null) })));
  });
  if (!what) { resume(); return; }
  let r;
  try {
    r = what === "shot" ? await call("share_screenshot", clip.path, t || 0) : await call("share_clip", clip.path);
  } catch (e) {
    r = { ok: false, error: String(e) };
  }
  if (!r || !r.ok) {
    if (r && r.error === "no_network") toast("Can't share", "Connect your Deck to WiFi first.", 5000);
    else toast("Can't share", (r && r.error) || "Unknown error", 5000);
    resume();
    return;
  }
  const stop = () => call("stop_share").catch(() => {});
  showModal(h(ConfirmModal, {
    strTitle: what === "shot" ? "Share screenshot over WiFi" : "Share over WiFi",
    bAlertDialog: true,
    strOKButtonText: "Stop sharing",
    onOK: stop,
    onCancel: stop,
  }, h(React.Fragment, null, h(ShareBody, { info: r, shot: what === "shot" }), h(OnGone, { fn: resume }))));
}

// Shares the diagnostics report the same way, as a page with each section, Copy all and a
// text download: the easy way to get it onto a PC.
async function shareReport(text) {
  let r;
  try {
    r = await call("share_report", text);
  } catch (e) {
    r = { ok: false, error: String(e) };
  }
  if (!r || !r.ok) {
    if (r && r.error === "no_network") toast("Can't share", "Connect your Deck to WiFi first.", 5000);
    else toast("Can't share", (r && r.error) || "Unknown error", 5000);
    return;
  }
  const stop = () => call("stop_share").catch(() => {});
  showModal(h(ConfirmModal, {
    strTitle: "Share report over WiFi",
    bAlertDialog: true,
    strOKButtonText: "Stop sharing",
    onOK: stop,
    onCancel: stop,
  }, h(ShareBody, { info: r, report: true })));
}

function TrashIcon() {
  // Same height as a line of button text (22px), so the button matches its neighbours.
  return h("span", { style: { display: "flex", height: "22px", alignItems: "center", justifyContent: "center" } },
    h("svg", { viewBox: "0 0 24 24", width: "18", height: "18", fill: "currentColor" },
      h("path", { d: "M9 3h6l1 2h4v2H4V5h4l1-2zm-3 6h12l-1 12H7L6 9zm4 2v8h2v-8h-2zm4 0v8h2v-8h-2z" })));
}

// The player's hidden info panel: lines of [label, value] from clip_info.
function infoLines(clip, info) {
  const lines = [["Name", clip.name]];
  if (info && info.ok) {
    const fmt = info.format || {};
    const streams = info.streams || [];
    const vid = streams.find((s) => s.codec_type === "video");
    const auds = streams.filter((s) => s.codec_type === "audio");
    const mbps = (b) => (b ? `${(Number(b) / 1e6).toFixed(1)} Mbps` : "");
    const fps = (r) => { const [a, b] = String(r || "").split("/").map(Number); return a && b ? `${Math.round((a / b) * 10) / 10} fps` : ""; };
    lines.push(["Saved", new Date(info.mtime * 1000).toLocaleString()]);
    lines.push(["Length", clockTenths(Number(fmt.duration) || clip.duration || 0)]);
    lines.push(["Size", `${sizeText(info.size)} (${info.size.toLocaleString()} bytes)`]);
    if (vid) lines.push(["Video", [vid.width && `${vid.width}×${vid.height}`, fps(vid.avg_frame_rate),
      (vid.codec_name || "").toUpperCase(), mbps(vid.bit_rate || fmt.bit_rate)].filter(Boolean).join(" · ")]);
    auds.forEach((a, i) => lines.push([auds.length > 1 ? (i === 0 ? "Game audio" : "Mic audio") : "Audio",
      [(a.codec_name || "").toUpperCase(), a.sample_rate && `${Number(a.sample_rate) / 1000} kHz`,
        a.channels === 1 ? "mono" : a.channels === 2 ? "stereo" : a.channels ? `${a.channels} channels` : "",
        a.bit_rate && `${Math.round(Number(a.bit_rate) / 1000)} kbps`].filter(Boolean).join(" · ")]));
    if (!auds.length) lines.push(["Audio", "none"]);
    lines.push(["Thumbnail", clip.thumb != null ? `frame at ${clockTenths(clip.thumb)}` : "default"]);
    lines.push(["Stored on", clip.location || ""]);
    lines.push(["File", info.path]);
  } else {
    lines.push(["", info ? info.error || "Couldn't read the file's details." : "Reading…"]);
  }
  return lines.filter(([, v]) => v !== "");
}

function Player({ clip, base, onClose, onDeleted, onChanged, onOpen }) {
  const video = useRef(null);
  const mic = useRef(null);
  const closing = useRef(false);   // player is going away: errors from tearing down the audio are expected
  const micRetried = useRef(false);
  const micSrc = useRef("");       // the mic track URL for the clip as it is now (favoriting moves it)
  const lastTime = useRef(0);      // where playback was, so a moved clip resumes in place
  const resume = useRef(null);     // { t, play } to apply after the source changes
  const firstPath = useRef(clip.path);
  const upload = useClipUpload(clip);
  const [paused, setPaused] = useState(false);
  const [time, setTime] = useState(0);
  const [dur, setDur] = useState(clip.duration || 0);
  const [mode, setMode] = useState("game"); // "game" | "mic" | "both"
  const [looping, setLooping] = useState(loopPref);
  const loopRef = useRef(looping);
  loopRef.current = looping;
  const [err, setErr] = useState("");
  // Trim mode: null, or { keys: keyframe times, start, end }. The start is always a keyframe.
  const [trim, setTrim] = useState(null);
  const [trimBusy, setTrimBusy] = useState(""); // "" | "Reading keyframes…" | "Saving…"
  const [discard, setDiscard] = useState(false);
  const [editing, setEditing] = useState(false); // Edit pane: rename, thumbnail, delete
  const trimRef = useRef(null);
  trimRef.current = trim;
  const playSel = useRef(false); // "Play selection" is running: stop at the selection's end
  // Skips happen while paused: Steam's player on the Deck can start the audio while the
  // picture is still decoding after a skip, and the picture then stays behind. So a skip
  // pauses, jumps, and resumes once the new frame is ready ("seeked").
  const seekResume = useRef(false);
  const hasMic = (clip.audio_tracks || 0) > 1;
  const micUrl = () => `${base}/audio?${q(clip)}&t=1`;

  // Full screen: the player covers the whole screen, with its controls on top of the video.
  // They hide after 3 s of playing untouched; any button or a tap brings them back first.
  const playerEl = useRef(null);
  useEffect(() => {
    const mine = () => {
      const x = video.current;
      if (!x || x.paused) return null;
      x.pause();
      return () => { const y = video.current; if (y === x && y.getAttribute("src")) y.play().catch(() => {}); };
    };
    pauseForModal = mine;
    return () => { if (pauseForModal === mine) pauseForModal = null; };
  }, []);
  const infoEl = useRef(null);
  // Does row 1 fit on one line? Measured from the buttons' natural widths (not where they
  // ended up), so moving the time to the second line can't flip the answer back.
  const leftEl = useRef(null);
  const rightEl = useRef(null);
  const [wrapped, setWrapped] = useState(false);
  const checkWrap = () => {
    const l = leftEl.current, r = rightEl.current, row = l && l.parentElement; // the row
    if (!row || !l || !r || !row.clientWidth) return;
    const nat = (el) => Array.from(el.children).reduce((n, c) => n + c.scrollWidth, 0) + 6 * Math.max(0, el.children.length - 1);
    const need = nat(l) + nat(r) + 100 + 12; // + room for the time and the gaps around it
    const w = need > row.clientWidth;
    if (w !== wrapped) setWrapped(w);
  };
  useEffect(checkWrap); // after every render: the buttons change with trim / edit / full screen
  useEffect(() => {
    const row = leftEl.current;
    const win = row && row.ownerDocument && row.ownerDocument.defaultView;
    if (!win) return;
    const on = () => checkWrap();
    win.addEventListener("resize", on);
    return () => win.removeEventListener("resize", on);
  });
  const [info, setInfo] = useState(null); // clip_info result, for the panel below the controls
  const [infoNote, setInfoNote] = useState("");
  useEffect(() => {
    let live = true;
    setInfo(null);
    call("clip_info", clip.path).then((r) => live && setInfo(r)).catch((e) => live && setInfo({ ok: false, error: String(e) }));
    return () => { live = false; };
  }, [clip.path, clip.thumb]);
  // The panel sits just below the screen: moving down past the controls scrolls it into view,
  // moving back up scrolls back.
  const page = () => playerEl.current && playerEl.current.closest(".bir-page");
  const scrollPage = (down) => {
    const pg = page();
    if (!pg) return;
    const top = down ? pg.scrollHeight : 0;
    if (Math.abs(pg.scrollTop - top) > 1) pg.scrollTo({ top, behavior: "smooth" });
  };
  const [full, setFull] = useState(false);
  const fullRef = useRef(false);
  fullRef.current = full;
  const [hidden, setHidden] = useState(false);
  const hiddenRef = useRef(false);
  hiddenRef.current = hidden;
  const [inset, setInset] = useState(null); // { top, bottom } if Steam's bars stay on top of us
  const hideTimer = useRef(null);
  const wakeUntil = useRef(0); // the press that woke the controls doesn't also press a button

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
      const t = trimRef.current;
      if (playSel.current && t && v.currentTime >= t.end && loopRef.current) {
        v.currentTime = t.start; // Loop on: the selection plays again
      } else if (playSel.current && t && v.currentTime >= t.end) {
        playSel.current = false;
        v.pause();
        v.currentTime = t.end;
      }
      if (!a) return;
      // Video paused, seeking or still loading after a skip: the mic waits for it.
      if (mode === "game" || v.paused || v.seeking || v.readyState < 3) {
        if (!a.paused) a.pause();
        a.playbackRate = 1;
        return;
      }
      const drift = a.currentTime - v.currentTime;
      if (Math.abs(drift) > 0.3) {          // far off: jump straight back
        a.currentTime = v.currentTime;
        a.playbackRate = 1;
      } else if (Math.abs(drift) > 0.03) {  // a little off: catch up smoothly, no audible jump
        a.playbackRate = drift > 0 ? 0.95 : 1.05;
      } else {
        a.playbackRate = 1;
      }
      if (a.paused) a.play().catch(() => {});
    }, 150);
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
  // Stop playing before the file moves or goes (recycle / restore / delete).
  const unload = () => { const x = v(); if (x) { x.pause(); x.removeAttribute("src"); x.load(); } };
  const toggle = () => {
    const x = v(); if (!x) return;
    if (seekResume.current) { seekResume.current = false; setPaused(true); return; } // pause during a skip
    if (x.paused) x.play().catch(() => {}); else x.pause();
  };
  const seekTo = (t, resume) => {
    const x = v(); if (!x) return;
    t = Math.max(0, Math.min((x.duration || dur) - 0.1, t));
    if (!x.paused || resume) seekResume.current = true;
    if (!x.paused) x.pause();
    x.currentTime = t;
    if (mic.current) { mic.current.pause(); mic.current.currentTime = t; }
  };
  const seek = (d) => { const x = v(); if (x) seekTo(x.currentTime + d); }; // mid-skip, currentTime is the target

  // Hold a skip button to scrub: after 0.4 s it keeps skipping every 0.2 s, in bigger steps
  // the longer it's held (x1, then x2 after ~1.6 s, x4 after ~4 s), until it's let go.
  // Works with the A button (onButtonDown/Up) and the touchscreen (pointer events).
  const holdTimer = useRef(null);
  const holding = useRef(false);
  const noClickUntil = useRef(0); // the click that ends a hold isn't one more skip
  const stopHold = () => {
    if (holdTimer.current) { clearTimeout(holdTimer.current); holdTimer.current = null; }
    if (holding.current) noClickUntil.current = Date.now() + 300;
    holding.current = false;
  };
  const startHold = (d) => {
    stopHold();
    noClickUntil.current = 0;
    const started = Date.now();
    let n = 0;
    const tick = () => {
      if (Date.now() - started > 60000) return stopHold(); // never scrub forever if a release is missed
      holding.current = true;
      n += 1;
      seek(d * (n < 8 ? 1 : n < 20 ? 2 : 4));
      holdTimer.current = setTimeout(tick, 200);
    };
    holdTimer.current = setTimeout(tick, 400); // a quick tap never gets here
  };
  useEffect(() => () => stopHold(), []);
  const OK_BUTTON = (DFL.GamepadButton && DFL.GamepadButton.OK) || 1;
  const isOK = (e) => !(e && e.detail && e.detail.button !== undefined) || e.detail.button === OK_BUTTON;
  const skipProps = (d) => ({
    ok: d < 0 ? `Back ${-d} s` : `Forward ${d} s`,
    onClick: () => { if (Date.now() < noClickUntil.current) return; seek(d); },
    onButtonDown: (e) => { if (isOK(e)) startHold(d); },
    onButtonUp: (e) => { if (isOK(e)) stopHold(); },
    onPointerDown: () => startHold(d),
    onPointerUp: stopHold,
    onPointerLeave: stopHold,
    onPointerCancel: stopHold,
    onBlur: stopHold,
  });

  const armHide = () => {
    clearTimeout(hideTimer.current);
    hideTimer.current = setTimeout(() => {
      if (!fullRef.current) return;
      const x = video.current;
      if (!x || x.paused || holding.current || seekResume.current) return armHide(); // stay up while paused
      setHidden(true);
    }, 3000);
  };
  const show = () => {
    if (hiddenRef.current) { hiddenRef.current = false; setHidden(false); }
    if (fullRef.current) armHide();
  };
  // Every player button goes through this: while the controls are hidden, a press only
  // brings them back.
  const guard = (props) => {
    const out = { ...props };
    for (const k of ["onClick", "onButtonDown", "onPointerDown"]) {
      const f = props[k];
      if (!f) continue;
      out[k] = (...a) => {
        if (hiddenRef.current) {
          if (k !== "onClick" && (k !== "onButtonDown" || isOK(a[0]))) wakeUntil.current = Date.now() + 1500;
          show();
          return undefined;
        }
        if (k === "onClick" && Date.now() < wakeUntil.current) { wakeUntil.current = 0; return undefined; }
        show();
        return f(...a);
      };
    }
    return out;
  };
  // ok: what A does, shown next to A in Steam's bottom bar (instead of "Select"). While the
  // full-screen controls are hidden, A only brings them back.
  const pbtn = ({ ok, ...props }, label) => {
    const what = full && hidden ? "Show controls" : ok;
    return btn(guard(what ? { ...props, onOKActionDescription: what } : props), label);
  };

  const enterFull = () => {
    fullRef.current = true;
    setInset(null);
    setFull(true);
    show();
  };
  const exitFull = () => {
    clearTimeout(hideTimer.current);
    fullRef.current = false;
    hiddenRef.current = false;
    setHidden(false);
    setFull(false);
  };
  useEffect(() => () => clearTimeout(hideTimer.current), []);

  // Place the full-screen player over the whole screen (an ancestor may offset "fixed"), then
  // check whether Steam's top or bottom bar is still drawn over it; if so, keep clear of them.
  // Measure Steam's screen window, the one the page is drawn in: this code runs in another,
  // hidden window ("window" here), whose size is a small square.
  useEffect(() => {
    if (!full) return undefined;
    const el = playerEl.current;
    if (!el) return undefined;
    const doc = el.ownerDocument || document;
    const win = doc.defaultView || window;
    const place = () => {
      el.style.top = "0px";
      el.style.left = "0px";
      const r = el.getBoundingClientRect();
      if (r.top || r.left) { el.style.top = `${-r.top}px`; el.style.left = `${-r.left}px`; }
      el.style.width = `${win.innerWidth}px`;
      el.style.height = `${win.innerHeight}px`;
    };
    // Steam's bottom bar comes and goes (it shows up for a moment, then slides away), so
    // keep looking twice a second. A change is followed only once two looks in a row agree,
    // so a bar that's still sliding in or out doesn't make the controls jump about.
    let applied = "0,0";
    let lastSeen = "";
    const check = () => {
      if (!fullRef.current || typeof doc.elementFromPoint !== "function") return;
      const W = win.innerWidth, H = win.innerHeight;
      const ours = (y) => { const e = doc.elementFromPoint(W / 2, y); return !!e && el.contains(e); };
      const top = ours(16) ? 0 : 40;
      const bottom = ours(H - 16) ? 0 : 52;
      const seen = `${top},${bottom}`;
      if (seen !== applied && seen === lastSeen) {
        applied = seen;
        setInset(top || bottom ? { top, bottom } : null);
        console.log(`[BIR] full screen · Steam bars on top: ${top ? "top " : ""}${bottom ? "bottom" : ""}${top || bottom ? "" : "none"}`);
      }
      lastSeen = seen;
    };
    place();
    const t1 = setTimeout(place, 400);
    const iv = setInterval(check, 500);
    const again = () => place();
    win.addEventListener("resize", again);
    return () => {
      clearTimeout(t1);
      clearInterval(iv);
      win.removeEventListener("resize", again);
      el.style.top = el.style.left = el.style.width = el.style.height = "";
    };
  }, [full]);

  // Safety net: compare the frame on screen with the audio clock. If the picture stays
  // more than a quarter second behind, jump to the current spot to line them up again.
  const frameGen = useRef(0);
  const lastFrameAt = useRef(0);
  const watchFrames = () => {
    const x = video.current;
    if (!x || typeof x.requestVideoFrameCallback !== "function") return;
    const gen = ++frameGen.current;
    let behindSince = 0;
    let lastFix = 0;
    const cb = (now, meta) => {
      if (gen !== frameGen.current || closing.current) return;
      lastFrameAt.current = now;
      const lag = x.currentTime - meta.mediaTime;
      if (!x.paused && !x.seeking && !seekResume.current && lag > 0.25) {
        if (!behindSince) behindSince = now;
        else if (now - behindSince > 400 && now - lastFix > 3000) {
          lastFix = now;
          behindSince = 0;
          console.log(`[BIR] picture ${lag.toFixed(2)}s behind audio, re-syncing`);
          seekTo(x.currentTime, true);
        }
      } else {
        behindSince = 0;
      }
      x.requestVideoFrameCallback(cb);
    };
    x.requestVideoFrameCallback(cb);
  };
  useEffect(() => {
    watchFrames();
    // Frame callbacks can stop after the source changes (favoriting moves the file): restart them.
    const iv = setInterval(() => {
      const x = video.current;
      if (x && !x.paused && !x.seeking && performance.now() - lastFrameAt.current > 2000) watchFrames();
    }, 2000);
    return () => { frameGen.current++; clearInterval(iv); };
  }, []);

  // ----- Trim mode -----
  const snap = (keys, t) => {           // keyframe at or before t
    let k = keys[0] || 0;
    for (const x of keys) { if (x <= t + 0.001) k = x; else break; }
    return k;
  };
  const total = () => (v() && v().duration) || dur;

  const enterTrim = async () => {
    setTrimBusy("Reading keyframes…");
    const r = await call("clip_keyframes", clip.path);
    setTrimBusy("");
    if (!r || !r.ok) { toast("Can't trim this clip", (r && r.error) || "Unknown error", 5000); return; }
    setDiscard(false);
    setTrim({ keys: r.keyframes, start: snap(r.keyframes, 0), end: total() });
  };
  const exitTrim = () => { playSel.current = false; setTrim(null); };

  // ----- Edit mode -----
  const enterEdit = () => setEditing(true);
  const exitEdit = () => setEditing(false);
  const setThumb = async (seconds) => {
    let r;
    try { r = await call("set_thumbnail", clip.path, seconds); } catch (e) { r = { ok: false, error: String(e) }; }
    if (!r || !r.ok) { toast("Thumbnail not changed", (r && r.error) || "Unknown error", 5000); return; }
    blip(seconds === null ? [990, 660] : [660, 990]);
    onChanged({ ...clip, thumb: r.thumb });
  };
  const rename = () => promptRename(clip, async (name) => {
    const x = v();
    const at = x ? { t: x.currentTime, play: !x.paused } : null;
    let r;
    try { r = await call("rename_clip", clip.path, name); } catch (e) { r = { ok: false, error: String(e) }; }
    if (!r || !r.ok) { if (!(r && r.busy)) toast("Not renamed", (r && r.error) || "Unknown error", 5000); return; }
    blip([660, 990]);
    if (r.path !== clip.path) resume.current = at; // the file moved: carry on from the same spot
    onChanged({ ...clip, path: r.path, name: r.name });
  });
  const tooClose = () => toast("Trim", `The selection must be at least ${MIN_TRIM} s long`, 2500);

  const startHere = () => {
    const t = trim; const x = v(); if (!t || !x) return;
    const s = snap(t.keys, x.currentTime);
    if (s > t.end - MIN_TRIM) return tooClose();
    setTrim({ ...t, start: s });
  };
  const endHere = () => {
    const t = trim; const x = v(); if (!t || !x) return;
    if (x.currentTime < t.start + MIN_TRIM) return tooClose();
    setTrim({ ...t, end: Math.min(total(), x.currentTime) });
  };
  const playSelection = () => {
    const t = trim; const x = v(); if (!t || !x) return;
    playSel.current = true;
    seekTo(t.start, true);
  };
  const saving = useRef(false); // one save at a time, whatever gets pressed
  const doSave = async (original) => { // original: "recycle" / "delete" when replacing it
    const t = trim; if (!t || saving.current) return;
    saving.current = true;
    const x = v();
    if (x) x.pause();
    playSel.current = false;
    setTrimBusy("Saving…");
    let r;
    try {
      r = await call("trim_clip", clip.path, t.start, t.end, discard ? original : false);
    } catch (e) {
      r = { ok: false, error: String(e) };
    }
    saving.current = false;
    setTrimBusy("");
    if (!r || !r.ok) { toast("Trim not saved", (r && r.error) || "Unknown error", 5000); return; }
    blip([660, 880, 1100]);
    toast("Trim saved", `${clock(r.clip.duration)} · ${r.recycled ? "original moved to the Recycle Bin" : r.replaced ? "original deleted" : r.clip.name}`, 3500);
    onOpen({ ...r.clip, location: clip.location });
  };
  const saveTrim = () => {
    if (saving.current) return;
    if (!discard) return doSave();
    confirmOnce({
      strTitle: "Replace the original?",
      strDescription: `${clip.name}\n\nThe trimmed clip takes its place. Recycle the original (you can restore it from the Recycle Bin), or delete it for good?`,
      strOKButtonText: "Recycle",
      strMiddleButtonText: "Delete",
      strCancelButtonText: "Cancel",
      bDestructiveWarning: false,
    }, () => doSave("recycle"), undefined, () => doSave("delete"));
  };
  const pct = (t) => `${dur ? Math.max(0, Math.min(100, (t / dur) * 100)) : 0}%`;

  const nextMode = { game: "mic", mic: "both", both: "game" };
  const modeLabel = { game: "Game", mic: "Mic", both: "Both" };
  const audioBtn = hasMic && pbtn({ ok: `Audio: ${modeLabel[nextMode[mode]]}`, onClick: () => setMode(nextMode[mode]), style: { width: "84px" } },
    h("span", { style: { display: "flex", alignItems: "center", justifyContent: "center", gap: "4px", height: "22px" } },
      h("svg", { viewBox: "0 0 24 24", width: "18", height: "18", fill: "currentColor", style: { flex: "none" } }, h("path", { d: ICON_SPEAKER })),
      modeLabel[mode]));
  const fullBtn = pbtn({
    // In full screen B already says "Exit full screen": not the same words twice in the bar.
    ok: full ? "Select" : "Full screen", onClick: () => (full ? exitFull() : enterFull()), style: { width: "44px", padding: "6px 0" } },
    h(SvgIcon, { d: full ? ICON_UNFULL : ICON_FULL }));
  const canRecycle = !trim && !editing && !full && !clip.recycled;
  const timeEl = h("div", { className: "bir-time" }, `${clock(time)} / ${clock(dur)}`);
  const infoText = () => infoLines(clip, info).map(([k, v]) => (k ? `${k}: ${v}` : v)).join("\n");

  const cls = "bir-player" + (full ? " bir-full" : "") + (full && hidden ? " bir-hide" : "");
  const insetStyle = full && inset ? { "--bir-top": `${inset.top}px`, "--bir-bottom": `${inset.bottom}px` } : undefined;
  return h(Focusable, { className: "bir-stack", "flow-children": "vertical" },
  h("div", { className: cls, ref: playerEl, style: insetStyle },
    h("div", { className: "bir-name", style: { padding: "0 0 6px", flex: "none" } },
      clip.favorite && h("span", { className: "bir-star" }, "★ "), clip.name),
    h("video", {
      ref: video,
      className: "bir-video",
      src: `${base}/clip?${q(clip)}`,
      autoPlay: true,
      loop: looping,
      preload: "auto",
      onPlay: () => setPaused(false),
      onPause: () => { if (!seekResume.current) setPaused(true); },
      onSeeked: (e) => {
        if (seekResume.current && !e.target.seeking) {
          seekResume.current = false;
          e.target.play().catch(() => {});
        }
      },
      onSeeking: () => { if (mic.current) mic.current.pause(); },
      onWaiting: () => { if (mic.current) mic.current.pause(); },
      onPlaying: (e) => {
        const a = mic.current;
        if (!a || mode === "game") return;
        a.currentTime = e.target.currentTime;
        a.playbackRate = 1;
        a.play().catch(() => {});
      },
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
      // Full screen: tapping the picture shows or hides the controls.
      onClick: () => { if (!fullRef.current) return; if (hiddenRef.current) show(); else { clearTimeout(hideTimer.current); setHidden(true); } },
    }),
    // Everything under the video; in full screen it floats over the bottom of the picture.
    h("div", { className: "bir-dock" },
    err && h("div", { style: { color: "#ff6b6b", fontSize: "13px", padding: "4px 0", flex: "none" } }, err),
    trim
      ? h("div", { className: "bir-bar bir-trimbar" },
          h("div", { className: "bir-sel", style: { left: pct(trim.start), width: `calc(${pct(trim.end)} - ${pct(trim.start)})` } }),
          h("div", { className: "bir-playhead", style: { left: pct(time) } }))
      : h("div", { className: "bir-bar" }, h("div", { className: "bir-prog", style: { width: pct(time) } })),
    trim && h("div", { className: "bir-selinfo" },
      h("span", null, `${clockTenths(trim.start)} – ${clockTenths(trim.end)}  (${clockTenths(trim.end - trim.start)})`),
      h("span", { className: "bir-dim" }, "Set the start and end points, then save the trimmed clip.")),
    h(Focusable, {
      className: "bir-controls",
      "flow-children": "vertical",
      onFocus: () => { show(); scrollPage(false); }, // keeps the controls up (and brings them back)
      // X recycles the clip, like on the Clips page (not while trimming, editing or in full screen).
      ...(canRecycle ? {
        onSecondaryButton: () => recycleClip(clip, { before: unload, done: onDeleted }),
        onSecondaryActionDescription: "Recycle",
      } : {}),
      onCancel: () => (hiddenRef.current ? show() : full ? exitFull() : trim ? exitTrim() : editing ? exitEdit() : onClose()),
      onCancelActionDescription: full ? "Exit full screen" : trim ? "Exit trim" : editing ? "Exit edit" : "Back to clips",
    },
      // Row 1: playback, the same in both modes so the clip can be previewed while trimming.
      // Two sides around the time (which fills the gap, pushing the right side right). If they
      // don't fit on one line (UI scaled up), the right side and the time move to a second
      // line, buttons first from the left, instead of squeezing the labels.
      h(Focusable, { className: "bir-row", "flow-children": "horizontal" },
      h("div", { className: "bir-side", ref: leftEl },
      pbtn({ ok: paused ? "Play" : "Pause", onClick: () => { playSel.current = false; toggle(); }, autoFocus: true, style: { width: "44px", padding: "6px 0" } },
        h(SvgIcon, { d: paused ? ICON_PLAY : ICON_PAUSE })),
      // Loop: the same button background either way; the icon is blue when on, grey when off
      // (like the favorite star's gold / grey).
      pbtn({
        ok: looping ? "Loop off" : "Loop on",
        onClick: () => { loopPref = !looping; setLooping(!looping); },
        style: { width: "44px", padding: "6px 0", color: looping ? "#1a9fff" : "#8b929a" },
      }, h(SvgIcon, { d: ICON_LOOP })),
      trim && pbtn(skipProps(-15), "« 15s"),
      pbtn(skipProps(-5), "« 5s"),
      pbtn(skipProps(5), "5s »"),
      trim && pbtn(skipProps(15), "15s »"),
      audioBtn,
      ),
      !wrapped && timeEl,
      wrapped && h("div", { style: { flexBasis: "100%", height: 0 } }), // line break
      h("div", { className: "bir-side bir-right", ref: rightEl },
      fullBtn,
      !trim && !editing && !full && !clip.recycled && pbtn({
        ok: clip.favorite ? "Unfavorite" : "Favorite",
        style: { width: "44px", padding: "6px 0", fontSize: "20px", color: clip.favorite ? "#ffc82c" : "#8b929a" },
        onClick: async () => {
          const x = v();
          const at = x ? { t: x.currentTime, play: !x.paused } : null;
          const c = await toggleFavorite(clip);
          if (c) { resume.current = at; onChanged(c); }
        },
      }, "★"), // gold when it's a favorite, grey when not
      trim && pbtn({ ok: "Play selection", onClick: playSelection }, "▶ Play selection"),
      !trim && !editing && !full && !clip.recycled && pbtn({
        disabled: !!trimBusy,
        ok: "Trim",
        onClick: enterTrim,
        style: { width: "44px", padding: "6px 0", fontSize: "18px" },
      }, trimBusy ? "…" : "✂"),
      !trim && !editing && !full && !clip.recycled && pbtn({
        ok: "Edit", onClick: enterEdit, style: { width: "44px", padding: "6px 0", fontSize: "18px" },
      }, "✎"),
      !trim && !editing && !full && !clip.recycled && pbtn({
        ok: "Share",
        onClick: () => { const x = v(); shareClip(clip, x ? x.currentTime : 0); },
        style: { width: "44px", padding: "6px 0" },
      }, h(ShareIcon, null)),
      !trim && !editing && !full && !clip.recycled && S("upload_host", "") && pbtn({
        ok: "Upload",
        disabled: !!upload && (upload.state === "waiting" || upload.state === "uploading"),
        onClick: () => uploadClip(clip),
      }, upload && (upload.state === "waiting" || upload.state === "uploading") ? uploadLabel(upload)
        : upload && (upload.state === "uploaded" || upload.state === "failed") ? "Upload again" : "Upload"),
      // Outside the bin, X recycles (see the controls above). In the bin: Restore, and Delete for good.
      !trim && !editing && !full && clip.recycled && pbtn({
        ok: "Restore",
        onClick: () => restoreClip(clip, { before: unload, done: onDeleted }),
      }, "Restore"),
      !trim && !editing && !full && clip.recycled && pbtn({
        ok: "Delete for good",
        onClick: () => confirmDelete(clip, { before: unload, done: onDeleted }),
        style: { width: "44px", padding: "6px 0" },
      }, h(TrashIcon, null)),
      !trim && !editing && !full && pbtn({ ok: "Close", onClick: onClose }, "Close"),
      editing && pbtn({ ok: "Rename", onClick: rename }, "Rename"),
      // "Thumbnail: …" sits right above the two buttons it's about.
      editing && h("div", { className: "bir-group" },
        h("div", { className: "bir-caption" },
          clip.thumb != null ? `Thumbnail: frame at ${clockTenths(clip.thumb)}` : "Thumbnail: default"),
        h("div", { className: "bir-row" },
          // Set picks the current frame; once one is set, the same button undoes it.
          pbtn({
            ok: clip.thumb != null ? "Undo thumbnail" : "Set thumbnail",
            style: { width: "150px" },
            onClick: () => { if (clip.thumb != null) return setThumb(null); const x = v(); if (x) setThumb(x.currentTime); },
          }, clip.thumb != null ? "Undo thumbnail" : "Set thumbnail"))),
      editing && pbtn({ ok: "Exit edit", onClick: exitEdit }, "Exit"),
      ),
      wrapped && timeEl,
      ),
      // Row 2 (Trim mode): move the selection's edges, then save.
      trim && h(Focusable, { className: "bir-row", "flow-children": "horizontal" },
        h("div", { className: "bir-side" },
        pbtn({ ok: "Set start here", onClick: startHere }, "Start: Set"),
        pbtn({ ok: "Set end here", onClick: endHere }, "End: Set"),
        ),
        h("div", { className: "bir-spacer" }),
        h("div", { className: "bir-side bir-right" },
        pbtn({
          ok: discard ? "Keep original" : "Discard original",
          onClick: () => setDiscard(!discard),
          style: { width: "150px", fontSize: "13px", color: discard ? "#ff8a80" : undefined },
        }, `${discard ? "☑" : "☐"} Discard original`),
        pbtn({ ok: "Save trim", onClick: saveTrim, disabled: !!trimBusy, style: { width: "68px", padding: "6px 6px" } }, trimBusy === "Saving…" ? "Saving…" : "Save"),
        pbtn({ ok: "Exit trim", onClick: exitTrim, disabled: trimBusy === "Saving…" }, "Exit"),
        ),
      ),
    ),
    ),
  ),
  // Hidden below the screen until the D-pad moves down past the controls. A copies it.
  !full && h(Focusable, {
    className: "bir-info",
    onFocus: () => scrollPage(true),
    onActivate: async () => {
      const ok = await copyText(infoText(), infoEl.current && infoEl.current.ownerDocument);
      setInfoNote(ok ? "Copied" : "Couldn't copy here: select the text instead");
      setTimeout(() => setInfoNote(""), 2500);
    },
    onOKActionDescription: "Copy info",
    onCancel: () => (editing ? exitEdit() : trim ? exitTrim() : onClose()),
  },
    h("div", { ref: infoEl, className: "bir-info-head" }, "File info", infoNote && h("span", { className: "bir-dim" }, infoNote)),
    h("div", { className: "bir-info-grid" },
      infoLines(clip, info).map(([k, val], i) => h(React.Fragment, { key: i },
        h("div", { className: "bir-dim" }, k), h("div", { className: "bir-info-val" }, val)))),
  ),
  );
}

let openCount = 0; // gives each opened clip its own player instance

function ClipsPage() {
  const [data, setData] = useState(null); // { base, clips }
  const [error, setError] = useState("");
  const [playing, setPlaying] = useState(null); // { clip, id }
  const [view, setView] = useState("all"); // "all" | "favs" | "bin"

  // The list arrives at once; clips whose length isn't known yet (first look since they
  // were saved, say) are probed a few at a time and filled in as the answers come.
  const fillRun = useRef(0);
  const live = useRef(true);
  useEffect(() => { live.current = true; return () => { live.current = false; }; }, []);
  const viewRef = useRef(view);
  viewRef.current = view;
  const fill = async (d) => {
    const run = ++fillRun.current;
    const vw = viewRef.current;
    const inView = (c) => (vw === "bin" ? c.recycled : !c.recycled && (vw !== "favs" || c.favorite));
    const todo = (d.clips || []).filter((c) => c.duration == null);
    todo.sort((a, b) => inView(b) - inView(a)); // what's on screen first, newest first within that
    while (todo.length) {
      const batch = todo.splice(0, 8).map((c) => c.path);
      let r = {};
      try { r = (await call("probe_clips", batch)) || {}; } catch (e) { /* leave them unknown */ }
      if (!live.current || run !== fillRun.current) return;
      setData((prev) => prev && ({ ...prev, clips: prev.clips.map((c) => (r[c.path] ? { ...c, ...r[c.path] } : c)) }));
    }
  };
  const load = async () => {
    try {
      const d = await call("list_clips");
      if (!live.current) return;
      setData(d);
      setError("");
      fill(d);
    } catch (e) {
      setError(String(e));
    }
  };
  const open = async (c) => {
    if (c.duration == null) {
      try { const r = await call("probe_clips", [c.path]); if (r && r[c.path]) c = { ...c, ...r[c.path] }; } catch (e) { /* the player reads the length itself */ }
    }
    setPlaying({ clip: c, id: ++openCount });
  };
  useEffect(() => { load(); }, []);
  // Upload progress and results reach the tiles as they happen (the backend sends the clip's path).
  useEffect(() => {
    const l = api.addEventListener("upload", (path, st, percent, error) => {
      setData((prev) => prev && prev.clips && ({ ...prev, clips: prev.clips.map((c) => (c.path === path ? { ...c, upload: { state: st, percent, error } } : c)) }));
    });
    return () => api.removeEventListener("upload", l);
  }, []);

  const all = data && data.clips ? data.clips : [];
  const binned = all.filter((c) => c.recycled);
  const kept = all.filter((c) => !c.recycled);
  const shown = view === "bin" ? binned : view === "favs" ? kept.filter((c) => c.favorite) : kept;
  const nFavs = kept.filter((c) => c.favorite).length;
  const binSize = binned.reduce((n, c) => n + (c.size || 0), 0);
  const keptSize = kept.reduce((n, c) => n + (c.size || 0), 0);
  const nextView = { all: "favs", favs: "bin", bin: "all" };
  const viewLabel = { all: "Showing: All clips", favs: "Showing: ★ Favorites", bin: "Showing: Recycle Bin" };
  const emptyBin = () => confirmOnce({
    strTitle: "Empty the Recycle Bin?",
    strDescription: `${binned.length} clip${binned.length === 1 ? "" : "s"} (${sizeText(binSize)}) will be deleted for good. This can't be undone.`,
    strOKButtonText: "Delete all",
    strCancelButtonText: "Cancel",
  }, async () => {
    let r;
    try { r = await call("empty_recycle_bin"); } catch (e) { r = { ok: false, error: String(e) }; }
    if (r && r.ok) toast("Recycle Bin emptied", `${r.count} clip${r.count === 1 ? "" : "s"} deleted (${sizeText(r.size)})${r.failed ? `, ${r.failed} still in use` : ""}`, 3500);
    else toast("Recycle Bin not emptied", (r && r.error) || "Unknown error", 5000);
    load();
  });

  let body;
  if (error) body = h("div", null, `Couldn't list clips: ${error}`);
  else if (!data) body = h("div", null, "Loading clips…");
  else if (!data.base) body = h("div", null, "The clip server isn't running. Run diagnostics in Settings › Troubleshooting.");
  else if (playing) {
    body = h(Player, {
      key: playing.id,
      clip: playing.clip,
      base: data.base,
      onClose: () => { setPlaying(null); load(); },
      onDeleted: () => { setPlaying(null); load(); },
      onChanged: (c) => setPlaying({ clip: c, id: playing.id }),
      onOpen: (c) => { setPlaying({ clip: c, id: ++openCount }); load(); },
    });
  } else if (!shown.length) {
    body = h("div", null, view === "bin"
      ? "The Recycle Bin is empty. Recycled clips wait here until you delete them."
      : view === "favs"
        ? "No favorites yet. Press ☰ on a clip, or the ★ in the player."
        : "No clips yet. Hold the shortcut in a game to save one.");
  } else {
    body = h(Focusable, { className: "bir-grid", onCancel: navigateBack, onCancelActionDescription: "Back" },
      shown.map((c) => h(Focusable, {
        key: c.path,
        className: "bir-tile",
        onActivate: () => open(c),
        onOKActionDescription: "Play",
        onSecondaryButton: () => (c.recycled ? confirmDelete(c, { done: load }) : recycleClip(c, { done: load })),
        onSecondaryActionDescription: c.recycled ? "Delete" : "Recycle",
        onOptionsButton: async () => {
          if (c.recycled) restoreClip(c, { done: load });
          else if (await toggleFavorite(c)) load();
        },
        onOptionsActionDescription: c.recycled ? "Restore" : c.favorite ? "Unfavorite" : "Favorite",
      },
        h("img", { className: "bir-thumb", loading: "lazy", src: `${data.base}/thumb?${q(c)}&v=${c.thumb == null ? "d" : c.thumb}` }),
        h("div", { className: "bir-name" }, c.favorite && h("span", { className: "bir-star" }, "★ "), c.name),
        h("div", { className: "bir-meta" },
          [c.duration == null ? "…" : clock(c.duration), new Date(c.mtime * 1000).toLocaleString(), c.location]
            .filter(Boolean).join(" · "),
          c.upload && uploadLabel(c.upload) && " · ",
          c.upload && (c.upload.state === "failed" ? errText(uploadLabel(c.upload)) : uploadLabel(c.upload))),
        c.upload && c.upload.state === "failed" && c.upload.error && h("div", { className: "bir-uperr" }, errText(c.upload.error)),
      )),
    );
  }

  return h("div", { className: playing ? "bir-page bir-playing" : "bir-page" },
    h("style", null, CLIPS_CSS),
    !playing && h("div", { className: "bir-head" },
      h("div", { style: { fontSize: "24px", fontWeight: "bold" } }, "Clips"),
      data && data.clips && h("div", { style: { color: "#8b929a" } },
        view === "bin"
          ? `${binned.length} in Recycle Bin${binned.length ? ` (${sizeText(binSize)})` : ""}`
          : `${kept.length} saved · ${nFavs} ★${kept.length ? ` (${sizeText(keptSize)})` : ""}`),
      // Steam scrolls just far enough to show the focused button, which leaves the page a
      // little short of the top: reaching the header buttons scrolls all the way up.
      h(Focusable, {
        style: { marginLeft: "auto", display: "flex", gap: "6px" },
        "flow-children": "horizontal",
        onFocus: (e) => {
          const pg = e.currentTarget && e.currentTarget.closest && e.currentTarget.closest(".bir-page");
          if (!pg) return;
          // After Steam's own scroll (it runs on the same focus change and would stop ours
          // partway when coming up from far down the list).
          setTimeout(() => { if (pg.scrollTop > 0) pg.scrollTo({ top: 0, behavior: "smooth" }); }, 80);
        },
      },
        btn({ onClick: load }, "⟳ Refresh"),
        view === "bin" && btn({ onClick: emptyBin, disabled: !binned.length, style: { flex: "none" } }, "Delete all"),
        btn({ onClick: () => setView(nextView[view]), style: { flex: "none", width: "176px" } }, viewLabel[view]),
      ),
    ),
    body,
  );
}

// Decky's header row already has Steam's title style (staticClasses.Title); our title just
// inherits it, like Decky's own default title (a plain div with flex 0.9). Adding the Title
// class again here blurred the back arrow. The inherited size is large for a three-word
// name, so it's scaled down a little, in whole pixels.
const TITLE_SCALE = 0.78;

function TitleView() {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const px = parseFloat(window.getComputedStyle(el).fontSize);
    if (!(px > 0)) return;
    const size = Math.round(px * TITLE_SCALE);
    el.style.fontSize = `${size}px`;
    el.style.lineHeight = `${Math.round(size * 1.25)}px`; // whole-pixel height for the header row
  }, []);
  return h("div", {
    ref,
    // May shrink (with "…") rather than squeeze the back button if the panel is narrow.
    style: { flex: 0.9, whiteSpace: "nowrap", minWidth: 0, overflow: "hidden", textOverflow: "ellipsis" },
  }, PLUGIN_NAME);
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
  refreshState().then(() => {
    // e.g. 0.6.6's Steam + Start, replaced by the default (see _load_settings in main.py).
    const note = S("combo_notice", "");
    if (note) { toast("Button combo changed", note, 10000); call("set_settings", { combo_notice: "" }).catch(() => {}); }
  });
  const statusListener = api.addEventListener("status", (s) => setState(s));
  const screenListener = api.addEventListener("screen_changed", () => {
    toast("Display changed", "Turn Replay buffer off and on", 8000);
  });
  const memListener = api.addEventListener("low_memory", () => {
    toast("Low memory", "Replay won't grow and may get shorter. Save now to keep it all.", 8000);
  });
  const diskListener = api.addEventListener("low_disk", (need, room) => {
    toast("Low disk space", `Replay buffer needs about ${need}, room for ${room}`, 8000);
  });
  const pausedListener = api.addEventListener("upload_paused", (reason) => {
    toast("Uploads paused", reason, 6000);
  });
  // One toast per clip per change of result (progress events repeat "uploading").
  const lastUpload = new Map();
  const uploadListener = api.addEventListener("upload", (path, st, percent, error) => {
    const was = lastUpload.get(path);
    lastUpload.set(path, st);
    if (st === was) return;
    const name = path.split(/[\\/]/).pop();
    if (st === "uploaded") toast("Uploaded", name);
    else if (st === "failed") toast("Upload failed", `${name}${error ? `: ${error}` : ""}`, 6000);
  });
  try {
    api.routerHook.addRoute(CLIPS_ROUTE, ClipsPage, { exact: true });
    api.routerHook.addRoute(SETTINGS_ROUTE, SettingsPage, { exact: true });
  } catch (e) {
    console.error("[BIR] addRoute failed", e);
  }

  // Buttons come from the backend, which reads the Deck's controller directly.
  const comboListener = api.addEventListener("combo", (down) => {
    if (down && !hold) onComboDown(0);
    else if (!down && hold) onComboUp();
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
      try { api.routerHook.removeRoute(SETTINGS_ROUTE); } catch (e) { /* ignore */ }
      api.removeEventListener("status", statusListener);
      api.removeEventListener("screen_changed", screenListener);
      api.removeEventListener("low_memory", memListener);
      api.removeEventListener("low_disk", diskListener);
      api.removeEventListener("upload", uploadListener);
      api.removeEventListener("upload_paused", pausedListener);
      api.removeEventListener("combo", comboListener);
      if (hold) { clearInterval(hold.timer); hold = null; setHomeButtons(true); }
    },
  };
}
