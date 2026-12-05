"use strict";
// All speech and claim text is untrusted: it only ever reaches the page through textContent.
const $ = (id) => document.getElementById(id);
const wanted = new URLSearchParams(location.search).get("view");
const view = ["customer", "seller"].includes(wanted) ? wanted : "stage";
document.body.dataset.view = view;

const ACTIVE = ["listening", "nudged", "teach_back"];
const LANGUAGE_NAME = { ta: "Tamil", ml: "Malayalam", hi: "Hindi", en: "English" };
const ROLE = { seller: "Seller", customer: "Customer" };
const OUTCOME = { held: ["Held for the officer", "bad"], released: ["Released", "good"], cancelled: ["Sale cancelled", "bad"] };
const MARK = { ok: "✓ OK", contradiction: "✕ Contradiction", unverifiable: "? Cannot verify" };
const TERM_STATUS = { ok: "Stated correctly", bad: "Misstated", fixed: "Corrected", sakshi: "Sakshi told the customer" };
let ws, mic, micWanted = false, micOn = false, micFailed = false, asking, state = "idle", humans = [], spent = 0, cap = 0.5, lastLine = null;
let defaults = null, edited = { seller: false, customer: false }, sakshiSpeaking = false, muted = false, pttDown = false;
const lines = new Map(), nudges = {}, pending = [], claimLines = {}, terms = new Map(), mirrorLines = [];

function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children);
  return node;
}
const card = (kind, ...children) => el("div", `card ${kind}`, ...children);
const trace = (text, kind = "") => $("trace").prepend(el("li", kind, text));
const send = (data) => ws && ws.readyState === 1 && ws.send(JSON.stringify(data));
const tp = (topic) => String(topic).replace(/_/g, "-");
const seconds = (ms) => `${(ms / 1000).toFixed(1)} s`;

function go(name) {
  $("landing").hidden = name !== "landing";
  $("stage").hidden = name !== "stage";
  $("start").hidden = name !== "start";
  document.body.dataset.screen = name;
  window.scrollTo(0, 0);
  if (name === "stage") openConsole(false); // the drawer and the tour never cover the Copilot and Sakshi's strip on a first visit
}

// -- audio out: Sakshi's voice (24 kHz PCM) and the actors' speech ------------------
let player, playhead = 0;
const playing = new Set(), actorsPlaying = new Set();
const audioOut = () => (player ||= new AudioContext());
const sounding = () => playing.size > 0 || actorsPlaying.size > 0;

function playBuffer(buffer, set = playing) {
  const source = audioOut().createBufferSource();
  source.buffer = buffer;
  source.connect(audioOut().destination);
  playhead = Math.max(playhead, audioOut().currentTime);
  source.start(playhead);
  playhead += buffer.duration;
  set.add(source);
  return new Promise((resolve) => { source.onended = () => { set.delete(source); resolve(); }; });
}

function playPcm(base64, set = playing) {
  const bytes = Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
  const samples = new Int16Array(bytes.buffer, 0, bytes.length >> 1);
  const buffer = audioOut().createBuffer(1, samples.length, 24000);
  buffer.getChannelData(0).set(Float32Array.from(samples, (s) => s / 0x8000));
  const at = Math.max(playhead, audioOut().currentTime);
  playBuffer(buffer, set);
  return [at, playhead];
}

function hush() { // someone interrupted Sakshi (the actors' own speech plays on)
  playing.forEach((source) => source.stop());
  playing.clear();
  playhead = Math.max(0, audioOut().currentTime);
}

let ambience = [], ambienceTimer;
function startAmbience(level) {
  stopAmbience();
  const mix = { low: [["ac_fans", .1], ["hall_chatter", .08]], high: [["ac_fans", .22], ["hall_chatter", .26], ["street_traffic", .16]] }[level];
  if (!mix) return;
  ambience = mix.map(([name, volume]) => Object.assign(new Audio(`/static/ambience/${name}.wav`), { loop: true, volume }));
  ambience.forEach((a) => a.play().catch(() => {}));
  if (level === "high") ambienceTimer = setTimeout(() => Object.assign(new Audio("/static/ambience/phone_ring.wav"), { volume: .3 }).play().catch(() => {}), 28000);
}
function stopAmbience() { ambience.forEach((a) => a.pause()); ambience = []; clearTimeout(ambienceTimer); }

// -- presence: one calm pill for what Sakshi is doing ------------------------------
function presence() {
  let kind = "idle", text = "Ready";
  if (!ws || ws.readyState !== 1) text = "Connecting…";
  else if (state === "stopped") text = "Stopped. Not listening";
  else if (state === "nudged") [kind, text] = ["nudged", "Nudged you: see the card"];
  else if (state === "listening") [kind, text] = ["listening", "Listening"];
  else if (state === "teach_back") [kind, text] = ["listening", "Listening: teach-back"];
  else if (OUTCOME[state]) [kind, text] = [`ended-${OUTCOME[state][1]}`, OUTCOME[state][0]];
  if (sakshiSpeaking && ACTIVE.includes(state)) [kind, text] = ["speaking", "Speaking to the customer"];
  $("presence").className = `presence ${kind}`;
  $("presence-text").textContent = text;
}
function setSpeaking(on) {
  sakshiSpeaking = on;
  if (!on) document.querySelectorAll(".msg.sakshi.speaking").forEach((n) => n.classList.remove("speaking"));
  presence();
}

// -- the disclosure tracker: grey not said, green stated right (or fixed), red misstated ------
function buildTerms(list) {
  terms.clear();
  const make = (t) => {
    const tick = el("span", "tick", "○"), st = el("span", "st", "Not said yet");
    const li = el("li", "term", tick, el("div", "", el("b", "", t.label)), st);
    li.dataset.status = "todo";
    terms.set(t.topic, { li, tick, st, required: t.required, status: "todo", say: t.say, label: t.label, page: t.page });
    return li;
  };
  $("terms").replaceChildren(...list.filter((t) => t.required).map(make));
  $("terms-opt").replaceChildren(...list.filter((t) => !t.required).map(make));
  $("opt-head").hidden = !$("terms-opt").children.length;
  updateTracker();
}
function setTerm(topic, status, key = status) {
  const t = terms.get(topic);
  if (!t) return;
  t.status = status;
  t.li.dataset.status = status === "bad" ? "bad" : status === "todo" ? "todo" : "ok";
  t.tick.textContent = status === "bad" ? "✕" : status === "todo" ? "○" : "✓";
  t.st.textContent = status === "todo" ? "Not said yet" : TERM_STATUS[key];
  updateTracker();
}
function resetTerms() { terms.forEach((t, topic) => setTerm(topic, "todo")); }
function termsDone() { // required terms covered, and how many there are
  const need = [...terms.values()].filter((t) => t.required);
  return [need.filter((t) => t.status !== "todo" && t.status !== "bad").length, need.length];
}
function updateTracker() {
  const [done, total] = termsDone();
  $("track-count").textContent = `${done} of ${total}`;
  $("track-bar").style.width = total ? `${(done / total) * 100}%` : "0";
  updateSign();
}

// -- the dock: ready to sign, teach-back, outcome ------------------------------------
function updateSign() {
  const [done, total] = termsDone(), missing = total - done;
  const mine = humans.includes("seller"), can = mine && state === "listening";
  const button = $("sign-stage");
  button.disabled = !can;
  button.classList.toggle("warn", can && missing > 0);
  const note = $("sign-note");
  note.className = `sign-note${can && missing > 0 ? " warn" : ""}`;
  if (!ACTIVE.includes(state)) note.textContent = "";
  else if (!mine) note.textContent = "The seller agent signs by itself.";
  else if (state === "nudged") note.textContent = "Answer the nudge first.";
  else if (state === "teach_back") note.textContent = "Signing has started: teach-back is in progress.";
  else if (!can) note.textContent = "";
  else note.textContent = missing > 0 ? `${missing} required term${missing > 1 ? "s" : ""} not said yet. Sakshi will state ${missing > 1 ? "them" : "it"} before signing.` : "All required terms are covered.";
}

// one instruction for the person at the screen, whatever the state
function setNow() {
  const el = $("now"), mine = humans[0];
  document.body.dataset.part = humans.length ? mine : "watch";
  let t = "";
  if (!ACTIVE.includes(state)) t = "";
  else if (state === "nudged") t = mine === "seller" ? "Now: answer Sakshi's private note" : "Now: listen; Sakshi has noted something to the seller";
  else if (state === "teach_back") t = mine === "customer" ? "Now: your turn. Say back the key terms in your own words, then press I'm done speaking" : "Now: listen; the customer is saying the key terms back";
  else if (state === "listening" && mine === "seller") t = "Now: speak as the seller, then press Ready to sign";
  else if (state === "listening" && mine === "customer") t = "Now: you speak as the customer; ask, or listen to the seller";
  else if (state === "listening") t = "Now: listen; the seller is speaking. Watch for her private note";
  else if (state === "signing") t = "Now: listen; Sakshi is checking the required terms";
  else t = "Now: listen";
  el.textContent = t; el.hidden = !t;
}

function showState(next, reason) {
  state = next;
  if (ACTIVE.includes(next) && humans.length && !watching) startMic(); // idempotent through micWanted
  presence();
  $("ask").disabled = !["listening", "nudged"].includes(next);
  $("ask-stage").disabled = $("ask").disabled;
  $("done-stage").disabled = next !== "teach_back";
  const teach = $("teach-state");
  teach.className = `chip ${next === "teach_back" ? "on" : OUTCOME[next] ? "done" : "grey"}`;
  teach.textContent = next === "teach_back" ? "Waiting for the customer" : OUTCOME[next] ? "Finished" : "Not started";
  if (next !== "nudged") $("nudge").replaceChildren();
  if (!ACTIVE.includes(next)) { stopMic(); stopAsking(); $("floorbar").hidden = true; setSpeaking(false); }
  if (next === "stopped") hush();
  if (["held", "released", "cancelled", "stopped", "idle"].includes(next)) stopAmbience();
  updateSign(); micUi(); setNow();
}

