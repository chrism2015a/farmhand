"""One-off print files that come with an order, such as made-to-order lithophanes.

The shop plugin "Photo to Lithophane" stores a 3MF with each order line. That
file isn't sliced, so it can't go to a printer yet. For each such line:

    fetch  Farmhand gets the file from the shop and puts it in Bambuddy's library
    slice  a person slices it in Bambuddy, which notes the file it was made from
    ready  Farmhand found the sliced file. The order still waits for Send.

Nothing here prints anything: the order goes the ordinary way once it's sent.
"""

import asyncio
import io
import logging
import re
import time
import zipfile

from . import db, engine
from .bambuddy import Bambuddy, BambuddyError
from .woo import Woo, WooError

log = logging.getLogger("farmhand")

FOLDER = "Lithophanes"
MAX_BYTES = 120 * 1024 * 1024
_lock = asyncio.Lock()
_made_from: dict[int, int | None] = {}  # sliced file -> the file it was sliced from


class DesignError(Exception):
    pass


def check_3mf(data: bytes) -> None:
    """Raises unless this is a whole 3MF. A cut-off download must not be printed."""
    if len(data) > MAX_BYTES:
        raise DesignError("The print file from the shop is too large.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if "3D/3dmodel.model" not in z.namelist() or z.testzip() is not None:
                raise DesignError("The print file from the shop is damaged.")
    except (zipfile.BadZipFile, OSError, EOFError, ValueError, zipfile.zlib.error):
        raise DesignError("The shop didn't send a usable print file.") from None


def filename(d: dict) -> str:
    number = re.sub(r"[^A-Za-z0-9-]+", "-", d["number"]).strip("-") or str(d["woo_id"])
    return f"order-{number}-{d['line_id']}-lithophane-{d['mode']}-{d['w']:g}x{d['h']:g}.3mf"


def waiting() -> list[dict]:
    return db.rows(
        """SELECT d.*, o.number, o.woo_id, o.shop_id FROM designs d JOIN orders o ON o.id=d.order_id
           JOIN items i ON i.order_id=d.order_id AND i.line_id=d.line_id
           WHERE o.state='todo' AND i.qty>0 AND i.skip=0 ORDER BY o.placed_at, d.line_id"""
    )


def _later(d: dict, error: str) -> None:
    """Try again after 1, 2, 4 … 30 minutes."""
    tries = d["tries"] + 1
    db.run("UPDATE designs SET tries=?, next_try=?, error=? WHERE order_id=? AND line_id=?",
           tries, time.time() + 60 * min(30, 2 ** min(tries - 1, 5)), error, d["order_id"], d["line_id"])


async def _folder(bb: Bambuddy) -> int:
    for f in await bb.json("GET", "/library/folders"):
        if f["name"] == FOLDER and f.get("parent_id") is None and not f.get("is_external"):
            return f["id"]
    return (await bb.json("POST", "/library/folders", json={"name": FOLDER}))["id"]


async def _fetch(bb: Bambuddy, d: dict, folder: int) -> None:
    name = filename(d)
    # An earlier try may have got through before its answer was lost.
    there = await bb.json("GET", "/library/files", params={"folder_id": folder})
    source = next((f["id"] for f in there if f["filename"] == name), None)
    if source is None:
        shop = db.one("SELECT * FROM shops WHERE id=?", d["shop_id"])
        async with Woo(shop, gentle=True) as woo:
            try:
                # Our own address, not one from the order: the shop keys go with it.
                r = await woo.call("GET", f"wc-lithophane/v1/orders/{d['woo_id']}/items/{d['line_id']}/file")
            except WooError as e:
                if e.status == 404:
                    raise DesignError("The shop doesn't have the print file. Was it deleted, or is Photo to Lithophane switched off?") from None
                raise
            await asyncio.to_thread(check_3mf, r.content)
            preview = None
            try:
                about = await woo.json("GET", f"wc-lithophane/v1/orders/{d['woo_id']}")
                preview = next((i.get("preview") for i in about["items"] if i["item_id"] == d["line_id"]), None)
            except (WooError, KeyError, TypeError):
                pass  # only a picture
        made = await bb.json("POST", "/library/files", params={"folder_id": folder},
                             files={"file": (name, r.content, "model/3mf")}, timeout=180)
        source = made["id"]
        if preview and str(preview).startswith(("http://", "https://")):
            db.run("UPDATE designs SET preview=? WHERE order_id=? AND line_id=?", str(preview)[:500], d["order_id"], d["line_id"])
    if db.run("UPDATE designs SET state='slice', source_id=?, source_name=?, error=NULL, tries=0, next_try=0 WHERE order_id=? AND line_id=? AND state='fetch'",
              source, name, d["order_id"], d["line_id"]).rowcount:
        engine.log(d["order_id"], f"Its print file is in Bambuddy, in {FOLDER}: {name}")


async def attach(bb: Bambuddy, order_id: int, line_id: int, file_id: int, picked: bool = False) -> None:
    """Use this sliced file for the order line."""
    f = await bb.json("GET", f"/library/files/{file_id}")
    if (f.get("file_type") or "").lower() not in ("gcode.3mf", "gcode"):
        raise DesignError("That file isn't sliced.")
    plates = (await bb.json("GET", f"/library/files/{file_id}/plates")).get("plates") or []
    if len(plates) > 1:
        raise DesignError(f"{f['filename']} has {len(plates)} plates. Slice the lithophane on a plate of its own.")
    plate = plates[0] if plates else {}
    engine.set_design_file(order_id, line_id, {
        "file_id": f["id"], "file_name": f["filename"], "plate_id": plate.get("index"),
        "target_model": f.get("sliced_for_model"),
        "print_seconds": plate.get("print_time_seconds") or f.get("print_time_seconds"),
        "grams": plate.get("filament_used_grams") or f.get("filament_used_grams"),
    }, len(plate.get("filaments") or []) or None, picked)


async def _match(bb: Bambuddy, open_designs: list[dict], folder: int) -> None:
    """Find what was sliced from our files. The newest wins, so slicing again
    with better settings just works until the order is sent."""
    sliced = [f for f in await bb.json("GET", "/library/files", params={"folder_id": folder})
              if (f.get("file_type") or "").lower() in ("gcode.3mf", "gcode")]
    for f in sliced:
        if f["id"] not in _made_from:
            about = await bb.json("GET", f"/library/files/{f['id']}")
            _made_from[f["id"]] = (about.get("metadata") or {}).get("sliced_from_library_file_id")
    for d in open_designs:
        best = max((f["id"] for f in sliced if _made_from.get(f["id"]) == d["source_id"]), default=None)
        have = db.val("SELECT file_id FROM parts WHERE id=?", d["part_id"]) if d["part_id"] else None
        if best is None or best == have:
            continue
        try:
            await attach(bb, d["order_id"], d["line_id"], best)
        except DesignError as e:
            db.run("UPDATE designs SET error=? WHERE order_id=? AND line_id=?", str(e), d["order_id"], d["line_id"])


async def sync() -> None:
    """One round. Problems with one order never hold up another."""
    async with _lock:
        todo = waiting()
        due = [d for d in todo if d["state"] == "fetch" and d["next_try"] <= time.time()]
        look = [d for d in todo if d["state"] != "fetch" and d["source_id"] and not d["picked"]]
        if not db.get("bb_url") or not (due or look):
            return
        try:
            async with Bambuddy() as bb:
                folder = await _folder(bb)
                for d in due:
                    try:
                        await _fetch(bb, d, folder)
                    except (WooError, DesignError) as e:
                        _later(d, str(e))
                    except BambuddyError as e:
                        _later(d, f"{e} The key also needs “Manage library”." if e.status == 403 else str(e))
                if look:
                    await _match(bb, look, folder)
        except BambuddyError as e:
            for d in due:
                _later(d, f"{e} The key also needs “Manage library”." if e.status == 403 else str(e))
        except Exception:
            log.exception("handling print files failed")
            for d in due:
                _later(d, "Unexpected error. See the Farmhand log.")
