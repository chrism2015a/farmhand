"""Engine and worker rules, without a network. Run: pytest"""

import asyncio
import json

import httpx
import pytest

from app import db, engine, security, worker
from app.bambuddy import Bambuddy, BambuddyError
from app.woo import Woo, WooError, clean_url


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    db.connect(":memory:")
    db.run("INSERT INTO shops(id,name,url,ck,cs) VALUES(1,'S','https://s.example',?,?)", security.encrypt("ck_1"), security.encrypt("cs_1"))
    db.run("INSERT INTO products(id,shop_id,woo_pid,name,mode) VALUES(1,1,10,'Dragon','print')")
    db.run("INSERT INTO parts(id,name,file_id,per_plate,target_model) VALUES(1,'Dragon',5,4,'P1S')")
    db.run("INSERT INTO product_parts VALUES(1,1,1)")
    db.put("auto_send", True)


def woo_order(oid, qty=1, status="processing", **line):
    return {"id": oid, "number": str(oid), "status": status, "date_paid_gmt": "2026-01-02T10:00:00", "total": "1", "currency": "GBP",
            "line_items": [{"id": oid * 10, "product_id": 10, "variation_id": 0, "name": "Dragon", "quantity": qty, "meta_data": [], **line}]}


def take(o, refunded=None):
    return engine.upsert(db.one("SELECT * FROM shops WHERE id=1"), o, refunded or {})


def state(oid):
    return db.val("SELECT state FROM orders WHERE id=?", oid)


def plates():
    return db.val("SELECT COALESCE(SUM(target),0) FROM batches WHERE state IN ('sending','active')")


def remote(done=0, pending=0, printing=0, status="active", **kw):
    return {"completed_count": done, "pending_count": pending, "printing_count": printing, "failed_count": 0, "status": status, **kw}


def start_all():
    db.run("UPDATE batches SET state='active', bb_id=id, pending=target WHERE state='sending'")


def test_whole_plates_and_spares_are_shared():
    a = take(woo_order(1, 3))
    assert plates() == 1
    b = take(woo_order(2, 1))  # the fourth piece
    assert plates() == 1
    c = take(woo_order(3, 1))
    assert plates() == 2
    start_all()
    engine.record_progress(1, remote(done=1))
    engine.allocate()
    assert [state(x) for x in (a, b, c)] == ["pack", "pack", "production"]


def test_stock_is_used_before_printing():
    engine.move_stock(1, 5, "t")
    a = take(woo_order(1, 3))
    assert state(a) == "pack" and plates() == 0
    take(woo_order(2, 7))
    assert plates() == 2  # 2 free, 5 missing


def test_ship_takes_pieces_once():
    engine.move_stock(1, 5, "t")
    a = take(woo_order(1, 3))
    engine.finish(a, "x")
    engine.finish(a, "x")
    assert db.val("SELECT on_shelf FROM parts") == 2


def test_failed_plate_needs_a_person_and_reprint_is_exact():
    a = take(woo_order(1, 8))
    start_all()
    engine.record_progress(1, remote(done=1))
    engine.allocate()
    assert engine.shortages() == {a: {1: 4}}
    assert plates() == 2  # nothing queued by itself
    assert engine.print_missing(a) == 1
    assert engine.print_missing(a) == 0  # pressed twice
    assert engine.shortages() == {}


def test_batch_deleted_in_bambuddy_shows_as_missing():
    a = take(woo_order(1, 1))
    start_all()
    engine.record_progress(1, None)
    assert a in engine.shortages()


def test_progress_is_not_counted_twice_or_lost_when_history_is_cleared():
    take(woo_order(1, 12))
    start_all()
    for r in (remote(1, 2), remote(1, 2), remote(0, 2), remote(1, 1), remote(2)):
        engine.record_progress(1, r)
    assert db.val("SELECT on_shelf FROM parts") == 12


def test_mark_printed_serves_that_order_only():
    a = take(woo_order(1, 4))
    b = take(woo_order(2, 4))
    start_all()
    engine.record_progress(1, remote(0, failed_count=1))
    engine.record_progress(2, remote(0, failed_count=1))
    # b's pieces turn up; a, although older, stays short
    assert engine.mark_printed(b) == 4
    assert (state(a), state(b)) == ("production", "pack")
    assert engine.shortages() == {a: {1: 4}} and engine.mark_printed(b) == 0
    assert engine.stats()["plates_failed"] == 2


