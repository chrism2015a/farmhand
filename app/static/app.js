"use strict";
// ---- helpers ----------------------------------------------------------------
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
class Raw { constructor(s) { this.s = s; } }
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const put = v => v == null || v === false ? "" : v instanceof Raw ? v.s : Array.isArray(v) ? v.map(put).join("") : esc(v);
/** Template whose values are escaped, except nested h`` results. */
const h = (parts, ...vals) => new Raw(parts.reduce((out, p, i) => out + p + (i < vals.length ? put(vals[i]) : ""), ""));
const n = (count, one, many = one + "s") => `${count} ${count === 1 ? one : many}`;
const safeUrl = u => /^https?:\/\//.test(u || "") ? u : "#";
const date = s => new Date(s).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
const stamp = s => new Date(s).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const hours = s => !s ? "" : s < 3600 ? `${Math.round(s / 60)} min` : `${Math.floor(s / 3600)} h ${Math.round(s % 3600 / 60)} min`;
const money = o => { try { return new Intl.NumberFormat("en-GB", { style: "currency", currency: o.currency }).format(o.total); } catch { return `${o.total} ${o.currency || ""}`; } };

/** Inside Bambuddy's sidebar the browser may drop our cookie, so there the session is kept here. */
const framed = window.self !== window.top;
let session = ""; if (framed) try { session = localStorage.getItem("session") || ""; } catch { }
function keepSession(s) { session = s || ""; try { session ? localStorage.setItem("session", session) : localStorage.removeItem("session"); } catch { } }
const auth = () => ({ "X-Farmhand": "1", ...(session ? { "X-Farmhand-Session": session } : {}) });
/** Pictures behind the sign-in: an <img> can't send the session along. */
async function loadPictures(el) {
  for (const img of $$("img[data-src]", el)) {
    const r = await fetch(img.dataset.src, { headers: auth() }).catch(() => null);
    if (r?.ok) { const url = URL.createObjectURL(await r.blob()); img.onload = () => URL.revokeObjectURL(url); img.src = url; }
  }
}

async function api(path, method = "GET", body) {
  let r;
  try {
    r = await fetch(path, { method, headers: { ...auth(), ...(body ? { "Content-Type": "application/json" } : {}) }, body: body && JSON.stringify(body) });
  } catch { throw new Error("Farmhand isn't answering. Is it running?"); }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== "/api/login") { boot(); throw new Error("Sign in again."); }
  if (!r.ok) throw new Error(Array.isArray(data.detail) ? data.detail.map(d => `${d.loc?.at(-1)}: ${d.msg}`).join(". ") : data.detail || `Error ${r.status}`);
  return data;
}
let toastTimer;
function toast(text) { $("#toast").textContent = text; clearTimeout(toastTimer); toastTimer = setTimeout(() => $("#toast").textContent = "", 5000); }

/** Run an action from a button: disabled meanwhile, errors shown. */
async function act(btn, fn, done) {
  if (btn) btn.disabled = true;
  try { const r = await fn(); if (done) toast(typeof done === "function" ? done(r) : done); await refresh(true); return true; }
  catch (e) { toast(e.message); return false; }
  finally { if (btn?.isConnected) btn.disabled = false; }
}
const dlg = $("#dialog");
function openDialog(content) { dlg.innerHTML = put(content); if (!dlg.open) dlg.showModal(); return dlg; }
dlg.addEventListener("click", e => { if (e.target.closest("[data-close]")) dlg.close(); });
dlg.addEventListener("close", () => { dlg.innerHTML = ""; });
/** Submit handler that shows errors inside the dialog and closes it on success. */
function onSubmit(form, fn, done) {
  form.addEventListener("submit", async e => {
    e.preventDefault();
    const btn = $("[type=submit]", form), err = $(".err", form);
    err.textContent = ""; btn.disabled = true;
    try { const r = await fn(new FormData(form)); if (form.closest("dialog")) dlg.close(); if (done) toast(typeof done === "function" ? done(r) : done); await refresh(true); }
    catch (x) { err.textContent = x.message; err.scrollIntoView({ block: "nearest" }); }
    finally { btn.disabled = false; }
  });
}

// ---- shell --------------------------------------------------------------------
let S = null, view = { name: "board" }, listState = { q: "", show: "all", archived: 0, days: 90 };
const PAGES = [["board", "Board"], ["todo", "To do"], ["production", "In production"], ["pack", "To pack"], ["shipped", "Shipped"], ["products", "Products"], ["parts", "Parts and stock"], ["filament", "Filament"], ["settings", "Settings"]];
const today = () => new Date().toLocaleDateString("en-CA");
const late = o => o.ship_by && o.ship_by < today() && !["shipped", "cancelled"].includes(o.state);
const inTodo = () => S.orders.filter(o => o.reasons.length);
const inProduction = () => S.orders.filter(o => o.state === "production");
const inPack = () => S.orders.filter(o => o.state === "pack");

async function boot() {
  dlg.close();
  const me = await api("/api/me").catch(e => ({ error: e.message }));
  if (!me.signed_in) return login(me);
  $("#app").innerHTML = put(h`<div class="shell"><nav aria-label="Pages"></nav><main id="main"></main></div>`);
  route();
}
function login(me) {
  S = null;
  $("#app").innerHTML = put(h`<div class="login"><form>
    <div class="row"><img src="/static/icon.svg" width="36" height="36" alt=""><h1>Farmhand</h1></div>
    ${me.setup ? h`<p>First start. Enter the setup code from the Farmhand log or the file <b>setup-code</b> in its data folder, and choose a password.</p>
    <label class="f">Setup code<input name="code" required autocomplete="off"></label>` : ""}
    <label class="f">${me.setup ? "New password" : "Password"}<input name="password" type="password" required minlength="${me.setup ? 10 : 1}" autocomplete="${me.setup ? "new-password" : "current-password"}">${me.setup ? h`<small>At least 10 characters</small>` : ""}</label>
    <p class="err">${me.error}</p><button class="btn main" type="submit">${me.setup ? "Set password" : "Sign in"}</button></form></div>`);
  const f = $("form");
  f.addEventListener("submit", async e => {
    e.preventDefault();
    try { keepSession((await api("/api/login", "POST", { ...Object.fromEntries(new FormData(f)), framed })).session); if (me.setup) location.hash = "settings"; boot(); }
    catch (x) { $(".err", f).textContent = x.message; }
  });
}
function nav() {
  const counts = { todo: inTodo().length + S.to_count.length, production: inProduction().length, pack: inPack().length, products: S.unset };
  $("nav").innerHTML = put(h`<div class="brand"><img src="/static/icon.svg" alt="">Farmhand</div>
    ${PAGES.map(([k, label]) => h`<a href="#${k}" ${view.name === k ? h`aria-current="page"` : ""}>${label}${counts[k] ? h`<b class="${k === "todo" ? "hot" : ""}">${counts[k]}</b>` : ""}</a>`)}
    <div class="links">${link("Bambuddy", S.bambuddy.set, S.bambuddy.error, S.bambuddy.ok)}${S.filaman.set ? link("FilaMan", true, S.filaman.error, S.filaman.ok) : ""}${S.shops.map(s => link(s.name, s.enabled, s.last_error, s.last_ok))}</div>`);
  document.title = counts.todo ? `(${counts.todo}) Farmhand` : "Farmhand";
}
const link = (name, on, error, ok) => h`<div title="${error || (ok ? "Last contact " + stamp(ok) : "")}"><span class="dot ${!on ? "" : error ? "bad" : ok ? "ok" : ""}"></span><span>${name}<br>${!on ? "Off" : error ? "Not reachable" : ok ? "Connected" : "Connecting"}</span></div>`;

function route() {
  const name = location.hash.slice(1);
  const next = PAGES.some(p => p[0] === name) ? name : "board";
  if (next !== view.name) { listState = { q: "", show: "all", archived: 0, days: 90 }; scrollTo(0, 0); }
  view = { name: next };
  refresh(true);
}
addEventListener("hashchange", () => S && route());
let turn = 0;
async function refresh(force) {
  const mine = ++turn;
  try {
    const state = await api("/api/state");
    if (mine !== turn || !$("#main")) return;
    S = state; nav();
    // Don't pull a page out from under someone who is typing in it.
    if (!force && (["settings", "products", "parts", "shipped", "filament"].includes(view.name) || $("#main").contains(document.activeElement) && document.activeElement.matches("input,select"))) return;
    const ticked = new Set($$("[data-tick]:checked").map(x => x.value));
    const page = await VIEWS[view.name]();
    if (mine !== turn) return;
    $("#main").innerHTML = put(page.body ?? page);
    $$("[data-tick]").forEach(x => { x.checked = ticked.has(x.value); });
    page.ready?.($("#main")); tickCount();
  } catch (e) { if ($("#main") && !S) $("#main").innerHTML = put(h`<p class="err">${e.message}</p>`); else if (force) toast(e.message); }
}
setInterval(() => { if (S && !document.hidden) refresh(); }, 10000);

// ---- pieces shared by the pages ---------------------------------------------------
const REASON = { setup: "No print setup yet", file: "Print file to slice", personalised: "Personalised", held: "Waiting for you to send it", short: "Pieces are missing", changed: "Changed in the shop", leftover: "Cancelled, plates still queued", error: "Shipping didn't go through", unpaid: "Not paid any more" };

