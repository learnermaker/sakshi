"use strict";
// Everything shown here came from speech or a model: it only reaches the page through textContent.
const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem("desk-token") || "", current = null, timer, shown = false;
const WHAT = { spoken: "Told the customer the fact aloud, because the seller did not correct it, and flagged the sale.",
  "teach-back wrong": "Held the sale: the customer said a key term back wrongly.",
  "teach-back incomplete": "Held the sale: the customer did not say a key term back." };
const WHO = { seller: "Seller", customer: "Customer", sakshi: "Sakshi" };

function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children);
  return node;
}
const time = (iso) => (iso || "").slice(11, 19);

async function api(path, options = {}) {
  const response = await fetch(path, { ...options, headers: { "x-console-token": token, "content-type": "application/json", ...options.headers } });
  if (response.status === 401) { $("login").hidden = false; $("desk").hidden = true; throw new Error("Sign in to open the desk."); }
  const body = response.headers.get("content-type")?.includes("json") ? await response.json() : response;
  if (!response.ok) throw new Error(body.detail || "Request failed");
  return body;
}

function clipButton(sid, line) {
  const button = el("button", "quiet", "▶ Listen");
  button.onclick = async () => {
    try {
      const blob = await (await api(`/api/sales/${sid}/clip/${line}`)).blob();
      const audio = new Audio(URL.createObjectURL(blob));
      await audio.play();
    } catch (error) { $("error").textContent = error.message; }
  };
  return button;
}

async function loadList() {
  try {
    const { sales } = await api("/api/sales");
    $("login").hidden = true; $("desk").hidden = false; $("onboard").hidden = false; $("deskchat").hidden = false; $("error").textContent = "";
    $("none").hidden = sales.length > 0;
    $("sales").replaceChildren(...sales.map((s) => {
      const button = el("button", "", el("b", "", `Sale ${s.id}`), el("span", `pill ${s.core ? s.core.toLowerCase() : "open"}`, s.core || s.state),
        el("small", "", `${time(s.started)} · ${s.mode} · ${s.exceptions} exception${s.exceptions === 1 ? "" : "s"}`));
      button.onclick = () => open(s.id);
      const item = el("li", "", button);
      if (s.id === current) item.setAttribute("aria-current", "true");
      return item;
    }));
    if (!shown && sales.length) {
      shown = true;
      open(sales.some((s) => s.id === current) ? current : (sales.find((s) => s.state === "held") || sales[0]).id);
    }
  } catch (error) { $("error").textContent = error.message; }
}

async function open(id) {
  current = id;
  location.hash = `sale=${id}`;
  try { render(await api(`/api/sales/${id}`)); await loadList(); } catch (error) { $("error").textContent = error.message; }
}

function render(s) {
  const held = s.state === "held";
  const parts = [el("h2", "", `Sale ${s.id}`), el("p", "muted", `Started ${time(s.started)} UTC · ${s.mode === "agents" ? "live play" : s.mode === "replay" ? "recorded replay" : "role screens"} · state: ${s.state}`)];
  if (s.core) {
    parts.push(el("div", "box core", el("span", `status ${s.core.status}`, s.core.status), el("small", "", `Mock core banking · account ${s.core.account}`),
      el("ul", "", ...s.core.history.map((h) => el("li", "", `${h.status} · ${time(h.at)} · ${h.by}: ${h.reason}`)))));
  }
  if (s.summary) parts.push(el("div", "box", el("h2", "", "Closing note"), el("p", "", s.summary.officer), el("p", "muted", s.summary.customer_english || "")));
  parts.push(el("h2", "findings-head", s.exceptions.length ? `Sakshi's findings (${s.exceptions.length})` : "Sakshi found nothing that needs you"));
  s.exceptions.forEach((e, i) => parts.push(finding(s, e, i + 1)));
  if (s.corrected.length) parts.push(el("p", "", el("b", "", "Corrected by the seller, so Sakshi stayed silent: "), s.corrected.map((t) => t.replace(/_/g, " ")).join(", "), "."));
  parts.push(el("div", "box decide", el("h2", "", "Decision"), ...decision(s, held)));
  parts.push(el("h2", "", "Transcript"), el("ul", "tr", ...s.lines.map((l) => el("li", "", el("span", "who", WHO[l.who] || l.who),
    l.text, ...(l.gloss ? [el("small", "", l.gloss)] : []), ...(l.clip ? [clipButton(s.id, l.clip)] : [])))));
  parts.push(el("h2", "", "What happened, in order"), el("ul", "tline", ...s.trail.map((t) => el("li", "", el("time", "", time(t.at)), t.text))));
  $("detail").replaceChildren(...parts);
}

