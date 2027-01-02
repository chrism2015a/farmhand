"""Orders, stock and plates. No network access in this file.

The model, in short:

* A *part* is one printed thing: a plate of a Bambuddy library file that yields
  ``per_plate`` pieces. A product needs some number of pieces of some parts.
* All good pieces of a part sit on one shelf, whichever order they were printed
  for. Orders hold *allocations* on the shelf, oldest order first.
* Sending an order works out what the shelf and the plates already queued don't
  cover, and queues whole plates for exactly that. Spare pieces from a plate go
  to the shelf and count for the next order.
* An order whose missing pieces no plate will bring is *short*: a print failed,
  was cancelled, or pieces were scrapped. That needs a person, so nothing is
  reprinted by itself.
* A part's filament can be changed for one order when it's sent. That order's
  need is then its *own*: its pieces never touch the shelf, because everything on
  the shelf is taken to be interchangeable.
"""

import html
import json
import math
import re
from datetime import datetime, timedelta

from . import db

OPEN = ("todo", "production", "pack")
DEAD_STATUSES = ("cancelled", "refunded", "failed", "trash")


def log(order_id: int, text: str) -> None:
    db.run("INSERT INTO events(order_id,at,text) VALUES(?,?,?)", order_id, db.now(), text)


def add_working_days(start: datetime, days: int) -> datetime:
    while days > 0:
        start += timedelta(days=1)
        if start.weekday() < 5:
            days -= 1
    return start


# ---- stock ---------------------------------------------------------------


def move_stock(part_id: int, delta: int, reason: str) -> None:
    if not delta:
        return
    db.run("UPDATE parts SET on_shelf=MAX(0,on_shelf+?) WHERE id=?", delta, part_id)
    balance = db.val("SELECT on_shelf FROM parts WHERE id=?", part_id)
    db.run(
        "INSERT INTO stock_log(part_id,at,delta,balance,reason) VALUES(?,?,?,?,?)",
        part_id, db.now(), delta, balance, reason,
    )


def incoming(part_id: int) -> int:
    """Pieces that queued and running plates will still bring, and pieces
    printed for the shelf that nobody has counted in yet."""
    uncounted = db.val("SELECT COALESCE(SUM(to_count),0) FROM batches WHERE part_id=? AND own=0", part_id)
    return uncounted + db.val(
        """SELECT COALESCE(SUM(per_plate * CASE WHEN close_remote THEN printing WHEN state='sending' THEN target-credited
             ELSE pending+printing END),0)
           FROM batches WHERE part_id=? AND own=0 AND state IN ('sending','active')""",
        part_id,
    )


def spare(part_id: int) -> int:
    """Pieces on the shelf or on the way that no order needs yet."""
    needed = db.val("SELECT COALESCE(SUM(n.qty),0) FROM needs n JOIN orders o ON o.id=n.order_id "
                    "WHERE n.part_id=? AND n.own=0 AND o.state IN ('production','pack')", part_id)
    return max(0, db.val("SELECT on_shelf FROM parts WHERE id=?", part_id) + incoming(part_id) - needed)


def own_incoming(order_id: int, part_id: int) -> int:
    return db.val(
        """SELECT COALESCE(SUM(per_plate * CASE WHEN close_remote THEN printing WHEN state='sending' THEN target-credited
             ELSE pending+printing END),0)
           FROM batches WHERE order_id=? AND part_id=? AND own=1 AND state IN ('sending','active')""",
        order_id, part_id,
    )


