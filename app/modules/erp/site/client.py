"""The connection to WooCommerce: settings, the HTTP client, reading the catalogue, the sync log, webhooks.

The site address and API keys are the shared connection (Settings → Connections); the ERP keeps only its sync options
(polling interval, webhook secret, last sync, when stock sync started).
"""
import asyncio
import base64
import hashlib
import hmac
import logging
from collections.abc import AsyncIterator

import httpx

from ....core import integrations
from .. import db

log = logging.getLogger("aiko.erp.site")


CURRENCY_FACTOR = {"IRR": 0.1, "IRHR": 100, "IRT": 1, "IRHT": 1000}


_sync_lock: asyncio.Lock | None = None      # one sync job at a time (worker vs. full sync)


def sync_lock() -> asyncio.Lock:
    global _sync_lock
    if _sync_lock is None:
        _sync_lock = asyncio.Lock()
    return _sync_lock


class WooError(Exception):
    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status            # the HTTP status when the site answered with an error


good_responses = 0                      # counts successful answers from the site: a tick that made none proves nothing


def settings() -> dict:
    """ERP sync options + the shared connection (address, keys, currency) from core."""
    return {**(db.get_setting("woo", {}) or {}), **integrations.woo()}


def configured(s: dict | None = None) -> bool:
    s = s or settings()
    return bool(s.get("url") and s.get("key") and s.get("secret"))


def ensure_webhook_secret() -> None:
    import secrets
    with db.tx() as con:
        s = db.get_setting("woo", {}, con) or {}
        if not s.get("webhook_secret"):
            s["webhook_secret"] = secrets.token_urlsafe(24)
            db.set_setting("woo", s, con)


def to_toman(value, currency: str | None) -> int:
    try:
        return int(round(float(value or 0) * CURRENCY_FACTOR.get((currency or "IRT").upper(), 1)))
    except (TypeError, ValueError):
        return 0


def wlog(action: str, ok: bool, detail: str = "") -> None:
    with db.tx() as con:
        con.execute("INSERT INTO woo_log (created_at, action, ok, detail) VALUES (?, ?, ?, ?)",
                    (db.now(), action, 1 if ok else 0, detail[:2000]))
        con.execute("DELETE FROM woo_log WHERE id < (SELECT MAX(id) - 500 FROM woo_log)")


def _save_woo(changes: dict) -> None:
    with db.tx() as con:
        s = db.get_setting("woo", {}, con) or {}
        s.update(changes)
        db.set_setting("woo", s, con)


_http: "httpx.AsyncClient | None" = None
_http_loop: asyncio.AbstractEventLoop | None = None


def _shared_http() -> "httpx.AsyncClient":
    """The one HTTP client of the process (connections and TLS sessions are reused). Not the environment's proxy:
    the shop is an Iranian site and the proxy is for services abroad. A client belongs to the event loop that made it."""
    global _http, _http_loop
    loop = asyncio.get_running_loop()
    if _http is None or _http_loop is not loop:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(45, connect=15), follow_redirects=True, trust_env=False,
                                  headers={"User-Agent": integrations.UA})
        _http_loop = loop
    return _http


async def close() -> None:
    """At shutdown."""
    global _http
    http, _http = _http, None
    if http is not None:
        await http.aclose()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


TRIES = 3
MAX_WAIT = 30          # the longest we wait for one retry, whatever the site asks for


def _wait(response, attempt: int) -> float:
    """Seconds before the next try: what the site asked for (Retry-After), else 2, 4, ... s; never more than MAX_WAIT."""
    try:
        asked = float(response.headers.get("retry-after")) if response is not None else None
    except (TypeError, ValueError):
        asked = None                    # an HTTP date or nothing
    return min(MAX_WAIT, max(0, asked) if asked is not None else 2 * (attempt + 1))


