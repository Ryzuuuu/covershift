"use strict";
const $ = (s) => document.querySelector(s);
const QUICK = ["Yes", "No sorry", "Only until 4", "I can do 4 to 6", "Yes but I need a ride", "Where is it?", "UNDO", "STOP"];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const time = (iso) => new Date(iso).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" }).replace(":00", "").replace(" ", "").toLowerCase();
const day = (iso) => new Date(iso).toLocaleDateString("en-US", { weekday: "short" });

let state = null, raw = "", phone = "";

async function api(path, body) {
  const opts = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, opts);
  if (!r.ok) { alert((await r.json().catch(() => ({}))).detail || `Error ${r.status}`); throw new Error(r.status); }
  return r.json();
}

async function refresh() {
  let r;
  try { r = await fetch("/api/state"); } catch { $("#clock").textContent = "Reconnecting…"; raw = ""; return; }
  if (!r.ok) return;
  const text = await r.text();
  if (text === raw) return;  // nothing changed, skip the re-render
  raw = text; state = JSON.parse(text); render();
}

function render() {
  const now = new Date(state.now);
  $("#clock").textContent = now.toLocaleString("en-US", { weekday: "short", hour: "numeric", minute: "2-digit" }) + (state.demo ? " · demo" : "");
  $("#skip").hidden = $("#reset").hidden = $("#phone").hidden = !state.demo;

  $("#callouts").innerHTML = state.callouts.map((k) => {
    const asked = k.candidates.filter((c) => c.status !== "queued").length;
    const note = k.summary ? `<p>${esc(k.summary)}</p>` : `<p class="muted">Texted ${asked} of ${k.candidates.length} ranked caregivers.</p>`;
    const chips = k.candidates.map((c) => `<a data-phone="${esc(c.phone)}" data-s="${c.status}" title="${esc(c.reasons.join(", "))}">${esc(c.name)}</a>`).join("");
    return `<div class="card"><b>${esc(k.client)}</b> <span class="muted">${day(k.start)} ${time(k.start)}</span> <span class="s ${k.status}">${k.status}</span>${note}<div class="chips">${chips}</div></div>`;
  }).join("");

  $("#shifts").innerHTML = state.shifts.map((s) => `<li>
    <span class="muted">${day(s.start)} ${time(s.start)}</span>
    <span>${esc(s.client)}<small>${esc(s.area)} · ${esc(s.caregiver || "unassigned")}</small></span>
    <span class="s ${s.status}">${s.status}</span>
    <span>${s.status === "assigned" ? `<button data-cancel="${s.id}">Callout</button>` : ""}</span></li>`).join("") || `<li class="muted">No upcoming visits.</li>`;

  if (state.demo) renderPhone();
}

function renderPhone() {
  const people = new Map();
  state.callouts.forEach((k) => k.messages.forEach((m) => m.phone && m.direction === "out" && people.set(m.phone, m.name)));
  if (!people.has(phone)) phone = people.keys().next().value || "";
  $("#who").innerHTML = people.size ? [...people].map(([p, n]) => `<option value="${esc(p)}"${p === phone ? " selected" : ""}>${esc(n)}</option>`).join("")
    : `<option>No texts yet. Click Callout on a visit.</option>`;
  const msgs = state.callouts.flatMap((k) => k.messages).filter((m) => m.phone === phone && m.direction !== "coordinator").sort((a, b) => a.id - b.id);
  $("#thread").innerHTML = msgs.map((m) => `<div class="m ${m.direction}">${esc(m.body)}<small>${time(m.at)}${m.intent ? ` · read as ${esc(m.intent)}` : ""}</small></div>`).join("");
  $("#thread").scrollTop = $("#thread").scrollHeight;
  $("#quick").innerHTML = phone ? QUICK.map((q) => `<button type="button" data-q="${q}">${q}</button>`).join("") : "";
}

async function reply(text) {
  if (!phone || !text.trim()) return;
  await api("/api/sms", { phone, text });
  $("#text").value = "";
  await refresh();
}

document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-cancel],[data-phone],[data-q]");
  if (!t) return;
  if (t.dataset.cancel) {
    if (!state.demo && !confirm("Start texting replacement caregivers for this visit?")) return;
    await api(`/api/shifts/${t.dataset.cancel}/cancel`, {});
    await refresh();
  } else if (t.dataset.phone) { phone = t.dataset.phone; renderPhone(); }
  else if (t.dataset.q) { await reply(t.dataset.q); }
});
$("#send").addEventListener("submit", (e) => { e.preventDefault(); reply($("#text").value); });
$("#who").addEventListener("change", (e) => { phone = e.target.value; renderPhone(); });
$("#skip").addEventListener("click", async () => { await api("/api/clock", { minutes: 10 }); await refresh(); });
$("#reset").addEventListener("click", async () => { phone = ""; await api("/api/reset", {}); await refresh(); });

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 3000);