def test_stock_prints_count_only_after_a_look():
    engine.queue_plates(1, 1, None)
    start_all()
    engine.record_progress(1, remote(1))
    assert db.val("SELECT on_shelf FROM parts") == 0 and engine.to_count()[0]["to_count"] == 4
    a = take(woo_order(1, 4))  # covered by the uncounted pieces, so nothing is queued
    assert plates() == 0 or db.val("SELECT COUNT(*) FROM batches") == 1
    engine.count_in(1, 4, 3)
    assert engine.shortages() == {a: {1: 1}} and engine.to_count() == []


def test_pickup_is_recognised():
    a = take({**woo_order(1), "shipping_lines": [{"method_id": "local_pickup", "method_title": "Collect"}]})
    assert db.val("SELECT pickup FROM orders WHERE id=?", a) == 1


def test_database_of_the_first_version_is_upgraded(tmp_path):
    path = str(tmp_path / "old.db")
    c = db.connect(path)
    c.execute("ALTER TABLE orders DROP COLUMN pickup")
    c.execute("ALTER TABLE batches DROP COLUMN to_count")
    c.close()
    db.connect(path)
    db.val("SELECT pickup FROM orders")
    db.val("SELECT to_count FROM batches")


def test_retry_inside_bambuddy_clears_the_shortage():
    a = take(woo_order(1, 1))
    start_all()
    engine.record_progress(1, remote(0))
    assert a in engine.shortages()
    engine.record_progress(1, remote(0, pending=1))
    assert engine.shortages() == {}


def test_personalised_stops_even_with_auto_send():
    a = take(woo_order(1, meta_data=[{"key": "Name", "value": "Liv"}, {"key": "_hidden", "value": "x"}]))
    assert engine.attention()[a] == ["personalised"]
    db.run("UPDATE products SET ignore_options=1")
    engine.release_ready()
    assert state(a) == "production"


@pytest.mark.parametrize("key", ["pa_size", "size", "Size", "attribute_size"])
def test_variation_attributes_are_not_personalisation(key):
    assert engine.options_of({"meta_data": [{"key": key, "value": "L", "display_key": "Size"}]}, ["Size"]) == []


def test_refunds_changes_and_cancellation():
    a = take(woo_order(1, 3))
    take(woo_order(1, 3), {10: 1})
    assert "changed" in engine.attention()[a]
    engine.apply_change(a)
    assert db.val("SELECT qty FROM needs") == 2
    take(woo_order(1, 3, status="cancelled"), {10: 1})
    assert state(a) == "cancelled" and engine.attention()[a] == ["leftover"]
    take(woo_order(1, 3, status="processing"))
    assert state(a) == "production"
    b = take(woo_order(2, 2))
    take(woo_order(2, 2), {20: 2})
    assert state(b) == "cancelled"


def test_set_aside_stays_aside():
    a = take(woo_order(1))
    engine.cancel(a, "x", set_aside=True)
    take(woo_order(1))
    assert state(a) == "cancelled"


def test_digital_only_orders_stay_out():
    db.run("UPDATE products SET digital=1")
    assert take(woo_order(1)) is None


def test_completed_in_shop_ships_here():
    engine.move_stock(1, 1, "t")
    a = take(woo_order(1))
    take(woo_order(1, status="completed"))
    assert state(a) == "shipped" and db.val("SELECT on_shelf FROM parts") == 0


def test_working_days():
    from datetime import datetime
    assert engine.add_working_days(datetime(2026, 1, 2), 3).day == 7  # Friday, then Mon Tue Wed


def test_shop_addresses():
    assert clean_url("shop.example.com/wp-admin/x") == "https://shop.example.com"
    with pytest.raises(WooError):
        clean_url("http://shop.example.com")


# ---- worker against a scripted Bambuddy and shop ------------------------------


class FakeBambuddy:
    def __init__(self):
        self.batches, self.runs, self.lose = {}, [], set()

    def __call__(self, req):
        body = json.loads(req.content) if req.content else {}
        path = req.url.path.removeprefix("/api/v1")
        counts = lambda b: {**b, **remote(pending=sum(r["quantity"] for r in self.runs if r["batch_id"] == b["id"])), "cancelled_count": 0, "skipped_count": 0}
        if req.method == "POST" and path == "/queue/batches":
            if body["external_ref"] in self.batches:
                return httpx.Response(409, json={"detail": "taken"})
            self.batches[body["external_ref"]] = {"id": len(self.batches) + 1}
            out = counts(self.batches[body["external_ref"]])
            if "batch" in self.lose:
                self.lose.discard("batch")
                raise httpx.ReadTimeout("lost")
            return httpx.Response(200, json=out)
        if req.method == "POST" and path == "/queue/":
            self.runs.append(body)
            if "runs" in self.lose:
                self.lose.discard("runs")
                raise httpx.ReadTimeout("lost")
            return httpx.Response(200, json={"id": 1})
        if req.method == "DELETE":
            bid = int(path.rsplit("/", 1)[1])
            self.runs = [r for r in self.runs if r["batch_id"] != bid]
            return httpx.Response(200, json={})
        if path == "/queue/batches":
            ref = req.url.params.get("external_ref")
            return httpx.Response(200, json=[counts(b) for r, b in self.batches.items() if not ref or r == ref])
        return httpx.Response(200, json=[])