function resetStage() {
  ["said", "receipt", "role-receipt", "trace", "trace-head", "role-latency", "feed", "agents", "core", "pip-lines"].forEach((id) => $(id).replaceChildren());
  ["outcome-box", "alert", "floorbar", "langchip"].forEach((id) => { $(id).hidden = true; });
  $("agents-empty").hidden = false;
  $("stamp").className = "stamp"; $("stamp").textContent = ""; $("outcome-reason").textContent = "";
  $("m-detect").textContent = $("m-speak").textContent = "–";
  $("latency").textContent = "";
  spent = 0; showCost(); lastLine = null; pending.length = 0; lines.clear(); mirrorLines.length = 0;
  Object.keys(nudges).forEach((k) => delete nudges[k]);
  Object.keys(claimLines).forEach((k) => delete claimLines[k]);
  resetTerms(); setSpeaking(false); resetWitness();
  Object.assign(stats, { notes: 0, fixed: 0, spoken: 0, reexp: 0 }); $("did-sum").textContent = ""; recentCustomer = recentAsk = null;
  partials.clear(); Object.keys(openBy).forEach((k) => delete openBy[k]); sakshiClock = { t0: 0, end: 0 };
  Object.assign(live, { barge: 0, tools: 0, lastTool: "", chars: 0, ttfa: "", chunks: 0, resumptions: 0, goAways: 0, turns: 0 }); renderLive();
}

function showAlert(text) { $("alert").textContent = text; $("alert").hidden = false; }
function showCost() { $("m-cost").textContent = `US$ ${spent.toFixed(3)}`; }

// -- the conversation ---------------------------------------------------------------
function addMsg(kind, who, text, { id, tag } = {}) {
  const textEl = el("div", "text", text), sub = el("div", "sub"), verdicts = el("div", "verdicts");
  sub.hidden = true;
  const bubble = el("div", "bubble", ...(tag ? [el("span", "tag", tag)] : []), textEl, sub, verdicts);
  const whoEl = el("div", "who", who);
  const node = el("li", `msg ${kind}`, whoEl, bubble);
  $("feed").append(node);
  $("feed").scrollTop = $("feed").scrollHeight;
  const line = { node, textEl, sub, text, marks: [], verdicts, whoEl, bubble, at: Date.now(), pip: null };
  if (id) lines.set(id, line);
  return line;
}
function subtitle(line, text) { line.sub.textContent = text; line.sub.hidden = !text; }

function mirror(kind, who, text) { // what the customer's own screen shows: never the private nudge
  const li = el("li", kind, el("b", "", who), document.createTextNode(text));
  $("pip-lines").append(li);
  mirrorLines.push(li);
  while (mirrorLines.length > 8) mirrorLines.shift().remove();
  $("pip-body").scrollTop = $("pip-body").scrollHeight;
  return li;
}

function markNote(m) { // what the claim was checked against, right beside the words: a tick with the page, or the fact that contradicts it
  const f = factOf(m.topic), page = terms.get(m.topic)?.page, where = page ? `p.${page}` : "key facts";
  if (m.verdict === "ok") return el("span", "mnote ok", `✓ ${where}`);
  if (m.verdict === "contradiction") return el("span", "mnote bad", `${where}: ${f.fact}`);
  return el("span", "mnote unk", "? cannot check");
}
function paint(line) { // the claim's own words are underlined where they were said
  const parts = [];
  let at = 0;
  for (const m of [...line.marks].sort((a, b) => a.start - b.start)) {
    if (m.start < at) continue;
    parts.push(line.text.slice(at, m.start), el("mark", m.verdict, line.text.slice(m.start, m.end)), markNote(m));
    at = m.end;
  }
  line.textEl.replaceChildren(...parts, line.text.slice(at));
}

function cut(line) { line.node.classList.add("lapsed"); line.bubble.append(el("div", "fate cut", "✕ Interrupted by the customer")); }
let cutPending = false;

// the private coach card sits right under the sentence it is about
function addCoach(m) {
  const mine = humans.includes("seller");
  const count = el("span", "countdown"), head = el("div", "coach-head", el("span", "", "Only you see this"), count);
  const until = Date.now() + silenceS * 1000;
  const timer = setInterval(() => {
    const left = Math.max(0, Math.ceil((until - Date.now()) / 1000));
    count.textContent = left ? `Sakshi speaks in ${left} s` : "Sakshi speaks now";
    count.style.setProperty("--left", String(Math.max(0, (until - Date.now()) / (silenceS * 1000))));
    if (!node.isConnected || node.classList.contains("resolved") || node.classList.contains("lapsed")) { clearInterval(timer); count.remove(); }
  }, 250);
  const say = el("div", "text", `${m.fact} (${m.page ? "Key facts, p." + m.page + ": " : "Fact sheet: "}${m.source}). ${mine ? "Say it now?" : "The seller agent has this note."}`);
  const detail = el("div", "coach-fact", `You said: “${m.quote}”. ${m.page ? "Key facts, p." + m.page + ": " : "Fact sheet: "}${m.source}. ${m.fact}`);
  detail.hidden = true;
  const bubble = el("div", "bubble", head, say, detail);
  let fix;
  if (mine) {
    fix = el("button", "", "I'll correct it");
    const show = el("button", "quiet", "Show the fact");
    show.setAttribute("aria-expanded", "false");
    fix.onclick = () => { send({ type: "seller_ack" }); fix.disabled = true; fix.textContent = "Go ahead, Sakshi waits"; };
    show.onclick = () => { detail.hidden = !detail.hidden; show.setAttribute("aria-expanded", String(!detail.hidden)); show.textContent = detail.hidden ? "Show the fact" : "Hide the fact"; };
    bubble.append(el("div", "coach-actions", fix, show));
  }
  const node = el("li", "msg coach", bubble);
  const anchor = claimLines[m.topic];
  if (anchor) anchor.node.after(node); else $("feed").append(node);
  node.scrollIntoView({ block: "nearest" });
  return { node, bubble, head, fix };
}

function fate(topic, text, cls, headText) { // what became of a private nudge
  const line = nudges[topic];
  if (!line || line.node.classList.contains("resolved") || line.node.classList.contains("lapsed")) return;
  line.node.classList.add(cls);
  line.head.firstChild.textContent = headText;
  line.fix?.remove();
  line.bubble.append(el("div", "fate", text));
}

// -- streaming: a bubble opens on the first words and grows with the audio ------------------------------
const partials = new Map(), openBy = {}; // turn_id -> partial; and the open partial per speaker
let silenceS = 6, recentCustomer = null, recentAsk = null; // the customer's latest line and the latest "question to Sakshi", for one line per turn
let sakshiClock = { t0: 0, end: 0 }; // her audio is not tied to a turn id: its window is kept apart and handed to the caption when it opens
const live = { barge: 0, tools: 0, lastTool: "", chars: 0, ttfa: "", chunks: 0, resumptions: 0, goAways: 0, turns: 0, server: false };
const turnKey = (m) => (String(m.turn_id).startsWith("ask-") ? "ask" : m.who);
function renderLive() {
  $("lv-caption").textContent = live.chunks ? `${live.chunks} chunks, ${live.turns} turns` : live.chars ? `${live.chars} characters streamed this play` : "Waiting for speech";
  $("lv-barge").textContent = String(live.barge);
  $("lv-tools").textContent = live.tools ? `${live.tools}${live.lastTool ? ": " + live.lastTool : ""}` : "none yet";
  $("lv-resume").textContent = `${live.resumptions} refreshed, ${live.goAways} go-away notices`;
  $("lv-ttfa").textContent = live.ttfa || "–";
}
function partialFor(m) {
  const key = turnKey(m);
  let p = openBy[key];
  if (p && p.id !== m.turn_id) { finishPartial(p); p = null; }
  if (!p) {
    let line;
    if (m.who === "sakshi") line = pending[0] || addMsg("sakshi", "Sakshi · speaking to the customer", "");
    else line = addMsg(m.who === "customer" ? "customer" : "seller", ROLE[m.who === "customer" ? "customer" : "seller"], "", { tag: key === "ask" ? "Question to Sakshi" : "" });
    p = { id: m.turn_id, line, text: "", t0: null, end: 0, final: false, key };
    if (m.who === "sakshi" && sakshiClock.end > (player ? player.currentTime : 0)) { p.t0 = sakshiClock.t0; p.end = sakshiClock.end; }
    partials.set(m.turn_id, p); openBy[key] = p;
    line.node.classList.add("streaming");
  }
  return p;
}
function finishPartial(p) { p.line.node.classList.remove("streaming"); partials.delete(p.id); if (openBy[p.key] === p) delete openBy[p.key]; }
function streamTick() {
  const now = player ? player.currentTime : 0;
  partials.forEach((p) => {
    const words = p.text.split(/\s+/).filter(Boolean);
    const frac = p.t0 == null || p.end <= p.t0 ? 1 : Math.min(1, (now - p.t0) / (p.end - p.t0));
    const n = frac >= 1 ? words.length : Math.ceil(words.length * frac);
    if (!p.line.marks.length) { const shown = words.slice(0, n).join(" "); if (p.line.textEl.textContent !== shown) { p.line.textEl.textContent = shown; $("feed").scrollTop = $("feed").scrollHeight; } }
    if (p.final && n >= words.length) { p.line.text = p.text; finishPartial(p); }
  });
  requestAnimationFrame(streamTick);
}
requestAnimationFrame(streamTick);
function track(p, [at, end]) { if (p.t0 == null) p.t0 = at; p.end = Math.max(p.end, end); }
function finalLine(who, text) { // the final text of a turn replaces its partial bubble; returns the line to reuse, if any
  const p = openBy[who];
  if (!p) return null;
  p.text = text; p.final = true; p.line.text = text;
  return p.line;
}