// one finding is one line of Sakshi's register, the same row the seller saw on the counter tablet
const VERDICT = { spoken: "Contradicts", "teach-back wrong": "Said back wrong", "teach-back incomplete": "Not said back" };
function finding(s, e, n) {
  const cell = (label, ...body) => el("div", "w-cell", el("dt", "", label), el("dd", "", ...body));
  const verdict = cell("Verdict", el("span", "verdict", VERDICT[e.action] || e.action));
  verdict.classList.add("w-verdict"); verdict.dataset.v = "bad";
  return el("div", "witness finding",
    el("div", "w-seal", el("b", "", `Finding ${n}`), el("small", "", e.topic.replace(/_/g, " ")), el("span", `pill ${e.status}`, e.status)),
    el("dl", "w-row",
      cell("Heard", e.quote ? `“${e.quote}”` : "Nothing: the term was not said.", ...(e.line ? [clipButton(s.id, e.line)] : [])),
      cell("Claim", e.topic.replace(/_/g, " ")),
      cell("Checked against", e.fact, el("small", "", `${e.source} section, key facts`)),
      verdict,
      cell("What she did", WHAT[e.action] || e.action, el("small", "", "Sakshi does not decide the sale. You do."))));
}

function decision(s, held) {
  if (!held) return [el("p", "", s.decision ? `Decided by ${s.decision.by}: ${s.decision.decision}. Reason: ${s.decision.reason}` : s.ended ? "No decision needed." : "The conversation is still running.")];
  const reason = Object.assign(el("textarea"), { id: "reason", maxLength: 200, placeholder: "Reason (required, at least three characters)" });
  reason.setAttribute("aria-label", "Reason");
  const act = (what) => async () => {
    try { await api(`/api/sales/${s.id}/decision`, { method: "POST", body: JSON.stringify({ decision: what, reason: reason.value }) }); await open(s.id); }
    catch (error) { $("error").textContent = error.message; }
  };
  const release = el("button", "go", "Release the sale"), cancel = el("button", "stop", "Cancel the sale");
  release.onclick = act("release"); cancel.onclick = act("cancel");
  return [el("p", "muted", "Only you can release or cancel. Sakshi never decides a sale."), reason, el("div", "row", release, cancel)];
}

// Onboarding: the model's candidate is shown with its evidence; only a person's Approve makes it the live sheet.
async function readPdf(blob) {
  $("onboard-state").textContent = "Reading the document...";
  $("candidate").replaceChildren();
  $("error").textContent = "";
  try {
    showCandidate(await api("/api/onboard", { method: "POST", body: blob, headers: { "content-type": "application/pdf" } }));
  } catch (error) { $("error").textContent = error.message; }
  $("onboard-state").textContent = "";
}