@pytest.fixture
def bb(monkeypatch):
    fake = FakeBambuddy()
    init = Bambuddy.__init__

    def patched(self, *a, **k):
        init(self, *a, **k)
        self._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))

    monkeypatch.setattr(Bambuddy, "__init__", patched)
    db.put("bb_url", "http://bb")
    return fake


@pytest.mark.parametrize("lost", ["batch", "runs"])
def test_lost_answer_never_prints_twice(bb, lost):
    take(woo_order(1, 8))
    bb.lose.add(lost)
    asyncio.run(worker.sync_bambuddy())
    assert worker.STATUS["bb_error"]
    asyncio.run(worker.sync_bambuddy())
    assert not worker.STATUS["bb_error"]
    assert sum(r["quantity"] for r in bb.runs) == 2


def test_cancel_after_lost_answer_clears_the_queue(bb):
    a = take(woo_order(1, 8))
    bb.lose.add("runs")
    asyncio.run(worker.sync_bambuddy())
    take(woo_order(1, 8, status="cancelled"))
    engine.drop_queued(a)
    asyncio.run(worker.sync_bambuddy())
    asyncio.run(worker.sync_bambuddy())
    assert bb.runs == [] and engine.incoming(1) == 0


def test_shop_that_drops_the_auth_header(monkeypatch):
    seen = []

    def shop(req):
        seen.append(req)
        return httpx.Response(200, json=[]) if "consumer_key" in req.url.params else httpx.Response(401, json={"message": "no"})

    s = db.one("SELECT * FROM shops")

    async def go():
        async with Woo(s, transport=httpx.MockTransport(shop)) as w:
            await w.json("GET", "wc/v3/orders")

    asyncio.run(go())
    assert db.val("SELECT auth_mode FROM shops") == "query"


def _ship(monkeypatch, fail_put_once=True, status="processing", plugin=None):
    calls = []

    def shop(req):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.method == "PUT" and fail_put_once and sum(c[0] == "PUT" for c in calls) == 1:
            return httpx.Response(500, json={})
        return httpx.Response(200, json={"id": 1, "number": "1", "status": status, "line_items": []})

    init = Woo.__init__
    monkeypatch.setattr(Woo, "__init__", lambda self, s, transport=None, gentle=False: init(self, s, httpx.MockTransport(shop)))
    engine.move_stock(1, 1, "t")
    a = take(woo_order(1))
    db.run("UPDATE shops SET tracking_plugin=?", plugin)
    return a, calls


def test_shipping_retry_posts_tracking_once(monkeypatch):
    a, calls = _ship(monkeypatch)
    with pytest.raises(WooError):
        asyncio.run(worker.ship(a, "Evri", "T1", True))
    assert state(a) == "pack" and "error" in engine.attention()[a]
    asyncio.run(worker.ship(a, "Evri", "T1", True))
    assert state(a) == "shipped" and sum(c[1].endswith("/notes") for c in calls) == 1


def test_shipping_uses_tracking_plugin(monkeypatch):
    a, calls = _ship(monkeypatch, fail_put_once=False, plugin="wc-shipment-tracking/v3")
    asyncio.run(worker.ship(a, "Evri", "T1", True))
    post = next(c for c in calls if c[0] == "POST")
    assert post[1].endswith("/wc-shipment-tracking/v3/orders/1/shipment-trackings") and "T1" in post[2]["custom_tracking_link"]


def test_order_cancelled_moments_ago_is_not_shipped(monkeypatch):
    a, calls = _ship(monkeypatch, status="cancelled")
    with pytest.raises(WooError):
        asyncio.run(worker.ship(a, "Evri", "T1", True))
    assert state(a) == "cancelled" and all(c[0] == "GET" for c in calls)


