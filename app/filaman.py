"""FilaMan: how much filament is left, and whether it's enough for the queue.

Read only, on purpose. FilaMan's Bambuddy plugin already takes off what each
print used; if Farmhand did too, everything would be counted twice.
"""

import asyncio
import json
import logging
import time

import httpx

from . import db, security
from .bambuddy import Bambuddy, BambuddyError, spools

log = logging.getLogger("farmhand")
STATUS = {"ok": None, "error": None}
FRESH = 120  # seconds an answer is used again
_cache: dict = {"at": 0.0, "data": None}
_lock = asyncio.Lock()
_plates: dict[tuple[int, int | None], tuple[float, list[dict]]] = {}


class FilamanError(Exception):
    pass


class Filaman:
    def __init__(self, url: str | None = None, key: str | None = None, transport=None):
        self.url = (url if url is not None else db.get("fm_url") or "").rstrip("/")
        key = key if key is not None else security.decrypt(db.get("fm_key") or "")
        self._http = httpx.AsyncClient(timeout=20, transport=transport, headers={
            "User-Agent": "Farmhand/1.0", "Accept": "application/json", "Authorization": f"ApiKey {key}"})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._http.aclose()

    async def json(self, path: str, params: dict | None = None):
        try:
            r = await self._http.get(f"{self.url}/api/v1{path}", params=params)
        except httpx.TimeoutException:
            raise FilamanError("FilaMan took too long to answer.") from None
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise FilamanError(f"Couldn't reach FilaMan at {self.url} ({type(e).__name__}).") from None
        if r.is_redirect:
            raise FilamanError("FilaMan's address redirects elsewhere. Use the final address.")
        if r.status_code == 401:
            raise FilamanError("FilaMan refused the API key.")
        if r.status_code == 403:
            raise FilamanError("The FilaMan account behind this API key may not see spools.")
        if r.status_code == 404:
            raise FilamanError("FilaMan answered, but doesn't know this request. Farmhand needs a current FilaMan System.")
        if r.status_code >= 400:
            raise FilamanError(f"FilaMan answered with error {r.status_code}.")
        try:
            return r.json()
        except ValueError:
            raise FilamanError("That address answered, but not like FilaMan's API does.") from None

    async def read(self) -> dict:
        """Every printer slot with its spool, and every spool that isn't archived."""
        printers = (await self.json("/dashboard/printer-slots"))["printers"]
        found, page = [], 1
        while True:
            d = await self.json("/spools", {"page": page, "page_size": 200, "sort_by": "id", "sort_order": "asc"})
            found += d["items"]
            if len(d["items"]) < 200 or len(found) >= d["total"]:
                break
            page += 1
        return {"printers": printers, "spools": {s["id"]: _spool(s) for s in found}}


def _spool(s: dict) -> dict:
    f = s.get("filament") or {}
    colors = [c["color"]["hex_code"] for c in f.get("colors") or [] if c.get("color")]
    maker = (f.get("manufacturer") or {}).get("name") or ""
    return {
        "id": s["id"], "filament_id": s["filament_id"], "name": f"{maker} {f.get('designation') or ''}".strip() or f"Spool {s['id']}",
        "type": (f.get("material_type") or "").upper(), "color": colors[0] if colors else None,
        "grams": s["remaining_weight_g"], "low_at": s.get("low_weight_threshold_g") or 0,
    }


def connected() -> bool:
    return bool(db.get("fm_url"))


async def snapshot(force: bool = False) -> dict | None:
    """What FilaMan knows, or None if it's off or can't be reached."""
    if not connected():
        return None
    async with _lock:
        if not force and time.time() - _cache["at"] < FRESH:
            return _cache["data"]
        try:
            async with Filaman() as fm:
                data = await fm.read()
            STATUS.update(ok=db.now(), error=None)
        except FilamanError as e:
            STATUS["error"], data = str(e), None
        except Exception:
            log.exception("reading FilaMan failed")
            STATUS["error"], data = "Unexpected answer from FilaMan. See the Farmhand log.", None
        _cache.update(at=time.time(), data=data)
        return data