function plates(b) {
  const total = Math.max(b.target, b.credited + b.pending + b.printing), cells = Math.min(b.per_plate, 16), cols = Math.ceil(Math.sqrt(cells));
  const running = b.live.filter(x => x.status === "printing"), out = [];
  for (let i = 0; i < Math.min(total, 24); i++) {
    const waiting = b.state === "sending" ? total : b.credited + b.printing + b.pending;
    const kind = i < b.credited ? "done" : i < b.credited + b.printing ? "printing" : i < waiting ? "queued" : "lost";
    const p = kind === "printing" ? running[i - b.credited]?.progress : null;
    out.push(h`<span class="plate ${kind}" style="grid-template-columns:repeat(${cols},1fr);${p ? `--p:${Number(p)}%` : ""}">${Array(cells).fill(h`<i></i>`)}</span>`);
  }
  return h`<div class="plates" role="img" aria-label="${b.credited} of ${total} plates done, ${b.printing} printing, ${b.pending} waiting">${out}${total > 24 ? h`<span class="more">+${total - 24}</span>` : ""}</div>`;
}
function runText(b) {
  if (b.state === "sending") return S.bambuddy.error ? "Waiting for Bambuddy to be reachable" : "Sending to Bambuddy";
  const bits = [];
  if (b.credited) bits.push(`${n(b.credited, "plate")} done`);
  for (const l of b.live.filter(x => x.status === "printing")) bits.push(`${l.printer || "A printer"}${l.progress != null ? ` at ${Math.round(l.progress)}%` : " is printing"}${l.minutes ? `, ${hours(l.minutes * 60)} left` : ""}`);
  const wait = b.live.filter(x => x.status === "pending");
  if (b.pending) bits.push(wait.some(x => x.manual) ? `${b.pending} waiting to be started in Bambuddy` : `${b.pending} waiting${wait.find(x => x.why) ? `: ${wait.find(x => x.why).why}` : " for a printer"}`);
  const lost = b.target - b.credited - b.pending - b.printing;
  if (b.error) bits.push(b.error); else if (lost > 0) bits.push(`${lost} didn't finish`);
  return bits.join(" · ");
}
const run = b => h`<div class="run"><div><b>${b.part}</b> <small>${onText(b)} · ${b.per_plate} per plate${b.bb_id && S.bambuddy.url ? h` · <a href="${safeUrl(S.bambuddy.url)}/queue?batch=${b.bb_id}" target="_blank" rel="noopener">In Bambuddy</a>` : ""}</small></div>${plates(b)}<small>${runText(b)}</small></div>`;

/** The one-off print file of a made-to-order item, while its order is in To do. */
function fileText(o, i) {
  const f = i.file; if (!f || o.state !== "todo" || i.skip) return "";
  const pick = h`<button class="btn link" data-pickfile="${i.id}">${f.state === "ready" ? "Use another file" : "Choose a sliced file"}</button>`;
  if (f.state === "fetch") return h`<p><small>${f.error ? h`<span class="err">The print file didn't come through. ${f.error}</span>` : "Fetching its print file from the shop"}</small></p>${f.error ? h`<button class="btn" data-retryfile="${i.id}">Try again</button>` : ""}`;
  if (f.state === "slice") return h`<p><small>To slice: <b>${f.source_name}</b>${f.error ? h`<br><span class="err">${f.error}</span>` : ""}</small></p>${pick}`;
  return h`<p><small>Prints from ${f.file_name}${f.print_seconds ? `, ${hours(f.print_seconds)}` : ""}${f.target_model ? `, for ${f.target_model}` : ""}</small></p>
    ${f.mode === "colour" && f.filaments === 1 ? h`<p><span class="tag bad">Only one filament</span> <small>A colour lithophane needs cyan, magenta, yellow and white. Check the filaments and slice it again.</small></p>` : ""}${pick}`;
}
const itemRow = (o, i) => h`<div class="item">${i.file?.preview || i.image ? h`<img class="pic" src="${safeUrl(i.file?.preview || i.image)}" alt="" loading="lazy">` : ""}<span class="q">${i.qty}</span>
  <div class="${i.skip || i.digital ? "gone" : ""}">${i.name}${i.sku ? h` <small>${i.sku}</small>` : ""}
  ${i.options.map(x => h`<span class="opt">${x.name}: ${x.value}</span>`)}${fileText(o, i)}
  ${i.digital ? h`<small> Nothing to post</small>` : i.skip ? h`<small> Not printed for this order</small>` : i.mode === "none" ? h`<small> Not printed</small>` : ""}
  ${o.state === "todo" && !i.digital ? h`<div class="row">${!i.mode && !i.file && !i.skip && i.product_id ? h`<button class="btn" data-setup="${i.product_id}">Set up product</button>` : ""}
    ${!i.mode && !i.file && !i.product_id && !i.skip ? h`<small>This item isn't a product in the shop any more.</small>` : ""}
    <button class="btn link" data-skip="${i.id}" data-to="${i.skip ? "" : 1}">${i.skip ? "Print it after all" : "Don't print for this order"}</button></div>` : ""}</div></div>`;

function why(o, r) {
  const box = (cls, text, buttons) => h`<div class="why ${cls}"><span>${text}</span><span class="row">${buttons}</span></div>`;
  const has = x => o.reasons.includes(x);
  if (r === "setup") return box("", "Tell Farmhand what to print for the marked items. It remembers for next time.");
  if (r === "file") return box("", o.items.some(i => !i.skip && i.file?.state === "slice") ? "Slice the file in Bambuddy, in the Lithophanes folder. Farmhand finds the result by itself, usually within a minute." : "Farmhand is getting the print file ready.", S.bambuddy.url ? h`<a class="btn" href="${safeUrl(S.bambuddy.url)}/files" target="_blank" rel="noopener">Open Bambuddy's files</a>` : "");
  if (r === "personalised" && has("file")) return "";
  if (r === "personalised") return box("", o.items.every(i => i.file || !i.options.length) ? "The print file is ready. Check it, then send." : "The buyer added details. Check them, prepare a file if it needs its own, then send.", has("setup") ? "" : h`<button class="btn main" data-do="send">Checked, send</button><button class="btn" data-choose="${o.id}">Choose printer and filament</button>`);
  if (r === "held" && !has("personalised") && !has("setup") && !has("file") && !has("unpaid")) return box("calm", "Ready to go.", h`<button class="btn main" data-do="send">Send to production</button>${S.ask_at_send ? "" : h`<button class="btn" data-choose="${o.id}">Choose printer and filament</button>`}`);
  if (r === "short") return box("bad", `Missing: ${o.needs.filter(x => x.short).map(x => `${x.short} × ${x.name}`).join(", ")}. ${[...new Set(o.batches.filter(b => b.error).map(b => b.error))].slice(-1)}`, h`<button class="btn main" data-do="print-missing">Print what's missing</button><button class="btn" data-choose="${o.id}">Choose printer and filament</button><button class="btn" data-do="mark-printed">They're done, mark printed</button>`);
  if (r === "changed") return box("", h`The order was changed in the shop. It's now: ${o.change.map(c => `${c.qty} × ${c.name}`).join(", ")}.`, h`<button class="btn main" data-do="apply-change">Use the new order</button>`);
  if (r === "leftover") return box("bad", `The order was cancelled, but ${o.batches.reduce((a, b) => a + (b.state === "sending" ? b.target : b.pending), 0) || "its"} plates are still waiting to print.`, h`<button class="btn" data-left="1">Print for the shelf</button><button class="btn main" data-left="">Take out of the queue</button>`);
  if (r === "error") return box("bad", o.error, h`<button class="btn main" data-ship="${o.id}">Try again</button>`);
  if (r === "unpaid") return box("bad", `The shop now has this order as “${o.woo_status}”. It won't be printed until that changes.`);
}
const dueText = o => o.state === "cancelled" ? "Cancelled" : o.ship_by && o.state !== "shipped" ? late(o) ? `Late, was due ${date(o.ship_by)}` : o.ship_by === today() ? "Ship today" : `Ship by ${date(o.ship_by)}` : "";
const orderRow = (o, extra, side) => h`<article class="order ${late(o) ? "late" : ""}" data-order="${o.id}">
  <div class="meta"><button class="num" data-open="${o.id}">#${o.number}</button><span class="due">${dueText(o)}</span><span>${o.shop}</span><span>${[o.country, o.shipping].filter(Boolean).join(", ")}</span></div>
  <div>${o.items.map(i => itemRow(o, i))}${o.has_note ? h`<p style="margin-top:8px"><a href="${safeUrl(o.shop_link)}" target="_blank" rel="noopener">The buyer left a note</a></p>` : ""}${extra}</div>
  <div class="side">${side}</div></article>`;
const shopLink = o => h`<a class="btn" href="${safeUrl(o.shop_link)}" target="_blank" rel="noopener">Open in shop</a>`;
const head = (title, lead, right) => h`<div class="top"><div><h1>${title}</h1>${lead ? h`<p class="lead">${lead}</p>` : ""}</div><div class="row">${right}</div></div>`;
const empty = (text, button) => h`<div class="empty"><p>${text}</p>${button}</div>`;
const list = rows => h`<div class="list">${rows}</div>`;
const setupHint = () => !S.bambuddy.set || !S.shops.length ? empty(!S.bambuddy.set ? "Connect Bambuddy and your WooCommerce shop to start." : "Bambuddy is connected. Add your WooCommerce shop next.", h`<a class="btn main" href="#settings">Open Settings</a>`) : null;

/** Stock prints that wait for someone to check them. */
const counting = () => S.to_count.length ? h`<section style="margin-bottom:22px"><h2 style="margin-bottom:10px">Stock to count</h2>${list(S.to_count.map(c => h`<div class="order"><div><b>${c.part}</b>${c.own || c.colors.length ? h`<br><small>${onText(c)}</small>` : ""}</div>
  <label class="row" for="good${c.id}">${c.own ? "Count as stock" : "Good pieces"} <input id="good${c.id}" type="number" min="0" max="${c.to_count}" value="${c.own ? 0 : c.to_count}" style="width:90px"> of ${c.own ? `${c.to_count} spare` : `${c.to_count} printed`}</label>
  <button class="btn main" data-count="${c.id}" data-of="${c.to_count}">Save count</button></div>`))}</section>` : "";
/** Fourteen days at a glance. */
function recent() {
  const s = S.stats, top = Math.max(...s.days.map(d => d.orders), 1), total = s.days.reduce((a, d) => a + d.orders, 0), made = s.plates_good + s.plates_failed;
  const fact = (value, label) => h`<div><dt>${label}</dt><dd>${value}</dd></div>`;
  return h`<section class="recent"><h2>Last 14 days</h2><div class="recentgrid"><figure><figcaption>${n(total, "order")}, by day. Busiest day: ${Math.max(...s.days.map(d => d.orders))}.</figcaption>
    <ol class="bars">${s.days.map(d => h`<li tabindex="0" aria-label="${date(d.day)}: ${n(d.orders, "order")}" data-tip="${date(d.day)}: ${n(d.orders, "order")}"><i style="height:${d.orders / top * 100}%"></i></li>`)}</ol>
    <div class="ends"><span>${date(s.days[0].day)}</span><span>Today</span></div></figure>
    <dl>${fact(s.shipped, "Shipped")}${fact(s.days_to_ship == null ? "–" : `${s.days_to_ship} days`, "Paid to shipped, average")}${fact(s.plates_good, "Plates printed")}${fact(made ? `${s.plates_failed} of ${made}` : "–", "Plates failed")}${fact(s.reprints, "Plates printed again")}${fact(`${s.days.at(-1).orders} in, ${s.shipped_today} out`, "Today")}</dl></div></section>`;
}

