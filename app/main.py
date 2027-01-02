"""HTTP API and pages."""

import asyncio
import html
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, designs, engine, filaman, security, woo, worker
from .bambuddy import Bambuddy, BambuddyError
from .woo import Woo, WooError, clean_url

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # would log URLs, and those can hold shop keys
log = logging.getLogger("farmhand")
STATIC = Path(__file__).parent / "static"
COOKIE = "farmhand_session"
# In Bambuddy's sidebar Farmhand is a framed page, and browsers drop a framed
# page's cookies when the two addresses belong to different sites. The page then
# keeps its session itself and sends it in this header.
SESSION_HEADER = "x-farmhand-session"
_packlists: dict[str, tuple[float, str]] = {}  # ticket -> (expiry, page)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.connect()
    if not security.has_password():
        log.warning("First start. Open Farmhand and set a password with this setup code: %s", security.setup_code())
    tasks = [] if os.environ.get("FARMHAND_NO_WORKER") else [
        asyncio.create_task(worker.shops_loop()), asyncio.create_task(worker.bambuddy_loop()),
        asyncio.create_task(worker.files_loop()),
        asyncio.create_task(worker.printed_loop()),
    ]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Farmhand", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _origin(url: str | None) -> str:
    p = urlsplit(url or "")
    return f"{p.scheme}://{p.netloc}" if p.scheme in ("http", "https") and p.netloc else ""


@app.middleware("http")
async def headers(request: Request, call_next):
    # A form on another site can't set this header, so it can't act for the user.
    if request.method not in ("GET", "HEAD") and request.headers.get("x-farmhand") != "1":
        return JSONResponse({"detail": "Missing request header."}, 403)
    r: Response = await call_next(request)
    r.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: blob: http: https:; style-src 'self' 'unsafe-inline'; object-src 'none'; "
        f"base-uri 'none'; form-action 'self'; frame-ancestors 'self' {_frame_ancestors()}"
    ).strip()
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api"):
        r.headers.setdefault("Cache-Control", "no-store")
    else:
        r.headers.setdefault("Cache-Control", "no-cache")
    return r


@app.exception_handler(WooError)
@app.exception_handler(BambuddyError)
@app.exception_handler(designs.DesignError)
@app.exception_handler(filaman.FilamanError)
async def upstream(_: Request, e: Exception):
    return JSONResponse({"detail": str(e)}, 502)


def _session(request: Request) -> str | None:
    header = request.headers.get(SESSION_HEADER)
    return header if security.valid_session(header) else request.cookies.get(COOKIE)


def _frame_ancestors() -> str:
    """Pages allowed to show Farmhand: every address Bambuddy is opened at."""
    return " ".join(dict.fromkeys(filter(None, map(_origin, [db.get("bb_url"), *(db.get("frame_urls") or [])]))))


async def signed_in(request: Request) -> None:
    if not security.valid_session(_session(request)):
        raise HTTPException(401, "Sign in first.")


Auth = Depends(signed_in)


# ---- signing in -----------------------------------------------------------


class Login(BaseModel):
    password: str = Field(max_length=200)
    code: str = ""
    framed: bool = False


class NewPassword(BaseModel):
    current: str = Field(max_length=200)
    password: str = Field(min_length=10, max_length=200)
    framed: bool = False


def _start_session(request: Request, response: Response, framed: bool = False) -> dict:
    https = "https" in (request.url.scheme, request.headers.get("x-forwarded-proto", "").split(",")[0].strip())
    token = security.new_session()
    if framed:
        return {"ok": True, "session": token}
    response.set_cookie(
        COOKIE, token, max_age=security.SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=https
    )
    return {"ok": True}


@app.get("/api/me")
async def me(request: Request):
    return {"setup": not security.has_password(), "signed_in": security.valid_session(_session(request))}


