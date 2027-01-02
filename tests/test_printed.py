"""Telling the shop's Filament Stock plugin what has been printed."""

import asyncio
import json

import httpx
import pytest

from app import db, engine, worker
from app.woo import Woo, WooError
from tests.test_engine import fresh, remote, start_all, take, woo_order  # noqa: F401


@pytest.fixture
def shop(monkeypatch):
    """A shop that records what it's told. ``shop.status`` is its answer."""
    class Shop:
        status, got = 200, []
    s = Shop()
    s.got = []

    def answer(req):
        if s.status == 200:
            s.got.append((req.method, req.url.path.split("v1/")[-1], json.loads(req.content)["lines"]))
        return httpx.Response(s.status, json={})

    real = Woo.__init__
    monkeypatch.setattr(Woo, "__init__", lambda self, sh, transport=None, gentle=False: real(self, sh, httpx.MockTransport(answer)))
    db.run("UPDATE shops SET filament_stock=1")
    return s


def tell():
    asyncio.run(worker.tell_printed(1))


def test_tells_each_plate_once(shop):
    take(woo_order(1, 6))
    start_all()
    tell()
    assert shop.got == []
    engine.record_progress(1, remote(done=1, pending=1))
    engine.allocate()
    tell(); tell()
    assert shop.got == [("PUT", "orders/1/printed", {"10": 4})]
    engine.record_progress(1, remote(done=2))
    engine.allocate()
    tell(); tell()
    assert shop.got[1:] == [("PUT", "orders/1/printed", {"10": 6})]


def test_pieces_off_the_shelf_count_and_a_lower_count_is_told(shop):
    engine.move_stock(1, 3, "t")
    take(woo_order(1, 3))
    tell()
    engine.move_stock(1, -2, "broken")
    engine.allocate()
    tell()
    assert [g[2] for g in shop.got] == [{"10": 3}, {"10": 1}]


def test_product_of_two_parts_needs_both():
    db.run("INSERT INTO parts(id,name,file_id,per_plate) VALUES(2,'Wing',6,1)")
    db.run("INSERT INTO product_parts VALUES(1,2,2)")
    a = take(woo_order(1, 2))
    engine.move_stock(1, 2, "t")
    engine.allocate()
    assert engine.printed_lines(a) == {10: 0}
    engine.move_stock(2, 3, "t")
    engine.allocate()
    assert engine.printed_lines(a) == {10: 1}


def test_two_lines_share_the_pieces():
    o = woo_order(1, 2)
    o["line_items"].append({**o["line_items"][0], "id": 11, "quantity": 3})
    a = take(o)
    engine.move_stock(1, 4, "t")
    engine.allocate()
    assert engine.printed_lines(a) == {10: 2, 11: 2}


def test_failures(shop):
    engine.move_stock(1, 1, "t")
    take(woo_order(1, 1))
    shop.status = 500
    with pytest.raises(WooError):
        tell()
    shop.status = 200
    tell()
    assert len(shop.got) == 1  # tried again
    engine.move_stock(1, 1, "t")
    take(woo_order(2, 1))
    shop.status = 410
    tell()
    assert engine.untold(1) == {}  # order gone: not asked for ever
    engine.move_stock(1, 1, "t")
    take(woo_order(3, 1))
    shop.status = 404
    tell()
    assert db.val("SELECT filament_stock FROM shops") == 0


def test_shops_without_the_plugin_are_left_alone(shop):
    db.run("UPDATE shops SET filament_stock=0")
    engine.move_stock(1, 1, "t")
    take(woo_order(1, 1))
    tell()
    assert shop.got == []