// ---- pages ------------------------------------------------------------------------
const VIEWS = {
  board() {
    const card = o => h`<button class="card ${late(o) ? "late" : ""}" data-open="${o.id}"><div class="h"><b>#${o.number}</b><span>${dueText(o)}</span></div>
      <p>${o.items.map(i => `${i.qty} × ${i.name}`).join(", ")}</p>${o.reasons.length ? h`<p class="r">${o.reasons.map(r => REASON[r]).join(" · ")}</p>` : ""}
      ${o.state === "production" ? o.batches.filter(b => b.state !== "done").slice(0, 3).map(b => h`<div style="margin-top:8px">${plates(b)}</div>`) : ""}</button>`;
    const col = (cls, title, page, orders, none) => h`<section class="col ${cls}"><header><h2>${title} <span class="gone">${orders.length}</span></h2>${orders.length ? h`<a href="#${page}">Open list</a>` : ""}</header>
      ${orders.slice(0, 12).map(card)}${orders.length > 12 ? h`<a href="#${page}">${orders.length - 12} more</a>` : ""}${orders.length ? "" : empty(none)}</section>`;
    const lateCount = S.orders.filter(late).length;
    return h`${head("Board", lateCount ? h`<b class="err">${n(lateCount, "order")} past the ship-by date.</b>` : "", h`<button class="btn" data-sync>Check shops now</button>`)}
      ${setupHint() || h`<div class="board">${col("todo", "To do", "todo", inTodo(), S.to_count.length ? "Only stock to count. Open To do." : "Nothing needs a decision.")}${col("prod", "In production", "production", inProduction().filter(o => !o.reasons.length), "No order is printing.")}${col("pack", "To pack", "pack", inPack().filter(o => !o.reasons.length), "Finished orders wait here.")}</div>${recent()}`}`;
  },
  todo() {
    const held = S.orders.filter(o => o.reasons.length === 1 && o.reasons[0] === "held");
    return h`${head("To do", "Orders that need a decision from you. Everything else moves by itself.", held.length > 1 && !S.ask_at_send ? h`<button class="btn main" data-sendall="${held.map(o => o.id).join()}">Send ${held.length} ready orders</button>` : "")}
      ${counting()}${inTodo().length ? list(inTodo().map(o => orderRow(o, o.reasons.map(r => why(o, r)), h`${shopLink(o)}${o.state !== "cancelled" ? h`<button class="btn" data-aside="${o.id}">Set aside</button>` : ""}`))) : S.to_count.length ? "" : setupHint() || empty("Nothing needs a decision.")}`;
  },
  production() {
    const orders = inProduction();
    return h`${head("In production", "Each square is a build plate, with one cell per piece. Gold is printed.")}
      ${orders.length ? list(orders.map(o => {
        const shelf = o.needs.filter(x => x.allocated);
        return orderRow(o, h`${o.batches.map(run)}${o.needs.some(x => x.qty > x.allocated) && !o.batches.some(b => b.pending || b.printing || b.state === "sending") && !o.reasons.includes("short") ? h`<div class="why calm"><span>Waiting for pieces from plates queued for another order.</span></div>` : ""}
          ${shelf.length ? h`<p><small>On the shelf for it: ${shelf.map(x => `${x.allocated} of ${x.qty} ${x.name}`).join(", ")}</small></p>` : ""}${o.reasons.map(r => why(o, r))}`, shopLink(o));
      })) : setupHint() || empty("No order is printing.")}
      ${S.stock_batches.length ? h`<h2 style="margin:28px 0 10px">Printing for the shelf</h2>${list(S.stock_batches.map(b => h`<article class="order"><div class="meta">Stock</div><div>${run(b)}</div><div class="side"><button class="btn" data-dismiss="${b.id}">${b.pending || b.state === "sending" ? "Cancel waiting plates" : "Dismiss"}</button></div></article>`))}` : ""}`;
  },
  pack() {
    const all = inPack(), orders = all.filter(o => !o.pickup), pickups = all.filter(o => o.pickup);
    const pick = {};
    all.forEach(o => o.needs.forEach(x => { pick[x.name] = (pick[x.name] || 0) + x.qty; }));
    return h`${head("To pack", "Everything these orders need is on the shelf.", all.length ? h`<button class="btn" data-packlist>Print pack list</button><button class="btn main" data-shipticked>Ship ticked</button>` : "")}
      ${Object.keys(pick).length ? h`<details class="panel" style="max-width:none"><summary><b>Pick list for all ${n(all.length, "order")}</b></summary><div class="row">${Object.entries(pick).sort().map(([k, v]) => h`<span class="tag">${v} × ${k}</span>`)}</div></details>` : ""}
      ${orders.length ? h`<label class="check" style="margin:0 0 12px 17px"><input type="checkbox" data-tickall> All orders</label>${list(orders.map(o => orderRow(o,
        h`${o.needs.length ? h`<p style="margin-top:10px"><small>From the shelf: ${o.needs.map(x => `${x.qty} × ${x.name}`).join(", ")}</small></p>` : ""}${o.reasons.map(r => why(o, r))}`,
        h`<label class="check"><input type="checkbox" data-tick value="${o.id}"> Tick</label><button class="btn main" data-ship="${o.id}">Ship</button>${shopLink(o)}`)))}` : pickups.length ? "" : setupHint() || empty("Finished orders wait here until you ship them.")}
      ${pickups.length ? h`<h2 style="margin:28px 0 10px">Waiting for pickup</h2>${list(pickups.map(o => orderRow(o, o.reasons.map(r => why(o, r)), h`<button class="btn main" data-pickedup="${o.id}">Picked up</button>${shopLink(o)}`)))}` : ""}`;
  },
  async shipped() {
    const d = await api(`/api/history?${new URLSearchParams({ q: listState.q, archived: listState.archived, days: listState.days })}`);
    return { body: h`${head("Shipped", "Shipped, cancelled and set-aside orders.", h`<button class="btn" data-archive>Archive old orders</button>`)}
      <div class="row" style="margin-bottom:14px"><input class="search" type="search" data-search placeholder="Order, item, SKU or tracking number" aria-label="Search" value="${listState.q}">
      <select data-set="days" aria-label="Period" style="width:auto">${[[30, "30 days"], [90, "90 days"], [365, "A year"], [0, "All time"]].map(([v, t]) => h`<option value="${v}" ${v == listState.days ? "selected" : ""}>${t}</option>`)}</select>
      <select data-set="archived" aria-label="Archive" style="width:auto"><option value="0">Not archived</option><option value="1" ${listState.archived == 1 ? "selected" : ""}>Archived</option></select></div>
      ${d.orders.length ? h`<div class="tablewrap"><table><tr><th>Order</th><th>Items</th><th>Tracking</th><th>Closed</th></tr>${d.orders.map(o => h`<tr><td><button class="num" data-open="${o.id}">#${o.number}</button><small>${o.shop}</small></td>
        <td>${o.items.map(i => `${i.qty} × ${i.name}`).join(", ")}</td><td>${o.state === "cancelled" ? h`<span class="tag">${o.set_aside ? "Set aside" : "Cancelled"}</span>` : o.tracking ? h`${o.carrier} ${o.tracking_url ? h`<a href="${safeUrl(o.tracking_url)}" target="_blank" rel="noopener">${o.tracking}</a>` : o.tracking}` : h`<small>No tracking</small>`}</td><td>${date(o.closed_at)}</td></tr>`)}</table></div>${d.more ? h`<p class="lead">Showing the latest 50. Search to find older ones.</p>` : ""}` : empty(listState.q ? "Nothing matches." : "Nothing here yet.")}`, ready: searchable };
  },
  async products() {
    const d = await api(`/api/products?${new URLSearchParams({ q: listState.q, show: listState.show })}`);
    return { body: h`${head("Products", "What to print when each product sells. Come here once per product, or do it from an order in To do.", h`<button class="btn" data-sync="full">Refresh from shops</button>`)}
      <div class="row" style="margin-bottom:14px"><input class="search" type="search" data-search placeholder="Name, variation or SKU" aria-label="Search" value="${listState.q}">
      <select data-set="show" aria-label="Show" style="width:auto">${[["all", "All products"], ["unset", `Without a setup (${S.unset})`], ["removed", "Removed from the shop"]].map(([v, t]) => h`<option value="${v}" ${v === listState.show ? "selected" : ""}>${t}</option>`)}</select></div>
      ${d.products.length ? h`<div class="tablewrap"><table><tr><th>Product</th><th>Shop</th><th>Prints</th><th></th></tr>${d.products.map(p => h`<tr><td><div class="item">${p.image ? h`<img class="pic" src="${safeUrl(p.image)}" alt="" loading="lazy">` : ""}<div>${p.name}${p.variant ? h`, <b>${p.variant}</b>` : ""}<br><small>${p.sku}</small></div></div></td>
        <td>${p.shop}</td><td>${p.digital ? h`<span class="tag">Nothing to post</span>` : p.mode === "none" ? h`<span class="tag">Not printed</span>` : p.mode ? p.parts.map(x => h`<div>${x.qty} × ${x.name}</div>`) : p.own_files ? h`<span class="tag">Own file per order</span>` : h`<span class="tag warn">No setup</span>`}</td>
        <td class="n">${p.digital || p.own_files && !p.mode ? "" : h`<button class="btn" data-setup="${p.id}">${p.mode ? "Change" : "Set up"}</button>`}</td></tr>`)}</table></div>${d.more ? h`<p class="lead">Showing the first 50. Search to narrow it down.</p>` : ""}` : setupHint() || empty(listState.q || listState.show !== "all" ? "Nothing matches." : "Products appear here after the first contact with your shop.")}`, ready: searchable };
  },
  async parts() {
    const parts = await api("/api/parts"), live = parts.filter(p => !p.archived), old = parts.filter(p => p.archived);
    const row = p => h`<tr><td>${p.name}<br><small>${p.file_name || "No file"}${p.plate_name ? `, ${p.plate_name}` : ""} · ${p.per_plate} per plate${p.plates.good + p.plates.failed ? ` · ${p.plates.failed} of ${p.plates.good + p.plates.failed} plates failed (${Math.round(100 * p.plates.failed / (p.plates.good + p.plates.failed))}%)` : ""}<br>${onText(p)}</small></td><td class="n"><b>${p.on_shelf}</b></td><td class="n">${p.promised}</td><td class="n">${p.on_shelf - p.promised}</td><td class="n">${p.incoming}</td>
      <td>${p.missing ? h`<span class="tag bad">${p.missing} missing</span>` : p.keep_min && p.on_shelf - p.promised + p.incoming < p.keep_min ? h`<span class="tag warn">Below ${p.keep_min}</span>` : ""}</td>
      <td class="n">${p.archived ? h`<button class="btn" data-archivepart="${p.id}" data-to="">Bring back</button>` : h`<button class="btn" data-stock="${p.id}">Count</button> <button class="btn" data-restock="${p.id}">Print</button> <button class="btn" data-part="${p.id}">Edit</button>`}</td></tr>`;
    const table = rows => h`<div class="tablewrap"><table><tr><th>Part</th><th class="n">On shelf</th><th class="n">For orders</th><th class="n">Free</th><th class="n">Printing</th><th></th><th></th></tr>${rows.map(row)}</table></div>`;
    return { body: h`${head("Parts and stock", "Spare pieces from a plate land on the shelf and are used for the next order.", h`<button class="btn main" data-part="new">Add part</button>`)}
      ${live.length ? table(live) : empty("Parts appear here as you set up products.")}${old.length ? h`<details style="margin-top:18px"><summary>Archived (${old.length})</summary><br>${table(old)}</details>` : ""}`, ready: el => { el.parts = parts; } };
  },
  async filament() {
    if (!S.bambuddy.set) return setupHint();
    const d = await api("/api/filament"), grams = g => g == null ? "–" : `${Math.round(g)} g`;
    const STATE = { ok: ["good", "Enough loaded"], swap: ["warn", "Loaded spool will run out"], load: ["warn", "Not loaded"], buy: ["bad", "Not enough"], unknown: ["", "Weight not known"] };
    const spoolLink = s => s.spool_id || s.id ? h`<a href="${safeUrl(S.filaman.url)}/spools/${s.spool_id || s.id}" target="_blank" rel="noopener">${s.name}</a>` : h`${s.brand || s.type}`;
    return h`${head("Filament", "What the queue needs, and what's on your printers.", S.filaman.set ? h`<button class="btn" data-freshfilament>Read again</button>` : "")}
      ${S.filaman.set ? "" : empty("Connect FilaMan to see how many grams are left on each spool.", h`<a class="btn main" href="#settings">Open Settings</a>`)}
      ${S.filaman.error ? h`<div class="why bad" style="margin-bottom:16px"><span>${S.filaman.error}</span></div>` : ""}
      <h2 style="margin:18px 0 10px">Needed by the queue</h2>${d.needs.length ? h`<div class="tablewrap"><table><tr><th>Filament</th><th class="n">Plates</th><th class="n">Needed</th><th class="n">Loaded</th><th class="n">In stock</th></tr>${d.needs.map(r => h`<tr><td style="min-width:170px">${swatch(r.color)} ${r.name || `${r.type}, ${colorName(r.color)}`}<br><small>${r.where.join(" · ") || "Not on a printer it may use"}</small><br><span class="tag ${STATE[r.state][0]}">${STATE[r.state][1]}</span></td>
        <td class="n">${r.plates}</td><td class="n"><b>${grams(r.needs)}</b>${r.total > r.needs ? h`<br><small>${grams(r.total)} in all</small>` : ""}</td><td class="n">${grams(r.loaded)}</td><td class="n">${grams(r.stock)}</td></tr>`)}</table></div><p class="lead"><small>In stock counts every spool of that filament, loaded ones too. Plates that are printing count in full until they finish.</small></p>` : empty("Nothing is queued.")}
      <h2 style="margin:28px 0 10px">On the printers</h2><div class="tablewrap"><table><tr><th>Printer</th><th>Slot</th><th>Spool</th><th class="n">Left</th></tr>${d.printers.map(p => p.spools.length ? p.spools.map((s, i) => h`<tr><td>${i ? "" : h`<b>${p.name}</b>`}</td><td>${s.where}</td><td>${swatch(s.color)} ${spoolLink(s)}${S.filaman.set && !s.spool_id && S.filaman.ok ? h`<br><small>No spool assigned in FilaMan</small>` : ""}</td><td class="n">${s.grams != null ? grams(s.grams) : s.remain ? `${s.remain}%` : "–"}</td></tr>`) : h`<tr><td><b>${p.name}</b></td><td colspan="3"><small>${p.connected ? "Nothing loaded" : "Offline"}</small></td></tr>`)}</table></div>
      ${d.low.length ? h`<h2 style="margin:28px 0 10px">Nearly empty spools</h2><div class="tablewrap"><table>${d.low.map(s => h`<tr><td>${s.color ? swatch(s.color) : ""} ${spoolLink(s)} <small>#${s.id}</small></td><td class="n">${grams(s.grams)}</td></tr>`)}</table></div>` : ""}`;
  },
  async settings() {
    const s = await api("/api/settings");
    return { body: h`${head("Settings")}
    <form class="panel" id="f-bb"><h2>Bambuddy</h2>
      <label class="f">Address<input name="url" required value="${s.bb_url}" placeholder="http://192.168.1.20:8000"></label>
      <label class="f">API key<input name="key" type="password" autocomplete="off" placeholder="${s.bb_key_set ? "Saved. Leave empty to keep it." : "bb_…"}"><small>In Bambuddy: Settings, API Keys. It needs Read status and Queue, plus Send notifications if you want messages, and Manage library for lithophanes made to order.</small></label>
      <p class="err">${S.bambuddy.error}</p><div class="row"><button class="btn main" type="submit">Save and test</button></div></form>
    <form class="panel" id="f-fm"><h2>FilaMan <small>optional</small></h2><p>Shows how much filament is left on each spool, and warns when the queue needs more than you have. Farmhand only reads from FilaMan.</p>
      <label class="f">Address<input name="url" value="${s.fm_url}" placeholder="http://192.168.1.20:8000"><small>Empty to disconnect</small></label>
      <label class="f">API key<input name="key" type="password" autocomplete="off" placeholder="${s.fm_key_set ? "Saved. Leave empty to keep it." : "uak.…"}"><small>In FilaMan: Settings, API Keys.</small></label>
      <div data-fmprinters></div>
      <p class="err">${S.filaman.error}</p><div class="row"><button class="btn ${s.fm_url ? "" : "main"}" type="submit">Save and test</button></div></form>
    <section class="panel"><h2>WooCommerce shops</h2>
      ${s.shops.map(x => h`<div class="row" style="justify-content:space-between"><div><b>${x.name}</b> ${x.enabled ? "" : h`<span class="tag">Off</span>`}<br><small>${x.url}${x.last_ok ? ` · last contact ${stamp(x.last_ok)}` : ""}</small>${x.load.requests ? h`<br><small>Last hour: ${n(x.load.requests, "request")}, answered in ${x.load.average} s on average, ${x.load.slowest} s at most</small>` : ""}${x.last_error ? h`<p class="err">${x.last_error}</p>` : ""}</div><button class="btn" data-shop="${x.id}">Edit</button></div>`)}
      <div class="row"><button class="btn ${s.shops.length ? "" : "main"}" data-shop="new">Add shop</button></div></section>
    <form class="panel" id="f-gen"><h2>Orders</h2>
      <label class="check"><input type="checkbox" name="auto_send" ${s.auto_send ? "checked" : ""}><span>Send paid orders automatically<small>Off: each order waits in To do until you press Send. Leave it off until your products are set up and a few orders went through.</small></span></label>
      <label class="check"><input type="checkbox" name="ask_at_send" ${s.ask_at_send ? "checked" : ""}><span>Ask for the printer and filament whenever I send an order<small>Orders sent automatically use what their parts are set to.</small></span></label>
      <label class="check"><input type="checkbox" name="manual_start" ${s.manual_start ? "checked" : ""}><span>Start each print by hand in Bambuddy<small>Off: Bambuddy starts prints as soon as a printer is free.</small></span></label>
      <label class="f">Minutes between checks for new orders<input name="poll_minutes" type="number" min="1" max="60" value="${s.poll_minutes}" style="max-width:110px"><small>Higher is easier on the shop. After an error Farmhand waits longer by itself.</small></label>
      <label class="f">Working days to ship<input name="handling_days" type="number" min="0" max="60" value="${s.handling_days}" style="max-width:110px"><small>Sets the ship-by date of new orders. 0 for none.</small></label>
      <h2>Messages</h2>
      <label class="check"><input type="checkbox" name="notify_todo" ${s.notify_todo ? "checked" : ""}><span>An order needs a decision</span></label>
      <label class="check"><input type="checkbox" name="notify_new" ${s.notify_new ? "checked" : ""}><span>A new order came in</span></label>
      <label class="check"><input type="checkbox" name="notify_pack" ${s.notify_pack ? "checked" : ""}><span>Orders are ready to pack, once a day</span></label>
      <label class="check"><input type="checkbox" name="notify_down" ${s.notify_down ? "checked" : ""}><span>A shop can't be reached for 15 minutes</span></label>
      <label class="check"><input type="checkbox" name="notify_filament" ${s.notify_filament ? "checked" : ""}><span>The queue needs more filament than FilaMan has</span></label>
      <label class="check"><input type="checkbox" name="badge" ${s.badge ? "checked" : ""}><span>Show the To do count on Bambuddy's sidebar link</span></label>
      <label class="f">Address of Farmhand<input name="public_url" value="${s.public_url}" placeholder="${location.origin}"><small>Used in messages and for the sidebar count. It must match the link you add in Bambuddy.</small></label>
      <label class="f">Other addresses you open Bambuddy at<input name="frame_urls" value="${s.frame_urls.join(", ")}" placeholder="https://print.example.com"><small>Needed for the sidebar if you open Bambuddy at another address than the one at the top of this page. Separate several with commas.</small></label>
      <div class="row"><button class="btn" type="button" data-notifytest>Send a test message</button></div>
      <h2>Pack list</h2><div class="two"><label class="f">Business name<input name="biz_name" value="${s.biz_name}"></label><label class="f">Second line<input name="biz_line" value="${s.biz_line}" placeholder="Website, contact"></label></div>
      <h2>Carriers</h2><label class="f">One per line: name, then the tracking address with {n} for the number<textarea name="carriers" rows="8" spellcheck="false">${s.carriers.map(c => `${c.name} | ${c.url}`).join("\n")}</textarea></label>
      <p class="err"></p><div class="row"><button class="btn main" type="submit">Save</button></div></form>
    <form class="panel" id="f-pw"><h2>Password</h2><div class="two"><label class="f">Current<input name="current" type="password" required autocomplete="current-password"></label><label class="f">New<input name="password" type="password" minlength="10" required autocomplete="new-password"></label></div>
      <p class="err"></p><div class="row"><button class="btn" type="submit">Change password</button><button class="btn" type="button" data-logout>Sign out</button></div></form>`,
    ready(el) {
      el.shops = s.shops;
      onSubmit($("#f-bb"), f => api("/api/bambuddy", "PUT", Object.fromEntries(f)), r => `Connected: ${n(r.printers, "printer")}, ${n(r.files, "sliced file")}.`);
      onSubmit($("#f-fm"), f => api("/api/filaman", "PUT", Object.fromEntries(f)), r => r.off ? "FilaMan disconnected." : `Connected: ${n(r.spools, "spool")}, ${n(r.printers, "printer")}.`);
      if (s.fm_url) api("/api/filaman/printers").then(d => {
        const box = $("[data-fmprinters]"); if (!box || !d.theirs.length) return;
        box.innerHTML = put(h`<b>Printers</b><br><small>Matched by name. Change one if FilaMan calls it something else.</small><div class="stack" style="gap:8px;margin-top:8px">${d.theirs.map(p => h`<label class="two" style="align-items:center"><span>${p.name}</span><select data-fmp="${p.id}"><option value="">Not in Bambuddy</option>${d.ours.map(o => h`<option value="${o.id}" ${o.id === p.is ? "selected" : ""}>${o.name}</option>`)}</select></label>`)}</div>`);
        box.addEventListener("change", () => api("/api/filaman/printers", "PUT", { printers: Object.fromEntries($$("[data-fmp]", box).map(x => [x.dataset.fmp, Number(x.value) || null])) }).then(() => toast("Saved."), e => toast(e.message)));
      }, () => { });
      onSubmit($("#f-pw"), async f => keepSession((await api("/api/password", "POST", { ...Object.fromEntries(f), framed })).session), "Password changed.");
      onSubmit($("#f-gen"), f => {
        const body = { poll_minutes: Number(f.get("poll_minutes")), handling_days: Number(f.get("handling_days")), public_url: f.get("public_url").trim(), biz_name: f.get("biz_name"), biz_line: f.get("biz_line"), frame_urls: f.get("frame_urls").split(",") };
        for (const k of ["auto_send", "ask_at_send", "manual_start", "notify_todo", "notify_new", "notify_pack", "notify_down", "notify_filament", "badge"]) body[k] = f.has(k);
        body.carriers = f.get("carriers").split("\n").filter(l => l.trim()).map(l => { const i = l.indexOf("|"); return i < 0 ? { name: l.trim(), url: "" } : { name: l.slice(0, i).trim(), url: l.slice(i + 1).trim() }; });
        return api("/api/settings", "PUT", body);
      }, "Saved.");
    } };
  },
};
function searchable(el) {
  let t; const box = $("[data-search]", el);
  if (listState.focus) { box.focus(); box.setSelectionRange(box.value.length, box.value.length); }
  listState.focus = false;
  box.addEventListener("input", () => { clearTimeout(t); t = setTimeout(() => { listState.q = box.value; listState.focus = true; refresh(true); }, 300); });
}