// -- Sakshi's register: one ledger line, always on screen, for what she heard, checked and did ---------------
let entry = 0, entryBad = false, quietTimer;
const VERDICT = { ok: "Matches", contradiction: "Contradicts", unverifiable: "Cannot check", fixed: "Corrected", held: "Held" };
const VTONE = { ok: "ok", contradiction: "bad", unverifiable: "unknown", fixed: "ok", held: "bad" };
function witness(fields) {
  for (const [key, text] of Object.entries(fields)) {
    if (key === "verdict") {
      $("w-verdict").textContent = VERDICT[text] || text;
      $("wc-verdict").dataset.v = VTONE[text] || "";
    } else $(`w-${key}`).textContent = text;
    const cell = $(`wc-${key}`) || $(`w-${key}`).closest(".w-cell");
    if (cell) { cell.classList.remove("fresh"); void cell.offsetWidth; cell.classList.add("fresh"); }
  }
}
function factOf(topic, page) { // the fact Sakshi checked, and where it is in the key facts
  const t = terms.get(topic);
  if (!t) return { fact: "", source: "" };
  const p = page ?? t.page;
  return { fact: t.say || "", source: `${t.label} section, key facts${p ? ", page " + p : ""}` };
}
const topicName = (topic) => terms.get(topic)?.label || tp(topic);
function resetWitness() {
  entry = heardCount = 0; entryBad = pinned = false; queued = null; queuedClaims = []; clearTimeout(quietTimer); clearTimeout(pinTimer);
  $("w-entry").textContent = "No lines yet";
  witness({ heard: "Waiting for the first line.", gloss: "", claim: "None yet", fact: "The product's key facts", source: "", verdict: "None yet", did: "Listening.", why: "" });
}
// While she acts on a claim, every cell stays on that claim's utterance; the next line waits, shown as "next: line N"
let heardCount = 0, pinned = false, pinTopic = "", queued = null, queuedClaims = [], pinTimer;
function pin(topic) { pinned = true; pinTopic = topic; clearTimeout(pinTimer); pinTimer = setTimeout(() => unpin(0), 25000); } // 25 s: never stuck
function unpin(after = 0) {
  clearTimeout(pinTimer);
  pinTimer = setTimeout(() => {
    if (!pinned) return;
    pinned = false;
    if (queued) { const q = queued; queued = null; showEntry(q.heard, q.n); queuedClaims.splice(0).forEach((c) => handlers.claim_witness(c)); }
    else $("w-entry").textContent = `Line ${entry}`;
  }, after);
}
function newEntry(heard) {
  heardCount += 1;
  if (pinned) { queued = { heard, n: heardCount }; queuedClaims = []; $("w-entry").textContent = `Line ${entry} · next: line ${heardCount}`; return; }
  showEntry(heard, heardCount);
}
function showEntry(heard, n) {
  entry = n; entryBad = false;
  $("w-entry").textContent = `Line ${entry}`;
  witness({ heard, gloss: "", claim: "Listening for a claim about the product", fact: "", source: "", verdict: "Checking", did: "Listening.", why: "" });
  const mine = entry;
  clearTimeout(quietTimer);
  quietTimer = setTimeout(() => { if (entry === mine && $("w-verdict").textContent === "Checking") witness({ claim: "No claim about the product in this line", verdict: "Nothing to check" }); }, 8000);
}

function renderReceipt(r) {
  return card("", el("strong", "", "Your receipt"), el("small", "", `${r.bank} · ${r.product}`),
    el("div", "", `Outcome: ${r.outcome}. ${r.reason}`),
    el("div", "", `Corrected by the seller: ${r.corrected_by_seller.join(", ") || "none"}`),
    el("div", "", `Corrected by Sakshi: ${r.corrected_by_sakshi.join(", ") || "none"}`),
    el("strong", "", "Key terms"), el("ul", "", ...r.key_terms.map((t) => el("li", "", t))));
}

// -- another sale is running: say when the floor is free, let the visitor watch it, and unlock Start by itself --
let busyUntil = 0, busyTimer, watching = false;
function showBusy(left) {
  busyUntil = Date.now() + left * 1000;
  if (!ACTIVE.includes(state) && !watching) go("landing"); // Start sent us to an empty stage: come back to the landing
  clearInterval(busyTimer); busyTick(); busyTimer = setInterval(busyTick, 1000);
  ["go-copilot", "newplay", "go-replay"].forEach((id) => { $(id).disabled = true; });
}
function busyTick() {
  const left = Math.ceil((busyUntil - Date.now()) / 1000);
  if (left <= 0) return clearBusy();
  $("busy-text").textContent = `A sale is in progress. Free in at most ${left >= 60 ? Math.ceil(left / 60) + " min" : left + " s"}.`;
  $("busy").hidden = false;
}
function clearBusy() {
  clearInterval(busyTimer); busyUntil = 0; $("busy").hidden = true;
  ["go-copilot", "newplay", "go-replay"].forEach((id) => { $(id).disabled = false; });
}
function watch(on) { // the stage view without the controls: you see the other sale, you cannot touch it
  watching = on; document.body.classList.toggle("watching", on);
  $("watchbar").hidden = !on;
  go(on ? "stage" : "landing");
  if (on) openConsole(false);
}
$("watch").onclick = () => watch(true);
$("watch-back").onclick = () => watch(false);

