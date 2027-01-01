"""Print files that come with an order: shop -> Bambuddy -> sliced -> sent."""

import asyncio
import io
import json
import zipfile

import httpx
import pytest

from app import db, designs, engine
from app.bambuddy import Bambuddy
from app.woo import Woo
from tests.test_engine import fresh, plates, state, take, woo_order  # noqa: F401


def three_mf() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", "<model/>" * 500)
    return out.getvalue()


def litho(oid, qty=1, mode="colour", **kw):
    return woo_order(oid, qty, product_id=77, name="Custom lithophane", meta_data=[
        {"key": "Type", "value": "Colour"}, {"key": "_ptl_design", "value": {"mode": mode, "w": 100, "h": 75, "price": 25}}], **kw)


class Fake:
    """A shop with the plugin, and Bambuddy's library."""

    def __init__(self):
        self.files, self.folders, self.file, self.status, self.asked, self.lose = {}, [], three_mf(), 200, [], False
        self.filaments, self.plate_count, self.upload_status = 4, 1, 200

    def slice(self, source, name="x.gcode.3mf", model="P1S"):
        i = len(self.files) + 1
        self.files[i] = {"id": i, "filename": name, "file_type": "gcode.3mf", "sliced_for_model": model,
                         "metadata": {"sliced_from_library_file_id": source} if source else {}}
        return i

    def __call__(self, req):
        path, ok = req.url.path, lambda x: httpx.Response(200, json=x)
        self.asked.append(f"{req.method} {path}")
        if req.url.host == "s.example":
            if path.endswith("/file"):
                return httpx.Response(self.status, content=self.file)
            if "wc-lithophane" in path:
                return ok({"items": [{"item_id": 10, "preview": "https://s.example/p.jpg"}]})
            return ok([])
        path = path.removeprefix("/api/v1/library")
        if path == "/folders":
            if req.method == "POST":
                self.folders.append({"id": len(self.folders) + 1, "name": json.loads(req.content)["name"], "parent_id": None})
                return ok(self.folders[-1])
            return ok(self.folders)
        if path == "/files" and req.method == "POST":
            if self.upload_status != 200:
                return httpx.Response(self.upload_status, json={"detail": "no"})
            assert self.file in req.content
            name = req.content.split(b'filename="')[1].split(b'"')[0].decode()
            i = len(self.files) + 1
            self.files[i] = {"id": i, "filename": name, "file_type": "3mf", "metadata": {}}
            if self.lose:
                self.lose = False
                raise httpx.ReadTimeout("lost")
            return ok(self.files[i])
        if path == "/files":
            return ok(list(self.files.values()))
        if path.endswith("/plates"):
            return ok({"plates": [{"index": n + 1, "print_time_seconds": 60, "filaments": [{}] * self.filaments} for n in range(self.plate_count)]})
        return ok(self.files[int(path.rsplit("/", 1)[1])])


@pytest.fixture
def world(monkeypatch):
    fake = Fake()
    for cls in (Bambuddy, Woo):
        def patched(self, *a, _init=cls.__init__, **k):
            _init(self, *a, **k)
            self._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        monkeypatch.setattr(cls, "__init__", patched)
    db.put("bb_url", "http://bb")
    designs._made_from.clear()
    return fake


def sync():
    db.run("UPDATE designs SET next_try=0")
    asyncio.run(designs.sync())


def design(oid):
    return db.one("SELECT * FROM designs WHERE order_id=?", oid)


def reasons(oid):
    return engine.blockers(db.one("SELECT * FROM orders WHERE id=?", oid))


def approve(oid):
    db.run("UPDATE orders SET approved=1 WHERE id=?", oid)
    return engine.release(oid)


def test_from_shop_to_queue(world):
    a = take(litho(1, 2))
    assert reasons(a) == ["file", "personalised"]
    sync()
    d = design(a)
    assert d["state"] == "slice" and d["source_name"] == "order-1-10-lithophane-colour-100x75.3mf" and d["preview"]
    assert world.folders[0]["name"] == "Lithophanes"
    world.slice(None, "someone-elses.gcode.3mf")
    sync()
    assert design(a)["state"] == "slice"
    world.slice(d["source_id"])
    sync()
    # auto_send is on in these tests, and still it waits for a person
    assert design(a)["state"] == "ready" and reasons(a) == ["personalised"] and state(a) == "todo" and plates() == 0
    assert approve(a) and state(a) == "production" and plates() == 2
    b = db.one("SELECT * FROM batches")
    assert json.loads(b["spec"])["file_id"] == 3 and json.loads(b["spec"])["target_model"] == "P1S"