class Woo:
    def __init__(self, s: dict | None = None):
        s = s or settings()
        self.base = (s.get("url") or "").rstrip("/")
        self.key, self.secret = (s.get("key") or "").strip(), (s.get("secret") or "").strip()
        self.query_auth = bool(s.get("query_auth"))
        self.client = _shared_http()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None                     # the client is shared; close() ends it with the app

    async def request(self, method: str, path: str, params: dict | None = None, json=None):
        if not (self.base and self.key and self.secret):
            raise WooError("کلیدهای ووکامرس وارد نشده")
        url = f"{self.base}/wp-json/wc/v3/{path.lstrip('/')}"
        params = dict(params or {})
        auth = None
        if self.query_auth:
            params.update(consumer_key=self.key, consumer_secret=self.secret)
        else:
            auth = (self.key, self.secret)
        last = None
        for attempt in range(TRIES):
            r = None
            try:
                r = await self.client.request(method, url, params=params, json=json, auth=auth)
            except httpx.HTTPError as exc:
                last = f"ارتباط با سایت برقرار نشد ({exc.__class__.__name__})"
            else:
                if r.status_code == 429:
                    last = "سایت درخواست‌ها را موقتاً محدود کرد (429)"
                elif r.status_code >= 500:
                    last = f"خطای سرور سایت ({r.status_code})"
                else:
                    answer = self._answer(r)
                    global good_responses
                    good_responses += 1
                    return answer
            if attempt < TRIES - 1:
                await _sleep(_wait(r, attempt))
        raise WooError(last or "ارتباط با سایت برقرار نشد")

    @staticmethod
    def _answer(r):
        try:
            data = r.json()
        except ValueError:
            raise WooError(f"پاسخ سایت قابل خواندن نیست ({r.status_code}). شاید فایروال هاست درخواست را بسته است.") from None
        if r.status_code >= 400:
            msg = data.get("message") if isinstance(data, dict) else None
            if r.status_code in (401, 403):
                hint = " — کلید را با دسترسی «خواندن/نوشتن» بسازید یا گزینه «ارسال کلید در آدرس» را روشن کنید."
                raise WooError(f"سایت اجازه نداد: {msg or r.status_code}{hint}")
            raise WooError(f"خطای سایت: {msg or r.status_code}", r.status_code)
        return data, r.headers

    async def paged(self, path: str, params: dict | None = None, limit_pages: int = 50) -> list:
        """Every page of a list. Without X-WP-TotalPages (a proxy strips it) a full page means there may be more.
        Stopping at `limit_pages` with more to come is an error: a catalogue cut short must not look complete."""
        per_page, out = 100, []
        for page in range(1, limit_pages + 1):
            data, headers = await self.request("GET", path, {**(params or {}), "per_page": per_page, "page": page})
            out.extend(data)
            try:
                last = page >= int(headers["x-wp-totalpages"])
            except (KeyError, ValueError):
                last = len(data) < per_page
            if last or not data:
                return out
        raise WooError(f"فهرست «{path}» بیش از {limit_pages} صفحه است و کامل خوانده نشد")


async def batch_update(woo: Woo, products: list[dict], fields) -> "AsyncIterator[tuple[list[dict], dict]]":
    """POST `{"update": [...]}` for linked panel products, 100 per request, products and colors on their own endpoints.
    Yields (chunk, results by site id) after each request; a request that fails gives an error result for each of its
    products, so one bad chunk never stops the rest. `fields(p)` is what to set on that product."""
    groups: dict[str, list[dict]] = {}
    for p in products:
        groups.setdefault(f"products/{p['woo_id']}/variations/batch" if p["woo_variation_id"] else "products/batch", []).append(p)
    for path, items in groups.items():
        for chunk in (items[i:i + 100] for i in range(0, len(items), 100)):
            try:
                data, _ = await woo.request("POST", path, json={"update": [
                    {"id": p["woo_variation_id"] or p["woo_id"], **fields(p)} for p in chunk]})
                results = {r.get("id"): r for r in data.get("update") or []}
            except WooError as exc:
                results = {p["woo_variation_id"] or p["woo_id"]: {"error": {"message": str(exc)}} for p in chunk}
            yield chunk, results