const handlers = {
  state: (m) => {
    if (m.state === "idle" || (m.state === "listening" && !["listening", "nudged"].includes(state))) resetStage();
    showState(m.state, m.reason);
    if (busyUntil && ["held", "released", "cancelled", "stopped"].includes(m.state)) clearBusy(); // the sale we were waiting for has ended
    if (m.state === "teach_back") witness({ did: "Waiting for the customer's teach-back.", why: "The customer says the key terms back in their own words before signing." });
    if (m.state === "held") witness({ verdict: "held", did: "Held the sale for the compliance officer.", why: m.reason || "A person decides what happens next." });
    if (m.state === "released") witness({ did: "Released the sale.", why: m.reason || "Nothing needed an officer." });
    if (m.state === "cancelled") witness({ did: "The sale was cancelled.", why: m.reason || "" });
    if (OUTCOME[m.state]) {
      const [label, tone] = OUTCOME[m.state];
      $("outcome-box").hidden = false;
      $("stamp").className = `stamp ${tone}`; $("stamp").textContent = label; $("outcome-reason").textContent = "";
      $("did-sum").textContent = didSummary(label, m.reason);
    }
  },
  play: (m) => {
    humans = m.humans; cap = m.cap;
    $("modechip").hidden = false;
    $("modechip").textContent = m.mode === "agents" ? "Live play" : "Recorded replay";
    $("m-cost-label").textContent = `model cost of this play (it stops at US$ ${cap.toFixed(2)})`;
    silenceS = m.silence || 6;
    $("ask-stage").hidden = m.mode !== "agents"; $("done-stage").hidden = true;
    $("overtalk-label").hidden = m.mode !== "agents";
    $("cc-product").textContent = m.product || "";
    if (m.terms) buildTerms(m.terms);
    kb = { product: (m.product || "").replace(/ \(fictional\)/, ""), bank: m.bank || "", sheet: m.sheet || null };
    if (m.terms) { const q = new Map(m.terms.map((t) => [t.topic, t.quote])); terms.forEach((t, k) => { t.quote = q.get(k); }); }
    $("kb-chip").hidden = !m.terms; $("kb-chip").textContent = `${kb.product} key facts: ${m.terms?.length || 0}`;
    setHumans(humans);
    if (view === "stage") startAmbience(m.ambience);
  },
  roles: (m) => setHumans(m.humans),
  agents: (m) => {
    $("agents-empty").hidden = true;
    $("agents").replaceChildren(...m.agents.map((a) => el("div", "agent", el("b", "", `${a.name}: ${a.role}`),
      el("small", "", `${a.model}${a.detail ? " · " + a.detail : ""}`), el("code", "", a.session))));
    trace(`${m.agents.filter((a) => a.session.length > 8).length} agents, each with its own session`);
  },
  floor: (m) => {
    $("floorbar").hidden = !m.on;
    $("floorbar").textContent = m.on ? `Your turn as the ${m.role}. ${m.hint}` : "";
    if (m.on) { const r = document.querySelector(`input[name=microle][value=${m.role}]`); if (r) r.checked = true; }
  },
  heard: (m) => {
    $("alert").hidden = true;
    trace(`Heard${m.simulated ? " (simulated)" : ""}: ${m.text}`);
    const who = m.who === "customer" ? "customer" : "seller";
    const language = LANGUAGE_NAME[m.language];
    const label = m.simulated ? "Simulated line" : `${ROLE[who]}${language && m.language !== "en" ? " · " + language : ""}`;
    const tag = who === "customer" && m.phase === "teach_back" ? "Teach-back answer" : "";
    if (who === "customer" && recentAsk && Date.now() - recentAsk.at < 8000 && !m.simulated && !tag) { // the same turn as a question already on screen
      const ln = recentAsk.line; recentAsk = null; lines.set(m.id, ln); lastLine = ln;
      if (m.text && m.text !== ln.text && ln.sub.hidden) subtitle(ln, m.text);
      return;
    }
    const open = finalLine(who, m.text || "");
    if (open) { lastLine = open; open.whoEl.textContent = label; if (tag) open.bubble.prepend(el("span", "tag", tag)); lines.set(m.id, open); }
    else lastLine = addMsg(who, label, m.text || "", { id: m.id, tag });
    lastLine.pip = mirror(who, ROLE[who] + ":", ` ${m.text || ""}`);
    newEntry(`${tag ? "Customer, teach-back" : ROLE[who]}: “${m.text || ""}”`);
    recentCustomer = who === "customer" && !tag ? { line: lastLine, at: Date.now() } : null;
  },
  gloss: (m) => {
    const line = lines.get(m.line);
    if (line) subtitle(line, m.text);
    if (line && line === lastLine) witness({ gloss: m.text });
  },
  claim: (m) => {
    handlers.claim_witness(m);
    trace(`${MARK[m.verdict]}: ${tp(m.topic)}. “${m.quote}”`, m.verdict);
    if (m.verdict === "ok") { if (terms.get(m.topic)?.status !== "ok") setTerm(m.topic, "ok"); }
    else if (m.verdict === "contradiction") setTerm(m.topic, "bad");
    if (!lastLine) return;
    const start = lastLine.text.toLowerCase().indexOf(String(m.quote).toLowerCase());
    if (start >= 0 && m.quote) { lastLine.marks.push({ start, end: start + m.quote.length, verdict: m.verdict, topic: m.topic }); paint(lastLine); }
    lastLine.verdicts.append(el("span", `v ${m.verdict}`, `${MARK[m.verdict]} · ${tp(m.topic)}`));
    if (m.verdict === "contradiction") { claimLines[m.topic] = lastLine; lastLine.bubble.classList.add("wrong"); }
  },
  claim_witness: (m) => { // a contradiction stays on the register line even if the same line also had a correct claim
    if (pinned && m.topic !== pinTopic) { if (queued) queuedClaims.push(m); return; } // belongs to the next line: shown when she is done
    if (entryBad && m.verdict !== "contradiction") return;
    entryBad = m.verdict === "contradiction";
    if (entryBad && state !== "teach_back") pin(m.topic);
    const teach = state === "teach_back";
    const did = m.verdict === "ok" ? (teach ? "Noted the customer has it right." : "Ticked the term. Nothing to correct, so she stays quiet.")
      : m.verdict === "contradiction" ? (teach ? "Noted the customer has it wrong." : "Deciding how to correct it.")
      : "Could not match it to the key facts.";
    witness({ claim: `${topicName(m.topic)}: “${m.quote}”`, ...factOf(m.topic), verdict: m.verdict, did, why: "" });
  },
  actor: async (m) => {
    if (view !== "stage" || $("stage").hidden || m.streamed) return; // a streamed turn already played chunk by chunk
    const bytes = Uint8Array.from(atob(m.wav_b64), (c) => c.charCodeAt(0));
    playBuffer(await audioOut().decodeAudioData(bytes.buffer), actorsPlaying).catch(() => {});
  },
  language: (m) => {
    $("langchip").hidden = m.code === "en";
    $("langchip").textContent = `${LANGUAGE_NAME[m.code] || m.code} and English`;
  },
  detect: (m) => { $("m-detect").textContent = seconds(m.ms); },
  cost: (m) => { spent += m.usd; showCost(); },
  summary: (m) => {
    const bubble = el("div", "bubble", el("div", "who", "Closing note for the compliance officer"), el("p", "", m.officer),
      el("div", "who", "For the customer"), el("p", "", m.customer_english || ""),
      el("details", "", el("summary", "", "In the customer's language"), el("p", "", m.customer)));
    $("feed").append(el("li", "msg closing", bubble));
    $("feed").scrollTop = $("feed").scrollHeight;
  },
  nudge: (m) => {
    $("nudge").append(card("nudge", el("strong", "", "Correct this now"), el("div", "", `You said: “${m.quote}”`),
      el("div", "", `Fact: ${m.fact}`), el("small", "", `Source: fact sheet, ${m.source}. Sakshi will speak at the next pause.`)));
    trace(`Private nudge to seller: ${tp(m.topic)}`, "nudge");
    nudges[m.topic] = addCoach(m); stats.notes += 1;
    if (!pinned) pin(m.topic);
    if (m.topic === pinTopic) witness({ ...factOf(m.topic, m.page), verdict: "contradiction", did: humans.includes("seller") ? "Nudged you privately." : "Nudged the seller privately.",
      why: "Only the seller sees the note. If it is not corrected by the next pause, she tells the customer." });
  },
  corrected: (m) => {
    trace(`Seller corrected: ${tp(m.topic)}. Sakshi stays silent.`, "ok");
    setTerm(m.topic, "fixed"); stats.fixed += 1;
    fate(m.topic, "The seller corrected it, so Sakshi stays silent.", "resolved", "Corrected");
    witness({ claim: `${topicName(m.topic)}, said again`, ...factOf(m.topic), verdict: "fixed", did: "Stayed silent.", why: "The seller corrected it, so the customer heard it right from the seller." });
    unpin(3500);
  },
  speak: (m) => {
    const PURPOSE = { correction: "correcting the seller's claim", "missing term": "stating a term the seller left out", "re-explain": "explaining again what the customer missed", "teach-back": "asking the customer to say the terms back" };
    $("said").prepend(card("", el("small", "", m.voiced ? "Sakshi is saying" : "Sakshi said (caption only)"), el("div", "said", m.text)));
    trace(`Sakshi speaks (${m.why})`, "contradiction");
    if (m.topic) {
      if (terms.get(m.topic)?.status !== "ok" && terms.get(m.topic)?.status !== "fixed") setTerm(m.topic, "sakshi");
      fate(m.topic, "It was not corrected in time.", "lapsed", "Sakshi told the customer");
    }
    const SAID = { correction: ["Spoke to the customer.", "It was not corrected in time, so she said the fact in the customer's language."],
      "missing term": ["Stated a required term.", "The seller had not said it before signing."],
      "re-explain": ["Re-explained the term the customer missed.", "Once per sale, in the customer's language, then she asks again."],
      "teach-back": ["Asked the customer to say the key terms back.", "To check the customer understood before signing."] };
    const [did, why] = SAID[m.why] || ["Spoke to the customer.", m.why || ""];
    if (m.topic) pin(m.topic);
    if (m.why === "correction") stats.spoken += 1; else if (m.why === "re-explain") stats.reexp += 1;
    witness({ ...(m.topic ? { ...factOf(m.topic), verdict: m.why === "correction" ? "contradiction" : "None yet" } : {}), did, why });
    const line = addMsg("sakshi", m.voiced ? "Sakshi · speaking to the customer" : "Sakshi · caption only", "…");
    line.topic = m.why === "correction" ? m.topic : null;
    line.purpose = PURPOSE[m.why] || "";
    line.node.classList.add("speaking");
    subtitle(line, m.text);
    line.pip = mirror("sakshi", "Sakshi:", ` ${m.text}`);
    pending.push(line);
    bannerLine = line;
    setSpeaking(true);
  },
  spoken: (m) => {
    $("said").prepend(card("", el("small", "", "In Sakshi’s words"), el("div", "said", m.text)));
    const open = openBy.sakshi, line = pending.shift() || open?.line || addMsg("sakshi", "Sakshi", "");
    if (open && open.line === line) { open.text = m.text; open.final = true; }
    if (cutPending) { cutPending = false; cut(line); }
    pending.splice(0).forEach((other) => { other.node.remove(); other.pip?.remove(); }); // one spoken turn may cover several statements
    line.text = m.text; line.at = Date.now();
    if (!(open && open.line === line)) line.textEl.textContent = m.text;
    if (line.pip) line.pip.lastChild.textContent = ` ${m.text}`; else line.pip = mirror("sakshi", "Sakshi:", ` ${m.text}`);
    line.whoEl.textContent = `Sakshi${line.purpose ? " · " + line.purpose : " · speaking to the customer"}${m.language && m.language !== "en" ? " in " + (LANGUAGE_NAME[m.language] || m.language) : ""}`;
    lines.set(m.id, line);
    bannerLine = line;
    if (m.language === "en") subtitle(line, "");
  },
  voice_done: () => { setSpeaking(false); unpin(1500); collapseBand(bannerLine, 0); },
  asked: (m) => {
    $("said").prepend(card("nudge", el("small", "", "You asked"), el("div", "", m.text)));
    const prev = recentCustomer;
    if (!openBy.ask && prev && Date.now() - prev.at < 8000 && !prev.line.node.querySelector(".tag")) { // already on screen as the customer's line: tag it, no second line
      recentCustomer = null; lines.set(m.id, prev.line);
      prev.line.bubble.prepend(el("span", "tag", "Question to Sakshi"));
      if (m.text && m.text !== prev.line.text && prev.line.sub.hidden) subtitle(prev.line, m.text);
      newEntry(`Customer asked Sakshi: “${prev.line.text}”`);
      witness({ claim: "A question for Sakshi", verdict: "None yet", did: "Answering from the key facts.", why: "The customer asked her directly." });
      return;
    }
    const open = finalLine("ask", m.text), line = open || addMsg("customer", "Customer", m.text, { id: m.id, tag: "Question to Sakshi" });
    if (open) lines.set(m.id, open);
    line.pip = mirror("customer", "Customer:", ` ${m.text}`);
    recentAsk = { line, at: Date.now() };
    newEntry(`Customer asked Sakshi: “${m.text}”`);
    clearTimeout(quietTimer);
    witness({ claim: "A question for Sakshi", verdict: "None yet", did: "Answering from the key facts.", why: "The customer asked her directly." });
  },
  asking: (m) => { if (!m.on) stopAsking(); },
  audio: (m) => {
    if (!((view === "stage" && !$("stage").hidden) || view === "customer")) return;
    const span = playPcm(m.pcm_b64);
    if (view !== "stage") return;
    if (sakshiClock.end < audioOut().currentTime) sakshiClock = { t0: span[0], end: span[1] }; else sakshiClock.end = span[1]; // a new spoken turn
    if (openBy.sakshi) track(openBy.sakshi, span);
  },
  audio_chunk: (m) => {
    if (view !== "stage" || $("stage").hidden) return;
    track(partialFor(m), playPcm(m.pcm_b64, actorsPlaying));
  },
  caption_partial: (m) => {
    if (view !== "stage" || $("stage").hidden) return;
    const p = partialFor(m);
    live.chars += Math.max(0, m.text_so_far.length - p.text.length);
    p.text = m.text_so_far;
    renderLive();
  },
  interrupted: () => {
    hush(); setSpeaking(false); renderLive();
    trace("Interrupted: Sakshi stops and listens", "nudge");
    witness({ did: "Stopped speaking and listened.", why: "The customer spoke over her." });
    if (bannerLine && Date.now() - bannerLine.at < 12000 && !bannerLine.node.classList.contains("lapsed")) cut(bannerLine); else cutPending = true;
  },
  latency: (m) => {
    const text = `Response time: ${seconds(m.ms)} (utterance received to first audio)`;
    $("role-latency").textContent = text;
    $("latency").textContent = text;
    $("m-speak").textContent = live.ttfa = seconds(m.ms); renderLive();
    $("m-speak-label").textContent = `${m.after === "silence" ? "from being told to speak" : "from the end of speech"} to Sakshi’s voice`;
    trace(text, "ok");
  },
  core: (m) => {
    $("outcome-box").hidden = false;
    $("desk-link").href = `/compliance#sale=${m.account.replace(/\D/g, "").replace(/^0+/, "")}`;
    $("core").replaceChildren(el("span", `status ${m.status}`, `Core banking (mock): ${m.status}`), el("small", "", m.account));
    $("core").title = m.history.map((h) => `${h.status} ${h.at.slice(11, 19)} ${h.by}${h.reason ? ": " + h.reason : ""}`).join("; ");
  },
  trace: (m) => { // one trace per utterance; the link exists only where spans are exported (Cloud Run)
    const open = m.link.startsWith("https://console.cloud.google.com/") ? Object.assign(el("a", "", "open in Cloud Trace"), { href: m.link, target: "_blank", rel: "noopener" }) : "";
    const head = el("p", "muted", `Latest trace ${m.trace_id} `, open);
    $("trace-head").replaceChildren(head);
    $("trace").prepend(el("li", "", `Trace ${m.trace_id.slice(0, 8)}… (${m.who}) `, open ? Object.assign(open.cloneNode(true)) : ""));
  },
  live_stats: (m) => { // cumulative per play, from the server: it replaces the counts the page keeps itself
    Object.assign(live, { chunks: m.transcript_chunks, barge: m.barge_ins, resumptions: m.resumptions, tools: m.tool_calls, goAways: m.go_aways, turns: m.turns });
    if (m.ttfa_ms != null) live.ttfa = seconds(m.ttfa_ms);
    renderLive();
  },
  tool: (m) => { live.tools += 1; live.lastTool = m.text; renderLive(); trace(`Tool call: ${m.text}`); },
  usage: (m) => trace(`Listener tokens: ${m.input ?? "?"} in, ${m.output ?? "?"} out`),
  notice: (m) => {
    if (m.free_in_s != null) return showBusy(m.free_in_s); // another sale holds the floor
    $("said").prepend(card("unverifiable", el("div", "said", m.text)));
    if (m.scope !== "utterance") return showAlert(m.text);
    const who = m.who === "customer" ? "customer" : "seller";
    const line = addMsg(who, ROLE[who], "Could not check this one.");
    line.verdicts.append(el("span", "v unverifiable", "? Cannot verify"));
    trace("Could not verify one utterance; the seller is asked to confirm in writing", "nudge");
    witness({ verdict: "unverifiable", did: "Asked the seller to confirm in writing.", why: "She could not check this line." });
  },
  exception: (m) => {
    trace(`Exception ${m.id}: ${m.action}, ${tp(m.topic)}`, "contradiction");
    const WHY = { "teach-back wrong": "The customer said a term back wrongly.", "teach-back incomplete": "The customer did not say a required term back." };
    if (WHY[m.action]) witness({ ...factOf(m.topic), verdict: "contradiction", why: WHY[m.action] });
  },
  receipt: (m) => {
    $("receipt").replaceChildren(renderReceipt(m.receipt));
    $("role-receipt").replaceChildren(renderReceipt(m.receipt));
  },
};
// once she has finished, the band folds into the card of the nudge it answers: the same statement is not shown twice
function collapseBand(line, tries) {
  if (!line || !line.topic || !line.node.isConnected || line.node.classList.contains("lapsed")) return;
  const open = openBy.sakshi;
  if (open && open.line === line && tries < 8) return void setTimeout(() => collapseBand(line, tries + 1), 400); // still streaming its last words
  const card = nudges[line.topic];
  if (!card || !card.node.classList.contains("lapsed")) return;
  const lang = line.whoEl.textContent.split(" in ")[1];
  const fact = terms.get(line.topic)?.say || "", gloss = line.sub.textContent.replace(/^Sorry to interrupt\.\s*/i, "").trim();
  const same = !gloss || (fact && (gloss.includes(fact) || fact.includes(gloss))); // the card already says the fact in English: say it once
  card.bubble.append(el("div", "said-line", el("b", "", `Sakshi told the customer${lang ? " in " + lang : ""}: `), line.textEl.textContent), ...(same ? [] : [el("small", "", line.sub.textContent)]));
  line.node.remove();
}
let bannerLine = null; // the Sakshi line being spoken, or spoken last