class FakeShop:
    """45 products, every third with two variations; can stop answering."""

    def __init__(self):
        self.calls, self.fail_after = [], None

    def __call__(self, req):
        if "/wc/v3/" not in req.url.path:
            return httpx.Response(200, json={"namespaces": ["wc/v3"]})
        path, q = req.url.path.split("/wc/v3/")[1], req.url.params
        self.calls.append(path + ("?page=" + q["page"] if "page" in q else ""))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise httpx.ReadTimeout("overloaded")
        if path == "products":
            if "modified_after" in q:
                return httpx.Response(200, json=[])
            ids = range(1, 46)[(int(q["page"]) - 1) * 20:int(q["page"]) * 20]
            return httpx.Response(200, json=[{"id": i, "name": f"P{i}", "date_modified_gmt": "2026-01-01", **(
                {"type": "variable", "variations": [i * 100, i * 100 + 1]} if i % 3 == 0 else {"type": "simple"})} for i in ids])
        if path.endswith("/variations"):
            i = int(path.split("/")[1])
            return httpx.Response(200, json=[{"id": i * 100}, {"id": i * 100 + 1}])
        return httpx.Response(200, json=[])


@pytest.fixture
def shop(monkeypatch):
    fake, init = FakeShop(), Woo.__init__

    def patched(self, s, transport=None, gentle=False):
        init(self, s, httpx.MockTransport(fake))

    monkeypatch.setattr(Woo, "__init__", patched)
    worker._failures.clear()
    worker._products_checked.clear()
    worker._shop_locks.clear()
    db.run("DELETE FROM product_parts")
    db.run("DELETE FROM products")
    return fake


def test_interrupted_product_sync_goes_on_where_it_stopped(shop):
    shop.fail_after = 12
    asyncio.run(worker.sync_shop(1))
    assert "Trying again" in db.val("SELECT last_error FROM shops")
    shop.calls, shop.fail_after = [], None
    asyncio.run(worker.sync_shop(1))
    assert "products?page=1" not in shop.calls or len([c for c in shop.calls if "variations" in c]) < 15
    assert db.val("SELECT COUNT(*) FROM products WHERE removed=0") == 30 + 15 * 2
    assert db.val("SELECT last_error FROM shops") is None


def test_quiet_shop_gets_one_request_per_check(shop):
    asyncio.run(worker.sync_shop(1))
    shop.calls = []
    for _ in range(5):
        asyncio.run(worker.sync_shop(1))
    assert len(shop.calls) == 5


def test_daily_product_run_skips_unchanged_variations(shop):
    asyncio.run(worker.sync_shop(1))
    shop.calls = []
    asyncio.run(worker.sync_shop(1, full=True))
    assert not [c for c in shop.calls if "variations" in c] and db.val("SELECT COUNT(*) FROM products WHERE removed=1") == 0


def test_struggling_shop_is_asked_less_and_less(shop):
    shop.fail_after = 0
    waits = []
    for _ in range(6):
        asyncio.run(worker.sync_shop(1))
        waits.append(worker.wait_minutes(1))
    assert waits == [4, 8, 16, 30, 30, 30] and len(shop.calls) == 6


def test_loaded_spools_are_read_from_a_printer_status():
    from app.bambuddy import spools
    found = spools({
        "ams": [{"id": 1, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "tray_sub_brands": "PLA Basic", "tray_info_idx": "GFA00", "remain": 40},
                                   {"id": 1, "tray_type": "", "tray_color": None}, {"id": 2, "tray_type": "PETG", "tray_color": "bad", "remain": -1}]},
                {"id": 128, "is_ams_ht": True, "tray": [{"id": 0, "tray_type": "PA", "tray_color": "000000FF"}]}],
        "vt_tray": [{"id": 254, "tray_type": "TPU", "tray_color": "FFFFFFFF"}]})
    assert [s["slot_no"] for s in found] == [4, 6, 512, 1000]
    assert [(s["where"], s["type"], s["color"], s["remain"]) for s in found] == [
        ("AMS B, slot 1", "PLA", "#FF0000FF", 40), ("AMS B, slot 3", "PETG", "#808080", None),
        ("AMS HT A", "PA", "#000000FF", None), ("External spool", "TPU", "#FFFFFFFF", None)]
    assert spools({}) == []


WHITE = {"part_id": 1, "target_model": None, "printer_id": 2, "printer_name": "Two",
         "colors": [{"slot_id": 1, "type": "PLA", "color": "#FFFFFFFF", "force_color_match": True}]}


def held(oid, qty):
    db.put("auto_send", False)
    a = take(woo_order(oid, qty))
    db.run("UPDATE orders SET approved=1 WHERE id=?", a)
    return a