PRODUCT_FIELDS = ("id,name,type,price,images,permalink,status,manage_stock,stock_quantity,stock_status,sku,"
                  "categories,brands,attributes")


# Every key process_order / order_figures / history read from an order (tests/test_woo_fixes.py checks the sale)
ORDER_FIELDS = ("id,number,date_modified_gmt,status,currency,date_created,line_items,refunds,total,total_tax,shipping_total,"
                "discount_total,fee_lines,billing,payment_method_title")


VARIATION_FIELDS = "id,attributes,price,image,status,manage_stock,stock_quantity,stock_status,sku"


def _entry(p: dict, currency: str) -> dict:
    image = (p.get("images") or [{}])[0].get("src") if p.get("images") else None
    return {
        "woo_id": p["id"], "variation_id": None, "type": p.get("type"), "name": _clean(p.get("name")),
        "price": to_toman(p.get("price"), currency), "image": image, "url": p.get("permalink"),
        "status": p.get("status"), "manage_stock": p.get("manage_stock") is True,
        "stock": p.get("stock_quantity"), "in_stock": p.get("stock_status") in ("instock", "onbackorder"),
        "sku": p.get("sku") or "", "categories": [_clean(c.get("name")) for c in p.get("categories") or []],
        "brand": next((_clean(b.get("name")) for b in p.get("brands") or []), "") or _attr(p, ("برند", "brand")),
    }


def _variation_entry(parent: dict, v: dict, currency: str) -> dict:
    label = " / ".join(a.get("option") or "" for a in v.get("attributes") or []) or f"#{v['id']}"
    shared = v.get("manage_stock") == "parent" and parent.get("manage_stock") and isinstance(parent.get("stock"), int)
    return {**parent, "variation_id": v["id"], "type": "variation", "name": f"{parent['name']} — {label}",
            "variation_label": label, "price": to_toman(v.get("price"), currency),
            "image": (v.get("image") or {}).get("src") or parent["image"], "status": v.get("status"),
            # "parent": the color uses the product's shared stock; it has no count of its own
            "manage_stock": v.get("manage_stock") is True,
            "stock": parent["stock"] if shared else v.get("stock_quantity"),
            "in_stock": v.get("stock_status") in ("instock", "onbackorder"), "sku": v.get("sku") or ""}


async def read_site(woo: "Woo", *, parents: list[int] | None = None, modified_after: str | None = None) -> list[dict]:
    """Site products and their colors with exact stock: all of them, the given products (`parents`), or the ones
    changed after `modified_after` (UTC ISO). A variable product always comes with all of its colors."""
    currency = settings().get("currency") or "IRT"
    base = {"status": "any", "_fields": PRODUCT_FIELDS}
    if modified_after:
        base.update(modified_after=modified_after[:19], dates_are_gmt="true")
    products = []
    if parents is None:
        products = await woo.paged("products", base, limit_pages=200)
    else:
        ids = sorted(set(parents))
        for i in range(0, len(ids), 100):
            products += await woo.paged("products", {**base, "include": ",".join(map(str, ids[i:i + 100]))})
    variable = [p for p in products if p.get("type") == "variable"]
    gate = asyncio.Semaphore(4)

    async def colors(p: dict) -> list:
        async with gate:
            return await woo.paged(f"products/{p['id']}/variations", {"_fields": VARIATION_FIELDS})
    try:
        async with asyncio.TaskGroup() as tg:          # one failure cancels the other reads
            tasks = [tg.create_task(colors(p)) for p in variable]
    except ExceptionGroup as group:
        raise group.exceptions[0] from None            # callers catch WooError, not a group
    by_parent = {p["id"]: t.result() for p, t in zip(variable, tasks, strict=True)}
    entries = []
    for p in products:
        parent = _entry(p, currency)
        entries.append(parent)
        entries += [_variation_entry(parent, v, currency) for v in by_parent.get(p["id"], [])]
    return entries