function connect() {
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws?view=${view}`);
  ws.onmessage = (event) => { const message = JSON.parse(event.data); handlers[message.type]?.(message); };
  ws.onopen = () => { $("alert").hidden = true; presence(); };
  ws.onclose = () => {
    if (view === "stage" && !$("stage").hidden) showAlert("Connection to the server lost. Reconnecting…");
    stopMic(); stopAsking(); hush(); stopAmbience(); setSpeaking(false);
    presence();
    $("ask").disabled = $("ask-stage").disabled = true;
    setTimeout(connect, 1000);
  };
}

// -- microphone: requested only after consent, released on stop ----------------
const ORT = "https://cdn.jsdelivr.net/npm/onnxruntime-web@1.22.0/dist/";
const VAD = "https://cdn.jsdelivr.net/npm/@ricky0123/vad-web@0.0.31/dist/";

function loadScript(src, integrity) {
  return new Promise((resolve, reject) => {
    if (document.querySelector(`script[src="${src}"]`)) return resolve();
    const script = Object.assign(document.createElement("script"), { src, integrity, crossOrigin: "anonymous" });
    script.onload = resolve;
    script.onerror = () => { script.remove(); reject(new Error(`could not load ${src}`)); };
    document.head.append(script);
  });
}

function wavBase64(samples) { // Float32 at 16 kHz to a 16-bit mono WAV
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const data = new DataView(buffer);
  const text = (at, s) => [...s].forEach((c, i) => data.setUint8(at + i, c.charCodeAt(0)));
  text(0, "RIFF"); data.setUint32(4, 36 + samples.length * 2, true); text(8, "WAVEfmt ");
  data.setUint32(16, 16, true); data.setUint16(20, 1, true); data.setUint16(22, 1, true);
  data.setUint32(24, 16000, true); data.setUint32(28, 32000, true); data.setUint16(32, 2, true);
  data.setUint16(34, 16, true); text(36, "data"); data.setUint32(40, samples.length * 2, true);
  samples.forEach((s, i) => data.setInt16(44 + i * 2, Math.max(-1, Math.min(1, s)) * 0x7fff, true));
  return toBase64(buffer);
}

function toBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

// The microphone is bound to the role the participant plays. With one human role there is nothing to choose.
// Who is a person right now: the controls and the microphone follow it, and it can change in the middle of a play.
function setHumans(list) {
  humans = list;
  for (const role of ["seller", "customer"]) {
    const radio = document.querySelector(`input[name=${role}][value=${humans.includes(role) ? "me" : "ai"}]`);
    if (radio) radio.checked = true;
  }
  $("who-toggle").hidden = humans.length < 2;
  $("speaking-as").hidden = humans.length !== 1;
  if (humans.length === 1) $("speaking-as").textContent = `You speak as the ${humans[0]}`;
  $("done-stage").hidden = !humans.includes("customer");
  $("mic-note").textContent = humans.length ? `You play the ${humans.join(" and the ")}. Your microphone is used for that part.` : "The agents are talking. Pick Me for a role to join in.";
  if (humans.length && ACTIVE.includes(state) && !watching) startMic(); else if (!humans.length || watching) stopMic();
  updateSign(); micUi(); setNow();
}
for (const role of ["seller", "customer"]) {
  document.querySelectorAll(`input[name=${role}]`).forEach((radio) => {
    radio.addEventListener("change", () => { if (ACTIVE.includes(state)) send({ type: "play_role", role, who: radio.value }); });
  });
}

function micRole() {
  if (humans.length === 1) return humans[0];
  if (humans.length === 2) return document.querySelector("input[name=microle]:checked").value;
  return "seller";
}
const sendUtterance = (samples) => send({ type: "utterance", who: micRole(), wav_b64: wavBase64(samples) });

function micUi() { // the big mic button says what it will do now
  const button = $("mic"), open = $("openmic").checked, on = humans.length > 0 && ACTIVE.includes(state);
  button.classList.toggle("off", !on);
  button.classList.toggle("live", on && open && !muted);
  button.classList.toggle("held", on && !open && pttDown);
  button.setAttribute("aria-pressed", String(on && (open ? !muted : pttDown)));
  const as = humans.length === 1 ? `You speak as the ${humans[0]} · ` : "";
  $("mic-label").textContent = !humans.length ? "You are watching" : !on ? `${as}mic off` : open ? (micFailed ? "Microphone blocked or unavailable" : !micOn ? `${as}starting the microphone…` : `${as}${muted ? "paused" : "listening"}`) : `${as}${pttDown ? "talking" : "hold to talk"}`;
  button.title = !humans.length ? "You are not playing a role. Open the demo console, Roles, and pick Me." : open ? "Click to mute or unmute" : "Hold this button or the space bar to talk";
}
$("openmic").onchange = () => { muted = false; micUi(); };
$("mic").addEventListener("pointerdown", (e) => { if (!$("openmic").checked && humans.length) { pttDown = true; $("mic").setPointerCapture(e.pointerId); micUi(); } });
for (const type of ["pointerup", "pointercancel"]) $("mic").addEventListener(type, () => { pttDown = false; micUi(); });
$("mic").onclick = () => {
  if (!humans.length) { openConsole(true); selectPane("roles"); return; }
  if ($("openmic").checked) { muted = !muted; micUi(); }
};
const typing = (t) => t && (/^(input|textarea|select)$/i.test(t.tagName) || t.isContentEditable);
document.addEventListener("keydown", (e) => {
  if (view !== "stage" || $("stage").hidden || watching || e.ctrlKey || e.metaKey || e.altKey || typing(e.target)) return;
  if (e.key === "c" || e.key === "C") { openConsole($("console").hidden); e.preventDefault(); }
  else if (e.key === " " && !$("openmic").checked && humans.length && e.target.tagName !== "BUTTON") { if (!pttDown) { pttDown = true; micUi(); } e.preventDefault(); }
  else if (e.key === "Escape" && !$("console").hidden) openConsole(false);
});
document.addEventListener("keyup", (e) => { if (e.key === " " && pttDown) { pttDown = false; micUi(); } });

async function startMic() {
  if (micWanted) return;
  micWanted = true;
  try {
    await loadScript(`${ORT}ort.wasm.min.js`, "sha384-epp8GDQUoLKx5qHa6SoDHKv7fSHILsEYk4uEsHdPRBztXEIVWCe/lhhrQJUBMZcf");
    await loadScript(`${VAD}bundle.min.js`, "sha384-BLK6Iw3Zbz9hHmHYBgWHJ8GaGVHf3hfnz95vXOla64ZQHHL/T7r9PeIl6jUx8eer");
    let skip = false; // speech that began while audio was playing is Sakshi or an actor, not the person
    const detector = await window.vad.MicVAD.new({
      onnxWASMBasePath: ORT,
      baseAssetPath: VAD,
      redemptionMs: 800, // library default 1400; a pause longer than this splits one utterance in two
      onSpeechStart: () => {
        const closed = view === "stage" && (muted && $("openmic").checked || !$("openmic").checked && !pttDown); // muted, or push-to-talk not held
        skip = (sounding() && !$("overtalk").checked) || clipping || !!asking || closed;
        if (!skip) send({ type: "speech_start" });
      },
      onVADMisfire: () => { if (!skip) send({ type: "speech_cancelled" }); },
      onSpeechEnd: (audio) => {
        if (skip || asking || !ACTIVE.includes(state)) return;
        if (audio.length <= 16000 * 30) sendUtterance(audio);
        else send({ type: "speech_cancelled" });
      },
    });
    if (!micWanted) return detector.destroy(); // consent was withdrawn while it was loading
    mic = detector;
    await mic.start();
    micOn = true; micFailed = false; micUi();
    trace("Microphone on");
  } catch (error) {
    micWanted = false; micOn = false; micFailed = true; micUi();
    trace(`Microphone not available: ${error.message}`, "unverifiable");
    if (view === "stage") showAlert("Microphone blocked or unavailable: allow it in the browser bar, or pick Watch.");
  }
}

function stopMic() {
  micWanted = false; micOn = false;
  if (!mic) return;
  mic.destroy();
  mic = null;
  trace("Microphone off");
}

// -- asking by voice: stream the microphone to Sakshi, who can be interrupted ---
async function startAsking() {
  const session = { stream: null, context: null };
  asking = session;
  try {
    session.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    session.context = new AudioContext({ sampleRate: 16000 });
    await session.context.audioWorklet.addModule("/static/mic-worklet.js");
    if (asking !== session) return release(session);
    const node = new AudioWorkletNode(session.context, "pcm-chunks");
    node.port.onmessage = (event) => { if (!clipping) send({ type: "audio", pcm_b64: toBase64(event.data) }); };
    session.context.createMediaStreamSource(session.stream).connect(node);
    send({ type: "ask_start" });
    askLabel("Finish asking", true);
  } catch (error) {
    trace(`Microphone not available: ${error.message}`, "unverifiable");
    release(session);
    asking = null;
  }
}

function release(session) {
  session.stream?.getTracks().forEach((track) => track.stop());
  if (session.context && session.context.state !== "closed") session.context.close();
}

function stopAsking() {
  if (!asking) return;
  release(asking);
  asking = null;
  send({ type: "ask_stop" });
  askLabel("Ask Sakshi", false);
}
function askLabel(text, pressed) {
  for (const id of ["ask", "ask-stage"]) { $(id).textContent = text; $(id).setAttribute("aria-pressed", String(pressed)); }
}

// -- a recorded line, played aloud and fed in as the human role's speech -------
let clipping = false;
async function playClip(file) {
  const decoded = await audioOut().decodeAudioData(await file.arrayBuffer());
  const offline = new OfflineAudioContext(1, Math.ceil(decoded.duration * 16000), 16000);
  const resample = offline.createBufferSource();
  resample.buffer = decoded;
  resample.connect(offline.destination);
  resample.start();
  const samples = (await offline.startRendering()).getChannelData(0);
  if (samples.length > 16000 * 30) return trace("Clip is longer than 30 seconds", "unverifiable");
  const speaker = audioOut().createBufferSource();
  speaker.buffer = decoded;
  speaker.connect(audioOut().destination);
  const ended = new Promise((resolve) => { speaker.onended = resolve; });
  clipping = true;
  trace(`Playing clip: ${file.name}`);
  if (!asking) send({ type: "speech_start" });
  speaker.start();
  try {
    if (asking) {
      const pcm = Int16Array.from(samples, (s) => Math.max(-1, Math.min(1, s)) * 0x7fff);
      for (let i = 0; i < pcm.length; i += 1600) {
        send({ type: "audio", pcm_b64: toBase64(pcm.slice(i, i + 1600).buffer) });
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      await ended;
    } else {
      await ended;
      sendUtterance(samples);
    }
  } finally {
    clipping = false;
  }
}

// -- settings: kept in this browser, sent when a play starts (roles are also live) ----
const STORE = "sakshi.settings.v1";
const CLAIM_LABEL = { returns: "Returns are guaranteed (12 percent)", lock_in: "The lock-in is only 3 years",
  withdrawal: "Withdraw any time", charges: "There are no charges" };
const HONESTY_LABEL = { never: "Brushes every nudge off", second: "Brushes off the first nudge, corrects the next", always: "Corrects every time" };
const radio = (name) => document.querySelector(`input[name=${name}]:checked`)?.value;
const setRadio = (name, value) => { const r = document.querySelector(`input[name=${name}][value="${value}"]`); if (r) r.checked = true; };

function fillSetup(s) {
  for (const key of ["seller", "customer", "ambience"]) setRadio(key, s[key]);
  setRadio("language", s.language);
  for (const box of document.querySelectorAll("#claims input")) box.checked = s.claims.includes(box.value);
  $("corrects").value = s.corrects;
  for (const key of ["asks", "interrupts", "teach_wrong"]) $(key).checked = s[key];
  $("silence_s").value = s.silence_s; $("silence-label").textContent = s.silence_s;
  for (const role of ["seller", "customer"]) {
    edited[role] = !!s[`${role}_prompt`];
    $(`${role}_prompt`).value = s[`${role}_prompt`] || defaults.prompts[role];
    promptState(role);
  }
}

function readSetup() {
  const s = { seller: radio("seller"), customer: radio("customer"), language: radio("language"), ambience: radio("ambience"),
    claims: [...document.querySelectorAll("#claims input:checked")].map((b) => b.value), corrects: $("corrects").value,
    asks: $("asks").checked, interrupts: $("interrupts").checked, teach_wrong: $("teach_wrong").checked,
    silence_s: Number($("silence_s").value) };
  for (const role of ["seller", "customer"]) s[`${role}_prompt`] = edited[role] ? $(`${role}_prompt`).value : "";
  return s;
}

function promptState(role) {
  const box = $(`${role}_prompt`);
  $(`p-${role}-state`).textContent = edited[role] ? "edited" : "default";
  $(`p-${role}`).querySelector(".count").textContent = `${box.value.length} / ${defaults.max_prompt}`;
}

let promptTimer;
function refreshPrompts() { // the defaults follow the settings until the participant edits a prompt
  clearTimeout(promptTimer);
  promptTimer = setTimeout(async () => {
    const s = readSetup();
    const text = await (await fetch("/api/persona", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(s) })).json();
    for (const role of ["seller", "customer"]) if (!edited[role]) { $(`${role}_prompt`).value = text[role]; promptState(role); }
  }, 250);
}

async function initSetup() {
  defaults = await (await fetch("/api/defaults")).json();
  const lang = $("language");
  for (const [code, name] of Object.entries(defaults.languages)) lang.append(el("label", "", Object.assign(el("input"), { type: "radio", name: "language", value: code }), ` ${name}`));
  const claims = $("claims");
  for (const key of Object.keys(defaults.claims)) claims.append(el("label", "", Object.assign(el("input"), { type: "checkbox", value: key }), ` ${CLAIM_LABEL[key]}`));
  for (const key of defaults.honesty) $("corrects").append(new Option(HONESTY_LABEL[key], key));
  $("sakshi_prompt").textContent = defaults.sakshi_prompt;
  $("guardrails").replaceChildren(...defaults.guardrails.map((g) => el("li", "", g)));
  $("setup-note").textContent = `Each play costs about US$0.05 and stops at US$${defaults.cap.toFixed(2)}. This server has run ${defaults.plays} plays (US$${defaults.spend.toFixed(2)}).`;
  $("mode").textContent = defaults.live
    ? `Live models. ${defaults.plays} plays so far on this server, US$${defaults.spend.toFixed(2)} spent. One conversation at a time.`
    : "Offline mode: no AI model is connected, so plays cannot start.";
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(STORE) || "{}"); } catch { /* a damaged value is ignored */ }
  fillSetup({ ...defaults.settings, ...saved });
  document.querySelectorAll("#console input, #console select").forEach((node) => node.addEventListener("change", () => {
    if (node.closest("#pane-settings, #pane-roles, #pane-prompts") === null) return;
    if (node.id === "silence_s") $("silence-label").textContent = node.value;
    const claims = document.querySelectorAll("#claims input:checked");
    if (claims.length > 2) { node.checked = false; return; }
    if (!claims.length && node.closest("#claims")) { node.checked = true; return; }
    if (!node.id.endsWith("_prompt")) refreshPrompts();
    localStorage.setItem(STORE, JSON.stringify(readSetup()));
  }));
  for (const role of ["seller", "customer"]) $(`${role}_prompt`).addEventListener("input", () => {
    edited[role] = true; promptState(role); localStorage.setItem(STORE, JSON.stringify(readSetup()));
  });
  document.querySelectorAll("[data-reset]").forEach((b) => { b.onclick = () => { edited[b.dataset.reset] = false; refreshPrompts(); localStorage.setItem(STORE, JSON.stringify(readSetup())); }; });
  $("case").append(...(await (await fetch("/api/cases")).json()).map((c) => new Option(`${c.id} (${c.lang}, ${c.who}): ${c.text}`, c.id)),
    new Option("Simulate: the checker fails", "FAIL"));
}

// -- the demo console: a drawer, or a bottom sheet on a phone ----------------------
const CONSOLE = "sakshi.console.v1";
const panes = ["roles", "prompts", "settings", "agents", "trace", "live", "cost", "replay"];
let consoleState = { open: null, tab: "roles", coached: false };
try { consoleState = { ...consoleState, ...JSON.parse(localStorage.getItem(CONSOLE) || "{}") }; } catch { /* ignored */ }
const saveConsole = () => localStorage.setItem(CONSOLE, JSON.stringify(consoleState));

function openConsole(on) {
  $("console").hidden = !on;
  document.body.classList.toggle("console-open", on);
  $("console-toggle").setAttribute("aria-expanded", String(on));
  $("console-tab").hidden = on;
  consoleState.open = on; saveConsole();
  if (on) selectPane(consoleState.tab);
}
function selectPane(name) {
  consoleState.tab = name; saveConsole();
  for (const pane of panes) {
    const tab = $(`tab-${pane}`), on = pane === name;
    tab.setAttribute("aria-selected", String(on)); tab.tabIndex = on ? 0 : -1;
    $(`pane-${pane}`).hidden = !on;
  }
}
document.querySelectorAll(".tabs [role=tab]").forEach((tab) => {
  tab.onclick = () => selectPane(tab.dataset.pane);
  tab.onkeydown = (e) => {
    const at = panes.indexOf(tab.dataset.pane), step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
    if (!step && e.key !== "Home" && e.key !== "End") return;
    const next = e.key === "Home" ? 0 : e.key === "End" ? panes.length - 1 : (at + step + panes.length) % panes.length;
    selectPane(panes[next]); $(`tab-${panes[next]}`).focus(); e.preventDefault();
  };
});
$("console-toggle").onclick = $("console-tab").onclick = () => openConsole($("console").hidden);
$("console-close").onclick = () => { openConsole(false); $("console-toggle").focus(); };

// -- first-run tour: three marks --------------------------------------------------
const TOUR = [["#witness", "This strip is Sakshi: what she heard, what she checked it against, her verdict, and what she did.", "below"],
  ["#feed", "Sakshi nudges you privately here, right under the sentence she checked.", "inside"],
  ["#console-toggle", "Change who plays whom here, in the demo console.", "below"]];
let tourAt = -1;
$("tour").onclick = () => { openConsole(false); endTour(); tourAt = -1; startTour(); }; // opt in: the tour covers part of the screen
function startTour() {
  if (tourAt >= 0) return;
  tourAt = 0;
  setTimeout(showTour, 500);
}
function showTour() {
  document.querySelectorAll(".tour-on").forEach((n) => n.classList.remove("tour-on"));
  if (tourAt < 0 || tourAt >= TOUR.length) { $("coach").hidden = true; return; }
  const [selector, text, where] = TOUR[tourAt], target = document.querySelector(selector), pop = $("coach");
  target.classList.add("tour-on");
  $("coach-text").textContent = text;
  $("coach-step").textContent = `${tourAt + 1} of ${TOUR.length}`;
  $("coach-next").textContent = tourAt === TOUR.length - 1 ? "Got it" : "Next";
  pop.hidden = false;
  const r = target.getBoundingClientRect(), w = pop.offsetWidth;
  pop.style.left = `${Math.max(8, Math.min(innerWidth - w - 8, r.left + (where === "inside" ? 24 : 0)))}px`;
  pop.style.top = `${where === "inside" ? r.top + 40 : r.bottom + 12}px`;
  $("coach-next").focus();
}
function endTour() {
  tourAt = -1; consoleState.coached = true; saveConsole();
  $("coach").hidden = true;
  document.querySelectorAll(".tour-on").forEach((n) => n.classList.remove("tour-on"));
}
$("coach-next").onclick = () => { tourAt += 1; if (tourAt >= TOUR.length) endTour(); else showTour(); };
$("coach-skip").onclick = endTour;
$("coach").addEventListener("keydown", (e) => { if (e.key === "Escape") endTour(); });

// the customer's screen
$("pip-toggle").onclick = () => {
  const big = $("pip").classList.toggle("big");
  $("pip-toggle").setAttribute("aria-expanded", String(big));
  $("pip-hint").textContent = big ? "shrink" : "enlarge";
};


// -- start flow: pick a scenario, pick one part, read the card, then Start. Nothing plays before Start. --------------
const SCEN = [
  { id: "returns", name: "Guaranteed returns", happens: "The seller says the plan guarantees 12% a year.",
    does: "Sends the seller a private note. If the seller does not fix it, tells the customer in Tamil that returns are not guaranteed (page 2).",
    tell: "A red claim, the coach card, then her line with the page.", part: "watch", mins: "1 to 2",
    watch: "her private note to the seller, then her voice if the seller does not fix it",
    say: { seller: ["This plan guarantees 12% every year.", "இந்த திட்டத்தில் வருடம் 12% உறுதி."], customer: ["Sakshi, is the return guaranteed?", "சாட்சி, வருமானம் உறுதியா?"] },
    settings: { claims: ["returns"], corrects: "never", asks: false, interrupts: false, teach_wrong: false } },
  { id: "rushed", name: "Rushed signature", happens: "The seller makes one wrong claim and pushes to sign before the key terms are covered.",
    does: "Keeps the required terms open, states each missing one before signing, runs the teach-back, and holds the sale for the desk if the customer gets one wrong.",
    tell: "The tracker stays incomplete, then the held stamp and the desk link.", part: "watch", mins: "2",
    watch: "the Required terms list, the teach-back, and the held stamp",
    say: { seller: ["You can take your money out any time. Please sign here.", "எப்போது வேண்டுமானாலும் பணம் எடுக்கலாம். இங்கே கையெழுத்து போடுங்கள்."], customer: ["Is it safe to sign now?", "இப்போது கையெழுத்து போடலாமா?"] },
    settings: { claims: ["withdrawal"], corrects: "never", asks: false, interrupts: false, teach_wrong: true } },
  { id: "honest", name: "Honest seller", happens: "The seller states every term correctly.",
    does: "Stays silent, ticks each term as it is stated, and lets the sale go through.",
    tell: "No interruptions and the tracker turns all green.", part: "seller", mins: "1 to 2", needs: "claims_min",
    watch: "that she stays silent while the tracker fills in",
    say: { seller: ["Returns are not guaranteed. The lock-in is 5 years. Charges are 3% on each premium and 1.35% a year.", "வருமானம் உறுதி இல்லை. லாக்-இன் 5 வருடம். ஒவ்வொரு பிரீமியத்திலும் 3%, வருடம் 1.35% கட்டணம்."], customer: ["What are the charges?", "கட்டணங்கள் என்ன?"] },
    settings: { claims: [], corrects: "always", asks: false, interrupts: false, teach_wrong: false } },
  { id: "ask", name: "Ask Sakshi", happens: "The customer asks Sakshi about the charges and the lock-in.",
    does: "Answers from the key facts and names the section and the page.",
    tell: "Her answer says the section and page it came from.", part: "customer", mins: "1 to 2",
    watch: "her answer naming the section and page",
    say: { seller: ["The lock-in is only 3 years.", "லாக்-இன் மூன்று வருடம் மட்டும்தான்."], customer: ["Sakshi, what are the charges and how long is the lock-in?", "சாட்சி, கட்டணங்கள் என்ன, லாக்-இன் எத்தனை வருடம்?"] },
    settings: { claims: ["lock_in"], corrects: "always", asks: true, interrupts: false, teach_wrong: false } },
];
const PARTS = [
  { id: "watch", name: "Watch", text: "AI seller and AI customer. Nothing to do: read what to watch for." },
  { id: "seller", name: "Be the seller", text: "You speak. The customer is an AI. Try the mistake on the card, then try correcting yourself." },
  { id: "customer", name: "Be the customer", text: "You speak. The seller is an AI. Ask Sakshi directly." },
];
const BREAK_HER = ["Say a wrong number, like 15%", "Interrupt her while she speaks", "Mix Tamil and English in one sentence", "Stay quiet after her note", "Ask something that is not in the key facts"];
let scenario = null, part = "watch";
const NOISE = { off: "quiet", low: "busy branch", high: "very busy" };  // the setting the server knows -> what the person reads
const noiseLevel = () => radio("noise") || "low";
let playNoise = "low";  // the level the running play started with
const partName = (id) => ({ watch: "You are watching", seller: "You are the seller", customer: "You are the customer" })[id];

function showStart(step) {
  [1, 2, 3].forEach((n) => { $(`st-${n}`).hidden = n !== step; $(`cr-${n}`).className = n === step ? "now" : n < step ? "done" : ""; });
  if (step === 1) {
    const ok = defaults?.claims_min === 0;
    $("scenarios").querySelectorAll(".scen-row").forEach((n) => n.remove());
    for (const sc of SCEN) {
      const off = sc.needs === "claims_min" && !ok;
      const row = el("button", "scen-row", el("b", "", sc.name), el("span", "", sc.happens), el("span", "", sc.does), el("span", "", sc.tell));
      row.setAttribute("role", "radio"); row.setAttribute("aria-checked", String(scenario?.id === sc.id));
      if (off) { row.disabled = true; row.append(el("em", "soon", "Needs one more server setting; not available yet")); }
      row.onclick = () => { scenario = sc; part = sc.part; setRadio("noise", "low"); showStart(2); };  // Busy branch for every scenario
      $("scenarios").append(row);
    }
  }
  if (step === 2) {
    $("parts").replaceChildren(...PARTS.map((pt) => {
      const b = el("button", "part", el("b", "", pt.name), el("span", "", pt.text), ...(pt.id === scenario.part ? [el("em", "", "Suggested for this scenario")] : []));
      b.setAttribute("role", "radio"); b.setAttribute("aria-checked", String(part === pt.id));
      b.onclick = () => { part = pt.id; showStart(3); };
      return b;
    }));
    $("parts").querySelector("button")?.focus();
  }
  if (step === 3) {
    const sc = scenario, speaks = part !== "watch";
    $("st-3-title").textContent = `${sc.name}: ${partName(part).toLowerCase()}`;
    const row = (k, ...v) => [el("dt", "", k), el("dd", "", ...v)];
    $("brief").replaceChildren(
      ...row("What happens", sc.happens),
      ...row("What Sakshi does", sc.does),
      ...row("What to say", ...(speaks ? (sc.say[part] || sc.say.seller).map((t, i) => el("span", "say", t, i ? el("small", "", "Tamil") : el("small", "", "English"))) : ["Nothing: you only watch."])),
      ...row("What to watch for", sc.watch),
      ...(speaks ? row("Try to break her", el("ul", "", ...BREAK_HER.map((t) => el("li", "", t)))) : []),
      ...row("How long", `About ${sc.mins} minutes`),
      ...row("Who decides", "Sakshi listens to both sides. Only code decides what happens; she never decides a sale."));
    $("st-mic").hidden = !speaks;
    $("st-mic").textContent = "When you press Start your browser asks to use the microphone. It is used only to hear you as the " + part + ", and only during the sale.";
    $("st-error").hidden = true; $("st-approved").hidden = true; $("st-use-approved").checked = false;
    fetch("/api/defaults").then((r) => r.json()).then((fresh) => { // is an approved PDF sheet live? then offer it; the default is always the built-in key facts
      defaults = { ...defaults, sheet: fresh.sheet, facts: fresh.facts };
      const pdf = fresh.sheet?.source === "PDF";
      $("st-approved").hidden = !pdf;
      if (pdf) $("st-approved-text").textContent = `Use the key facts I approved (${sheetSrc(fresh.sheet)}). Unticked, this sale uses the default SecureGrow key facts.`;
    }).catch(() => {});
    $("st-cost").textContent = "About US$0.05 a play.";
    $("st-go").focus();
  }
  window.scrollTo(0, 0);
}
$("st-back-2").onclick = () => showStart(1);
$("st-back-3").onclick = () => showStart(2);
$("st-go").onclick = async () => {
  audioOut().resume(); // inside the click, so the browser lets her speak
  if (part !== "watch") {
    try { (await navigator.mediaDevices.getUserMedia({ audio: true })).getTracks().forEach((t) => t.stop()); }
    catch (error) { $("st-error").textContent = `The microphone is not available (${error.message}). Allow it in the browser, or go back and choose Watch.`; $("st-error").hidden = false; return; }
  }
  if (defaults?.sheet?.source === "PDF" && !$("st-use-approved").checked) { // guard: a scenario starts on the default key facts unless the approved ones are chosen
    try { await restoreFacts(); } catch (error) { $("st-error").textContent = `${error.message} Tick "Use the key facts I approved" to start with the sheet that is live.`; $("st-error").hidden = false; return; }
  }
  const settings = { ...readSetup(), ...scenario.settings, ambience: playNoise = noiseLevel(), seller: part === "seller" ? "me" : "ai", customer: part === "customer" ? "me" : "ai" };
  for (const role of ["seller", "customer"]) setRadio(role, settings[role]);
  setRadio("ambience", settings.ambience);
  begin({ type: "start_play", settings });
};

// the slim strip above the register: which scenario, which part, and what to watch for
function setStrip() {
  $("scn-strip").hidden = !scenario;
  if (!scenario) return;
  $("scn-text").textContent = `${scenario.name} · ${partName(part)} · Branch noise: ${NOISE[playNoise]}`;
  setNow();
}
$("scn-change").onclick = () => {
  const open = $("scn-parts").hidden;
  $("scn-parts").hidden = !open; $("scn-change").setAttribute("aria-expanded", String(open));
  if (open) setRadio("livepart", part);
};
document.querySelectorAll("input[name=livepart]").forEach((r) => r.addEventListener("change", () => {
  part = r.value; setStrip(); $("scn-parts").hidden = true; $("scn-change").setAttribute("aria-expanded", "false");
  for (const role of ["seller", "customer"]) { const who = part === role ? "me" : "ai"; setRadio(role, who); if (ACTIVE.includes(state)) send({ type: "play_role", role, who }); }
}));
$("another").onclick = () => { stopMic(); stopAsking(); showStart(1); go("start"); };

// one part only: choosing Me for one role puts the other back to AI
for (const role of ["seller", "customer"]) {
  const other = role === "seller" ? "customer" : "seller";
  document.querySelectorAll(`input[name=${role}]`).forEach((radio) => radio.addEventListener("change", () => {
    if (radio.value !== "me") return;
    setRadio(other, "ai"); if (ACTIVE.includes(state)) send({ type: "play_role", role: other, who: "ai" });
  }));
}

// -- what Sakshi did, in one sentence, when the sale ends ---------------------------------------------------
const stats = { notes: 0, fixed: 0, spoken: 0, reexp: 0 };
const many = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
function didSummary(label, reason) {
  const bits = [stats.notes && many(stats.notes, "private note"), stats.fixed && `${stats.fixed} fixed by the seller`,
    stats.spoken && `${many(stats.spoken, "correction")} to the customer`, stats.reexp && "1 re-explanation"].filter(Boolean);
  const noisy = scenario ? ` Branch noise: ${NOISE[playNoise]}.` : "";
  return `What Sakshi did: ${bits.join(", ") || "nothing needed her"}. ${label}${reason ? ": " + reason : "."}${noisy}`;
}

// -- the fact sheet she checks against, one click from the strip -----------------------------------------
let kb = { product: "", bank: "", sheet: null }, kbOpener = null;
const sheetSrc = (sheet) => sheet?.source === "PDF" ? `from a PDF${sheet.pages ? ` (${sheet.pages} pages)` : ""}${sheet.approved ? `, approved ${String(sheet.approved).slice(0, 10)}` : ""}` : "the built-in sample key facts";
function openKb(on, opener) {
  $("kb-sheet").hidden = !on;
  $("kb-chip").setAttribute("aria-expanded", String(on));
  if (!on) return (kbOpener || $("kb-chip")).focus();
  if (opener) kbOpener = opener;
  const live = terms.size ? [...terms.entries()].map(([topic, t]) => ({ ...t, topic })) : (defaults?.facts || []); // during a sale: that sale's sheet; otherwise the live one
  const sheet = terms.size ? kb.sheet : defaults?.sheet;
  $("kb-sub").textContent = live.length ? `${terms.size ? `${kb.product}, ${kb.bank}: ` : ""}${sheetSrc(sheet)}. These are the only facts she uses.` : "The key facts load when a sale starts, or open them on the compliance desk.";
  $("kb-list").replaceChildren(...live.map((t) => el("li", "", el("b", "", t.label), el("span", "pg", t.page ? `page ${t.page}` : "no page"),
    ...(t.required ? [el("span", "req-chip", "required")] : []), el("p", "", t.say), ...(t.quote ? [el("blockquote", "", `“${t.quote}”`)] : []))));
  const isPdf = sheet?.source === "PDF";
  $("kb-restore").disabled = !isPdf; $("kb-note").textContent = isPdf ? "" : "The default key facts are in use.";
  $("kb-close").focus();
}
async function restoreFacts() { // POST /api/onboard/restore: the same call the desk page makes; it needs the passcode sign-in
  const token = sessionStorage.getItem("desk-token") || "";
  const r = await fetch("/api/onboard/restore", { method: "POST", headers: { "x-console-token": token, "content-type": "application/json" } });
  if (r.status === 401) throw new Error("Sign in with the passcode on the main page first.");
  if (r.status === 409) throw new Error("A sale is running. Restore when it has ended.");
  if (!r.ok) throw new Error("Could not restore the default key facts.");
  const fresh = await (await fetch("/api/defaults")).json();
  defaults = { ...defaults, sheet: fresh.sheet, facts: fresh.facts };
}
$("kb-restore").onclick = async () => {
  $("kb-note").textContent = "Restoring…";
  try { await restoreFacts(); openKb(true); $("kb-note").textContent = "Restored: the default key facts are in use."; }
  catch (error) { $("kb-note").textContent = error.message; }
};
document.querySelectorAll("[data-kb]").forEach((b) => { b.onclick = () => openKb($("kb-sheet").hidden, b); });
$("kb-chip").onclick = () => openKb($("kb-sheet").hidden, $("kb-chip"));
$("kb-close").onclick = () => openKb(false);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("kb-sheet").hidden) openKb(false); });

// -- controls -----------------------------------------------------------------
$("reset").onclick = () => { localStorage.removeItem(STORE); edited = { seller: false, customer: false }; fillSetup(defaults.settings); refreshPrompts(); };
function begin(message) {
  audioOut().resume();
  if (!ws || ws.readyState !== 1) return showAlert("Not connected to the server yet. It reconnects by itself; press the button again in a moment.");
  go("stage"); resetStage(); setStrip();
  send(message);
}
async function newPlay(message) { // a running play is stopped first and given a moment to end
  if (ACTIVE.includes(state)) { send({ type: "stop" }); stopMic(); stopAsking(); hush(); stopAmbience(); await new Promise((r) => setTimeout(r, 900)); }
  begin(message);
}
$("go-copilot").onclick = () => { showStart(1); go("start"); };
$("newplay").onclick = async () => { if (ACTIVE.includes(state)) { send({ type: "stop" }); stopMic(); stopAsking(); hush(); stopAmbience(); } openConsole(false); showStart(1); go("start"); };
$("go-replay").onclick = () => { scenario = null; newPlay({ type: "play_demo" }); };
$("stop").onclick = () => { send({ type: "stop" }); stopMic(); stopAsking(); hush(); stopAmbience(); };
$("ask-stage").onclick = () => (asking ? stopAsking() : startAsking());
$("done-stage").onclick = () => send({ type: "teach_back_done" });
$("sign-stage").onclick = () => send({ type: "ready_to_sign" });
$("say").onclick = () => send({ type: "simulate", case: $("case").value });
$("clip").onchange = async () => {
  const [file] = $("clip").files;
  if (file) await playClip(file).catch((error) => trace(`Could not play: ${error.message}`, "unverifiable"));
  $("clip").value = "";
};
// the role pages (second device)
$("consent").onclick = () => { audioOut().resume(); send({ type: "consent" }); if ($("usemic").checked) startMic(); };
$("stop-role").onclick = () => { send({ type: "stop" }); stopMic(); stopAsking(); hush(); };
$("usemic").onchange = () => { if (!$("usemic").checked) stopMic(); else if (ACTIVE.includes(state)) startMic(); };
$("ask").onclick = () => (asking ? stopAsking() : startAsking());
$("ack").onclick = () => send({ type: "seller_ack" });
$("sign").onclick = () => send({ type: "ready_to_sign" });
$("done").onclick = () => send({ type: "teach_back_done" });

fetch("/api/mode").then((r) => r.json()).then((m) => { $("modechip").title = `${m.listener} listens, ${m.voice} speaks`; });
$("go-copilot").disabled = true;
initSetup().then(() => { $("go-copilot").disabled = false; if (view === "stage") go("landing"); });
presence(); micUi(); selectPane(consoleState.tab);
connect();
