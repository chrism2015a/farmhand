"""WooCommerce REST API v3 client."""

import asyncio
import ipaddress
import time
from collections import deque
import re
from email.utils import parsedate_to_datetime
from datetime import timezone
from urllib.parse import urlsplit

import httpx

from . import db, security

TRACKING_NAMESPACES = ("wc-shipment-tracking/v3", "wc-ast/v3")
FILAMENT_STOCK = "wc-filament-stock/v1"


# (when, seconds) of the last requests per shop, to show what we ask of it.
CALLS: dict[int, deque] = {}


def load(shop_id: int) -> dict:
    recent = [s for t, s in CALLS.get(shop_id, ()) if t > time.time() - 3600]
    return {"requests": len(recent), "average": round(sum(recent) / len(recent), 1) if recent else None,
            "slowest": round(max(recent), 1) if recent else None}


class WooError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def clean_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "https://" + url
    url = re.sub(r"/wp-(json|admin).*$", "", url)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WooError("That isn't a web address. Use something like https://shop.example.com")
    if parts.scheme == "http":
        try:
            private = ipaddress.ip_address(parts.hostname).is_private
        except ValueError:
            private = parts.hostname == "localhost" or parts.hostname.endswith((".local", ".lan", ".internal"))
        if not private:
            raise WooError("Use the https:// address. WooCommerce refuses API keys over plain http.")
    return url


class Woo:
    """A connection to one shop. Use as ``async with``.

    ``gentle`` is for background work: after each answer it waits as long as the
    shop took to give it, so Farmhand never keeps a PHP worker busy more than
    half the time, and a struggling shop gets longer breaks by itself."""

    def __init__(self, shop: dict, transport=None, gentle: bool = False):
        self.gentle, self._rest_until = gentle, 0.0
        self.shop = shop
        self.mode = shop.get("auth_mode") or "basic"
        self._keys = (security.decrypt(shop["ck"]), security.decrypt(shop["cs"]))
        self._http = httpx.AsyncClient(
            timeout=40, headers={"User-Agent": "Farmhand/1.0", "Accept": "application/json"}, transport=transport
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._http.aclose()

    async def _send(self, method: str, path: str, params: dict, body) -> httpx.Response:
        url = f"{self.shop['url']}/wp-json/{path}"
        auth = None
        if self.mode == "basic":
            auth = httpx.BasicAuth(*self._keys)
        else:
            params = {**params, "consumer_key": self._keys[0], "consumer_secret": self._keys[1]}
        if self.gentle:
            await asyncio.sleep(max(0.0, self._rest_until - time.monotonic()))
        began = time.monotonic()
        try:
            return await self._http.request(method, url, params=params, json=body, auth=auth)
        except httpx.TimeoutException:
            raise WooError("The shop took too long to answer.") from None
        except httpx.HTTPError as e:
            # Never str(e) alone: it can hold the URL, and the URL the keys.
            raise WooError(f"Couldn't reach the shop ({type(e).__name__}).") from None
        finally:
            took = time.monotonic() - began
            self._rest_until = time.monotonic() + max(0.2, took)
            if self.shop.get("id"):
                CALLS.setdefault(self.shop["id"], deque(maxlen=2000)).append((time.time(), took))

    async def call(self, method: str, path: str, params: dict | None = None, body=None) -> httpx.Response:
        params = params or {}
        r = await self._send(method, path, params, body)
        if r.status_code == 401 and self.mode == "basic" and self.shop["url"].startswith("https"):
            # Some PHP-FPM/CGI hosts drop the Authorization header before
            # WordPress sees it. WooCommerce accepts the keys in the query then.
            self.mode = "query"
            retry = await self._send(method, path, params, body)
            if retry.status_code == 401:
                self.mode = "basic"
            else:
                r = retry
                if self.shop.get("id"):
                    db.run("UPDATE shops SET auth_mode='query' WHERE id=?", self.shop["id"])
        if r.is_redirect:
            host = urlsplit(r.headers.get("location", "")).netloc
            raise WooError(f"The shop redirects to {host or 'another address'}. Use that address here.", r.status_code)
        if r.status_code >= 400:
            try:
                data = r.json()
                detail = re.sub(r"<[^>]+>", "", str(data.get("message") or ""))
            except Exception:
                detail = ""
            hint = {
                401: "The shop refused the API key. Check the key and secret, and that the key is Read/Write.",
                403: "The shop, or a security plugin or firewall in front of it, blocked the request.",
                404: "The shop has no WooCommerce API at this address, or the item is gone. "
                "Permalinks must not be set to Plain.",
            }.get(r.status_code, f"The shop answered with error {r.status_code}.")
            raise WooError(f"{hint} {detail}".strip()[:400], r.status_code)
        return r

    async def json(self, method: str, path: str, params: dict | None = None, body=None):
        r = await self.call(method, path, params, body)
        try:
            return r.json()
        except ValueError:
            raise WooError("The shop answered with something that isn't JSON. Is a cache or login page in the way?") from None

    async def pages(self, path: str, params: dict | None = None, size: int = 50):
        """Every item of a listing, and the shop's own clock when it began."""
        out, page, clock = [], 1, None
        while True:
            r = await self.call("GET", path, {**(params or {}), "per_page": size, "page": page})
            if clock is None:
                try:
                    clock = parsedate_to_datetime(r.headers["date"]).astimezone(timezone.utc)
                except (KeyError, ValueError, TypeError):
                    clock = None
            try:
                batch = r.json()
            except ValueError:
                raise WooError("The shop answered with something that isn't JSON.") from None
            if not isinstance(batch, list):
                raise WooError("The shop's answer wasn't a list, as WooCommerce sends.")
            out += batch
            if len(batch) < size or page >= int(r.headers.get("x-wp-totalpages") or 1):
                return out, clock
            page += 1

    async def refunded(self, order_id: int) -> dict[int, int]:
        """Refunded quantity per order line."""
        lines: dict[int, int] = {}
        refunds, _ = await self.pages(f"wc/v3/orders/{order_id}/refunds")
        for refund in refunds:
            for li in refund.get("line_items") or []:
                ref = next((m["value"] for m in li.get("meta_data") or [] if m.get("key") == "_refunded_item_id"), None)
                if ref:
                    lines[int(ref)] = lines.get(int(ref), 0) + abs(int(li.get("quantity") or 0))
        return lines

    async def plugins(self) -> tuple[str | None, bool]:
        """The shop's shipment tracking plugin, and whether it has Filament Stock."""
        data = await self.json("GET", "", {"_fields": "namespaces"})
        spaces = data.get("namespaces") or []
        return next((n for n in TRACKING_NAMESPACES if n in spaces), None), FILAMENT_STOCK in spaces