def test_ignoring_buyer_options_doesnt_skip_the_look(world):
    db.run("INSERT INTO products(shop_id,woo_pid,name,mode,ignore_options) VALUES(1,77,'Custom lithophane','none',1)")
    a = take(litho(1))
    sync()
    world.slice(design(a)["source_id"])
    sync()
    assert state(a) == "todo" and reasons(a) == ["personalised"]
    assert engine.wanted(a) == {design(a)["part_id"]: 1}


def test_newest_slice_wins_until_sent(world):
    a = take(litho(1))
    sync()
    src = design(a)["source_id"]
    world.slice(src)
    sync()
    newer = world.slice(src)
    sync()
    part = design(a)["part_id"]
    assert db.val("SELECT file_id FROM parts WHERE id=?", part) == newer and db.val("SELECT COUNT(*) FROM parts WHERE one_off=1") == 1
    approve(a)
    world.slice(src)
    sync()
    assert db.val("SELECT file_id FROM parts WHERE id=?", part) == newer
    assert not engine.set_design_file(a, 10, {"file_id": 99, "file_name": "z"}, 4, True)


def test_two_orders_never_share_prints(world):
    a, b = take(litho(1)), take({**litho(2)})
    sync()
    for o in (a, b):
        world.slice(design(o)["source_id"])
    sync()
    approve(a), approve(b)
    assert design(a)["part_id"] != design(b)["part_id"] and plates() == 2


@pytest.mark.parametrize("bad", [b"<html>login</html>", three_mf()[:-200], b""])
def test_damaged_download_never_reaches_bambuddy(world, bad):
    world.file = bad
    a = take(litho(1))
    sync()
    d = design(a)
    assert d["state"] == "fetch" and d["error"] and d["tries"] == 1 and d["next_try"] > 0 and not world.files
    world.file = three_mf()
    sync()
    assert design(a)["state"] == "slice" and design(a)["error"] is None


def test_lost_upload_answer_doesnt_upload_twice(world):
    world.lose = True
    a = take(litho(1))
    sync()
    assert design(a)["state"] == "fetch"
    sync()
    assert design(a)["state"] == "slice" and len(world.files) == 1


def test_missing_permission_and_missing_file_are_explained(world):
    a = take(litho(1))
    world.upload_status = 403
    sync()
    assert "Manage library" in design(a)["error"]
    world.status = 404
    sync()
    assert "doesn't have the print file" in design(a)["error"]


def test_waits_between_tries(world):
    world.status = 500
    take(litho(1))
    asyncio.run(designs.sync())
    n = len(world.asked)
    asyncio.run(designs.sync())
    assert len(world.asked) == n


def test_file_with_several_plates_is_refused(world):
    a = take(litho(1))
    sync()
    world.plate_count = 2
    world.slice(design(a)["source_id"])
    sync()
    assert design(a)["state"] == "slice" and "2 plates" in design(a)["error"]


def test_ordinary_shops_cost_bambuddy_nothing(world):
    take(woo_order(1))
    asyncio.run(designs.sync())
    assert world.asked == []


def test_order_from_before_the_update_is_picked_up(world):
    a = take(litho(1))
    db.run("DELETE FROM designs")
    db.run("UPDATE orders SET approved=1")
    take(litho(1))
    assert reasons(a) == ["file", "personalised"]


def test_lithophane_added_later_needs_a_new_look(world):
    a = take(woo_order(1))
    assert state(a) == "production"
    both = woo_order(1)
    both["line_items"].append({**litho(1)["line_items"][0], "id": 11})
    take(both)
    engine.apply_change(a)
    assert state(a) == "todo" and "file" in reasons(a) and "personalised" in reasons(a)


def test_cancelled_order_is_left_alone(world):
    a = take(litho(1))
    take(litho(1, status="cancelled"))
    sync()
    assert state(a) == "cancelled" and not world.files


def test_nonsense_from_the_shop_is_ignored():
    for v in (None, "x", {}, {"mode": "colour"}, {"mode": "../x", "w": 1, "h": 1}, {"mode": "mono", "w": "a", "h": 1}, {"mode": "mono", "w": -1, "h": 1}):
        assert engine.design_of({"meta_data": [{"key": "_ptl_design", "value": v}]}) is None