@app.post("/api/login")
async def login(body: Login, request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    if security.throttled(ip):
        raise HTTPException(429, "Too many tries. Wait 15 minutes.")
    if not security.has_password():
        if body.code.strip().lower() != security.setup_code():
            security.record_failure(ip)
            raise HTTPException(403, "That setup code isn't right. It's in the Farmhand log and in data/setup-code.")
        if len(body.password) < 10:
            raise HTTPException(400, "Use at least 10 characters.")
        security.set_password(body.password)
    elif not security.check_password(body.password):
        security.record_failure(ip)
        raise HTTPException(403, "Wrong password.")
    return _start_session(request, response, body.framed)


@app.post("/api/logout")
async def logout(request: Request, response: Response):
    security.end_session(_session(request))
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.post("/api/password", dependencies=[Auth])
async def change_password(body: NewPassword, request: Request, response: Response):
    if not security.check_password(body.current):
        raise HTTPException(403, "The current password is wrong.")
    security.set_password(body.password)
    return _start_session(request, response, body.framed)


# ---- orders ---------------------------------------------------------------


def _on(spec: str) -> dict:
    """What a batch prints on and with."""
    s = json.loads(spec)
    return {k: s.get(k) for k in ("target_model", "printer_id", "printer_name", "colors")}


def _file_view(order_id: int, line_id: int) -> dict | None:
    """Where the one-off print file of an order line has got to."""
    return db.one("""SELECT d.state, d.error, d.mode, d.preview, d.source_name, d.filaments, p.file_name, p.target_model, p.printer_id, p.print_seconds
                     FROM designs d LEFT JOIN parts p ON p.id=d.part_id WHERE d.order_id=? AND d.line_id=?""", order_id, line_id)


def order_view(o: dict, reasons: list[str], short: dict[int, int], full: bool = False) -> dict:
    shop = db.one("SELECT name, url FROM shops WHERE id=?", o["shop_id"])
    out = {k: o[k] for k in (
        "id", "number", "state", "country", "total", "currency", "shipping", "has_note", "placed_at", "ship_by", "error",
        "carrier", "tracking", "tracking_url", "closed_at", "archived", "set_aside", "woo_status", "pickup")}
    out |= {
        "shop": shop["name"], "shop_link": f"{shop['url']}/wp-admin/post.php?post={o['woo_id']}&action=edit", "reasons": reasons,
        "items": [{
            "id": i["id"], "product_id": i["product_id"], "name": i["name"], "sku": i["sku"], "qty": i["qty"], "image": i["image"],
            "options": json.loads(i["options"]), "skip": i["skip"], "digital": i["digital"], "mode": i["mode"],
            "file": _file_view(o["id"], i["line_id"]) if i["file_state"] else None,
        } for i in engine.items_of(o["id"]) if i["qty"]],
        "needs": [{**n, "short": short.get(n["part_id"], 0)} for n in db.rows(
            "SELECT n.part_id, n.qty, n.allocated, n.own, p.name FROM needs n JOIN parts p ON p.id=n.part_id WHERE order_id=? ORDER BY p.name", o["id"])],
        "batches": [{
            **{k: b[k] for k in ("id", "bb_id", "name", "target", "per_plate", "state", "credited", "pending", "printing", "error")},
            "part": b["part_name"], "live": worker.LIVE.get(b["id"], []), **_on(b["spec"]),
        } for b in db.rows(
            "SELECT b.*, p.name part_name FROM batches b JOIN parts p ON p.id=b.part_id WHERE order_id=? AND state<>'closed' ORDER BY b.id", o["id"])],
    }
    if o["pending_items"]:
        out["change"] = [{"name": i["name"], "qty": i["qty"]} for i in json.loads(o["pending_items"]) if i["qty"]]
    if full:
        out["events"] = db.rows("SELECT at, text FROM events WHERE order_id=? ORDER BY id DESC", o["id"])
    return out


@app.get("/api/state", dependencies=[Auth])
async def state():
    todo, short = engine.attention(), engine.shortages()
    ids = set(todo) | {r["id"] for r in db.rows("SELECT id FROM orders WHERE state IN ('todo','production','pack')")}
    orders = [db.one("SELECT * FROM orders WHERE id=?", i) for i in ids]
    orders.sort(key=lambda o: (o["ship_by"] or "9999", o["placed_at"], o["id"]))
    return {
        "orders": [order_view(o, todo.get(o["id"], []), short.get(o["id"], {})) for o in orders],
        "stock_batches": [{**b, **_on(b["spec"]), "live": worker.LIVE.get(b["id"], [])} for b in db.rows(
            """SELECT b.id, b.bb_id, b.name, b.target, b.per_plate, b.state, b.credited, b.pending, b.printing, b.error, b.spec, p.name part
               FROM batches b JOIN parts p ON p.id=b.part_id WHERE b.order_id IS NULL AND b.state IN ('sending','active','failed') ORDER BY b.id""")],
        "bambuddy": {"set": bool(db.get("bb_url")), "url": db.get("bb_url"), "ok": worker.STATUS["bb_ok"], "error": worker.STATUS["bb_error"]},
        "shops": db.rows("SELECT id, name, enabled, last_ok, last_error FROM shops ORDER BY id"),
        "filaman": {"set": filaman.connected(), "url": db.get("fm_url"), "ok": filaman.STATUS["ok"], "error": filaman.STATUS["error"]},
        "carriers": [c["name"] for c in db.get("carriers")],
        "auto_send": db.get("auto_send"),
        "to_count": [{**{k: v for k, v in c.items() if k != "spec"}, **_on(c["spec"])} for c in engine.to_count()],
        "ask_at_send": db.get("ask_at_send"),
        "stats": engine.stats(),
        "unset": db.val("SELECT COUNT(*) FROM products WHERE mode IS NULL AND removed=0 AND digital=0 AND own_files=0"),
    }


@app.get("/api/history", dependencies=[Auth])
async def history(q: str = "", archived: int = 0, days: int = 90, offset: int = 0):
    like = f"%{q.strip().lstrip('#')}%"
    found = db.rows(
        """SELECT o.* FROM orders o WHERE state IN ('shipped','cancelled') AND archived=? AND (?=0 OR closed_at>=datetime('now',?))
           AND (number LIKE ? OR tracking LIKE ? OR EXISTS(SELECT 1 FROM items i WHERE i.order_id=o.id AND (i.name LIKE ? OR i.sku LIKE ?)))
           ORDER BY closed_at DESC, id DESC LIMIT 51 OFFSET ?""",
        archived, days, f"-{days} days", like, like, like, like, offset,
    )
    return {"orders": [order_view(o, [], {}) for o in found[:50]], "more": len(found) > 50}


def _order(order_id: int, *states: str) -> dict:
    o = db.one("SELECT * FROM orders WHERE id=?", order_id)
    if not o:
        raise HTTPException(404, "No such order.")
    if states and o["state"] not in states:
        raise HTTPException(409, "The order has moved on in the meantime. Reload to see where it is.")
    return o


@app.get("/api/orders/{order_id}", dependencies=[Auth])
async def get_order(order_id: int):
    return order_view(_order(order_id), engine.attention().get(order_id, []), engine.shortages().get(order_id, {}), full=True)


class Target(BaseModel):
    """A printer, or any of a model, and the filaments."""

    target_model: str | None = Field(None, max_length=50)
    printer_id: int | None = None
    printer_name: str | None = Field(None, max_length=120)
    colors: list[dict] = Field([], max_length=16)

    def clean(self) -> dict:
        if not self.printer_id and not self.target_model:
            raise HTTPException(400, "Choose a printer model or one printer. Without it the print would wait in Bambuddy for ever.")
        try:
            colors = [{
                "slot_id": int(c["slot_id"]), "type": str(c.get("type") or ""), "color": str(c["color"])[:9], "force_color_match": True,
                **{k: str(c[k])[:80] for k in ("tray_info_idx", "color_name") if c.get(k)},
            } for c in self.colors if c.get("color")]
        except (KeyError, ValueError, TypeError):
            raise HTTPException(400, "A filament choice is incomplete.") from None
        return {"target_model": None if self.printer_id else self.target_model, "printer_id": self.printer_id,
                "printer_name": self.printer_name if self.printer_id else None, "colors": colors}


class Choice(Target):
    part_id: int
    fresh: bool = False  # print it all, even if there is stock


class Choices(BaseModel):
    choices: list[Choice] = Field([], max_length=50)

    def clean(self) -> list[dict]:
        return [{"part_id": c.part_id, "fresh": c.fresh, **c.clean()} for c in self.choices]


@app.get("/api/orders/{order_id}/parts", dependencies=[Auth])
async def order_parts(order_id: int):
    """What sending the order, or printing what it lacks, would print."""
    o = _order(order_id, "todo", "production")
    pieces = engine.wanted(order_id) if o["state"] == "todo" else engine.shortages().get(order_id, {})
    chosen = {n["part_id"]: json.loads(n["choice"]) for n in db.rows("SELECT * FROM needs WHERE order_id=? AND choice IS NOT NULL", order_id)}
    out = []
    for part_id, qty in pieces.items():
        p = _part_view(_part(part_id))
        out.append({**{k: p[k] for k in ("id", "name", "file_id", "file_name", "plate_id", "per_plate", "target_model", "printer_id", "printer_name", "colors")},
                    "usual_colors": p["colors"], **{k: v for k, v in chosen.get(part_id, {}).items() if k not in ("part_id", "fresh")},
                    "pieces": qty, "free": engine.spare(part_id)})
    return out


@app.post("/api/orders/{order_id}/send", dependencies=[Auth])
async def send(order_id: int, body: Choices | None = None):
    choices = body.clean() if body else []
    o = _order(order_id, "todo")
    if "file" in engine.blockers(o):
        raise HTTPException(409, "Its print file isn't sliced yet.")
    # A part of the usual kind can't be saved without a printer. A one-off file can lack one.
    chosen = {c["part_id"] for c in choices}
    for part_id in engine.wanted(order_id):
        p = _part(part_id)
        if p["one_off"] and part_id not in chosen and not p["target_model"] and not p["printer_id"]:
            raise HTTPException(409, "Use “Choose printer and filament”: Bambuddy doesn't know which printer this file was sliced for.")
    db.run("UPDATE orders SET approved=1 WHERE id=?", order_id)
    if not engine.release(order_id, choices):
        left = engine.blockers({**o, "approved": 1})
        raise HTTPException(409, "Set up its products first." if "setup" in left else "The shop doesn't have this order as paid.")
    worker.kick()
    return {"ok": True}


class Skip(BaseModel):
    skip: bool


@app.post("/api/items/{item_id}/skip", dependencies=[Auth])
async def skip_item(item_id: int, body: Skip):
    item = db.one("SELECT * FROM items WHERE id=?", item_id)
    if not item:
        raise HTTPException(404, "No such item.")
    _order(item["order_id"], "todo")
    db.run("UPDATE items SET skip=? WHERE id=?", int(body.skip), item_id)
    engine.release(item["order_id"])
    worker.kick()
    return {"ok": True}


def _design_item(item_id: int) -> dict:
    item = db.one("SELECT i.* FROM items i JOIN designs d ON d.order_id=i.order_id AND d.line_id=i.line_id WHERE i.id=?", item_id)
    if not item:
        raise HTTPException(404, "This item has no print file of its own.")
    _order(item["order_id"], "todo")
    return item


class DesignFile(BaseModel):
    file_id: int


@app.post("/api/items/{item_id}/file", dependencies=[Auth])
async def choose_design_file(item_id: int, body: DesignFile):
    """For a file that was sliced elsewhere, so nothing links it to the order."""
    item = _design_item(item_id)
    async with Bambuddy() as bb:
        await designs.attach(bb, item["order_id"], item["line_id"], body.file_id, picked=True)
    return {"ok": True}


@app.post("/api/items/{item_id}/file/retry", dependencies=[Auth])
async def retry_design_file(item_id: int):
    item = _design_item(item_id)
    db.run("UPDATE designs SET next_try=0 WHERE order_id=? AND line_id=?", item["order_id"], item["line_id"])
    await designs.sync()
    d = db.one("SELECT state, error FROM designs WHERE order_id=? AND line_id=?", item["order_id"], item["line_id"])
    if d["state"] == "fetch" and d["error"]:
        raise HTTPException(502, d["error"])
    return {"ok": True}


@app.post("/api/orders/{order_id}/print-missing", dependencies=[Auth])
async def print_missing(order_id: int, body: Choices | None = None):
    choices = body.clean() if body else []
    _order(order_id, "production")
    engine.choose(order_id, choices)
    plates = engine.print_missing(order_id, reprint=True)
    if not plates:
        raise HTTPException(409, "Nothing is missing any more.")
    worker.kick()
    return {"plates": plates}


@app.post("/api/orders/{order_id}/mark-printed", dependencies=[Auth])
async def mark_printed(order_id: int):
    _order(order_id, "production")
    if not engine.mark_printed(order_id):
        raise HTTPException(409, "Nothing is missing any more.")
    worker.kick()
    return {"ok": True}


@app.post("/api/orders/{order_id}/apply-change", dependencies=[Auth])
async def apply_change(order_id: int):
    _order(order_id, "production", "pack")
    engine.apply_change(order_id)
    worker.kick()
    return {"ok": True}


@app.post("/api/orders/{order_id}/set-aside", dependencies=[Auth])
async def set_aside(order_id: int):
    _order(order_id, "todo", "production", "pack")
    engine.cancel(order_id, "Set aside in Farmhand. The shop wasn't told.", set_aside=True)
    return {"ok": True}


@app.post("/api/orders/{order_id}/bring-back", dependencies=[Auth])
async def bring_back(order_id: int):
    o = _order(order_id, "cancelled")
    if o["woo_status"] in engine.DEAD_STATUSES:
        raise HTTPException(409, f"The shop has this order as {o['woo_status']}.")
    db.run("UPDATE orders SET state='todo', approved=0, set_aside=0, leftover=0, closed_at=NULL, archived=0 WHERE id=?", order_id)
    engine.log(order_id, "Brought back.")
    engine.release(order_id)
    worker.kick()
    return {"ok": True}


class Leftover(BaseModel):
    keep: bool


@app.post("/api/orders/{order_id}/leftover", dependencies=[Auth])
async def leftover(order_id: int, body: Leftover):
    _order(order_id, "cancelled")
    if body.keep:
        db.run("UPDATE orders SET leftover=0 WHERE id=?", order_id)
        engine.log(order_id, "Its plates keep printing, for the shelf.")
    else:
        engine.drop_queued(order_id)
        worker.kick()
    return {"ok": True}


class Ship(BaseModel):
    carrier: str = Field("", max_length=80)
    tracking: str = Field("", max_length=100)
    notify: bool = True


@app.post("/api/orders/{order_id}/ship", dependencies=[Auth])
async def ship(order_id: int, body: Ship):
    _order(order_id, "pack")
    # Finishes even if the browser goes away halfway through.
    warnings = await asyncio.shield(asyncio.create_task(worker.ship(order_id, body.carrier.strip(), "".join(body.tracking.split()), body.notify)))
    return {"ok": True, "warnings": warnings}


class Archive(BaseModel):
    days: int = Field(ge=1)


@app.post("/api/archive", dependencies=[Auth])
async def archive(body: Archive):
    n = db.run(
        "UPDATE orders SET archived=1 WHERE state IN ('shipped','cancelled') AND leftover=0 AND archived=0 AND closed_at<datetime('now',?)",
        f"-{body.days} days",
    ).rowcount
    return {"archived": n}


class PackList(BaseModel):
    ids: list[int] = Field(max_length=200)


@app.post("/api/packlist", dependencies=[Auth])
async def make_packlist(body: PackList):
    """The list opens in its own tab, which has no session when Farmhand is
    framed, so it's fetched with a short-lived ticket."""
    now = time.time()
    for old in [k for k, v in _packlists.items() if v[0] < now]:
        del _packlists[old]
    ticket = secrets.token_urlsafe(24)
    _packlists[ticket] = (now + 600, _packlist_page(body.ids))
    return {"url": f"/packlist?ticket={ticket}"}


@app.get("/packlist", response_class=HTMLResponse)
async def packlist(ticket: str = ""):
    expiry, page = _packlists.get(ticket, (0, ""))
    if expiry < time.time():
        return HTMLResponse("This pack list has expired. Open it again from Farmhand.", 410)
    return page


def _packlist_page(ids: list[int]) -> str:
    e = html.escape
    slips = []
    for i in ids:
        o = db.one("SELECT * FROM orders WHERE id=?", i)
        if not o:
            continue
        lines = "".join(
            f"<tr><td class=q>{it['qty']}</td><td><b>{e(it['name'])}</b>"
            + (f"<br><small>{e(it['sku'])}</small>" if it["sku"] else "")
            + "".join(f"<br><small>{e(x['name'])}: {e(x['value'])}</small>" for x in json.loads(it["options"]))
            + "</td><td class=box></td></tr>"
            for it in engine.items_of(i) if it["qty"] and not it["digital"])
        pick = ", ".join(f"{n['qty']} × {e(n['name'])}" for n in db.rows(
            "SELECT n.qty, p.name FROM needs n JOIN parts p ON p.id=n.part_id WHERE order_id=?", i))
        facts = " · ".join(e(str(x)) for x in (o["country"], o["shipping"], f"ship by {o['ship_by']}" if o["ship_by"] else None) if x)
        slips.append(
            f"<section><header><div><h1>#{e(o['number'])}</h1><p>{facts}</p></div><div class=biz><b>{e(db.get('biz_name'))}</b>"
            f"<br>{e(db.get('biz_line'))}</div></header><table>{lines}</table>"
            + (f"<p class=pick>From the shelf: {pick}</p>" if pick else "")
            + ("<p class=pick>The buyer left a note. Read it in the shop before packing.</p>" if o["has_note"] else "") + "</section>")
    return (
        "<!doctype html><html lang=en-GB><meta charset=utf-8><title>Pack list</title><link rel=stylesheet href=/static/packlist.css>"
        f"<body>{''.join(slips) or '<p>No orders.</p>'}<script src=/static/print.js></script>")


# ---- products and parts ----------------------------------------------------


def _part_view(p: dict, short_by_part: dict[int, int] | None = None) -> dict:
    held = db.val("SELECT COALESCE(SUM(allocated),0) FROM needs WHERE part_id=? AND own=0", p["id"])
    return {
        **p, "colors": json.loads(p["colors"]), "promised": held, "incoming": engine.incoming(p["id"]),
        "missing": (short_by_part or {}).get(p["id"], 0),
        "plates": db.one("SELECT COALESCE(SUM(good),0) good, COALESCE(SUM(failed),0) failed FROM plate_log WHERE part_id=?", p["id"]),
        "used_by": db.val("SELECT COUNT(*) FROM product_parts WHERE part_id=?", p["id"]),
    }


@app.get("/api/products", dependencies=[Auth])
async def products(q: str = "", show: str = "all", offset: int = 0):
    where = {
        "all": "p.removed=0", "unset": "p.removed=0 AND p.mode IS NULL AND p.digital=0 AND p.own_files=0", "removed": "p.removed=1",
    }.get(show, "p.removed=0")
    like = f"%{q.strip()}%"
    found = db.rows(
        f"""SELECT p.*, s.name shop FROM products p JOIN shops s ON s.id=p.shop_id WHERE {where}
            AND (p.name LIKE ? OR p.variant LIKE ? OR p.sku LIKE ?) ORDER BY p.name COLLATE NOCASE, p.woo_pid, p.id LIMIT 51 OFFSET ?""",
        like, like, like, offset,
    )
    for p in found:
        p["parts"] = db.rows(
            "SELECT pp.part_id, pp.qty, t.name FROM product_parts pp JOIN parts t ON t.id=pp.part_id WHERE product_id=?", p["id"])
        p.pop("attrs")
    return {"products": found[:50], "more": len(found) > 50}


@app.get("/api/products/{product_id}", dependencies=[Auth])
async def product(product_id: int):
    p = db.one("SELECT p.*, s.name shop FROM products p JOIN shops s ON s.id=p.shop_id WHERE p.id=?", product_id)
    if not p:
        raise HTTPException(404, "No such product.")
    p["parts"] = db.rows("SELECT part_id, qty FROM product_parts WHERE product_id=?", product_id)
    # The same SKU set up elsewhere, usually in another shop: offer that setup.
    p["twin"] = db.one(
        """SELECT p.id, p.name, p.variant, p.mode, s.name shop FROM products p JOIN shops s ON s.id=p.shop_id
           WHERE p.sku<>'' AND p.sku=? COLLATE NOCASE AND p.id<>? AND p.mode IS NOT NULL LIMIT 1""", p["sku"], product_id)
    if p["twin"]:
        p["twin"]["parts"] = db.rows("SELECT part_id, qty FROM product_parts WHERE product_id=?", p["twin"]["id"])
    return p


class SetupPart(BaseModel):
    part_id: int
    qty: int = Field(ge=1, le=999)


class ProductSetup(BaseModel):
    mode: str = Field(pattern="^(print|none)$")
    ignore_options: bool = False
    parts: list[SetupPart] = []
    also: list[int] = []


@app.put("/api/products/{product_id}", dependencies=[Auth])
async def set_product(product_id: int, body: ProductSetup):
    if body.mode == "print" and not body.parts:
        raise HTTPException(400, "Add at least one printed part, or choose “Not printed”.")
    if len({p.part_id for p in body.parts}) != len(body.parts):
        raise HTTPException(400, "The same part is listed twice. Raise its count instead.")
    with db.tx():
        for pid in {product_id, *body.also}:
            if not db.val("SELECT 1 FROM products WHERE id=?", pid):
                raise HTTPException(404, "No such product.")
            db.run("UPDATE products SET mode=?, ignore_options=? WHERE id=?", body.mode, int(body.ignore_options), pid)
            db.run("DELETE FROM product_parts WHERE product_id=?", pid)
            if body.mode == "print":
                for p in body.parts:
                    if not db.val("SELECT 1 FROM parts WHERE id=?", p.part_id):
                        raise HTTPException(404, "No such part.")
                    db.run("INSERT INTO product_parts VALUES(?,?,?)", pid, p.part_id, p.qty)
        engine.release_ready()
    worker.kick()
    return {"ok": True}


@app.get("/api/parts", dependencies=[Auth])
async def parts():
    missing: dict[int, int] = {}
    for by_part in engine.shortages().values():
        for pid, n in by_part.items():
            missing[pid] = missing.get(pid, 0) + n
    return [_part_view(p, missing) for p in db.rows("SELECT * FROM parts WHERE one_off=0 ORDER BY archived, name COLLATE NOCASE")]


class PartBody(Target):
    name: str = Field(min_length=1, max_length=120)
    file_id: int
    file_name: str = Field(max_length=255)
    plate_id: int | None = None
    plate_name: str | None = Field(None, max_length=255)
    per_plate: int = Field(ge=1, le=999)
    print_seconds: int | None = None
    grams: float | None = None
    keep_min: int = Field(0, ge=0, le=9999)


def _part_values(b: PartBody) -> dict:
    v = b.model_dump() | b.clean()
    return v | {"name": b.name.strip(), "colors": json.dumps(v["colors"])}


@app.post("/api/parts", dependencies=[Auth])
async def add_part(body: PartBody):
    v = _part_values(body)
    cur = db.run(f"INSERT INTO parts({','.join(v)}) VALUES({','.join('?' * len(v))})", *v.values())
    return _part_view(db.one("SELECT * FROM parts WHERE id=?", cur.lastrowid))


def _part(part_id: int) -> dict:
    p = db.one("SELECT * FROM parts WHERE id=?", part_id)
    if not p:
        raise HTTPException(404, "No such part.")
    return p


@app.put("/api/parts/{part_id}", dependencies=[Auth])
async def edit_part(part_id: int, body: PartBody):
    _part(part_id)
    v = _part_values(body)
    db.run(f"UPDATE parts SET {','.join(k + '=?' for k in v)} WHERE id=?", *v.values(), part_id)
    return _part_view(_part(part_id))


class StockCount(BaseModel):
    change: int = Field(ge=-99999, le=99999)
    reason: str = Field("", max_length=120)


@app.post("/api/parts/{part_id}/stock", dependencies=[Auth])
async def count_stock(part_id: int, body: StockCount):
    """A change, not a new total: a plate may finish while the form is open."""
    p = _part(part_id)
    if p["on_shelf"] + body.change < 0:
        raise HTTPException(400, f"Only {p['on_shelf']} are on the shelf.")
    with db.tx():
        engine.move_stock(part_id, body.change, body.reason.strip() or "Counted by hand")
        engine.allocate()
    return _part_view(_part(part_id))


class Restock(BaseModel):
    plates: int = Field(ge=1, le=99)
    choice: Target | None = None


@app.post("/api/parts/{part_id}/restock", dependencies=[Auth])
async def restock(part_id: int, body: Restock):
    if not _part(part_id)["file_id"]:
        raise HTTPException(400, "This part has no print file.")
    engine.queue_plates(part_id, body.plates, None, choice=body.choice.clean() if body.choice else None)
    worker.kick()
    return {"ok": True}


class ArchivePart(BaseModel):
    archived: bool


@app.post("/api/parts/{part_id}/archive", dependencies=[Auth])
async def archive_part(part_id: int, body: ArchivePart):
    p = _part_view(_part(part_id))
    if body.archived and (p["used_by"] or p["on_shelf"] or p["incoming"] or db.val("SELECT 1 FROM needs WHERE part_id=?", part_id)):
        raise HTTPException(409, "It's still in use: by a product, on the shelf, or in the queue.")
    db.run("UPDATE parts SET archived=? WHERE id=?", int(body.archived), part_id)
    return {"ok": True}


@app.get("/api/parts/{part_id}/log", dependencies=[Auth])
async def part_log(part_id: int):
    return db.rows("SELECT at, delta, balance, reason FROM stock_log WHERE part_id=? ORDER BY id DESC LIMIT 100", part_id)


class CountIn(BaseModel):
    checked: int = Field(ge=1)
    good: int = Field(ge=0)


@app.post("/api/batches/{batch_id}/count", dependencies=[Auth])
async def count_batch(batch_id: int, body: CountIn):
    """``checked`` is what the page showed: another plate may finish meanwhile."""
    waiting = db.val("SELECT to_count FROM batches WHERE id=?", batch_id)
    if not waiting or body.checked > waiting:
        raise HTTPException(409, "These were counted already.")
    if body.good > body.checked:
        raise HTTPException(400, f"Only {body.checked} were printed.")
    engine.count_in(batch_id, body.checked, body.good)
    return {"ok": True}


@app.post("/api/batches/{batch_id}/dismiss", dependencies=[Auth])
async def dismiss_batch(batch_id: int):
    """Close a stock batch: its waiting plates leave the queue."""
    b = db.one("SELECT * FROM batches WHERE id=? AND order_id IS NULL", batch_id)
    if not b:
        raise HTTPException(404, "No such batch.")
    done = b["state"] == "failed" or (b["state"] == "active" and not b["pending"] and not b["printing"])
    db.run("UPDATE batches SET close_remote=1, state=CASE WHEN ? THEN 'closed' ELSE state END WHERE id=?", int(done), batch_id)
    worker.kick()
    return {"ok": True}


# ---- choosing files and printers in Bambuddy -------------------------------


@app.get("/api/bambuddy/files", dependencies=[Auth])
async def bb_files():
    async with Bambuddy() as bb:
        return [{k: f.get(k) for k in ("id", "filename", "print_time_seconds", "filament_used_grams", "sliced_for_model")} for f in await bb.files()]


@app.get("/api/bambuddy/files/{file_id}/plates", dependencies=[Auth])
async def bb_plates(file_id: int):
    async with Bambuddy() as bb:
        d = await bb.json("GET", f"/library/files/{file_id}/plates")
    return [{k: p.get(k) for k in ("index", "name", "object_count", "has_thumbnail", "print_time_seconds", "filament_used_grams", "filaments")} for p in d["plates"]]


@app.get("/api/bambuddy/files/{file_id}/thumb/{plate}", dependencies=[Auth])
async def bb_thumb(file_id: int, plate: int):
    async with Bambuddy() as bb:
        r = await bb.raw("GET", f"/library/files/{file_id}/plate-thumbnail/{plate}")
    kind = r.headers.get("content-type", "")
    if kind not in ("image/png", "image/jpeg", "image/webp"):
        raise HTTPException(404, "No picture.")
    return Response(r.content, media_type=kind, headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/bambuddy/printers", dependencies=[Auth])
async def bb_printers():
    async with Bambuddy() as bb:
        return await filaman.printers_with_spools(bb)


# ---- settings ---------------------------------------------------------------

PLAIN = ("auto_send", "manual_start", "ask_at_send", "handling_days", "poll_minutes", "public_url", "notify_todo", "notify_new", "notify_pack", "notify_down", "notify_filament", "badge",
         "biz_name", "biz_line", "carriers", "bb_url", "frame_urls")


@app.get("/api/settings", dependencies=[Auth])
async def settings():
    return {k: db.get(k) for k in PLAIN} | {
        "bb_key_set": bool(db.get("bb_key")), "fm_url": db.get("fm_url"), "fm_key_set": bool(db.get("fm_key")),
        "shops": [{**s, "load": woo.load(s["id"])} for s in db.rows(
            "SELECT id,name,url,enabled,import_statuses,done_status,tracking_plugin,filament_stock,last_ok,last_error FROM shops ORDER BY id")],
    }


class Carrier(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field("", max_length=300, pattern=r"^($|https?://)")


class SettingsBody(BaseModel):
    auto_send: bool | None = None
    manual_start: bool | None = None
    ask_at_send: bool | None = None
    handling_days: int | None = Field(None, ge=0, le=60)
    poll_minutes: int | None = Field(None, ge=1, le=60)
    public_url: str | None = Field(None, max_length=300, pattern=r"^($|https?://)")
    notify_todo: bool | None = None
    notify_new: bool | None = None
    notify_pack: bool | None = None
    notify_down: bool | None = None
    notify_filament: bool | None = None
    badge: bool | None = None
    biz_name: str | None = Field(None, max_length=120)
    biz_line: str | None = Field(None, max_length=300)
    carriers: list[Carrier] | None = None
    frame_urls: list[str] | None = Field(None, max_length=10)


@app.put("/api/settings", dependencies=[Auth])
async def save_settings(body: SettingsBody):
    if body.frame_urls is not None:
        body.frame_urls = [_origin(u.strip()) for u in body.frame_urls if u.strip()]
        if not all(body.frame_urls):
            raise HTTPException(400, "Bambuddy's addresses must start with http:// or https://")
    for k, v in body.model_dump(exclude_none=True).items():
        db.put(k, v.strip() if isinstance(v, str) else v)
    if body.auto_send:
        engine.release_ready()
    worker.kick()
    return {"ok": True}


class BambuddyBody(BaseModel):
    url: str = Field(max_length=300)
    key: str = Field("", max_length=300)


@app.put("/api/bambuddy", dependencies=[Auth])
async def save_bambuddy(body: BambuddyBody):
    url = body.url.strip().rstrip("/").removesuffix("/api/v1")
    if "://" not in url:
        url = "http://" + url
    if not _origin(url):
        raise HTTPException(400, "That isn't a web address. Use something like http://192.168.1.20:8000")
    if not body.key and db.get("bb_key") and _origin(url) != _origin(db.get("bb_url")):
        raise HTTPException(400, "Enter the API key again when you change the address.")
    async with Bambuddy(url, body.key.strip() or None) as bb:
        await bb.json("GET", "/queue/batches", params={"external_source": "farmhand", "status": "active"})
        files, printers = await bb.files(), await bb.json("GET", "/printers/")
    db.put("bb_url", url)
    if body.key.strip():
        db.put("bb_key", security.encrypt(body.key.strip()))
    worker.STATUS.update(bb_ok=db.now(), bb_error=None)
    worker.kick()
    return {"files": len(files), "printers": len(printers)}


class FilamanBody(BaseModel):
    url: str = Field(max_length=300)
    key: str = Field("", max_length=300)


@app.put("/api/filaman", dependencies=[Auth])
async def save_filaman(body: FilamanBody):
    url = body.url.strip().rstrip("/").removesuffix("/api/v1")
    if not url:
        for k, v in (("fm_url", ""), ("fm_key", ""), ("fm_printers", {})):
            db.put(k, v)
        filaman.forget()
        filaman.STATUS.update(ok=None, error=None)
        return {"off": True}
    if "://" not in url:
        url = "http://" + url
    if not _origin(url):
        raise HTTPException(400, "That isn't a web address. Use something like http://192.168.1.20:8000")
    if not body.key.strip() and (not db.get("fm_key") or _origin(url) != _origin(db.get("fm_url"))):
        raise HTTPException(400, "Enter the API key too.")
    async with filaman.Filaman(url, body.key.strip() or None) as fm:
        data = await fm.read()
    db.put("fm_url", url)
    if body.key.strip():
        db.put("fm_key", security.encrypt(body.key.strip()))
    filaman.forget()
    filaman.STATUS.update(ok=db.now(), error=None)
    return {"spools": len(data["spools"]), "printers": len(data["printers"])}


@app.get("/api/filaman/printers", dependencies=[Auth])
async def filaman_printers():
    """Which FilaMan printer is which in Bambuddy."""
    data = await filaman.snapshot()
    async with Bambuddy() as bb:
        ours = [{"id": p["id"], "name": p["name"]} for p in await bb.json("GET", "/printers/") if p.get("is_active")]
    if not data:
        return {"ours": ours, "theirs": []}
    mapping = filaman.match_printers(data["printers"], ours)
    return {"ours": ours, "theirs": [{"id": p["printer_id"], "name": p["printer_name"], "is": mapping.get(p["printer_id"])} for p in data["printers"]]}


class FilamanPrinters(BaseModel):
    printers: dict[int, int | None]


@app.put("/api/filaman/printers", dependencies=[Auth])
async def save_filaman_printers(body: FilamanPrinters):
    db.put("fm_printers", {str(k): v for k, v in body.printers.items()})
    return {"ok": True}


@app.get("/api/filament", dependencies=[Auth])
async def filament(fresh: bool = False):
    if fresh:
        filaman.forget()
    async with Bambuddy() as bb:
        return await filaman.overview(bb)


@app.post("/api/notify-test", dependencies=[Auth])
async def notify_test():
    async with Bambuddy() as bb:
        r = await bb.json("POST", "/notifications/app-message", json={"title": "Farmhand", "message": "Messages from Farmhand arrive here."})
    return {"channels": r.get("channels", 0)}


class ShopBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(max_length=300)
    ck: str = Field("", max_length=200)
    cs: str = Field("", max_length=200)
    enabled: bool = True
    import_statuses: list[str] = Field(["processing"], min_length=1, max_length=20)
    done_status: str = Field("completed", min_length=1, max_length=40)


async def _check_shop(body: ShopBody, url: str, ck: str, cs: str) -> tuple[str, str | None, bool]:
    probe = Woo({"url": url, "ck": ck, "cs": cs, "auth_mode": "basic"})
    async with probe as woo:
        await woo.json("GET", "wc/v3/orders", {"per_page": 1})
        plugin, filament = await woo.plugins()
        return woo.mode, plugin, filament


def _statuses(body: ShopBody) -> str:
    found = [s.strip().lower().removeprefix("wc-") for s in body.import_statuses if s.strip()]
    if not found:
        raise HTTPException(400, "Name at least one order status to bring in.")
    return json.dumps(found)


@app.post("/api/shops", dependencies=[Auth])
async def add_shop(body: ShopBody):
    if not body.ck.startswith("ck_") or not body.cs.startswith("cs_"):
        raise HTTPException(400, "The consumer key starts with ck_ and the consumer secret with cs_.")
    url, ck, cs = clean_url(body.url), security.encrypt(body.ck.strip()), security.encrypt(body.cs.strip())
    if db.val("SELECT 1 FROM shops WHERE url=?", url):
        raise HTTPException(409, "That shop is already connected.")
    mode, plugin, filament = await _check_shop(body, url, ck, cs)
    sid = db.run(
        "INSERT INTO shops(name,url,ck,cs,auth_mode,enabled,import_statuses,done_status,tracking_plugin,filament_stock) VALUES(?,?,?,?,?,?,?,?,?,?)",
        body.name.strip(), url, ck, cs, mode, int(body.enabled), _statuses(body), body.done_status.strip().removeprefix("wc-"), plugin, int(filament),
    ).lastrowid
    _background(worker.sync_shop(sid))
    return {"id": sid}


@app.put("/api/shops/{shop_id}", dependencies=[Auth])
async def edit_shop(shop_id: int, body: ShopBody):
    s = db.one("SELECT * FROM shops WHERE id=?", shop_id)
    if not s:
        raise HTTPException(404, "No such shop.")
    url = clean_url(body.url)
    if url != s["url"] and not (body.ck and body.cs):
        raise HTTPException(400, "Enter the API key and secret again when you change the address.")
    ck = security.encrypt(body.ck.strip()) if body.ck else s["ck"]
    cs = security.encrypt(body.cs.strip()) if body.cs else s["cs"]
    mode, plugin, filament = await _check_shop(body, url, ck, cs) if body.enabled else (s["auth_mode"], s["tracking_plugin"], s["filament_stock"])
    db.run(
        """UPDATE shops SET name=?,url=?,ck=?,cs=?,auth_mode=?,enabled=?,import_statuses=?,done_status=?,tracking_plugin=?,filament_stock=?,
           swept_at=NULL WHERE id=?""",
        body.name.strip(), url, ck, cs, mode, int(body.enabled), _statuses(body), body.done_status.strip().removeprefix("wc-"), plugin, int(filament), shop_id,
    )
    _background(worker.sync_shop(shop_id))
    return {"id": shop_id}


@app.delete("/api/shops/{shop_id}", dependencies=[Auth])
async def delete_shop(shop_id: int):
    if db.val("SELECT 1 FROM orders WHERE shop_id=? AND state IN ('todo','production','pack')", shop_id):
        raise HTTPException(409, "It still has open orders. Ship them or set them aside first, or switch the shop off instead.")
    db.run("DELETE FROM shops WHERE id=?", shop_id)
    return {"ok": True}


_running: set[asyncio.Task] = set()


def _background(coro) -> None:
    task = asyncio.create_task(coro)
    _running.add(task)  # the loop itself keeps only a weak reference
    task.add_done_callback(_running.discard)


@app.post("/api/sync", dependencies=[Auth])
async def sync_now(full: bool = False):
    async def every_shop():
        for s in db.rows("SELECT id FROM shops WHERE enabled=1"):
            await worker.sync_shop(s["id"], sweep=True, full=full)

    if full:  # can take minutes in a big shop
        _background(every_shop())
        return {"ok": True}
    await every_shop()
    worker.kick()
    return {"ok": True}


@app.get("/healthz")
async def healthz():
    db.val("SELECT 1")
    return {"ok": True}


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")