def test_other_filament_for_one_order_stays_apart_from_the_stock():
    engine.move_stock(1, 10, "t")
    a = held(1, 5)
    assert engine.release(a, [WHITE])
    assert plates() == 2 and state(a) == "production"  # the shelf has the usual colour, so it isn't used
    spec = json.loads(db.val("SELECT spec FROM batches"))
    assert spec["printer_id"] == 2 and spec["colors"][0]["color"] == "#FFFFFFFF"
    b = take(woo_order(2, 10))
    db.run("UPDATE orders SET approved=1 WHERE id=?", b)
    engine.release(b)
    assert state(b) == "pack"
    start_all()
    engine.record_progress(1, remote(2))
    engine.allocate()
    assert state(a) == "pack" and db.val("SELECT on_shelf FROM parts") == 10
    assert engine.to_count()[0]["to_count"] == 3 and engine.incoming(1) == 0
    engine.finish(a, "x")
    assert db.val("SELECT on_shelf FROM parts") == 10


def test_other_printer_alone_still_uses_the_stock():
    engine.move_stock(1, 2, "t")
    a = held(1, 5)
    engine.release(a, [{**WHITE, "colors": []}])
    assert plates() == 1 and db.val("SELECT own FROM needs") == 0
    assert json.loads(db.val("SELECT spec FROM batches"))["printer_id"] == 2


def test_failed_plate_of_an_own_filament_is_reprinted_in_it():
    a = held(1, 4)
    engine.release(a, [WHITE])
    start_all()
    engine.record_progress(1, remote(0, failed_count=1))
    engine.move_stock(1, 50, "t")
    engine.allocate()
    assert engine.shortages() == {a: {1: 4}}
    engine.print_missing(a)
    assert json.loads(db.val("SELECT spec FROM batches ORDER BY id DESC"))["colors"][0]["color"] == "#FFFFFFFF"


def test_cancelled_order_leaves_its_own_pieces_to_be_checked():
    a = held(1, 8)
    engine.release(a, [WHITE])
    start_all()
    engine.record_progress(1, remote(1, 1))
    engine.cancel(a, "x")
    engine.record_progress(1, remote(2))
    assert engine.to_count()[0]["to_count"] == 8 and db.val("SELECT on_shelf FROM parts") == 0


def test_switching_filament_for_the_missing_rest():
    a = held(1, 8)
    engine.release(a)
    start_all()
    engine.record_progress(1, remote(1, failed_count=1))
    engine.allocate()
    engine.choose(a, [WHITE])
    assert db.val("SELECT on_shelf FROM parts") == 0 and engine.shortages() == {a: {1: 4}}
    engine.print_missing(a)
    start_all()
    engine.record_progress(2, remote(1))
    engine.allocate()
    assert state(a) == "pack"


def test_everything_can_be_printed_new_despite_stock():
    engine.move_stock(1, 10, "t")
    assert engine.spare(1) == 10
    a = held(1, 5)
    engine.release(a, [{**WHITE, "colors": [], "fresh": True}])
    assert plates() == 2 and state(a) == "production" and engine.spare(1) == 10


def _crashing_shop(monkeypatch, saves):
    """Answers 500 to every change; ``saves`` says whether it's kept anyway."""
    order, notes, writes = {"id": 1, "number": "1", "status": "processing", "line_items": []}, [], []

    def shop(req):
        body = json.loads(req.content) if req.content else None
        if req.method == "GET":
            return httpx.Response(200, json=notes if req.url.path.endswith("/notes") else order)
        writes.append(req.method)
        if saves:
            notes.append(body) if req.method == "POST" else order.update(body)
        return httpx.Response(500, json={"message": "There has been a critical error on this website."})

    init = Woo.__init__
    monkeypatch.setattr(Woo, "__init__", lambda self, s, transport=None, gentle=False: init(self, s, httpx.MockTransport(shop)))
    engine.move_stock(1, 1, "t")
    return take(woo_order(1)), writes


def test_shop_that_saves_and_then_crashes_counts_as_shipped(monkeypatch):
    a, writes = _crashing_shop(monkeypatch, True)
    warnings = asyncio.run(worker.ship(a, "Evri", "T1", True))
    assert len(warnings) == 2 and writes == ["POST", "PUT"]
    assert state(a) == "shipped" and db.val("SELECT tracking FROM orders") == "T1"


def test_shop_that_crashes_without_saving_does_not(monkeypatch):
    a, _ = _crashing_shop(monkeypatch, False)
    with pytest.raises(WooError):
        asyncio.run(worker.ship(a, "Evri", "T1", True))
    assert state(a) == "pack"