// ---- dialogs ------------------------------------------------------------------------
async function openOrder(id) {
  const o = await api(`/api/orders/${id}`);
  openDialog(h`<div class="dlg"><div class="row" style="justify-content:space-between"><h2>#${o.number}</h2><small>${o.shop} · ${date(o.placed_at)} · ${money(o)}</small></div>
    <p>${[dueText(o), o.country, o.shipping].filter(Boolean).join(" · ")}</p>
    <div data-order="${o.id}">${o.items.map(i => itemRow(o, i))}${o.reasons.map(r => why(o, r))}</div>
    ${o.batches.length ? h`<div>${o.batches.map(run)}</div>` : ""}
    ${o.tracking ? h`<p>${o.carrier} ${o.tracking_url ? h`<a href="${safeUrl(o.tracking_url)}" target="_blank" rel="noopener">${o.tracking}</a>` : o.tracking}</p>` : ""}
    <div><h3>History</h3><ul class="events">${o.events.map(e => h`<li><time>${stamp(e.at)}</time><span>${e.text}</span></li>`)}</ul></div>
    <footer>${["todo", "production", "pack"].includes(o.state) ? h`<button class="btn" data-aside="${o.id}">Set aside</button>` : ""}${o.state === "cancelled" ? h`<button class="btn" data-back="${o.id}">Bring back</button>` : ""}${shopLink(o)}${o.state === "pack" ? h`<button class="btn main" data-ship="${o.id}">Ship</button>` : ""}<button class="btn" data-close>Close</button></footer></div>`);
}
/** The shop saved the change but crashed afterwards: the parcel is fine, the shop isn't. */
const shopTrouble = list => openDialog(h`<div class="dlg"><h2>Shipped, but your shop has a problem</h2>${[...new Set(list)].map(w => h`<p>${w}</p>`)}
  <p>Nothing needs doing in Farmhand. Something in the shop crashed after saving, usually another plugin or an email, so check that the buyer got the emails. The cause is in WooCommerce, Status, Logs, in the file that starts with “fatal-errors”.</p>
  <footer><button class="btn main" data-close>Close</button></footer></div>`);