def forget() -> None:
    _cache.update(at=0.0, data=None)


def slot_number(ams: int | None, tray: int) -> int:
    """FilaMan's number for a slot. ``ams`` is None for an external holder."""
    if ams is None:
        return 1000 + (tray - 254 if tray in (254, 255) else tray)
    return ams * 4 + tray


def match_printers(theirs: list[dict], ours: list[dict]) -> dict[int, int]:
    """{FilaMan printer: Bambuddy printer}: as chosen in Settings, else by name."""
    chosen = {int(k): v for k, v in (db.get("fm_printers") or {}).items()}
    by_name: dict[str, list[int]] = {}
    for p in ours:
        by_name.setdefault(p["name"].strip().casefold(), []).append(p["id"])
    out = {}
    for p in theirs:
        same = by_name.get(p["printer_name"].strip().casefold(), [])
        target = chosen[p["printer_id"]] if p["printer_id"] in chosen else same[0] if len(same) == 1 else None
        if target and any(o["id"] == target for o in ours):
            out[p["printer_id"]] = target
    return out


def _kind(material: str) -> str:
    """PLA+, PLA Silk and PLA-CF print unalike, but name the same slot's spool."""
    return "".join(c if c.isalnum() else " " for c in material.upper()).split(" ")[0]


def annotate(printers: list[dict], data: dict | None) -> None:
    """Add what FilaMan knows to the loaded spools Bambuddy reports."""
    if not data:
        return
    mapping = match_printers(data["printers"], printers)
    slots = {(mapping[p["printer_id"]], s["slot_no"]): s for p in data["printers"] if p["printer_id"] in mapping for s in p["slots"]}
    for p in printers:
        for s in p.get("spools") or []:
            theirs = slots.get((p["id"], s["slot_no"]))
            spool = data["spools"].get(theirs["spool_id"]) if theirs and theirs["spool_id"] else None
            # Another material in the slot than FilaMan thinks: the spool was swapped without telling it.
            if spool and (not spool["type"] or _kind(spool["type"]) == _kind(s["type"])):
                s |= {"spool_id": spool["id"], "filament_id": spool["filament_id"], "name": spool["name"], "grams": spool["grams"]}


async def printers_with_spools(bb: Bambuddy) -> list[dict]:
    found = [{"id": p["id"], "name": p["name"], "model": p.get("model")} for p in await bb.json("GET", "/printers/") if p.get("is_active")]

    async def loaded(p: dict) -> None:
        try:
            status = await bb.json("GET", f"/printers/{p['id']}/status")
        except BambuddyError:
            status = {}
        p["connected"], p["spools"] = bool(status.get("connected")), spools(status)

    await asyncio.gather(*map(loaded, found))
    annotate(found, await snapshot())
    return found


async def _usage(bb: Bambuddy, file_id: int, plate_id: int | None) -> list[dict]:
    """Filaments one plate of a file uses, with grams."""
    at, known = _plates.get((file_id, plate_id), (0.0, []))
    if time.time() - at < 3600:
        return known
    try:
        plates = (await bb.json("GET", f"/library/files/{file_id}/plates"))["plates"]
    except BambuddyError as e:
        if e.status != 404:
            raise
        plates = []  # deleted in Bambuddy since
    plate = next((p for p in plates if p["index"] == plate_id), plates[0] if plates else None)
    used = [{"slot_id": f["slot_id"], "type": f.get("type") or "", "color": f.get("color") or "#FFFFFF", "grams": float(f.get("used_grams") or 0)}
            for f in (plate or {}).get("filaments") or []]
    _plates[(file_id, plate_id)] = (time.time(), used)
    return used


def _rgb(color: str | None) -> tuple[int, int, int] | None:
    c = (color or "").lstrip("#")[:6]
    try:
        return (int(c[:2], 16), int(c[2:4], 16), int(c[4:6], 16)) if len(c) == 6 else None
    except ValueError:
        return None