function showCandidate({ candidate, stats, diff, required_disclosures: current }) {
  const rows = Object.entries(candidate.facts).map(([topic, fact]) => {
    const ev = fact.evidence;
    const values = Object.entries(fact).filter(([k]) => !["source", "say", "evidence"].includes(k)).map(([k, v]) => `${k}: ${v}`).join(", ");
    return el("li", ev.verified ? "" : "bad", el("b", "", `${topic} `), el("span", "", ev.verified ? "✓ verified" : "✗ not verified"),
      el("div", "", `Value: ${values}`), el("div", "", `Page ${ev.page}: “${ev.quote}”`), el("div", "muted", `Sakshi would say: ${fact.say}`));
  });
  const unverified = candidate.unverified.length;
  const allow = el("input");
  allow.type = "checkbox";
  const approve = el("button", "go", "Approve and use this sheet");
  approve.onclick = async () => {
    try {
      const done = await api("/api/onboard/approve", { method: "POST", body: JSON.stringify({ allow_unverified: allow.checked }) });
      $("candidate").replaceChildren(el("p", "", `Approved. New conversations use the ${done.product} sheet from ${done.bank}.`));
    } catch (error) { $("error").textContent = error.message; }
  };
  $("candidate").replaceChildren(
    el("p", "", `${candidate.bank}: ${candidate.product}. ${stats.verified} of ${stats.facts} facts verified. Cost US$${stats.cost_usd}, ${stats.seconds} s, check: ${stats.check}.`),
    el("ul", "facts", ...rows),
    el("p", "muted", `Required disclosures: ${current.join(", ")} (set by the bank, not from the document; approving does not change them).`),
    el("h3", "", "What changes from the current sheet"),
    el("ul", "", ...(diff.length ? diff : ["Nothing: the same as the current sheet."]).map((d) => el("li", "", d))),
    ...(unverified ? [el("label", "", allow, ` Approve even though ${unverified} fact(s) are not verified`)] : []),
    approve);
}

$("upload").onclick = () => {
  const file = $("pdf").files[0];
  if (file) readPdf(file); else $("error").textContent = "Choose a PDF first.";
};
$("restore").onclick = async () => {
  try {
    const done = await api("/api/onboard/restore", { method: "POST" });
    $("candidate").replaceChildren(el("p", "", `Restored. New conversations use the default ${done.product} key facts from ${done.bank}.`));
    $("error").textContent = "";
  } catch (error) { $("error").textContent = error.message; }
};
$("sample").onclick = async () => {
  try { readPdf(await (await api("/api/onboard/sample")).blob()); } catch (error) { $("error").textContent = error.message; }
};

let chatSession = null;
function say(who, ...children) { const row = el("div", "chat-" + who, ...children); $("chat-log").append(row); row.scrollIntoView({ block: "nearest" }); return row; }
async function ask(body) {
  $("chat-send").disabled = true;
  const wait = say("tool", "Thinking…");
  try {
    const r = await api("/api/desk/chat", { method: "POST", body: JSON.stringify({ session_id: chatSession, ...body }) });
    chatSession = r.session_id; wait.remove();
    r.tools.filter((t) => !(r.confirm && t === "decide_sale")).forEach((t) => say("tool", "Used " + t));
    r.text.forEach((t) => say("agent", t));
    if (r.confirm) confirmCard(r.confirm);
    if (r.tools.includes("decide_sale") || body.confirm?.ok) { loadList(); if (current !== null) api(`/api/sales/${current}`).then(render).catch(() => {}); }
  } catch (error) { wait.remove(); say("tool", error.message); }
  $("chat-send").disabled = false;
}
function confirmCard(c) {
  const a = c.args || {}, yes = el("button", "primary", "Confirm"), no = el("button", "quiet", "Cancel");
  const card = say("confirm", el("b", "", "Confirm this decision?"), el("p", "", `${a.action || "decide"} ${a.sale_id || ""}`.trim()), el("p", "muted", a.reason || ""), el("div", "row", yes, no));
  [[yes, true], [no, false]].forEach(([b, ok]) => { b.onclick = () => { card.querySelectorAll("button").forEach((x) => { x.disabled = true; }); ask({ confirm: { id: c.id, ok } }); }; });
}
$("chat-form").onsubmit = (e) => { e.preventDefault(); const m = $("chat-text").value.trim(); if (!m) return; say("you", m); $("chat-text").value = ""; ask({ message: m }); };
$("chat-chips").onclick = (e) => { if (e.target.matches("button")) { say("you", e.target.textContent); ask({ message: e.target.textContent }); } };

$("use-token").onclick = () => { token = $("token").value; sessionStorage.setItem("desk-token", token); loadList(); };
const fromHash = /sale=(\d+)/.exec(location.hash);
if (fromHash) current = Number(fromHash[1]);
loadList();
timer = setInterval(() => { loadList(); if (current !== null && !document.activeElement?.matches("textarea")) api(`/api/sales/${current}`).then(render).catch(() => {}); }, 6000);
