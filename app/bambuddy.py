"""Bambuddy API client: library, print queue batches, notifications."""

import httpx

from . import db, security

SOURCE = "farmhand"


def spools(status: dict) -> list[dict]:
    """The filaments in a printer's AMS units and on its external holders."""
    found = []

    def add(tray: dict, where: str, slot_no: int) -> None:
        if not tray.get("tray_type"):
            return  # empty, or a spool the printer knows nothing about
        color = (tray.get("tray_color") or "").lstrip("#")
        remain = tray.get("remain") or 0
        found.append({
            "where": where, "slot_no": slot_no, "type": tray["tray_type"], "brand": tray.get("tray_sub_brands") or "",
            "color": f"#{color}" if len(color) in (6, 8) else "#808080", "tray_info_idx": tray.get("tray_info_idx") or "",
            "remain": remain if 0 < remain <= 100 else None,
        })

    for unit in status.get("ams") or []:
        uid = int(unit.get("id") or 0)
        single = unit.get("is_ams_ht") or uid >= 128
        name = f"AMS HT {chr(65 + uid - 128)}" if 128 <= uid < 154 else f"AMS {chr(65 + uid)}" if 0 <= uid < 26 else "AMS"
        for tray in unit.get("tray") or []:
            add(tray, name if single else f"{name}, slot {int(tray.get('id') or 0) + 1}", uid * 4 + int(tray.get("id") or 0))
    outside = status.get("vt_tray") or []
    for i, tray in enumerate(outside):
        add(tray, "External spool" if len(outside) == 1 else f"External spool {i + 1}", 1000 + (1 if tray.get("id") == 255 and len(outside) > 1 else i))
    return found


class BambuddyError(Exception):
    """``refused`` is True when Bambuddy answered and said no, so trying the
    same request again won't help."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status
        self.refused = status is not None and 400 <= status < 500 and status not in (401, 403, 408, 429)


class Bambuddy:
    def __init__(self, url: str | None = None, key: str | None = None):
        self.url = (url if url is not None else db.get("bb_url") or "").rstrip("/")
        self._key = key if key is not None else security.decrypt(db.get("bb_key") or "")
        headers = {"User-Agent": "Farmhand/1.0"}
        if self._key:
            headers["X-API-Key"] = self._key
        self._http = httpx.AsyncClient(timeout=30, headers=headers)

    async def __aenter__(self):
        if not self.url:
            raise BambuddyError("Bambuddy isn't connected yet. Add its address in Settings.")
        return self

    async def __aexit__(self, *exc):
        await self._http.aclose()

    async def raw(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            r = await self._http.request(method, f"{self.url}/api/v1{path}", **kw)
        except httpx.TimeoutException:
            raise BambuddyError("Bambuddy took too long to answer.") from None
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise BambuddyError(f"Couldn't reach Bambuddy at {self.url} ({type(e).__name__}).") from None
        if r.is_redirect:
            raise BambuddyError("Bambuddy's address redirects elsewhere. Use the final address, such as https://…")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
                if isinstance(detail, list):
                    detail = "; ".join(str(d.get("msg")) for d in detail)
            except Exception:
                detail = None
            if r.status_code == 401:
                detail = "Bambuddy refused the API key."
            elif r.status_code == 403:
                detail = f"The Bambuddy API key isn't allowed to do this. {detail or ''}".strip()
            raise BambuddyError(str(detail or f"Bambuddy answered with error {r.status_code}.")[:400], r.status_code)
        return r

    async def json(self, method: str, path: str, **kw):
        r = await self.raw(method, path, **kw)
        try:
            return r.json()
        except ValueError:
            raise BambuddyError("That address answered, but not like Bambuddy's API does.") from None

    async def files(self) -> list[dict]:
        """Sliced files only: anything else can't be printed."""
        files = await self.json("GET", "/library/files", params={"include_root": "false"})
        return [f for f in files if (f.get("file_type") or "").lower() in ("gcode.3mf", "gcode")]

    async def find_batch(self, ref: str) -> dict | None:
        found = await self.json("GET", "/queue/batches", params={"external_source": SOURCE, "external_ref": ref})
        return found[0] if found else None

    async def ensure_batch(self, ref: str, name: str, spec: dict, target: int, due: str | None) -> dict:
        """Create the batch, or return the one an earlier try already made."""
        body = {
            "name": name[:255],
            "library_file_id": spec["file_id"],
            "plates": [{"plate_id": spec["plate_id"], "plate_name": spec.get("plate_name"), "quantity_target": target}],
            "external_source": SOURCE,
            "external_ref": ref,
        }
        if due:
            body["due_date"] = due
        try:
            return await self.json("POST", "/queue/batches", json=body)
        except BambuddyError as e:
            if e.status != 409:
                raise
            existing = await self.find_batch(ref)
            if existing is None:
                raise
            return existing

    async def add_runs(self, batch_id: int, spec: dict, quantity: int, label: str | None, manual: bool) -> None:
        body = {
            "library_file_id": spec["file_id"],
            "plate_id": spec["plate_id"],
            "quantity": quantity,
            "batch_id": batch_id,
            "label": (label or "")[:100] or None,
            "manual_start": manual,
        }
        if spec.get("printer_id"):
            body["printer_id"] = spec["printer_id"]
        elif spec.get("target_model"):
            body["target_model"] = spec["target_model"]
        if spec.get("colors"):
            body["filament_overrides"] = spec["colors"]
        await self.json("POST", "/queue/", json=body)