def allocate() -> None:
    """Share the shelves out over the orders in work, oldest first, and move
    orders between In production and To pack to match."""
    with db.tx():
        open_needs = db.rows(
            """SELECT n.*, o.state FROM needs n JOIN orders o ON o.id=n.order_id
               WHERE o.state IN ('production','pack') AND n.own=0 ORDER BY o.released_at, o.id"""
        )
        by_part: dict[int, list[dict]] = {}
        for n in open_needs:
            by_part.setdefault(n["part_id"], []).append(n)
        for part_id, needs in by_part.items():
            free = db.val("SELECT on_shelf FROM parts WHERE id=?", part_id) - sum(n["allocated"] for n in needs)
            # The shelf was corrected downwards: the newest orders give back first.
            for n in reversed(needs):
                if free >= 0:
                    break
                give = min(n["allocated"], -free)
                n["allocated"] -= give
                free += give
            for n in needs:
                take = max(0, min(free, n["qty"] - n["allocated"]))
                n["allocated"] += take
                free -= take
                db.run(
                    "UPDATE needs SET allocated=? WHERE order_id=? AND part_id=? AND allocated<>?",
                    n["allocated"], n["order_id"], part_id, n["allocated"],
                )
        for o in db.rows("SELECT id, state FROM orders WHERE state IN ('production','pack')"):
            missing = db.val("SELECT COALESCE(SUM(qty-allocated),0) FROM needs WHERE order_id=?", o["id"])
            if o["state"] == "production" and not missing:
                db.run("UPDATE orders SET state='pack' WHERE id=?", o["id"])
                log(o["id"], "Everything is on the shelf. Ready to pack.")
            elif o["state"] == "pack" and missing:
                db.run("UPDATE orders SET state='production' WHERE id=?", o["id"])
                log(o["id"], "Pieces are missing again. Back in production.")


def shortages() -> dict[int, dict[int, int]]:
    """{order_id: {part_id: pieces}} that neither shelf nor queue will cover."""
    out: dict[int, dict[int, int]] = {}
    supply: dict[int, int] = {}
    for n in db.rows(
        """SELECT n.* FROM needs n JOIN orders o ON o.id=n.order_id
           WHERE o.state='production' AND n.qty>n.allocated ORDER BY o.released_at, o.id"""
    ):
        if n["own"]:
            coming = own_incoming(n["order_id"], n["part_id"])
            if n["qty"] - n["allocated"] > coming:
                out.setdefault(n["order_id"], {})[n["part_id"]] = n["qty"] - n["allocated"] - coming
            continue
        left = supply.setdefault(n["part_id"], incoming(n["part_id"]))
        missing = n["qty"] - n["allocated"]
        covered = min(left, missing)
        supply[n["part_id"]] = left - covered
        if missing > covered:
            out.setdefault(n["order_id"], {})[n["part_id"]] = missing - covered
    return out


# ---- plates --------------------------------------------------------------


def same_filament(a: list[dict], b: list[dict]) -> bool:
    def key(colors):
        return sorted((c["slot_id"], c["type"].upper(), c["color"].lstrip("#")[:6].lower(), c.get("tray_info_idx") or "") for c in colors)

    return key(a) == key(b)


def _to_check(order_id: int, part_id: int, pieces: int) -> None:
    """Pieces in an order's own filament that it no longer needs: a person
    decides whether they count as stock."""
    if pieces > 0:
        db.run("UPDATE batches SET to_count=to_count+? WHERE id=(SELECT MAX(id) FROM batches WHERE order_id=? AND part_id=? AND own=1)",
               pieces, order_id, part_id)


def choose(order_id: int, choices: list[dict]) -> None:
    """Printer and filament for this order only, instead of the part's own."""
    for c in choices:
        need = db.one("SELECT * FROM needs WHERE order_id=? AND part_id=?", order_id, c["part_id"])
        if not need:
            continue
        usual = json.loads(db.val("SELECT colors FROM parts WHERE id=?", c["part_id"]))
        own = need["own"] or c.get("fresh") or not same_filament(usual, c["colors"])
        if own and not need["own"] and need["allocated"]:
            number = db.val("SELECT number FROM orders WHERE id=?", order_id)
            move_stock(c["part_id"], -need["allocated"], f"Kept for #{number}")
        db.run("UPDATE needs SET own=?, choice=? WHERE order_id=? AND part_id=?", int(own), json.dumps(c), order_id, c["part_id"])