const warned = [];
function shipDialog(ids) {
  const orders = ids.map(id => S.orders.find(o => o.id === id)).filter(o => o?.state === "pack");
  if (!orders.length) return toast("Tick the orders you're shipping first.");
  let last = ""; try { last = localStorage.getItem("carrier") || ""; } catch { }
  openDialog(h`<form class="dlg"><h2>Ship ${n(orders.length, "order")}</h2>
    <label class="f">Carrier<select name="carrier">${S.carriers.map(c => h`<option ${c === last ? "selected" : ""}>${c}</option>`)}<option value="" ${last === "-" ? "selected" : ""}>None, or collected by the buyer</option></select></label>
    ${orders.map(o => h`<label class="f">Tracking number for #${o.number}<input name="t${o.id}" autocomplete="off" maxlength="100"><small>${[o.items.map(i => `${i.qty} × ${i.name}`).join(", "), o.country].filter(Boolean).join(" · ")}</small></label>`)}
    <label class="check"><input type="checkbox" name="notify" checked><span>Email the tracking number to the buyer<small>WooCommerce also sends its own “order complete” email if that's switched on in the shop.</small></span></label>
    <p class="err"></p><footer><button class="btn" type="button" data-close>Cancel</button><button class="btn main" type="submit">Mark as shipped</button></footer></form>`);
  $("input", dlg).focus();
  const form = $("form", dlg);
  onSubmit(form, async f => {
    const carrier = f.get("carrier"); try { localStorage.setItem("carrier", carrier || "-"); } catch { }
    const failed = [];
    warned.length = 0;
    for (const o of orders) {
      const field = form.elements[`t${o.id}`];
      if (field.dataset.done) continue;
      try { const r = await api(`/api/orders/${o.id}/ship`, "POST", { carrier, tracking: f.get(`t${o.id}`), notify: f.has("notify") }); warned.push(...r.warnings.map(w => `#${o.number}: ${w}`)); field.dataset.done = 1; field.readOnly = true; }
      catch (e) { failed.push(`#${o.number}: ${e.message}`); }
    }
    if (failed.length) throw new Error(failed.join(" "));
  }, () => { if (warned.length) setTimeout(() => shopTrouble(warned)); return `${n(orders.length, "order")} shipped.`; });
}
/** What a product prints. */
async function setupDialog(id) {
  const [p, parts] = await Promise.all([api(`/api/products/${id}`), api("/api/parts")]);
  const st = { mode: p.mode || "print", ignore: !!p.ignore_options, rows: p.parts.map(x => ({ ...x })) };
  if (!st.rows.length) st.rows.push({ part_id: "", qty: 1 });
  const keep = () => { const f = $("form", dlg); if (!f) return; st.mode = f.elements.mode.value; st.ignore = f.elements.ignore.checked; st.rows.forEach((r, i) => { r.part_id = Number(f.elements[`p${i}`].value) || ""; r.qty = Number(f.elements[`q${i}`].value) || 1; }); };
  const draw = () => {
    openDialog(h`<form class="dlg"><div><h2>${p.name}${p.variant ? `, ${p.variant}` : ""}</h2><small>${[p.sku, p.shop].filter(Boolean).join(" · ")}</small></div>
      ${p.twin && !p.mode ? h`<div class="why calm"><span>${p.twin.shop} has the same SKU set up already.</span><button class="btn" type="button" data-twin>Use that setup</button></div>` : ""}
      <label class="check"><input type="radio" name="mode" value="print" ${st.mode === "print" ? "checked" : ""}><span>Printed<small>One unit of the product is made of:</small></span></label>
      <div class="stack" ${st.mode === "print" ? "" : "hidden"} data-parts>${st.rows.map((r, i) => h`<div class="partrow"><label class="f">Pieces<input type="number" name="q${i}" min="1" max="999" value="${r.qty}"></label>
        <label class="f">Part<select name="p${i}"><option value="">Choose a part</option>${parts.filter(x => !x.archived || x.id === r.part_id).map(x => h`<option value="${x.id}" ${x.id === r.part_id ? "selected" : ""}>${x.name} (${x.per_plate} per plate)</option>`)}</select></label>
        <div class="row"><button class="btn" type="button" data-newpart="${i}">New part</button>${st.rows.length > 1 ? h`<button class="btn" type="button" data-droprow="${i}">Remove</button>` : ""}</div></div>`)}
        <div><button class="btn link" type="button" data-addrow>Add another part</button></div></div>
      <label class="check"><input type="radio" name="mode" value="none" ${st.mode === "none" ? "checked" : ""}><span>Not printed<small>Bought in, posted gift cards, stickers. It only appears on the pack list.</small></span></label>
      <label class="check"><input type="checkbox" name="ignore" ${st.ignore ? "checked" : ""}><span>Buyer options need no check<small>Otherwise an order with extra details, such as a name to print, stops in To do.</small></span></label>
      <p class="err"></p><footer><button class="btn" type="button" data-close>Cancel</button><button class="btn main" type="submit">Save</button></footer></form>`);
    const f = $("form", dlg);
    $$("[name=mode]", f).forEach(x => x.addEventListener("change", () => { $("[data-parts]", f).hidden = x.value !== "print"; }));
    f.addEventListener("click", async e => {
      const b = e.target.closest("button"); if (!b) return;
      if ("addrow" in b.dataset) { keep(); st.rows.push({ part_id: "", qty: 1 }); draw(); }
      if ("droprow" in b.dataset) { keep(); st.rows.splice(b.dataset.droprow, 1); draw(); }
      if ("twin" in b.dataset) { keep(); st.mode = p.twin.mode; if (p.twin.parts.length) st.rows = p.twin.parts; draw(); }
      if ("newpart" in b.dataset) { keep(); partDialog(null, { name: [p.name, p.variant].filter(Boolean).join(" "), sku: p.sku }, part => { if (part) { parts.push(part); st.rows[b.dataset.newpart].part_id = part.id; } draw(); }); }
    });
    onSubmit(f, () => { keep(); return api(`/api/products/${id}`, "PUT", { mode: st.mode, ignore_options: st.ignore, parts: st.mode === "print" ? st.rows.filter(r => r.part_id) : [] }); }, "Saved. Orders waiting for it move on.");
  };
  draw();
}
/** A rough name, so a colour isn't told by its swatch alone. */
const NAMED = { black: "000000", "dark grey": "4d4d4d", grey: "8c8c8c", "light grey": "c8c8c8", white: "ffffff", red: "c81e1e", "dark red": "7a1420", orange: "f07020", yellow: "f5d020", beige: "e8d8b8", brown: "7a4a28", green: "2e9e40", "dark green": "1f5030", "light green": "90d870", teal: "159090", "light blue": "78c0f0", blue: "2050d0", navy: "182850", purple: "7030a0", pink: "f080b0", magenta: "d02090", gold: "c89838" };
const rgb = c => [0, 2, 4].map(i => parseInt(c.replace("#", "").slice(i, i + 2), 16) || 0);
const colorName = c => {
  if (/^#?[0-9a-f]{6}00$/i.test(c)) return "clear";
  const a = rgb(c), far = b => { const m = (a[0] + b[0]) / 2; return (2 + m / 256) * (a[0] - b[0]) ** 2 + 4 * (a[1] - b[1]) ** 2 + (2 + (255 - m) / 256) * (a[2] - b[2]) ** 2; };
  return Object.entries(NAMED).sort((x, y) => far(rgb(x[1])) - far(rgb(y[1])))[0][0];
};
const swatch = c => h`<i class="swatch" style="background:#${c.replace(/[^0-9a-f]/gi, "").slice(0, 8)}"></i>`;
const sameColor = (a, b) => a.replace("#", "").slice(0, 6).toLowerCase() === b.replace("#", "").slice(0, 6).toLowerCase();
const sameSpool = (a, b) => a.type.toUpperCase() === b.type.toUpperCase() && sameColor(a.color, b.color) && (!a.tray_info_idx || !b.tray_info_idx || a.tray_info_idx === b.tray_info_idx);

/** Printer and filament fields, drawn from what's loaded now. Changes `v`: target_model, printer_id, printer_name, colors. */
function picker(key, v, ctx) {
  const choices = {};
  const targets = () => ctx().printers.filter(p => v.printer_id ? p.id === v.printer_id : p.model === v.target_model);
  const spoolsFor = c => {
    const spools = [];
    for (const p of targets()) for (const s of p.spools) {
      if (s.type.toUpperCase() !== c.type.toUpperCase()) continue;
      let entry = spools.find(x => sameSpool(x, s));
      if (!entry) spools.push(entry = { ...s, places: [], most: s.grams });
      else if (entry.most != null) entry.most = s.grams == null ? null : Math.max(entry.most, s.grams);
      entry.places.push(`${v.printer_id ? "" : `${p.name}, `}${s.where}${s.grams != null ? ` (${Math.round(s.grams)} g left)` : s.remain ? ` (${s.remain}% left)` : ""}`);
      if (s.name) entry.name ||= s.name;
    }
    return spools;
  };
  const filament = c => {
    // Bambuddy treats the two differently: a job for a model waits by itself, one for a fixed printer gets staged.
    const waits = v.printer_id ? "If it isn't loaded, Bambuddy holds the print. Load it, then press Start there." : "The print waits until a printer has it loaded.";
    const chosen = v.colors.find(x => x.slot_id === c.slot_id), list = choices[c.slot_id] = spoolsFor(c), hit = chosen ? list.findIndex(s => sameSpool(s, chosen)) : -1;
    const own = chosen && hit < 0 && !chosen.color_name, away = chosen && hit < 0 && chosen.color_name, sliced = list.some(s => sameColor(s.color, c.color || "#ffffff"));
    const row = (value, on, color, title, note) => h`<label class="spool"><input type="radio" name="fil_${key}_${c.slot_id}" value="${value}" ${on ? "checked" : ""}>${color && swatch(color)}<span>${title}<small>${note}</small></span></label>`;
    return h`<fieldset data-slot="${c.slot_id}" data-type="${c.type}"><legend>${ctx().filaments.length > 1 ? `Filament ${c.slot_id}, ${c.type}` : `Filament, ${c.type}`}</legend>
      ${row("", !chosen, c.color || "#ffffff", `As sliced, ${colorName(c.color || "#ffffff")}`, targets().some(p => p.connected) && !sliced ? "Not loaded now. Bambuddy would use the nearest colour of this material." : "Bambuddy picks the best match when it prints")}
      ${list.map((s, i) => row(i, i === hit, s.color, s.name ? (s.name.toLowerCase().includes(colorName(s.color)) ? s.name : `${s.name}, ${colorName(s.color)}`) : `${s.brand || s.type}, ${colorName(s.color)}`, h`${s.places.join(" · ")}${s.most != null && c.used_grams > s.most ? h`<br><span class="err">Not enough for one plate, which needs ${Math.round(c.used_grams)} g.</span>` : ""}`))}
      ${away ? row("keep", true, chosen.color, chosen.color_name, `Not loaded now. ${waits}`) : ""}
      <div class="row">${row("own", own, null, "Another colour", waits)}<input type="color" aria-label="Another colour" value="${(own ? chosen.color : c.color || "#ffffff").slice(0, 7)}"></div></fieldset>`;
  };
  return {
    printer() {
      const { printers, sliced } = ctx(), models = [...new Set([...printers.map(x => x.model), v.target_model].filter(Boolean))];
      const other = m => sliced && m && m !== sliced ? `, but sliced for ${sliced}` : "";
      return h`<label class="f">Printer<select name="target_${key}">${v.target_model || v.printer_id ? "" : h`<option value="">Choose a printer</option>`}${models.map(m => h`<option value="m:${m}" ${v.target_model === m ? "selected" : ""}>Any ${m}${other(m)}</option>`)}${printers.map(x => h`<option value="p:${x.id}" ${v.printer_id === x.id ? "selected" : ""}>${x.name}${x.connected ? "" : " (offline)"}${other(x.model)}</option>`)}</select></label>`;
    },
    filaments() {
      const offline = targets().filter(p => !p.connected).map(p => p.name), all = ctx().filaments;
      return all.length ? h`<div class="stack" style="gap:12px" data-fil="${key}">${all.map(filament)}
        <div class="row"><small style="flex:1 1 260px">Shows what's loaded now, in the material the file was sliced for. At print time Bambuddy finds the spool itself, also if it moved to another slot.${offline.length ? ` No answer from: ${offline.join(", ")}.` : ""}</small><button class="btn" type="button" data-reread>Read printers again</button></div></div>` : "";
    },
    keep(form) {
      const t = form.elements[`target_${key}`].value; v.printer_id = t.startsWith("p:") ? Number(t.slice(2)) : null; v.target_model = t.startsWith("m:") ? t.slice(2) : null;
      v.printer_name = ctx().printers.find(p => p.id === v.printer_id)?.name || null;
      if (!$(`[data-fil="${key}"]`, form)) return;
      v.colors = $$(`[data-fil="${key}"] [data-slot]`, form).map(x => {
        const slot = Number(x.dataset.slot), to = $("input[type=radio]:checked", x)?.value, old = v.colors.find(c => c.slot_id === slot);
        if (to === "keep") return old;
        if (to === "own") return { slot_id: slot, type: x.dataset.type, color: $("input[type=color]", x).value };
        const s = choices[slot]?.[to];
        return s && { slot_id: slot, type: s.type, color: s.color, tray_info_idx: s.tray_info_idx, color_name: `${s.brand || s.type}, ${colorName(s.color)}` };
      }).filter(Boolean);
    },
    wire(form, redraw, reread) {
      form.elements[`target_${key}`].addEventListener("change", () => { redraw(); $(`[name=target_${key}]`, dlg).focus(); });
      const area = $(`[data-fil="${key}"]`, form); if (!area) return;
      $$("input[type=color]", area).forEach(x => x.addEventListener("input", () => { $("input[value=own]", x.closest("[data-slot]")).checked = true; }));
      $("[data-reread]", area).addEventListener("click", async e => { e.target.disabled = true; try { await reread(); } catch (x) { e.target.disabled = false; $(".err", form).textContent = x.message; } });
    },
  };
}
const targetOf = v => ({ target_model: v.target_model, printer_id: v.printer_id, printer_name: v.printer_name, colors: v.colors });
const onText = b => h`${b.printer_id ? b.printer_name || `Printer ${b.printer_id}` : `Any ${b.target_model}`}${(b.colors || []).map(c => h` · ${swatch(c.color)}${c.color_name || `${c.type}, ${colorName(c.color)}`}`)}`;
const filamentKey = colors => JSON.stringify(colors.map(c => [c.slot_id, c.type.toUpperCase(), c.color.replace("#", "").slice(0, 6).toLowerCase(), c.tray_info_idx || ""]).sort());

/** Printer and filament for this print only. `items` are parts with a count and a text; `send` gets the choices. */
async function chooseDialog({ title, items, extra, note, submit, send, done }) {
  openDialog(h`<div class="dlg"><p>Reading Bambuddy's printers…</p></div>`);
  let files, printers, plates;
  try {
    [files, printers, plates] = await Promise.all([api("/api/bambuddy/files"), api("/api/bambuddy/printers"),
      Promise.all(items.map(p => p.file_id ? api(`/api/bambuddy/files/${p.file_id}/plates`).catch(() => []) : []))]);
  } catch (e) { openDialog(h`<div class="dlg"><p class="err">${e.message}</p><footer><button class="btn" data-close>Close</button></footer></div>`); return; }
  const rows = items.map((p, i) => {
    const plate = plates[i].find(x => x.index === p.plate_id) || plates[i][0];
    return { p, pick: picker(String(p.id), p, () => ({ printers, filaments: plate?.filaments || [], sliced: files.find(f => f.id === p.file_id)?.sliced_for_model })) };
  });
  let values = {};
  const keep = () => { const f = $("form", dlg); rows.forEach(r => { r.pick.keep(f); r.p.fresh = !!f.elements[`fresh_${r.p.id}`]?.checked; }); $$("[data-extra] input", f).forEach(x => { values[x.name] = x.value; }); };
  const draw = () => {
    const scroll = dlg.scrollTop;
    openDialog(h`<form class="dlg"><h2>${title}</h2>${extra ? h`<div data-extra>${extra(values)}</div>` : ""}
      ${rows.map(({ p, pick }) => h`<section class="stack" style="gap:12px">${items.length > 1 || p.pieces ? h`<h3>${p.pieces ? `${p.pieces} × ` : ""}${p.name}</h3>` : ""}${pick.printer()}${pick.filaments()}<small data-note="${p.id}"></small>${p.free ? h`<label class="check" data-fresh><input type="checkbox" name="fresh_${p.id}" ${p.fresh ? "checked" : ""}><span>Print it all new, only for this order</span></label>` : ""}</section>`)}
      <p class="err"></p><footer><button class="btn" type="button" data-close>Cancel</button><button class="btn main" type="submit">${submit}</button></footer></form>`);
    dlg.scrollTop = scroll;
    const f = $("form", dlg), notes = () => { keep(); rows.forEach(r => { const other = filamentKey(r.p.colors) !== filamentKey(r.p.usual_colors), box = f.elements[`fresh_${r.p.id}`]; if (box) box.closest("label").hidden = other; $(`[data-note="${r.p.id}"]`, f).textContent = note(r.p, other); }); };
    rows.forEach(r => r.pick.wire(f, () => { keep(); draw(); }, async () => { keep(); printers = await api("/api/bambuddy/printers"); draw(); }));
    f.addEventListener("change", notes); notes();
    onSubmit(f, () => { keep(); return send(rows.map(r => ({ part_id: r.p.id, fresh: !!r.p.fresh, ...targetOf(r.p) })), values); }, done);
  };
  draw();
}
async function chooseForOrder(id) {
  const o = S.orders.find(x => x.id == id) || await api(`/api/orders/${id}`), items = await api(`/api/orders/${id}/parts`), fresh = o.state === "todo";
  if (!items.length) { await api(`/api/orders/${id}/${fresh ? "send" : "print-missing"}`, "POST"); dlg.close(); toast("Nothing to print for this order."); return refresh(true); }
  await chooseDialog({
    title: fresh ? `Send #${o.number}` : `Print what's missing for #${o.number}`, items, submit: fresh ? "Send to production" : "Print",
    note: (p, other) => other ? "Another filament than usual: printed for this order only, and kept apart from the stock. Spare pieces are yours to count in or not." : p.fresh ? "Printed for this order only. Spare pieces are yours to count in or not." : p.free >= p.pieces ? "Nothing new is printed: enough is on the shelf or in the queue already." : p.free ? `${p.free} on the shelf or in the queue already ${p.free === 1 ? "is" : "are"} used first. Only the rest is printed.` : "",
    send: choices => api(`/api/orders/${id}/${fresh ? "send" : "print-missing"}`, "POST", { choices }), done: fresh ? "Sent to production." : r => `${n(r.plates, "plate")} queued.`,
  });
}

/** A plate in Bambuddy's library, the printer and the filament. `back` returns to the product setup. */
async function partDialog(part, hint, back, copy) {
  openDialog(h`<div class="dlg"><p>Reading Bambuddy's library and printers…</p></div>`);
  let files, printers;
  try { [files, printers] = await Promise.all([api("/api/bambuddy/files"), api("/api/bambuddy/printers")]); }
  catch (e) { openDialog(h`<div class="dlg"><p class="err">${e.message}</p><footer><button class="btn" data-close>Close</button></footer></div>`); if (back) $("[data-close]", dlg).addEventListener("click", ev => { ev.stopPropagation(); back(); }); return; }
  const stem = f => f.filename.replace(/(\.gcode)?\.3mf$|\.gcode$/i, "").toLowerCase();
  const v = part || copy ? { ...(part || copy) } : { name: hint?.name || "", file_id: hint?.sku ? files.find(f => stem(f) === hint.sku.toLowerCase())?.id : null, per_plate: 1, plate_id: null, target_model: null, printer_id: null, colors: [], keep_min: 0 };
  const suggested = !part && !copy && v.file_id; let plateList = [], filter = "";
  const loadPlates = async () => {
    plateList = v.file_id ? await api(`/api/bambuddy/files/${v.file_id}/plates`).catch(e => { toast(e.message); return []; }) : [];
    if (plateList.length && !plateList.some(x => x.index === v.plate_id)) v.plate_id = plateList[0].index;
    if (!plateList.length) v.plate_id = null;
  };
  const pick = picker("part", v, () => ({ printers, filaments: plateList.find(x => x.index === v.plate_id)?.filaments || [], sliced: files.find(f => f.id === v.file_id)?.sliced_for_model }));
  const keep = () => {
    const f = $("form", dlg); if (!f) return; const e = f.elements;
    v.name = e.name.value; v.per_plate = Number(e.per_plate.value) || 1; v.keep_min = Number(e.keep_min.value) || 0;
    pick.keep(f);
  };
  const draw = () => {
    const file = files.find(f => f.id === v.file_id), plate = plateList.find(x => x.index === v.plate_id);
    if (!v.printer_id && !v.target_model && file) v.target_model = file.sliced_for_model;
    const shown = files.filter(f => f.id === v.file_id || f.filename.toLowerCase().includes(filter.toLowerCase())).slice(0, 200);
    const scroll = dlg.scrollTop;
    openDialog(h`<form class="dlg"><h2>${part ? "Edit part" : "New part"}</h2>
      <label class="f">Name<input name="name" required maxlength="120" value="${v.name}"></label>
      <div class="stack" style="gap:6px"><label class="f">Sliced file in Bambuddy${files.length > 12 ? h`<input type="search" data-filter placeholder="Filter ${files.length} files" value="${filter}">` : ""}<select name="file"><option value="">Choose a file</option>${shown.map(f => h`<option value="${f.id}" ${f.id === v.file_id ? "selected" : ""}>${f.filename}</option>`)}</select></label>
        ${suggested && v.file_id === suggested ? h`<small>Suggested because its name matches the SKU.</small>` : ""}${files.length ? "" : h`<small>Bambuddy's library has no sliced files (.gcode.3mf) yet. Upload one there first.</small>`}</div>
      ${plateList.length > 1 || plate?.has_thumbnail ? h`<div class="thumbs">${plateList.map(x => h`<button type="button" class="thumb" data-plate="${x.index}" aria-pressed="${x.index === v.plate_id}">${x.has_thumbnail ? h`<img data-src="/api/bambuddy/files/${v.file_id}/thumb/${x.index}" alt="">` : ""}${x.name || "Plate"} <small>(${x.index})</small></button>`)}</div>` : ""}
      ${plate ? h`<small>${[hours(plate.print_time_seconds), plate.filament_used_grams && `${plate.filament_used_grams} g`, plate.object_count && `${n(plate.object_count, "object")} on the plate`].filter(Boolean).join(" · ")}</small>` : ""}
      <div class="two"><label class="f">Good pieces per plate<input name="per_plate" type="number" min="1" max="999" required value="${v.per_plate}"></label>
      ${pick.printer()}</div>
      ${pick.filaments()}
      <label class="f">Mark as low below<input name="keep_min" type="number" min="0" max="9999" value="${v.keep_min}" style="max-width:110px"><small>Free pieces, including those printing. 0 for never.</small></label>
      <p class="err"></p><footer>${part && !part.used_by ? h`<button class="btn" type="button" data-archivepart="${part.id}" data-to="1">Archive</button>` : ""}${part ? h`<button class="btn" type="button" data-copy>Copy for another colour</button>` : ""}<button class="btn" type="button" data-cancel>Cancel</button><button class="btn main" type="submit">Save part</button></footer></form>`);
    dlg.scrollTop = scroll;
    const f = $("form", dlg); loadPictures(f);
    f.elements.file.addEventListener("change", async e => { keep(); v.file_id = Number(e.target.value) || null; v.plate_id = null; v.colors = []; v.target_model = v.printer_id = null; await loadPlates(); if (plateList.length === 1 && plateList[0].object_count > 1) v.per_plate = plateList[0].object_count; draw(); });
    pick.wire(f, () => { keep(); draw(); }, async () => { keep(); printers = await api("/api/bambuddy/printers"); draw(); });
    $("[data-filter]", f)?.addEventListener("change", e => { keep(); filter = e.target.value; draw(); });
    f.addEventListener("click", async e => {
      const b = e.target.closest("button"); if (!b) return;
      if (b.dataset.plate) { keep(); v.plate_id = Number(b.dataset.plate); v.colors = []; draw(); }
      if ("cancel" in b.dataset) back ? back() : dlg.close();
      if ("copy" in b.dataset) { keep(); partDialog(null, null, null, { ...v, id: undefined, name: `${v.name} copy`.slice(0, 120) }); }
    });
    f.addEventListener("submit", async e => {
      e.preventDefault(); keep(); const err = $(".err", f); err.textContent = "";
      const file = files.find(x => x.id === v.file_id), plate = plateList.find(x => x.index === v.plate_id);
      if (!file) { err.textContent = "Choose a file."; return; }
      const body = { name: v.name, file_id: file.id, file_name: file.filename, plate_id: plateList.length ? v.plate_id : null, plate_name: plateList.length > 1 ? plate?.name || `Plate ${v.plate_id}` : null, per_plate: v.per_plate, target_model: v.target_model, printer_id: v.printer_id, printer_name: v.printer_name, colors: v.colors, keep_min: v.keep_min, print_seconds: plate?.print_time_seconds || file.print_time_seconds, grams: plate?.filament_used_grams || file.filament_used_grams };
      try { const saved = await api(part ? `/api/parts/${part.id}` : "/api/parts", part ? "PUT" : "POST", body); if (back) back(saved); else { dlg.close(); toast("Saved. It applies to plates queued from now on."); refresh(true); } } catch (x) { err.textContent = x.message; }
    });
  };
  await loadPlates(); draw();
}
async function stockDialog(p) {
  const entries = await api(`/api/parts/${p.id}/log`);
  openDialog(h`<form class="dlg"><div><h2>${p.name}</h2><p>${p.on_shelf} on the shelf, ${p.promised} of them for orders.</p></div>
    <label class="f">How many are really there?<input name="count" type="number" min="0" max="99999" required value="${p.on_shelf}" style="max-width:140px"><small>Take out bad pieces here too. Orders that then lack pieces go to To do.</small></label>
    <label class="f">Reason<input name="reason" maxlength="120" placeholder="Counted by hand"></label><p class="err"></p>
    ${entries.length ? h`<div><h3>History</h3><ul class="events">${entries.slice(0, 30).map(e => h`<li><time>${stamp(e.at)}</time><span>${e.delta > 0 ? "+" : "−"}${Math.abs(e.delta)}, then ${e.balance}. ${e.reason}</span></li>`)}</ul></div>` : ""}
    <footer><button class="btn" type="button" data-close>Cancel</button><button class="btn main" type="submit">Save count</button></footer></form>`);
  onSubmit($("form", dlg), f => api(`/api/parts/${p.id}/stock`, "POST", { change: Number(f.get("count")) - p.on_shelf, reason: f.get("reason") }), "Count saved.");
}
function restockDialog(p) {
  return chooseDialog({
    title: `Print ${p.name} for the shelf`, items: [{ ...p, colors: [...p.colors], usual_colors: p.colors }], submit: "Queue in Bambuddy", done: "Queued.",
    extra: v => h`<label class="f">Plates<input name="plates" type="number" min="1" max="99" value="${v.plates || 1}" required style="max-width:110px"><small>${n(p.per_plate, "piece")} per plate${p.print_seconds ? `, ${hours(p.print_seconds)} each` : ""}. You count the good ones in from To do afterwards.</small></label>`,
    note: (_, other) => other ? "Another filament than usual. Once counted in, these pieces are mixed with the part's other stock. For a colour you sell separately, use Edit, then Copy for another colour." : "",
    send: ([c], v) => api(`/api/parts/${p.id}/restock`, "POST", { plates: Number(v.plates), choice: targetOf(c) }),
  });
}
function shopDialog(s) {
  openDialog(h`<form class="dlg"><h2>${s ? s.name : "Add a WooCommerce shop"}</h2>
    ${s ? "" : h`<ol class="steps"><li>In WordPress, open WooCommerce, Settings, Advanced, REST API.</li><li>Add a key with Read/Write permission.</li><li>Paste the key and secret here.</li></ol>`}
    <div class="two"><label class="f">Name<input name="name" required maxlength="80" value="${s?.name}"></label><label class="f">Shop address<input name="url" required value="${s?.url}" placeholder="https://shop.example.com"></label></div>
    <label class="f">Consumer key<input name="ck" autocomplete="off" ${s ? "" : "required"} placeholder="${s ? "Saved. Leave empty to keep it." : "ck_…"}"></label>
    <label class="f">Consumer secret<input name="cs" type="password" autocomplete="off" ${s ? "" : "required"} placeholder="${s ? "Saved. Leave empty to keep it." : "cs_…"}"></label>
    <details><summary>Order statuses</summary><div class="two" style="margin-top:12px"><label class="f">Bring in orders with<input name="import_statuses" value="${s ? JSON.parse(s.import_statuses).join(", ") : "processing"}"><small>Separate several with commas</small></label><label class="f">Set shipped orders to<input name="done_status" value="${s?.done_status || "completed"}"></label></div></details>
    ${s ? h`<label class="check"><input type="checkbox" name="enabled" ${s.enabled ? "checked" : ""}><span>Connected</span></label><small>${s.tracking_plugin ? "Tracking goes into the shop's shipment tracking plugin." : "No shipment tracking plugin found. Tracking goes into an order note."} ${s.filament_stock ? "The Filament Stock plugin is told what has been printed." : ""}</small>` : ""}
    <p class="err"></p><footer>${s ? h`<button class="btn bad" type="button" data-delshop>Remove shop</button>` : ""}<button class="btn" type="button" data-close>Cancel</button><button class="btn main" type="submit">${s ? "Save and test" : "Connect"}</button></footer></form>`);
  const f = $("form", dlg);
  onSubmit(f, d => api(s ? `/api/shops/${s.id}` : "/api/shops", s ? "PUT" : "POST", { name: d.get("name"), url: d.get("url"), ck: d.get("ck").trim(), cs: d.get("cs").trim(), import_statuses: d.get("import_statuses").split(","), done_status: d.get("done_status"), enabled: s ? d.has("enabled") : true }), s ? "Saved." : "Connected. Products and orders are coming in.");
  $("[data-delshop]", f)?.addEventListener("click", () => confirmDialog(`Remove ${s.name}?`, "Its products, setups and order history are deleted from Farmhand. Nothing changes in the shop.", "Remove shop", () => api(`/api/shops/${s.id}`, "DELETE"), "Shop removed."));
}
/** For a file sliced outside Bambuddy: nothing there says which order it belongs to. */
async function pickFileDialog(id) {
  openDialog(h`<div class="dlg"><p>Reading Bambuddy's library…</p></div>`);
  let files;
  try { files = (await api("/api/bambuddy/files")).sort((a, b) => b.id - a.id).slice(0, 200); }
  catch (e) { openDialog(h`<div class="dlg"><p class="err">${e.message}</p><footer><button class="btn" data-close>Close</button></footer></div>`); return; }
  openDialog(h`<form class="dlg"><h2>Choose the sliced file</h2><p>Only needed if you sliced it outside Bambuddy and uploaded the result.</p>
    <label class="f">Sliced file in Bambuddy, newest first<select name="file" required><option value="">Choose a file</option>${files.map(f => h`<option value="${f.id}">${f.filename}</option>`)}</select></label>
    <p class="err"></p><footer><button class="btn" type="button" data-close>Cancel</button><button class="btn main" type="submit">Use this file</button></footer></form>`);
  onSubmit($("form", dlg), f => api(`/api/items/${id}/file`, "POST", { file_id: Number(f.get("file")) }), "The order prints from this file.");
}
function confirmDialog(title, text, yes, fn, done) {
  openDialog(h`<form class="dlg"><h2>${title}</h2><p>${text}</p><p class="err"></p><footer><button class="btn" type="button" data-close>Cancel</button><button class="btn main" type="submit">${yes}</button></footer></form>`);
  onSubmit($("form", dlg), fn, done);
}

// ---- clicks ---------------------------------------------------------------------------
function tickCount() { const b = $("[data-shipticked]"), c = $$("[data-tick]:checked").length; if (b) { b.disabled = !c; b.textContent = c ? `Ship ${n(c, "ticked order")}` : "Ship ticked"; } }
document.addEventListener("change", e => {
  const t = e.target;
  if ("tickall" in t.dataset) $$("[data-tick]").forEach(x => { x.checked = t.checked; });
  if (t.dataset.set) { listState[t.dataset.set] = t.value; refresh(true); }
  tickCount();
});
document.addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  const d = b.dataset, main = $("#main"), order = b.closest("[data-order]")?.dataset.order;
  const inDialog = () => { if (b.closest("dialog")) dlg.close(); };
  try {
    if (d.open) await openOrder(d.open);
    else if (d.ship) shipDialog([Number(d.ship)]);
    else if (d.pickedup) await act(b, () => api(`/api/orders/${d.pickedup}/ship`, "POST", { notify: false }), "Marked as picked up.");
    else if (d.count) await act(b, () => api(`/api/batches/${d.count}/count`, "POST", { checked: Number(d.of), good: Number($(`#good${d.count}`).value) }), "Counted in.");
    else if ("shipticked" in d) shipDialog($$("[data-tick]:checked").map(x => Number(x.value)));
    else if ("packlist" in d) { const ids = $$("[data-tick]:checked").map(x => x.value); const r = await api("/api/packlist", "POST", { ids: ids.length ? ids.map(Number) : inPack().map(o => o.id) }); open(r.url, "_blank", "noopener"); }
    else if (d.choose || (d.do === "send" && S.ask_at_send)) await chooseForOrder(d.choose || order);
    else if (d.do) { if (await act(b, () => api(`/api/orders/${order}/${d.do}`, "POST"), { send: "Sent to production.", "mark-printed": "Marked as printed.", "print-missing": r => `${n(r.plates, "plate")} queued.`, "apply-change": "Taken over." }[d.do])) inDialog(); }
    else if (d.sendall) await act(b, async () => { for (const id of d.sendall.split(",")) await api(`/api/orders/${id}/send`, "POST"); }, "Sent to production.");
    else if ("left" in d) { if (await act(b, () => api(`/api/orders/${order}/leftover`, "POST", { keep: !!d.left }))) inDialog(); }
    else if (d.skip) { if (await act(b, () => api(`/api/items/${d.skip}/skip`, "POST", { skip: !!d.to }))) inDialog(); }
    else if (d.pickfile) await pickFileDialog(d.pickfile);
    else if (d.retryfile) await act(b, () => api(`/api/items/${d.retryfile}/file/retry`, "POST"), "The print file is in Bambuddy.");
    else if (d.setup) await setupDialog(d.setup);
    else if (d.aside) confirmDialog("Set this order aside?", "Farmhand stops working on it. The shop and the buyer aren't told. You can bring it back from Shipped.", "Set aside", () => api(`/api/orders/${d.aside}/set-aside`, "POST"), "Set aside.");
    else if (d.back) { if (await act(b, () => api(`/api/orders/${d.back}/bring-back`, "POST"), "Brought back.")) inDialog(); }
    else if (d.dismiss) await act(b, () => api(`/api/batches/${d.dismiss}/dismiss`, "POST"));
    else if (d.part) await partDialog(d.part === "new" ? null : main.parts.find(p => p.id == d.part));
    else if (d.stock) await stockDialog(main.parts.find(p => p.id == d.stock));
    else if (d.restock) await restockDialog(main.parts.find(p => p.id == d.restock));
    else if (d.archivepart) { if (await act(b, () => api(`/api/parts/${d.archivepart}/archive`, "POST", { archived: !!d.to }))) inDialog(); }
    else if (d.shop) shopDialog(d.shop === "new" ? null : main.shops.find(s => s.id == d.shop));
    else if ("sync" in d) await act(b, () => api(`/api/sync${d.sync ? "?full=1" : ""}`, "POST"), d.sync ? "Reading all products. This can take a few minutes." : "Shops checked.");
    else if ("freshfilament" in d) await act(b, () => api("/api/filament?fresh=1"));
    else if ("notifytest" in d) await act(b, () => api("/api/notify-test", "POST"), r => r.channels ? `Sent to ${n(r.channels, "channel")}.` : "Bambuddy has no channel with “Messages from connected apps” switched on.");
    else if ("archive" in d) confirmDialog("Archive old orders?", "Orders closed more than 90 days ago move to the archive. You can still search them there.", "Archive", () => api("/api/archive", "POST", { days: 90 }), r => `${n(r.archived, "order")} archived.`);
    else if ("logout" in d) { await api("/api/logout", "POST"); keepSession(""); boot(); }
  } catch (x) { toast(x.message); }
});
boot();