def _far(a: str | None, b: str | None) -> float:
    x, y = _rgb(a), _rgb(b)
    return sum((i - j) ** 2 for i, j in zip(x, y)) ** 0.5 if x and y else 999.0


def _pick(spools_: list[dict], material: str, color: str, chosen: bool) -> list[dict]:
    """The loaded spools a print would take: the wanted colour, or, if no colour
    was insisted on, the nearest of the same material, as Bambuddy does."""
    same = [s for s in spools_ if s["type"].upper() == material.upper()]
    exact = [s for s in same if _far(s["color"], color) < 1]
    if exact or chosen or not same:
        return exact
    nearest = min(_far(s["color"], color) for s in same)
    return [s for s in same if _far(s["color"], color) == nearest]


async def overview(bb: Bambuddy) -> dict:
    """Loaded spools, and for each filament what the queue needs of it."""
    data = await snapshot()
    printers = await printers_with_spools(bb)
    need: dict[tuple, dict] = {}
    for b in db.rows("SELECT * FROM batches WHERE state IN ('sending','active') AND close_remote=0"):
        spec = json.loads(b["spec"])
        plates = b["target"] if b["state"] == "sending" else b["pending"] + b["printing"]
        if not plates or not spec.get("file_id"):
            continue
        chosen = {c["slot_id"]: c for c in spec.get("colors") or []}
        on = [p for p in printers if (p["id"] == spec["printer_id"] if spec.get("printer_id") else p["model"] == spec.get("target_model"))]
        for f in await _usage(bb, spec["file_id"], spec.get("plate_id")):
            pick = chosen.get(f["slot_id"])
            material, color = (pick or f)["type"] or f["type"], (pick or f)["color"]
            took = _pick([{**s, "printer": p["name"]} for p in on for s in p["spools"]], material, color, bool(pick))
            shown = took[0]["color"] if took else color
            where = tuple(f"{s['printer']}, {s['where']}" for s in took)
            key = (material.upper(), _rgb(shown), where)
            row = need.setdefault(key, {"type": material, "color": shown, "name": None, "needs": 0.0, "plates": 0, "where": [], "loaded": None, "stock": None, "filaments": set()})
            row["needs"] += f["grams"] * plates
            row["plates"] += plates
            if took and not row["where"]:
                row["where"] = list(where)
                row["name"] = next((s["name"] for s in took if s.get("name")), None)
                weighed = [s["grams"] for s in took if s.get("grams") is not None]
                row["loaded"] = sum(weighed) if len(weighed) == len(took) else None
                row["filaments"] = {s["filament_id"] for s in took if s.get("filament_id")}
    # The same filament on several printers comes out of one stock.
    total: dict[tuple, float] = {}
    for (material, color, _), row in need.items():
        total[material, color] = total.get((material, color), 0) + row["needs"]
    rows = []
    for (material, color, _), row in need.items():
        if data:
            ids = row.pop("filaments")
            stock = [s for s in data["spools"].values() if s["grams"] is not None and (
                s["filament_id"] in ids if ids else _kind(s["type"]) == _kind(row["type"]) and _far(s["color"], row["color"]) < 40)]
            row["stock"] = sum(s["grams"] for s in stock)
            row["name"] = row["name"] or (stock[0]["name"] if stock else None)
        else:
            row.pop("filaments")
        row["needs"], row["total"] = round(row["needs"], 1), round(total[material, color], 1)
        row["state"] = (
            "unknown" if not data or (row["loaded"] is None and row["where"])
            else "buy" if row["stock"] < total[material, color]
            else "load" if not row["where"]
            else "swap" if row["loaded"] < row["needs"]
            else "ok")
        rows.append(row)
    order = ["buy", "load", "swap", "unknown", "ok"]
    rows.sort(key=lambda r: (order.index(r["state"]), -r["needs"]))
    low = [s for s in (data or {"spools": {}})["spools"].values() if s["grams"] is not None and 0 < s["low_at"] and s["grams"] <= s["low_at"]]
    return {"printers": printers, "needs": rows, "low": sorted(low, key=lambda s: s["grams"])}
