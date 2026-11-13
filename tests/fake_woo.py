"""An in-memory WooCommerce REST API behind httpx.MockTransport.

`client.Woo` runs for real (URL building, auth, retries, JSON, headers) and only the network is replaced, so tests
see exactly what the panel would send. Every request is recorded in `.requests`; failures can be injected.
"""
import json
import re
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

PREFIX = "/wp-json/wc/v3/"


@dataclass
class Req:
    method: str
    path: str          # relative to /wp-json/wc/v3/, e.g. "products/10/variations"
    params: dict       # query string, values as the strings that went over the wire
    json: object       # parsed JSON body or None
    auth: str | None = None


@dataclass
class _Failure:
    method: str | None
    pattern: re.Pattern
    status: int
    times: int
    headers: dict
    body: object


class FakeWoo:
    def __init__(self):
        self.products: dict[int, dict] = {}
        self.variations: dict[int, dict[int, dict]] = {}
        self.orders: list[dict] = []
        self.webhooks: list[dict] = []
        self.requests: list[Req] = []
        self.writes: list[tuple[str, dict]] = []      # (path, body) of every */batch POST
        self.omit_total_headers = False               # a proxy/firewall that strips X-WP-Total*
        self.sleeps: list[float] = []                 # the back-off delays the client asked for (it does not really wait)
        self._failures: list[_Failure] = []

    # ---------------------------------------------------------------- building the site
    def add(self, pid, name, stock=None, *, manage=True, price=100_000, type_="simple"):
        self.products[pid] = {"id": pid, "name": name, "type": type_, "price": str(price), "status": "publish",
                              "manage_stock": manage, "stock_quantity": stock if manage else None,
                              "stock_status": "instock", "sku": "", "categories": [], "images": [],
                              "permalink": f"https://shop/{pid}"}

    def add_variable(self, pid, name, colors: dict[int, tuple[str, int]], *, price=100_000):
        """A variable product whose stock is counted per color: {variation_id: (label, stock)}."""
        self.add(pid, name, manage=False, price=price, type_="variable")
        for vid, (label, qty) in colors.items():
            self.add_color(pid, vid, label, qty, price=price)

    def add_color(self, pid, vid, label, stock, *, price=100_000):
        self.variations.setdefault(pid, {})[vid] = {
            "id": vid, "attributes": [{"option": label}], "price": str(price), "status": "publish",
            "manage_stock": True, "stock_quantity": stock, "stock_status": "instock", "sku": "", "image": {}}

    def order(self, oid, pid, qty, status="processing", *, vid=0, unit=100_000):
        """A customer buys on the site: WooCommerce takes it out of stock at once."""
        pool = self.variations[pid][vid] if vid else self.products[pid]
        pool["stock_quantity"] -= qty
        self.orders.append({
            "id": oid, "number": str(oid), "status": status, "currency": "IRT", "date_created": "2026-10-20T10:00:00",
            "line_items": [{"product_id": pid, "variation_id": vid, "name": self.products[pid]["name"], "quantity": qty,
                            "subtotal": str(qty * unit), "total": str(qty * unit)}],
            "shipping_total": "0", "discount_total": "0", "total": str(qty * unit), "total_tax": "0",
            "fee_lines": [], "refunds": [], "billing": {}})
        return self.orders[-1]

    # ---------------------------------------------------------------- failure injection
    def fail(self, path_regex: str, status: int = 500, *, method: str | None = None, times: int = 1,
             headers: dict | None = None, body=None):
        """The next `times` requests whose path matches get this status (429, 500, ...). times=-1: forever."""
        self._failures.append(_Failure(method, re.compile(path_regex), status, times, headers or {},
                                       body if body is not None else {"code": "injected", "message": "injected failure"}))

    # ---------------------------------------------------------------- asserting
    def calls(self, method: str | None = None, path: str | None = None) -> list[Req]:
        return [r for r in self.requests if (method is None or r.method == method)
                and (path is None or re.fullmatch(path, r.path))]

    # ---------------------------------------------------------------- the wire
    def handler(self, request: httpx.Request) -> httpx.Response:
        path = urlparse(str(request.url)).path.removeprefix(PREFIX)
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        self.requests.append(Req(request.method, path, params, body, request.headers.get("authorization")))
        for f in self._failures:
            if f.times != 0 and (f.method is None or f.method == request.method) and f.pattern.fullmatch(path):
                f.times -= 1
                return httpx.Response(f.status, json=f.body, headers=f.headers)
        try:
            data = self._route(request.method, path, params, body)
        except KeyError:
            return httpx.Response(404, json={"code": "woocommerce_rest_invalid_id", "message": "Invalid ID."})
        if data is None:
            return httpx.Response(404, json={"code": "rest_no_route", "message": f"No route {request.method} {path}"})
        payload, extra = data if isinstance(data, tuple) else (data, {})
        return httpx.Response(200, json=payload, headers=extra)

    def _page(self, items: list, params: dict):
        per, page = int(params.get("per_page", 10)), int(params.get("page", 1))
        if params.get("_fields"):                     # like WordPress: only the asked top-level fields are sent
            keep = params["_fields"].split(",")
            items = [{k: v for k, v in i.items() if k in keep} for i in items]
        headers = {} if self.omit_total_headers else {"X-WP-Total": str(len(items)),
                                                      "X-WP-TotalPages": str(max(1, -(-len(items) // per)))}
        return items[(page - 1) * per:page * per], headers

    def _route(self, method, path, params, body):
        if path == "products" and method == "GET":
            ids = {int(x) for x in params["include"].split(",")} if params.get("include") else None
            return self._page([p for p in self.products.values() if ids is None or p["id"] in ids], params)
        if m := re.fullmatch(r"products/(\d+)", path):
            return self._one(self.products, int(m[1]), method, body)
        if m := re.fullmatch(r"products/(\d+)/variations", path):
            if method == "GET":
                return self._page(list(self.variations.get(int(m[1]), {}).values()), params)
        if m := re.fullmatch(r"products/(\d+)/variations/(\d+)", path):
            return self._one(self.variations[int(m[1])], int(m[2]), method, body)
        if m := re.fullmatch(r"(products|products/(\d+)/variations)/batch", path):
            if method == "POST":
                self.writes.append((path, body))
                pool = self.variations.setdefault(int(m[2]), {}) if m[2] else self.products
                out = {"create": [], "update": [], "delete": []}
                for u in body.get("update", []):
                    if u["id"] not in pool:
                        out["update"].append({"id": u["id"], "error": {"code": "invalid_id", "message": "Invalid ID."}})
                        continue
                    pool[u["id"]].update({k: v for k, v in u.items() if k != "id"})
                    out["update"].append(dict(pool[u["id"]]))
                for c in body.get("create", []):
                    new = {"id": max(pool, default=1000) + 1, **c}
                    pool[new["id"]] = new
                    out["create"].append(new)
                for i in body.get("delete", []):
                    out["delete"].append(pool.pop(i))
                return out
        if path == "orders" and method == "GET":
            wanted = params.get("status")
            after = params.get("modified_after")
            return self._page([o for o in self.orders if (o["status"] == wanted or (wanted in (None, "any") and o["status"] != "trash"))
                               and (not after or not o.get("date_modified_gmt") or o["date_modified_gmt"] >= after)], params)
        if m := re.fullmatch(r"orders/(\d+)", path):
            pool = {o["id"]: o for o in self.orders}
            return self._one(pool, int(m[1]), method, body)
        if path == "webhooks":
            if method == "GET":
                return self._page(self.webhooks, params)
            if method == "POST":
                hook = {"id": len(self.webhooks) + 1, **body}
                self.webhooks.append(hook)
                return hook
        if m := re.fullmatch(r"webhooks/(\d+)", path):
            return self._one({w["id"]: w for w in self.webhooks}, int(m[1]), method, body)
        return None

    def _one(self, pool: dict, key: int, method: str, body):
        item = pool[key]                       # KeyError -> 404
        if method == "PUT":
            item.update(body or {})
        elif method == "DELETE":
            pool.pop(key)
        return item


def install(monkeypatch, fake: FakeWoo) -> None:
    """Point `client.Woo` at the fake: its httpx.AsyncClient gets a MockTransport; retries do not sleep (the delays
    they asked for are in `fake.sleeps`)."""
    from types import SimpleNamespace

    from app.modules.erp.site import client

    def factory(**kw):
        return httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), **kw)
    monkeypatch.setattr(client, "httpx", SimpleNamespace(AsyncClient=factory, Timeout=httpx.Timeout,
                                                         HTTPError=httpx.HTTPError))
    monkeypatch.setattr(client, "_http", None)         # the shared client of an earlier test belongs to another site

    async def no_wait(seconds):
        fake.sleeps.append(seconds)
    monkeypatch.setattr(client, "_sleep", no_wait)
