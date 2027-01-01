"""Matching FilaMan's spools to Bambuddy's slots, and the sums for the queue."""

import asyncio
import json

import httpx
import pytest

from app import db, filaman, security, worker
from app.bambuddy import Bambuddy


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    db.connect(":memory:")
    db.put("bb_url", "http://bb")
    db.put("fm_url", "http://fm")
    db.put("fm_key", security.encrypt("uak.1.x"))
    filaman.forget()
    filaman._plates.clear()
    filaman._lock = asyncio.Lock()
    filaman.STATUS.update(ok=None, error=None)
    db.run("INSERT INTO parts(id,name,file_id,plate_id,per_plate,target_model) VALUES(1,'D',5,1,1,'P1S')")


SPOOLS = {1: ("PLA", "#FF0000", 100, 7), 2: ("PLA", "#FF0000", 900, 7), 3: ("PLA", "#0000FF", 500, 8)}
FM = {"slots": [(0, 1), (1, 3)], "fail": 0, "name": "one "}


def queue(plates, colors=(), printer=None):
    db.run("INSERT INTO batches(part_id,name,target,per_plate,spec,state,pending,created_at) VALUES(1,'x',?,1,?,'active',?,'')", plates,
           json.dumps({"file_id": 5, "plate_id": 1, "target_model": None if printer else "P1S", "printer_id": printer, "colors": list(colors)}), plates)


def run(monkeypatch, sliced="#FF0000", sent=None, slots=None):
    slots = FM["slots"] if slots is None else slots

    def bb(req):
        p = req.url.path.removeprefix("/api/v1")
        if p == "/printers/":
            return httpx.Response(200, json=[{"id": 1, "name": "One", "model": "P1S", "is_active": True}])
        if p.endswith("/status"):
            return httpx.Response(200, json={"connected": True, "ams": [{"id": 0, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF"}, {"id": 1, "tray_type": "PLA", "tray_color": "0000FFFF"}]}]})
        if p.endswith("/plates"):
            return httpx.Response(200, json={"plates": [{"index": 1, "filaments": [{"slot_id": 1, "type": "PLA", "color": sliced, "used_grams": 50}]}]})
        if p == "/notifications/app-message":
            sent.append(json.loads(req.content)["message"])
        return httpx.Response(200, json={})

    def fm(req):
        assert req.headers["authorization"] == "ApiKey uak.1.x" and req.method == "GET"
        if FM["fail"]:
            return httpx.Response(FM["fail"], json={})
        if req.url.path.endswith("/printer-slots"):
            return httpx.Response(200, json={"printers": [{"printer_id": 9, "printer_name": FM["name"], "slots": [{"slot_no": n, "spool_id": s} for n, s in slots]}]})
        return httpx.Response(200, json={"total": 3, "items": [{"id": i, "filament_id": f, "remaining_weight_g": g, "low_weight_threshold_g": 150, "filament": {
            "designation": t, "material_type": t, "manufacturer": {"name": "Acme"}, "colors": [{"color": {"hex_code": c}}]}} for i, (t, c, g, f) in SPOOLS.items()]})

    bi, fi = Bambuddy.__init__, filaman.Filaman.__init__

    def pb(self, *a, **k):
        bi(self, *a, **k)
        self._http = httpx.AsyncClient(transport=httpx.MockTransport(bb))

    with monkeypatch.context() as m:
        m.setattr(Bambuddy, "__init__", pb)
        m.setattr(filaman.Filaman, "__init__", lambda self, url=None, key=None: fi(self, url, key, httpx.MockTransport(fm)))

        async def go():
            if sent is not None:
                return await worker._report_filament()
            async with Bambuddy() as b:
                return await filaman.overview(b)

        return asyncio.run(go())


def states(d):
    return [(r["state"], r["needs"], r["loaded"], r["stock"]) for r in d["needs"]]


def test_grams_reach_the_right_slot(monkeypatch):
    d = run(monkeypatch)
    assert [(s["name"], s["grams"]) for s in d["printers"][0]["spools"]] == [("Acme PLA", 100), ("Acme PLA", 500)]
    assert [s["id"] for s in d["low"]] == [1]


@pytest.mark.parametrize("plates, state", [(2, "ok"), (3, "swap"), (21, "buy")])
def test_queue_against_stock(monkeypatch, plates, state):
    queue(plates)
    assert states(run(monkeypatch)) == [(state, plates * 50, 100, 1000)]


def test_batches_of_the_same_filament_add_up(monkeypatch):
    queue(1)
    queue(2)
    assert states(run(monkeypatch)) == [("swap", 150, 100, 1000)]


def test_nearest_colour_unless_one_was_chosen(monkeypatch):
    queue(1)
    assert states(run(monkeypatch, sliced="#1010F0")) == [("ok", 50, 500, 500)]
    db.run("DELETE FROM batches")
    queue(1, [{"slot_id": 1, "type": "PLA", "color": "#00FF00"}])
    filaman.forget()
    assert states(run(monkeypatch)) == [("buy", 50, None, 0)]


def test_slot_without_a_spool_in_filaman_is_unknown_not_empty(monkeypatch):
    queue(1)
    assert states(run(monkeypatch, slots=[]))[0][0] == "unknown"


def test_filaman_down_leaves_the_rest_working(monkeypatch):
    queue(1)
    monkeypatch.setitem(FM, "fail", 500)
    d = run(monkeypatch)
    assert filaman.STATUS["error"] and d["needs"][0]["state"] == "unknown" and len(d["printers"][0]["spools"]) == 2


def test_printers_with_other_names_can_be_matched_by_hand(monkeypatch):
    monkeypatch.setitem(FM, "name", "Workshop")
    assert "grams" not in run(monkeypatch)["printers"][0]["spools"][0]
    db.put("fm_printers", {"9": 1})
    assert run(monkeypatch)["printers"][0]["spools"][0]["grams"] == 100


def test_shortage_is_reported_once(monkeypatch):
    queue(21)
    sent = []
    run(monkeypatch, sent=sent)
    run(monkeypatch, sent=sent)
    assert sent == ["Acme PLA: 1050 g needed, 1000 g left"]


def test_one_stock_serves_every_printer(monkeypatch):
    queue(11)
    queue(11, [{"slot_id": 1, "type": "PLA", "color": "#FF0000"}], printer=2)  # no such printer: not loaded there
    assert sorted(states(run(monkeypatch)), key=str) == [("buy", 550, 100, 1000), ("buy", 550, None, 1000)]