def queue_plates(part_id: int, plates: int, order_id: int | None, reprint: bool = False, choice: dict | None = None, own: bool = False) -> int:
    """Record plates to print. The worker sends them to Bambuddy."""
    part = db.one("SELECT * FROM parts WHERE id=?", part_id)
    number = db.val("SELECT number FROM orders WHERE id=?", order_id) if order_id else None
    spec = {k: part[k] for k in ("file_id", "plate_id", "plate_name", "target_model", "printer_id", "printer_name")}
    spec["colors"] = json.loads(part["colors"])
    if choice:
        spec |= {k: choice.get(k) for k in ("target_model", "printer_id", "printer_name", "colors")}
    return db.run(
        """INSERT INTO batches(part_id,order_id,name,label,target,per_plate,spec,created_at,reprint,own) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        part_id, order_id, part["name"] if part["one_off"] else f"#{number} {part['name']}" if number else f"Stock: {part['name']}",
        f"#{number}" if number else "Stock", plates, part["per_plate"], json.dumps(spec), db.now(), int(reprint), int(own),
    ).lastrowid


def _close_dead(order_id: int, part_id: int) -> None:
    """Failed leftovers of this order would sit in Bambuddy as owed forever."""
    db.run(
        """UPDATE batches SET state='closed', close_remote=(bb_id IS NOT NULL)
           WHERE order_id=? AND part_id=? AND (state='failed' OR (state='active' AND pending+printing=0))""",
        order_id, part_id,
    )


def mark_printed(order_id: int) -> int:
    """The missing pieces exist after all: put them on the shelf, for this order."""
    total = 0
    with db.tx():
        number = db.val("SELECT number FROM orders WHERE id=?", order_id)
        for part_id, pieces in shortages().get(order_id, {}).items():
            _close_dead(order_id, part_id)
            if not db.val("SELECT own FROM needs WHERE order_id=? AND part_id=?", order_id, part_id):
                move_stock(part_id, pieces, f"Marked as printed for #{number}")
            db.run("UPDATE needs SET allocated=allocated+? WHERE order_id=? AND part_id=?", pieces, order_id, part_id)
            total += pieces
        if total:
            log(order_id, f"{total} missing piece{'s' if total != 1 else ''} marked as printed.")
        allocate()
    return total


def count_in(batch_id: int, checked: int, good: int) -> None:
    """Pieces printed for the shelf passed their check, or didn't."""
    with db.tx():
        b = db.one("SELECT * FROM batches WHERE id=?", batch_id)
        db.run("UPDATE batches SET to_count=to_count-? WHERE id=?", checked, batch_id)
        bad = checked - good
        move_stock(b["part_id"], good, "Counted in after printing" + (f", {bad} left out" if bad else ""))
        allocate()


def print_missing(order_id: int, reprint: bool = False) -> int:
    """Queue plates for what this order is short of. Returns the plate count."""
    total = 0
    with db.tx():
        for part_id, pieces in shortages().get(order_id, {}).items():
            _close_dead(order_id, part_id)
            per = db.val("SELECT per_plate FROM parts WHERE id=?", part_id)
            plates = math.ceil(pieces / per)
            need = db.one("SELECT own, choice FROM needs WHERE order_id=? AND part_id=?", order_id, part_id)
            queue_plates(part_id, plates, order_id, reprint, json.loads(need["choice"]) if need["choice"] else None, bool(need["own"]))
            total += plates
        if total:
            log(order_id, f"Queued {total} plate{'s' if total != 1 else ''} for printing.")
    return total


# ---- orders --------------------------------------------------------------


def items_of(order_id: int) -> list[dict]:
    return db.rows(
        """SELECT i.*, p.mode, p.digital, p.ignore_options, p.image, p.variant, d.state file_state, d.part_id file_part FROM items i
           LEFT JOIN products p ON p.id=i.product_id
           LEFT JOIN designs d ON d.order_id=i.order_id AND d.line_id=i.line_id WHERE i.order_id=? ORDER BY i.id""",
        order_id,
    )


def import_statuses(shop_id: int) -> list[str]:
    return json.loads(db.val("SELECT import_statuses FROM shops WHERE id=?", shop_id))


def blockers(order: dict, items: list[dict] | None = None) -> list[str]:
    """Why an order in To do can't go by itself. Codes, most fundamental first."""
    items = items if items is not None else items_of(order["id"])
    out = []
    if order["woo_status"] not in import_statuses(order["shop_id"]):
        out.append("unpaid")
    live = [i for i in items if i["qty"] > 0 and not i["skip"] and not i["digital"]]
    if any(i["mode"] is None and not i["file_state"] for i in live):
        out.append("setup")
    if any(i["file_state"] and i["file_state"] != "ready" for i in live):
        out.append("file")
    if not order["approved"]:
        # A file made for one buyer is always looked at first, whatever the settings.
        if any(i["file_state"] or (json.loads(i["options"]) and not i["ignore_options"]) for i in live):
            out.append("personalised")
        if not db.get("auto_send"):
            out.append("held")
    return out


def wanted(order_id: int) -> dict[int, int]:
    need: dict[int, int] = {}
    for i in items_of(order_id):
        if i["skip"] or i["digital"]:
            continue
        if i["file_state"]:
            if i["file_part"] and i["qty"]:
                need[i["file_part"]] = need.get(i["file_part"], 0) + i["qty"]
            continue
        if i["mode"] != "print":
            continue
        for pp in db.rows("SELECT part_id, qty FROM product_parts WHERE product_id=?", i["product_id"]):
            if i["qty"]:
                need[pp["part_id"]] = need.get(pp["part_id"], 0) + pp["qty"] * i["qty"]
    return need


def printed_lines(order_id: int) -> dict[int, int]:
    """{line_id: how many of it exist}, for the lines of an order that are printed.

    Pieces are shared out over the lines from the top. A product of several parts
    counts once all of them are there."""
    left = {n["part_id"]: n["allocated"] for n in db.rows("SELECT part_id, allocated FROM needs WHERE order_id=?", order_id)}
    out: dict[int, int] = {}
    for i in items_of(order_id):
        if i["skip"] or i["digital"] or not i["qty"]:
            continue
        if i["file_state"]:
            parts = {i["file_part"]: 1} if i["file_part"] else {}
        elif i["mode"] == "print":
            parts = {p["part_id"]: p["qty"] for p in db.rows("SELECT part_id, qty FROM product_parts WHERE product_id=? AND qty>0", i["product_id"])}
        else:
            parts = {}
        if not parts:
            continue
        done = min(i["qty"], *(left.get(p, 0) // qty for p, qty in parts.items()))
        for p, qty in parts.items():
            left[p] = left.get(p, 0) - done * qty
        out[i["line_id"]] = done
    return out


def untold(shop_id: int) -> dict[int, dict[int, int]]:
    """{order_id: {line_id: printed}} that the shop doesn't know yet."""
    out: dict[int, dict[int, int]] = {}
    for o in db.rows("SELECT id FROM orders WHERE shop_id=? AND state IN ('production','pack') ORDER BY id", shop_id):
        told = {r["line_id"]: r["told"] for r in db.rows("SELECT line_id, told FROM printed WHERE order_id=?", o["id"])}
        news = {line: n for line, n in printed_lines(o["id"]).items() if n != told.get(line, 0)}
        if news:
            out[o["id"]] = news
    return out


def set_needs(order_id: int) -> None:
    need = wanted(order_id)
    held = {n["part_id"]: n for n in db.rows("SELECT * FROM needs WHERE order_id=?", order_id)}
    db.run("DELETE FROM needs WHERE order_id=?", order_id)
    for part_id, old in held.items():
        if old["own"]:
            _to_check(order_id, part_id, old["allocated"] - need.get(part_id, 0))
    for part_id, qty in need.items():
        old = held.get(part_id) or {"allocated": 0, "own": 0, "choice": None}
        db.run("INSERT INTO needs(order_id,part_id,qty,allocated,own,choice) VALUES(?,?,?,?,?,?)",
               order_id, part_id, qty, min(qty, old["allocated"]), old["own"], old["choice"])
        db.run("UPDATE parts SET archived=0 WHERE id=?", part_id)


def release(order_id: int, choices: list[dict] | None = None) -> bool:
    """Send an order to production if nothing blocks it."""
    with db.tx():
        order = db.one("SELECT * FROM orders WHERE id=?", order_id)
        if not order or order["state"] != "todo" or blockers(order):
            return False
        set_needs(order_id)
        choose(order_id, choices or [])
        db.run("UPDATE orders SET state='production', released_at=?, error=NULL WHERE id=?", db.now(), order_id)
        log(order_id, "Sent to production.")
        allocate()
        print_missing(order_id)
    return True


def release_ready() -> None:
    for o in db.rows("SELECT id FROM orders WHERE state='todo' ORDER BY placed_at, id"):
        release(o["id"])


def _drop_needs(order_id: int) -> None:
    for n in db.rows("SELECT * FROM needs WHERE order_id=? AND own=1", order_id):
        _to_check(order_id, n["part_id"], n["allocated"])
    db.run("DELETE FROM needs WHERE order_id=?", order_id)


def cancel(order_id: int, reason: str, set_aside: bool = False) -> None:
    with db.tx():
        _drop_needs(order_id)
        queued = db.val(
            "SELECT COUNT(*) FROM batches WHERE order_id=? AND state IN ('sending','active') AND (pending>0 OR state='sending')",
            order_id,
        )
        db.run(
            "UPDATE orders SET state='cancelled', set_aside=?, closed_at=?, pending_items=NULL, error=NULL, leftover=? WHERE id=?",
            int(set_aside), db.now(), int(bool(queued)), order_id,
        )
        log(order_id, reason)
        allocate()


def finish(order_id: int, text: str) -> None:
    """The parcel is gone: its pieces leave the shelf."""
    with db.tx():
        order = db.one("SELECT number, state FROM orders WHERE id=?", order_id)
        if order["state"] == "shipped":
            return
        number = order["number"]
        for n in db.rows("SELECT * FROM needs WHERE order_id=? AND allocated>0 AND own=0", order_id):
            move_stock(n["part_id"], -n["allocated"], f"Shipped with #{number}")
        db.run("DELETE FROM needs WHERE order_id=?", order_id)
        db.run(
            "UPDATE orders SET state='shipped', closed_at=?, error=NULL, pending_items=NULL WHERE id=?", db.now(), order_id
        )
        log(order_id, text)
        allocate()


def plain(text) -> str:
    """WooCommerce sends names and options as HTML; keep the text."""
    return html.unescape(re.sub(r"<[^>]+>", " ", str(text or ""))).strip()


def options_of(line: dict, attrs: list[str]) -> list[dict]:
    """What the buyer typed or picked beyond the variation itself."""

    def norm(s) -> str:
        return str(s).lower().removeprefix("attribute_").removeprefix("pa_").replace("-", " ").replace("_", " ").strip()

    known = {norm(a) for a in attrs}
    out = []
    for m in line.get("meta_data") or []:
        key = str(m.get("key") or "")
        shown_key, shown = m.get("display_key") or key, m.get("display_value")
        if not key or key.startswith("_") or norm(key) in known or norm(shown_key) in known:
            continue
        if shown is None:
            shown = m.get("value")
        if isinstance(shown, (dict, list)) or shown in (None, ""):
            continue
        out.append({"name": plain(shown_key)[:80], "value": plain(shown)[:300]})
    return out


def design_of(line: dict) -> dict | None:
    """The one-off print file that Photo to Lithophane keeps with an order line."""
    d = next((m.get("value") for m in line.get("meta_data") or [] if m.get("key") == "_ptl_design"), None)
    try:
        if d["mode"] in ("mono", "colour") and 0 < float(d["w"]) < 2000 and 0 < float(d["h"]) < 2000:
            return {"mode": d["mode"], "w": float(d["w"]), "h": float(d["h"])}
    except (KeyError, TypeError, ValueError):
        pass
    return None


def set_design_file(order_id: int, line_id: int, file: dict, filaments: int | None, picked: bool) -> bool:
    """A sliced file for an order line with its own design. It becomes a part
    that only this line uses. False if the order has moved on meanwhile."""
    with db.tx():
        d = db.one("""SELECT d.*, o.number, o.state order_state FROM designs d JOIN orders o ON o.id=d.order_id
                      WHERE d.order_id=? AND d.line_id=?""", order_id, line_id)
        if not d or d["order_state"] != "todo":
            return False
        size = f"{d['w']:g} × {d['h']:g} mm"
        v = {**file, "name": f"#{d['number']} Lithophane {d['mode']} {size}", "per_plate": 1, "colors": "[]",
             "printer_id": None, "printer_name": None, "plate_name": None, "one_off": 1}
        if d["part_id"]:
            db.run(f"UPDATE parts SET {','.join(k + '=?' for k in v)} WHERE id=?", *v.values(), d["part_id"])
            part_id = d["part_id"]
        else:
            part_id = db.run(f"INSERT INTO parts({','.join(v)}) VALUES({','.join('?' * len(v))})", *v.values()).lastrowid
        db.run("UPDATE designs SET state='ready', error=NULL, part_id=?, filaments=?, picked=? WHERE order_id=? AND line_id=?",
               part_id, filaments, int(picked), order_id, line_id)
        log(order_id, f"Prints from {file['file_name']}.")
        release(order_id)
    return True


def parse_items(shop_id: int, woo: dict, refunded: dict[int, int]) -> list[dict]:
    out = []
    for li in woo.get("line_items") or []:
        product = db.one(
            "SELECT id, attrs FROM products WHERE shop_id=? AND woo_pid=? AND woo_vid=?",
            shop_id, li.get("product_id") or 0, li.get("variation_id") or 0,
        )
        out.append({
            "line_id": li["id"],
            "product_id": product["id"] if product else None,
            "name": plain(li.get("name") or "Item")[:300],
            "sku": str(li.get("sku") or "")[:100],
            "qty": max(0, math.ceil(float(li.get("quantity") or 0)) - refunded.get(li["id"], 0)),
            "options": json.dumps(options_of(li, json.loads(product["attrs"]) if product else [])),
            "design": design_of(li),
        })
    return out


def _same_items(order_id: int, items: list[dict]) -> bool:
    keys = ("line_id", "product_id", "qty", "options")
    have = db.rows("SELECT line_id,product_id,qty,options FROM items WHERE order_id=?", order_id)
    # A line at zero and a line that's gone mean the same thing.
    return {tuple(i[k] for k in keys) for i in have if i["qty"]} == {tuple(i[k] for k in keys) for i in items if i["qty"]}


def replace_items(order_id: int, items: list[dict]) -> None:
    skipped = {r["line_id"] for r in db.rows("SELECT line_id FROM items WHERE order_id=? AND skip=1", order_id)}
    db.run("DELETE FROM items WHERE order_id=?", order_id)
    for i in items:
        db.run(
            "INSERT INTO items(order_id,line_id,product_id,name,sku,qty,options,skip) VALUES(?,?,?,?,?,?,?,?)",
            order_id, i["line_id"], i["product_id"], i["name"], i["sku"], i["qty"], i["options"],
            int(i["line_id"] in skipped),
        )
    note_designs(order_id, items)


def note_designs(order_id: int, items: list[dict]) -> None:
    """Remember which lines bring their own print file. A new one takes back an
    earlier go-ahead: nobody has seen it yet."""
    for i in items:
        d = i.get("design")
        if d and db.run("INSERT OR IGNORE INTO designs(order_id,line_id,mode,w,h) VALUES(?,?,?,?,?)",
                        order_id, i["line_id"], d["mode"], d["w"], d["h"]).rowcount:
            db.run("UPDATE orders SET approved=0 WHERE id=?", order_id)
            db.run("UPDATE products SET own_files=1 WHERE id=?", i["product_id"])


def _physical(items: list[dict]) -> bool:
    return any(
        i["qty"] and not (i["product_id"] and db.val("SELECT digital FROM products WHERE id=?", i["product_id"]))
        for i in items
    )


def upsert(shop: dict, woo: dict, refunded: dict[int, int]) -> int | None:
    """Take in the shop's current version of an order."""
    status = str(woo.get("status") or "")
    wanted_statuses = json.loads(shop["import_statuses"])
    items = parse_items(shop["id"], woo, refunded)
    with db.tx():
        order = db.one("SELECT * FROM orders WHERE shop_id=? AND woo_id=?", shop["id"], woo["id"])
        if order is None:
            # Orders with nothing to post, such as e-gift cards, never come in.
            if status not in wanted_statuses or not _physical(items):
                return None
            stamp = woo.get("date_paid_gmt") or woo.get("date_created_gmt")
            placed = datetime.fromisoformat(stamp) if stamp else datetime.fromisoformat(db.now()[:-1])
            days = int(db.get("handling_days") or 0)
            ship = woo.get("shipping_lines") or []
            address = woo.get("shipping") or {}
            billing = woo.get("billing") or {}
            oid = db.run(
                """INSERT INTO orders(shop_id,woo_id,number,woo_status,country,total,currency,shipping,has_note,placed_at,ship_by,pickup)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                shop["id"], woo["id"], str(woo.get("number") or woo["id"]), status,
                address.get("country") or billing.get("country") or None, str(woo.get("total") or ""),
                woo.get("currency"), ", ".join(str(s.get("method_title") or "") for s in ship)[:120] or None,
                int(bool(woo.get("customer_note"))), placed.strftime("%Y-%m-%dT%H:%M:%SZ"),
                add_working_days(placed, days).date().isoformat() if days else None,
                int(any(str(s.get("method_id")) in ("local_pickup", "pickup_location") for s in ship)),
            ).lastrowid
            replace_items(oid, items)
            log(oid, f"Order came in from {shop['name']}.")
            release(oid)
            return oid

        oid = order["id"]
        db.run(
            "UPDATE orders SET woo_status=?, has_note=? WHERE id=?", status, int(bool(woo.get("customer_note"))), oid
        )
        if order["state"] == "shipped":
            return oid
        if order["state"] == "cancelled":
            if status in wanted_statuses and not order["set_aside"]:
                replace_items(oid, items)
                db.run("UPDATE orders SET state='todo', approved=0, closed_at=NULL, leftover=0 WHERE id=?", oid)
                log(oid, "Reopened in the shop.")
                release(oid)
            return oid
        if status in DEAD_STATUSES:
            cancel(oid, f"The shop marked the order as {'deleted' if status == 'trash' else status}.")
            return oid
        if status in ("completed", shop["done_status"]) and status not in wanted_statuses:
            finish(oid, "Marked complete in the shop.")
            return oid
        if order["state"] == "todo":
            note_designs(oid, items)
        if _same_items(oid, items):
            db.run("UPDATE orders SET pending_items=NULL WHERE id=?", oid)
        elif not any(i["qty"] for i in items):
            cancel(oid, "Every item was refunded.")
        elif order["state"] == "todo":
            replace_items(oid, items)
        elif order["pending_items"] != json.dumps(items):
            db.run("UPDATE orders SET pending_items=? WHERE id=?", json.dumps(items), oid)
            log(oid, "The order was changed in the shop after printing began.")
        release(oid)
    return oid


def apply_change(order_id: int) -> None:
    """Take over a change made in the shop after the order went to production."""
    with db.tx():
        order = db.one("SELECT * FROM orders WHERE id=?", order_id)
        if not order["pending_items"] or order["state"] not in ("production", "pack"):
            return
        replace_items(order_id, json.loads(order["pending_items"]))
        if any((i["file_state"] != "ready" if i["file_state"] else i["mode"] is None) and i["qty"] and not i["skip"] and not i["digital"] for i in items_of(order_id)):
            # A new item without a setup: back to the start, plates keep running.
            _drop_needs(order_id)
            db.run("UPDATE orders SET pending_items=NULL, state='todo' WHERE id=?", order_id)
            log(order_id, "Took over the shop's change. A new item needs a setup.")
            allocate()
            return
        db.run("UPDATE orders SET pending_items=NULL, state='production' WHERE id=?", order_id)
        log(order_id, "Took over the shop's change.")
        set_needs(order_id)
        allocate()
        print_missing(order_id)


# ---- batches reported back by Bambuddy ------------------------------------


def record_progress(batch_id: int, remote: dict | None) -> None:
    """Take in Bambuddy's counts for a batch; None means it's gone there."""
    with db.tx():
        b = db.one("SELECT * FROM batches WHERE id=?", batch_id)
        if not b or b["state"] != "active":
            return
        if remote is None:
            db.run("UPDATE batches SET state='failed', pending=0, printing=0, error=? WHERE id=?",
                   "The batch was deleted in Bambuddy.", batch_id)
            return
        completed = remote["completed_count"]
        # Clearing the history in Bambuddy lowers the count; it never un-prints.
        fresh = max(0, completed - b["last_completed"])
        if fresh:
            if b["own"]:
                pieces = fresh * b["per_plate"]
                need = db.one("SELECT * FROM needs WHERE order_id=? AND part_id=? AND own=1", b["order_id"], b["part_id"])
                take = min(pieces, need["qty"] - need["allocated"]) if need else 0
                if take:
                    db.run("UPDATE needs SET allocated=allocated+? WHERE order_id=? AND part_id=?", take, b["order_id"], b["part_id"])
                db.run("UPDATE batches SET to_count=to_count+? WHERE id=?", pieces - take, batch_id)
            elif b["order_id"] is None:
                db.run("UPDATE batches SET to_count=to_count+? WHERE id=?", fresh * b["per_plate"], batch_id)
            else:
                move_stock(b["part_id"], fresh * b["per_plate"], f"Printed: {b['name']}")
                log(b["order_id"], f"{fresh} plate{'s' if fresh != 1 else ''} finished: {b['name']}")
        lost = remote["failed_count"]
        if fresh or lost > b["last_failed"]:
            db.run("INSERT INTO plate_log(part_id,at,good,failed) VALUES(?,?,?,?)",
                   b["part_id"], db.now(), fresh, max(0, lost - b["last_failed"]))
        db.run("UPDATE batches SET last_failed=? WHERE id=?", lost, batch_id)
        credited = b["credited"] + fresh
        pending, printing = remote["pending_count"], remote["printing_count"]
        state, error = "active", None
        if not pending and not printing:
            if credited >= b["target"]:
                state = "done"
            elif remote["status"] == "cancelled":
                state, error = "failed", "The prints were cancelled in Bambuddy."
            else:
                error = f"{b['target'] - credited} of {b['target']} plates didn't finish."
        db.run(
            "UPDATE batches SET credited=?, last_completed=?, pending=?, printing=?, state=?, error=? WHERE id=?",
            credited, completed, pending, printing, state, error, batch_id,
        )
        if error and error != b["error"] and b["order_id"]:
            log(b["order_id"], error)


def drop_queued(order_id: int) -> None:
    """Take a cancelled order's waiting plates out of Bambuddy's queue. Plates
    already printing finish, and go to the shelf."""
    with db.tx():
        db.run("UPDATE batches SET close_remote=1 WHERE order_id=? AND state IN ('sending','active')", order_id)
        db.run("UPDATE orders SET leftover=0 WHERE id=?", order_id)
        log(order_id, "Took its waiting plates out of the queue.")


# ---- what needs a person --------------------------------------------------


def attention() -> dict[int, list[str]]:
    """{order_id: reasons} for everything in To do."""
    out: dict[int, list[str]] = {}
    for o in db.rows("SELECT * FROM orders WHERE state='todo'"):
        out[o["id"]] = blockers(o)
    for oid in shortages():
        out.setdefault(oid, []).append("short")
    for o in db.rows("SELECT id, pending_items, leftover, error, state FROM orders WHERE pending_items IS NOT NULL OR leftover=1 OR error IS NOT NULL"):
        if o["pending_items"]:
            out.setdefault(o["id"], []).append("changed")
        if o["leftover"]:
            out.setdefault(o["id"], []).append("leftover")
        if o["error"] and o["state"] in OPEN:
            out.setdefault(o["id"], []).append("error")
    return out


def to_count() -> list[dict]:
    """Prints waiting for a look before they count as stock."""
    return db.rows(
        """SELECT b.id, b.to_count, b.per_plate, b.own, b.spec, p.name part FROM batches b JOIN parts p ON p.id=b.part_id
           WHERE b.to_count>0 ORDER BY b.id"""
    )


def stats() -> dict:
    """The last 14 days, today last."""
    today = datetime.fromisoformat(db.now()[:-1]).date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    placed = {r["d"]: r["n"] for r in db.rows("SELECT substr(placed_at,1,10) d, COUNT(*) n FROM orders WHERE placed_at>=? GROUP BY d", days[0])}
    shipped = db.rows(
        "SELECT placed_at, closed_at FROM orders WHERE state='shipped' AND closed_at>=?", days[0])
    waits = [(datetime.fromisoformat(o["closed_at"][:-1]) - datetime.fromisoformat(o["placed_at"][:-1])).total_seconds() / 86400 for o in shipped]
    plates = lambda since: db.one("SELECT COALESCE(SUM(good),0) good, COALESCE(SUM(failed),0) failed FROM plate_log WHERE at>=?", since)
    return {
        "days": [{"day": d, "orders": placed.get(d, 0)} for d in days],
        "shipped": len(shipped), "shipped_today": sum(o["closed_at"] >= days[-1] for o in shipped),
        "plates_today": plates(days[-1])["good"], **{f"plates_{k}": v for k, v in plates(days[0]).items()},
        "days_to_ship": round(sum(waits) / len(waits), 1) if waits else None,
        "reprints": db.val("SELECT COALESCE(SUM(target),0) FROM batches WHERE reprint=1 AND created_at>=?", days[0]),
    }
