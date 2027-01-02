"""Background sync with the shops and Bambuddy."""

import asyncio
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

from . import db, designs, engine, filaman
from .bambuddy import Bambuddy, BambuddyError
from .woo import FILAMENT_STOCK, Woo, WooError

log = logging.getLogger("farmhand")

STATUS = {"bb_ok": None, "bb_error": None, "bb_version": None, "bb_alerted": False}
LIVE: dict[int, list[dict]] = {}  # batch id -> its waiting and running prints
_bb_lock = asyncio.Lock()
_ship_lock = asyncio.Lock()
_shop_locks: dict[int, asyncio.Lock] = {}
_kick = asyncio.Event()
_kick_files = asyncio.Event()
_failures: dict[int, int] = {}  # failed syncs in a row, per shop
_products_checked: dict[int, float] = {}


def kick() -> None:
    """Run the Bambuddy sync now instead of at the next tick."""
    _kick.set()
    _kick_files.set()


def install_id() -> str:
    v = db.get("install_id")
    if not v:
        v = secrets.token_hex(6)
        db.put("install_id", v)
    return v


# ---- WooCommerce ----------------------------------------------------------


def _images(p: dict) -> str | None:
    img = p.get("image") or next(iter(p.get("images") or []), None)
    return img.get("src") if img else None


def save_product(shop_id: int, p: dict, parent: dict | None = None) -> int:
    pid, vid = (parent["id"], p["id"]) if parent else (p["id"], 0)
    attrs = [a.get("name") or a.get("slug") or "" for a in p.get("attributes") or []] if parent else []
    # "Any size" variations leave an attribute out; the order line still names it.
    if parent:
        attrs += [a["name"] for a in parent.get("attributes") or [] if a.get("variation")]
    values = (
        engine.plain((parent or p).get("name")) or "Unnamed",
        ", ".join(engine.plain(a.get("option")) for a in p.get("attributes") or []) if parent else "",
        p.get("sku") or "", _images(p) or (_images(parent) if parent else None),
        int(bool(p.get("virtual"))), json.dumps(sorted(set(attrs))),
    )
    db.run(
        """INSERT INTO products(shop_id,woo_pid,woo_vid,name,variant,sku,image,digital,attrs) VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(shop_id,woo_pid,woo_vid) DO UPDATE SET name=excluded.name, variant=excluded.variant,
           sku=excluded.sku, image=excluded.image, digital=excluded.digital, attrs=excluded.attrs, removed=0""",
        shop_id, pid, vid, *values,
    )
    return db.val("SELECT id FROM products WHERE shop_id=? AND woo_pid=? AND woo_vid=?", shop_id, pid, vid)


PRODUCT_FIELDS = "id,name,type,sku,virtual,images,attributes,variations,date_modified_gmt"
VARIATION_FIELDS = "id,sku,virtual,image,attributes"
ORDER_FIELDS = ("id,number,status,date_paid_gmt,date_created_gmt,total,currency,customer_note,billing,shipping,"
                "shipping_lines,line_items,refunds")
_absent: dict[tuple[int, int, int], float] = {}  # items of orders the shop no longer has


async def _take_product(woo: Woo, shop_id: int, p: dict, run: str | None = None) -> None:
    if p.get("type") in ("grouped", "external"):
        return
    stamp = p.get("date_modified_gmt")
    if p.get("type") in ("variable", "variable-subscription"):
        have = {r["woo_vid"] for r in db.rows(
            "SELECT woo_vid FROM products WHERE shop_id=? AND woo_pid=? AND removed=0 AND stamp=?", shop_id, p["id"], stamp)}
        # One request per product is what makes a sync heavy. Skip the unchanged.
        if not stamp or not p.get("variations") or set(p["variations"]) != have:
            variations, _ = await woo.pages(f"wc/v3/products/{p['id']}/variations", {"_fields": VARIATION_FIELDS})
            with db.tx():
                db.run("UPDATE products SET stamp=NULL WHERE shop_id=? AND woo_pid=?", shop_id, p["id"])
                for v in variations:
                    db.run("UPDATE products SET stamp=? WHERE id=?", stamp, save_product(shop_id, v, p))
        db.run("UPDATE products SET seen_run=? WHERE shop_id=? AND woo_pid=? AND stamp IS ?", run, shop_id, p["id"], stamp)
        return
    db.run("UPDATE products SET stamp=?, seen_run=? WHERE id=?", stamp, run, save_product(shop_id, p))