def store_catalog(entries: list[dict], *, full: bool) -> dict:
    """Keep the copy of the site catalogue used for linking and for products created from orders. A partial read
    replaces only the products it read."""
    with db.tx() as con:
        catalog = db.get_setting("woo_catalog", {}, con) or {}
        if full:
            items = entries
        else:
            read = {e["woo_id"] for e in entries}
            items = [e for e in catalog.get("items") or [] if e["woo_id"] not in read] + entries
        catalog = {"fetched_at": db.now() if full else catalog.get("fetched_at") or db.now(), "source": "api",
                   "items": items, "updated_at": db.now()}
        db.set_setting("woo_catalog", catalog, con)
    return catalog


async def fetch_catalog() -> dict:
    """Every site product and color (variation) with exact stock, through the API (keys required)."""
    s = settings()
    if not configured(s):
        raise WooError("اول در «تنظیمات ← سایت و اتصال‌ها» کلیدهای ووکامرس را وارد کنید")
    async with Woo(s) as woo:
        entries = await read_site(woo)
    return store_catalog(entries, full=True)


def _attr(p: dict, names: tuple) -> str:
    for a in p.get("attributes") or []:
        if (a.get("name") or "").strip().lower() in names and a.get("options"):
            return _clean(a["options"][0])
    return ""


def _clean(name: str | None) -> str:
    import html
    return html.unescape(name or "").strip()


def verify_webhook(body: bytes, signature: str | None) -> bool:
    secret = (settings().get("webhook_secret") or "").encode()
    if not secret or not signature:
        return False
    expected = base64.b64encode(hmac.new(secret, body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(expected, signature.strip())


WEBHOOK_TOPICS = {"order.created": "سفارش ایجاد شد", "order.updated": "سفارش به‌روز شد",
                  "product.created": "محصول ایجاد شد", "product.updated": "محصول به‌روز شد",
                  "product.deleted": "محصول حذف شد", "order.deleted": "سفارش حذف شد"}


async def ensure_webhooks(delivery_url: str) -> dict:
    """Create (or re-activate) the site's webhooks to this panel, so orders and product edits arrive instantly.
    Needs a read/write API key. The periodic checks keep everything in step even without them."""
    s = settings()
    if not configured(s):
        raise WooError("اول کلیدهای ووکامرس را وارد کنید")
    secret = s.get("webhook_secret") or ""
    made, fixed, status = [], [], {}
    async with Woo(s) as woo:
        existing = [w for w in await woo.paged("webhooks", {}, limit_pages=5)
                    if (w.get("delivery_url") or "").rstrip("/") == delivery_url.rstrip("/")]
        by_topic = {w.get("topic"): w for w in existing}
        for topic, label in WEBHOOK_TOPICS.items():
            body = {"name": f"پنل آیکو — {label}", "topic": topic, "delivery_url": delivery_url, "secret": secret,
                    "status": "active", "api_version": "wp_api_v3"}
            if topic in by_topic:
                data, _ = await woo.request("PUT", f"webhooks/{by_topic[topic]['id']}", json=body)
                fixed.append(topic)
            else:
                data, _ = await woo.request("POST", "webhooks", json=body)
                made.append(topic)
            status[topic] = data.get("status") or "unknown" if isinstance(data, dict) else "unknown"       # what the site says now
    _save_woo({"webhooks_at": db.now(), "webhooks_url": delivery_url, "webhooks_topics": list(WEBHOOK_TOPICS),
               "webhooks_status": status, "webhooks_error": ""})
    wlog("webhooks", True, f"{len(made)} وب‌هوک ساخته شد، {len(fixed)} وب‌هوک به‌روز شد")
    return {"created": made, "updated": fixed}