async def sync_products(shop_id: int, full: bool = False) -> None:
    """A full run works page by page and remembers where it was, so a shop that
    stops answering halfway isn't asked for everything again."""
    shop = db.one("SELECT * FROM shops WHERE id=?", shop_id)
    base = {"status": "any", "orderby": "id", "order": "asc", "_fields": PRODUCT_FIELDS}
    async with Woo(shop, gentle=True) as woo:
        run = json.loads(shop["product_run"]) if shop["product_run"] else None
        if run is None and (full or not shop["product_cursor"]):
            run = {"id": secrets.token_hex(4), "page": 1, "from": _cursor(None)}
        if run is None:
            changed, clock = await woo.pages(
                "wc/v3/products", {**base, "modified_after": shop["product_cursor"], "dates_are_gmt": "true"}, size=20)
            for p in changed:
                await _take_product(woo, shop_id, p)
            db.run("UPDATE shops SET product_cursor=? WHERE id=?", _cursor(clock), shop_id)
            return
        while True:
            db.run("UPDATE shops SET product_run=? WHERE id=?", json.dumps(run), shop_id)
            page = await woo.json("GET", "wc/v3/products", {**base, "per_page": 20, "page": run["page"]})
            for p in page:
                await _take_product(woo, shop_id, p, run["id"])
            if len(page) < 20:
                break
            run["page"] += 1
        with db.tx():
            db.run("UPDATE products SET removed=1 WHERE shop_id=? AND removed=0 AND seen_run IS NOT ?", shop_id, run["id"])
            db.run("UPDATE shops SET products_at=?, product_cursor=?, product_run=NULL WHERE id=?", db.now(), run["from"], shop_id)


def _cursor(clock: datetime | None) -> str:
    return ((clock or datetime.now(timezone.utc)) - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%S")


async def _take_order(woo: Woo, shop: dict, o: dict) -> None:
    known = db.one("SELECT id, state FROM orders WHERE shop_id=? AND woo_id=?", shop["id"], o["id"])
    if not known and o.get("status") not in json.loads(shop["import_statuses"]):
        return
    if known and known["state"] == "shipped":
        return
    for li in o.get("line_items") or []:
        pid, vid = li.get("product_id") or 0, li.get("variation_id") or 0
        key = (shop["id"], pid, vid)
        if pid and _absent.get(key, 0) < time.time() and not db.val(
            "SELECT 1 FROM products WHERE shop_id=? AND woo_pid=? AND woo_vid=?", *key
        ):
            _absent[key] = time.time() + 6 * 3600
            try:
                await _take_product(woo, shop["id"], await woo.json("GET", f"wc/v3/products/{pid}", {"_fields": PRODUCT_FIELDS}))
            except WooError as e:
                if e.status != 404:  # deleted in the shop: the order still comes in
                    _absent.pop(key, None)
                    raise
    refunded = await woo.refunded(o["id"]) if o.get("refunds") else {}
    new_id = engine.upsert(shop, o, refunded)
    if new_id and not known and db.get("notify_new"):
        await notify("New order", f"#{o.get('number')} from {shop['name']}")


def wait_minutes(shop_id: int) -> int:
    """Doubles with each failure, up to half an hour, so a shop that is down or
    overloaded gets room to recover."""
    return min(30, int(db.get("poll_minutes")) * 2 ** min(_failures.get(shop_id, 0), 6)) if _failures.get(shop_id) else int(db.get("poll_minutes"))


async def sync_shop(shop_id: int, sweep: bool = False, full: bool = False) -> None:
    """Orders first, then products: those can wait, orders can't."""
    lock = _shop_locks.setdefault(shop_id, asyncio.Lock())
    async with lock:
        shop = db.one("SELECT * FROM shops WHERE id=?", shop_id)
        if not shop or not shop["enabled"]:
            return
        try:
            async with Woo(shop, gentle=True) as woo:
                sweep = sweep or not shop["cursor"] or not shop["swept_at"] or _age(shop["swept_at"]) > timedelta(hours=1)
                clock = None
                if shop["cursor"]:
                    changed, clock = await woo.pages(
                        "wc/v3/orders",
                        {"modified_after": shop["cursor"], "dates_are_gmt": "true", "orderby": "id", "order": "asc", "_fields": ORDER_FIELDS},
                    )
                    for o in changed:
                        await _take_order(woo, shop, o)
                if sweep:
                    # Catches whatever a missed poll or a changed clock left out.
                    paid, sweep_clock = await woo.pages(
                        "wc/v3/orders",
                        {"status": ",".join(json.loads(shop["import_statuses"])), "orderby": "id", "order": "asc", "_fields": ORDER_FIELDS},
                    )
                    clock = clock or sweep_clock
                    for o in paid:
                        await _take_order(woo, shop, o)
                    listed = {o["id"] for o in paid}
                    rest = [r["woo_id"] for r in db.rows(
                        "SELECT woo_id FROM orders WHERE shop_id=? AND state IN ('todo','production','pack')", shop_id) if r["woo_id"] not in listed]
                    for i in range(0, len(rest), 50):
                        found, _ = await woo.pages("wc/v3/orders", {
                            "include": ",".join(map(str, rest[i:i + 50])), "status": "any", "_fields": ORDER_FIELDS})
                        for o in found:
                            listed.add(o["id"])
                            await _take_order(woo, shop, o)
                    for mine in ({"woo_id": w} for w in rest if w not in listed):
                        # Trashed orders vanish from listings without a trace.
                        try:
                            o = await woo.json("GET", f"wc/v3/orders/{mine['woo_id']}", {"_fields": ORDER_FIELDS})
                        except WooError as e:
                            if e.status != 404:
                                raise
                            o = {"id": mine["woo_id"], "status": "trash", "line_items": []}
                        await _take_order(woo, shop, o)
                    db.run("UPDATE shops SET swept_at=? WHERE id=?", db.now(), shop_id)
                    # Plugins come and go without anyone telling Farmhand.
                    try:
                        db.run("UPDATE shops SET filament_stock=? WHERE id=?", int((await woo.plugins())[1]), shop_id)
                    except WooError:
                        pass  # some security plugins hide this list; orders matter more
                db.run("UPDATE shops SET cursor=? WHERE id=?", _cursor(clock), shop_id)
            stale = not shop["products_at"] or _age(shop["products_at"]) > timedelta(hours=24)
            if full or stale or time.time() - _products_checked.get(shop_id, 0) > 1800:
                await sync_products(shop_id, full=full or stale)
                _products_checked[shop_id] = time.time()
            _failures.pop(shop_id, None)
            db.run("UPDATE shops SET last_ok=?, last_error=NULL, alerted=0 WHERE id=?", db.now(), shop_id)
        except WooError as e:
            _failures[shop_id] = _failures.get(shop_id, 0) + 1
            db.run("UPDATE shops SET last_error=? WHERE id=?", f"{e} Trying again in {wait_minutes(shop_id)} min.", shop_id)
            if not shop["alerted"] and shop["last_ok"] and _age(shop["last_ok"]) > timedelta(minutes=15) and db.get("notify_down"):
                db.run("UPDATE shops SET alerted=1 WHERE id=?", shop_id)
                await notify("Shop unreachable", f"{shop['name']}: {e}")
        except Exception:
            _failures[shop_id] = _failures.get(shop_id, 0) + 1
            log.exception("sync of shop %s failed", shop_id)
            db.run("UPDATE shops SET last_error=? WHERE id=?", "Unexpected error. See the Farmhand log.", shop_id)


def _age(stamp: str) -> timedelta:
    return datetime.now(timezone.utc) - datetime.fromisoformat(stamp.replace("Z", "+00:00"))


async def _despite_crash(send, went_through, what: str, warnings: list[str]) -> None:
    """Send a change to the shop. WooCommerce saves first and then runs other
    plugins and emails; when one of those crashes it answers with an error
    although the change is in. So after such an answer, look before believing it."""
    try:
        await send
    except WooError as e:
        if e.status is not None and e.status < 500:
            raise
        try:
            done = await went_through()
        except WooError:
            done = False
        if not done:
            raise
        warnings.append(f"The shop reported an error ({e.status or 'no answer in time'}) but {what}.")


async def ship(order_id: int, carrier: str, tracking: str, notify_buyer: bool) -> list[str]:
    """Report an order as shipped. Safe to repeat after an error: tracking that
    already reached the shop isn't posted twice. Returns warnings."""
    warnings: list[str] = []
    order = db.one("SELECT * FROM orders WHERE id=?", order_id)
    shop = db.one("SELECT * FROM shops WHERE id=?", order["shop_id"])
    async with _ship_lock:
        order = db.one("SELECT * FROM orders WHERE id=?", order_id)
        if order["state"] != "pack":
            raise WooError("This order isn't waiting to be packed any more.")
        template = next((c["url"] for c in db.get("carriers") if c["name"] == carrier), "")
        link = template.replace("{n}", tracking) if tracking and template else ""
        try:
            async with Woo(shop) as woo:
                # The shop has the last word: it may have been cancelled since the last poll.
                current = await woo.json("GET", f"wc/v3/orders/{order['woo_id']}")
                if current["status"] in engine.DEAD_STATUSES:
                    engine.upsert(shop, current, {})
                    raise WooError(f"The shop has this order as {current['status']}. Don't send it.")
                base = f"wc/v3/orders/{order['woo_id']}"
                if tracking and not order["tracking_posted"]:
                    path = f"{shop['tracking_plugin']}/orders/{order['woo_id']}/shipment-trackings" if shop["tracking_plugin"] else f"{base}/notes"

                    async def tracking_there() -> bool:
                        return any(tracking in str(x.get("tracking_number") or x.get("note") or "") for x in await woo.json("GET", path))

                    if shop["tracking_plugin"]:
                        body = {
                            "custom_tracking_provider": carrier or "Carrier", "custom_tracking_link": link,
                            "tracking_number": tracking, "date_shipped": db.now()[:10],
                        }
                    else:
                        text = f"Your order is on its way with {carrier or 'our carrier'}. Tracking number: {tracking}"
                        body = {"note": f"{text}\n{link}".strip(), "customer_note": notify_buyer}
                    await _despite_crash(woo.call("POST", path, body=body), tracking_there, "the tracking number is saved", warnings)
                    db.run("UPDATE orders SET tracking_posted=1 WHERE id=?", order_id)
                if current["status"] != shop["done_status"]:
                    async def complete() -> bool:
                        return (await woo.json("GET", base))["status"] == shop["done_status"]

                    await _despite_crash(woo.call("PUT", base, body={"status": shop["done_status"]}), complete, "the order is complete", warnings)
        except WooError as e:
            if db.val("SELECT state FROM orders WHERE id=?", order_id) == "pack":
                db.run("UPDATE orders SET error=? WHERE id=?", f"Not shipped: {e}", order_id)
            raise
        with db.tx():
            db.run(
                "UPDATE orders SET carrier=?, tracking=?, tracking_url=?, woo_status=? WHERE id=?",
                carrier or None, tracking or None, link or None, shop["done_status"], order_id,
            )
            collected = order["pickup"] and not carrier and not tracking
            engine.finish(order_id, "Picked up by the buyer." if collected else f"Shipped{' with ' + carrier if carrier else ''}{', ' + tracking if tracking else ''}.")
            for w in warnings:
                engine.log(order_id, w + " An email or another plugin may not have finished.")
    return warnings


# ---- Bambuddy -------------------------------------------------------------


async def _send_batch(bb: Bambuddy, b: dict) -> None:
    spec = json.loads(b["spec"])
    ref = f"{install_id()}-{b['id']}"
    if not spec["file_id"]:
        raise BambuddyError("The part has no print file.", 400)
    due = db.val("SELECT ship_by FROM orders WHERE id=?", b["order_id"]) if b["order_id"] else None
    remote = await bb.ensure_batch(ref, b["name"], spec, b["target"], f"{due}T00:00:00" if due else None)
    db.run("UPDATE batches SET bb_id=? WHERE id=?", remote["id"], b["id"])
    # Runs an earlier try got through before its answer was lost count.
    there = sum(remote[f"{k}_count"] for k in ("pending", "printing", "completed", "failed", "cancelled", "skipped"))
    if there < b["target"]:
        await bb.add_runs(remote["id"], spec, b["target"] - there, b["label"], bool(db.get("manual_start")))
    db.run("UPDATE batches SET state='active', pending=target, error=NULL WHERE id=? AND state='sending'", b["id"])


async def sync_bambuddy() -> None:
    async with _bb_lock:
        if not db.get("bb_url"):
            return
        try:
            async with Bambuddy() as bb:
                for b in db.rows("SELECT * FROM batches WHERE close_remote=1"):
                    # Without an id it may still exist: the answer to an earlier try can have got lost.
                    bb_id = b["bb_id"] or ((await bb.find_batch(f"{install_id()}-{b['id']}")) or {}).get("id")
                    try:
                        if bb_id:
                            await bb.raw("DELETE", f"/queue/batches/{bb_id}")
                    except BambuddyError as e:
                        if e.status != 404:
                            raise
                    db.run("UPDATE batches SET close_remote=0, state=CASE state WHEN 'sending' THEN 'closed' ELSE state END WHERE id=?", b["id"])
                for b in db.rows("SELECT * FROM batches WHERE state='sending' AND close_remote=0 ORDER BY id"):
                    if db.val("SELECT state FROM batches WHERE id=?", b["id"]) != "sending":
                        continue
                    try:
                        await _send_batch(bb, b)
                    except BambuddyError as e:
                        if not e.refused:
                            raise
                        db.run("UPDATE batches SET state='failed', error=? WHERE id=?", f"Bambuddy refused: {e}", b["id"])
                        if b["order_id"]:
                            engine.log(b["order_id"], f"Bambuddy refused: {e}")
                mine = db.rows("SELECT * FROM batches WHERE state='active'")
                if mine:
                    listed = {r["id"]: r for r in await bb.json("GET", "/queue/batches", params={"status": "active", "external_source": "farmhand"})}
                    for b in mine:
                        remote = listed.get(b["bb_id"])
                        if remote is None:
                            try:
                                remote = await bb.json("GET", f"/queue/batches/{b['bb_id']}")
                            except BambuddyError as e:
                                if e.status != 404:
                                    raise
                        engine.record_progress(b["id"], remote)
                engine.allocate()
                await _live(bb, {b["bb_id"]: b["id"] for b in mine})
            STATUS.update(bb_ok=db.now(), bb_error=None, bb_alerted=False)
        except BambuddyError as e:
            STATUS["bb_error"] = str(e)
        except Exception:
            log.exception("sync with Bambuddy failed")
            STATUS["bb_error"] = "Unexpected error. See the Farmhand log."


async def _live(bb: Bambuddy, batches: dict[int, int]) -> None:
    found: dict[int, list[dict]] = {}
    if batches:
        queue = await bb.json("GET", "/queue/", params={"status": "pending,printing"})
        progress: dict[int, dict] = {}
        for q in queue:
            if q.get("batch_id") not in batches:
                continue
            row = {"status": q["status"], "printer": q.get("printer_name"), "manual": q.get("manual_start"), "why": q.get("waiting_reason")}
            pid = q.get("printer_id")
            if q["status"] == "printing" and pid:
                if pid not in progress:
                    try:
                        progress[pid] = await bb.json("GET", f"/printers/{pid}/status")
                    except BambuddyError:
                        progress[pid] = {}
                row |= {"progress": progress[pid].get("progress"), "minutes": progress[pid].get("remaining_time")}
            found.setdefault(batches[q["batch_id"]], []).append(row)
    LIVE.clear()
    LIVE.update(found)


async def notify(title: str, message: str) -> None:
    """Through Bambuddy's own notification channels. Never fatal."""
    if not db.get("bb_url"):
        return
    try:
        async with Bambuddy() as bb:
            body = {"title": title, "message": message}
            if db.get("public_url"):
                body["url"] = db.get("public_url")
            await bb.raw("POST", "/notifications/app-message", json=body)
    except BambuddyError as e:
        log.warning("notification not sent: %s", e)


async def _report_filament() -> None:
    """Say once when the queue needs more of a filament than there is."""
    if not filaman.connected() or not db.get("notify_filament"):
        return
    try:
        async with Bambuddy() as bb:
            rows = (await filaman.overview(bb))["needs"]
    except BambuddyError:
        return
    if filaman.STATUS["error"]:
        return
    lacking = {f"{r['type']} {r['color']}": r for r in rows if r["state"] == "buy"}
    told = set(db.get("filament_told") or [])
    fresh = [r for k, r in lacking.items() if k not in told]
    if set(lacking) != told:
        db.put("filament_told", sorted(lacking))
    if fresh:
        await notify("Not enough filament", ", ".join(
            f"{r['name'] or r['type']}: {r['total']:.0f} g needed, {r['stock']:.0f} g left" for r in fresh[:5]))


async def report() -> None:
    """Tell people about new To do entries, and Bambuddy's sidebar the count."""
    todo = engine.attention()
    told = set(db.get("told") or [])
    fresh = [oid for oid in todo if oid not in told]
    if set(todo) != told:
        db.put("told", sorted(todo))
    if fresh and db.get("notify_todo"):
        numbers = [db.val("SELECT number FROM orders WHERE id=?", oid) for oid in fresh]
        shown = ", ".join(f"#{n}" for n in numbers[:8]) + (" and more" if len(numbers) > 8 else "")
        await notify("1 order needs you" if len(fresh) == 1 else f"{len(fresh)} orders need you", shown)
    today = datetime.now()
    if db.get("notify_pack") and today.hour >= 8 and db.get("pack_told") != today.date().isoformat():
        waiting = db.val("SELECT COUNT(*) FROM orders WHERE state='pack'")
        if waiting:
            db.put("pack_told", today.date().isoformat())
            await notify("Ready to pack", f"{waiting} order{'s' if waiting != 1 else ''} in To pack")
    await _report_filament()
    if db.get("badge") and db.get("public_url") and db.get("bb_url"):
        try:
            async with Bambuddy() as bb:
                await bb.raw("PUT", "/external-links/badge", json={"url": db.get("public_url"), "count": len(todo) + len(engine.to_count())})
        except BambuddyError:
            pass  # no sidebar link yet, or an older Bambuddy


async def shops_loop() -> None:
    due: dict[int, float] = {}
    while True:
        # One after the other: several shops often share one server.
        for s in db.rows("SELECT id FROM shops WHERE enabled=1"):
            if due.get(s["id"], 0) <= time.time():
                await sync_shop(s["id"])
                due[s["id"]] = time.time() + 60 * wait_minutes(s["id"])
                kick()
        await asyncio.sleep(5)


async def tell_printed(shop_id: int) -> None:
    """Tell the shop's Filament Stock plugin which pieces exist. It holds back
    filament for open orders, and FilaMan has already taken off what is printed."""
    shop = db.one("SELECT * FROM shops WHERE id=? AND enabled=1 AND filament_stock=1", shop_id)
    news = engine.untold(shop_id) if shop else {}
    if not news:
        return
    async with Woo(shop, gentle=True) as woo:
        for order_id, lines in news.items():
            woo_id = db.val("SELECT woo_id FROM orders WHERE id=?", order_id)
            try:
                await woo.json("PUT", f"{FILAMENT_STOCK}/orders/{woo_id}/printed", body={"lines": {str(k): v for k, v in lines.items()}})
            except WooError as e:
                if e.status == 404:  # the plugin is gone; the next sweep looks again
                    db.run("UPDATE shops SET filament_stock=0 WHERE id=?", shop_id)
                    return
                if e.status not in (400, 410):  # 410: the order is gone, which the next sweep finds out
                    raise
            # The order can have been removed here while the shop was answering.
            with db.tx():
                if db.val("SELECT 1 FROM orders WHERE id=?", order_id):
                    for line, n in lines.items():
                        db.run("INSERT INTO printed(order_id,line_id,told) VALUES(?,?,?) "
                               "ON CONFLICT(order_id,line_id) DO UPDATE SET told=excluded.told", order_id, line, n)


async def printed_loop() -> None:
    """Apart from the order sync, so a shop that fails here can't hold up orders."""
    rest: dict[int, float] = {}
    while True:
        for s in db.rows("SELECT id FROM shops WHERE enabled=1 AND filament_stock=1"):
            if rest.get(s["id"], 0) > time.time():
                continue
            try:
                await tell_printed(s["id"])
            except WooError as e:
                log.warning("shop %s wasn't told what is printed: %s", s["id"], e)
                rest[s["id"]] = time.time() + 300
            except Exception:
                log.exception("telling shop %s what is printed failed", s["id"])
                rest[s["id"]] = time.time() + 300
        await asyncio.sleep(20)


async def files_loop() -> None:
    """Print files that come with orders. Apart from the queue, because fetching
    one can take a while."""
    while True:
        _kick_files.clear()
        try:
            await designs.sync()
        except Exception:
            log.exception("print file tick failed")
        try:
            await asyncio.wait_for(_kick_files.wait(), 15)
        except asyncio.TimeoutError:
            pass


async def bambuddy_loop() -> None:
    last_report = 0.0
    loop = asyncio.get_running_loop()
    while True:
        try:
            _kick.clear()
            await sync_bambuddy()
            if loop.time() - last_report > 60:
                last_report = loop.time()
                await report()
        except Exception:
            log.exception("background tick failed")
        try:
            await asyncio.wait_for(_kick.wait(), 15)
        except asyncio.TimeoutError:
            pass
