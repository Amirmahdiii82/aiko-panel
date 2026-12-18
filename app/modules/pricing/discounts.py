"""Comparative anchor discounts: raise WooCommerce regular_price to a realistic high competitor price
while keeping our real selling price as sale_price.

Safety guarantees:
* Never modifies a product or variation that already has a manual sale on WooCommerce.
* Always preserves the live selling price read from WooCommerce (never uses a stale DB price).
* Tracks every managed product/variation in `discount_state` so updates and one-click reverts
  cleanly restore `regular_price = selling_price` and `sale_price = ""`.
* Handles both simple products and variable products (every variation independently, even when
  shades have different prices), and skips Aiko packs (`AIKO-SEL-*`) by default.
"""
import asyncio
import logging
import os
import statistics
from collections import defaultdict

import httpx

from ...core import activity, events, integrations
from . import db, insights, sources

log = logging.getLogger("aiko.pricing.discounts")

CURRENCY_FACTOR = {"IRR": 0.1, "IRHR": 100, "IRT": 1, "IRHT": 1000}
OUTLIER_MEDIAN_MULT = 1.45    # when >=3 competitor offers exist, ignore offers > 1.45x market median
PACK_SKU_PREFIX = "AIKO-SEL-"
ROUND_STEPS = (0, 1000, 5000, 10000)

DEFAULT_SETTINGS = {
    "min_discount_pct": 5.0,
    "max_discount_pct": 50.0,
    "round_step": 1000,
    "auto_sync": False,
    "skip_packs": True,
    "excluded_products": [],
}

_sync_lock = asyncio.Lock()


class DiscountError(ValueError):
    """User-facing validation or WooCommerce sync error."""


def is_syncing() -> bool:
    return _sync_lock.locked()


# ------------------------------------------------------------------ settings
def get_settings() -> dict:
    saved = db.get_setting("discount_settings", {}) or {}
    out = {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}
    out["min_discount_pct"] = float(out["min_discount_pct"])
    out["max_discount_pct"] = float(out["max_discount_pct"])
    out["round_step"] = int(out["round_step"])
    out["auto_sync"] = bool(out["auto_sync"])
    out["skip_packs"] = bool(out["skip_packs"])
    out["excluded_products"] = sorted({int(x) for x in (out["excluded_products"] or []) if str(x).isdigit()})
    return out


def save_settings(changes: dict) -> dict:
    cur = get_settings()
    if "min_discount_pct" in changes and changes["min_discount_pct"] is not None:
        v = float(changes["min_discount_pct"])
        if not 1 <= v <= 60:
            raise DiscountError("حداقل درصد تخفیف باید بین ۱ تا ۶۰ باشد")
        cur["min_discount_pct"] = round(v, 1)
    if "max_discount_pct" in changes and changes["max_discount_pct"] is not None:
        v = float(changes["max_discount_pct"])
        if not 5 <= v <= 80:
            raise DiscountError("حداکثر درصد تخفیف باید بین ۵ تا ۸۰ باشد")
        cur["max_discount_pct"] = round(v, 1)
    if cur["min_discount_pct"] >= cur["max_discount_pct"]:
        raise DiscountError("حداقل درصد تخفیف باید کمتر از حداکثر باشد")
    if "round_step" in changes and changes["round_step"] is not None:
        step = int(changes["round_step"])
        if step not in ROUND_STEPS:
            raise DiscountError("پله گرد کردن نامعتبر است")
        cur["round_step"] = step
    if "auto_sync" in changes and changes["auto_sync"] is not None:
        cur["auto_sync"] = bool(changes["auto_sync"])
    if "skip_packs" in changes and changes["skip_packs"] is not None:
        cur["skip_packs"] = bool(changes["skip_packs"])
    if "excluded_products" in changes and changes["excluded_products"] is not None:
        cur["excluded_products"] = sorted({int(x) for x in changes["excluded_products"]})
    db.set_setting("discount_settings", cur)
    return cur


def set_product_excluded(pid: int, excluded: bool) -> dict:
    cur = get_settings()
    s = set(cur["excluded_products"])
    if excluded:
        s.add(int(pid))
    else:
        s.discard(int(pid))
    return save_settings({"excluded_products": sorted(s)})


# ------------------------------------------------------------------ anchor calculation
def _round_price(value: float, step: int) -> int:
    if step <= 0:
        return int(round(value))
    return int(round(value / step) * step)


def _is_pack(product: dict) -> bool:
    sku = (product.get("sku") or "").strip().upper()
    return sku.startswith(PACK_SKU_PREFIX)


def _valid_offers(product: dict, raw_offers: list[dict], cutoff: str, excluded_sites: set[str],
                  reads: dict[str, str]) -> list[dict]:
    normalized = [
        {**o, "price": insights.unit_price(o, product["name"]), "listed_price": o["price"]}
        for o in raw_offers if o["site"] not in excluded_sites
    ]
    fresh = insights.current_offers(normalized, cutoff, reads)
    return [o for o in fresh if insights._offer_ok(o, product.get("price"))]


def pick_anchor(my_price: int | None, valid_offers: list[dict], cfg: dict) -> tuple[dict | None, str, int]:
    """Choose the highest realistic competitor price for `my_price`.

    Returns `(anchor_or_none, reason_code, outlier_count)`.
    """
    if not my_price or my_price <= 0:
        return None, "no_price", 0
    priced = [o for o in valid_offers if o.get("price") and o["price"] > 0]
    if not priced:
        return None, "no_competitors", 0

    all_prices = sorted(o["price"] for o in priced)
    upper_fence = None
    if len(all_prices) >= 3:
        upper_fence = statistics.median(all_prices) * OUTLIER_MEDIAN_MULT

    min_pct = cfg["min_discount_pct"]
    max_pct = cfg["max_discount_pct"]
    step = cfg["round_step"]

    best = None
    outliers = 0
    saw_higher = False
    saw_below_min = False

    for o in priced:
        p = o["price"]
        if p <= my_price:
            continue
        saw_higher = True
        if upper_fence is not None and p > upper_fence:
            outliers += 1
            continue
        reg = _round_price(p, step)
        if reg <= my_price:
            saw_below_min = True
            continue
        pct = (reg - my_price) / reg * 100.0
        if pct > max_pct:
            outliers += 1
            continue
        if pct < min_pct:
            saw_below_min = True
            continue
        if best is None or reg > best["regular_price"]:
            best = {
                "regular_price": reg,
                "sale_price": my_price,
                "discount_pct": round(pct, 1),
                "saving": reg - my_price,
                "source_site": o["site"],
                "source_price": p,
                "source_url": o.get("url") or "",
                "source_seller": o.get("seller") or "",
            }

    if best is not None:
        return best, "ok", outliers
    if not saw_higher:
        return None, "no_higher_competitor", outliers
    if outliers and not saw_below_min:
        return None, "only_outliers", outliers
    return None, "below_min_discount", outliers


# ------------------------------------------------------------------ preview (DB-only, fast)
def _managed_by_product() -> dict[int, list[dict]]:
    rows = db.q("SELECT * FROM discount_state ORDER BY product_id, variation_id")
    by_p: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        by_p[r["product_id"]].append(r)
    return by_p


def preview() -> dict:
    """Compute what would be applied, updated, kept, restored, or skipped across the catalog."""
    cfg = get_settings()
    excluded_sites = insights.excluded_sites()
    excluded_pids = set(cfg["excluded_products"])
    cutoff = insights._cutoff()
    reads = insights.site_reads()
    managed = _managed_by_product()

    products = db.q("SELECT * FROM products WHERE active=1 AND tracked=1 ORDER BY name")
    by_p: dict[int, list[dict]] = defaultdict(list)
    for o in db.q("SELECT * FROM offers WHERE status IN ('auto', 'confirmed')"):
        by_p[o["product_id"]].append(o)

    items = []
    counts = {"apply": 0, "update": 0, "active": 0, "restore": 0, "manual_sale": 0, "excluded": 0, "skip": 0}
    discount_pcts = []

    for p in products:
        pid = p["id"]
        my_price = p["price"]
        my_reg = p["regular_price"] or my_price
        m_rows = managed.get(pid, [])
        is_managed = bool(m_rows)
        is_pack = cfg["skip_packs"] and _is_pack(p)
        is_excluded = pid in excluded_pids or is_pack
        has_manual_sale = (not is_managed) and bool(my_price and my_reg and my_reg > my_price)

        valid = _valid_offers(p, by_p.get(pid, []), cutoff, excluded_sites, reads)
        anchor, reason, outliers = pick_anchor(my_price if p["in_stock"] else None, valid, cfg)

        if is_excluded:
            status = "restore" if is_managed else "excluded"
            reason = "pack" if is_pack else "excluded"
            anchor = None
        elif has_manual_sale:
            status = "manual_sale"
            reason = "manual_sale"
            anchor = None
        elif not p["in_stock"] or not my_price:
            status = "restore" if is_managed else "skip"
            reason = "out_of_stock"
            anchor = None
        elif anchor:
            if is_managed:
                cur_reg = m_rows[0]["applied_regular"]
                cur_sale = m_rows[0]["applied_sale"]
                changed = abs(anchor["regular_price"] - cur_reg) >= max(cfg["round_step"], 1000) or cur_sale != my_price
                status = "update" if changed else "active"
            else:
                status = "apply"
            discount_pcts.append(anchor["discount_pct"])
        else:
            status = "restore" if is_managed else "skip"

        counts[status] += 1
        current = None
        if is_managed:
            r0 = m_rows[0]
            current = {
                "regular_price": r0["applied_regular"],
                "sale_price": r0["applied_sale"],
                "discount_pct": r0["discount_pct"],
                "source_site": r0["source_site"],
                "applied_at": r0["applied_at"],
                "variations": len(m_rows) if any(r["variation_id"] for r in m_rows) else 0,
            }

        items.append({
            "id": pid,
            "name": p["name"],
            "brand": p["brand"],
            "sku": p["sku"],
            "image": p["image"],
            "permalink": p["permalink"],
            "in_stock": bool(p["in_stock"]),
            "my_price": my_price,
            "my_regular_price": my_reg,
            "status": status,
            "reason": reason,
            "excluded": pid in excluded_pids,
            "is_pack": is_pack,
            "outliers": outliers,
            "n_offers": len(valid),
            "target": anchor,
            "current": current,
        })

    # Include any managed product that disappeared from active/tracked products so revert still sees it
    active_ids = {p["id"] for p in products}
    for pid, m_rows in managed.items():
        if pid in active_ids:
            continue
        p = db.q1("SELECT * FROM products WHERE id=?", (pid,))
        r0 = m_rows[0]
        counts["restore"] += 1
        items.append({
            "id": pid,
            "name": (p or {}).get("name") or f"محصول #{pid}",
            "brand": (p or {}).get("brand"),
            "sku": (p or {}).get("sku"),
            "image": (p or {}).get("image"),
            "permalink": (p or {}).get("permalink"),
            "in_stock": bool((p or {}).get("in_stock")),
            "my_price": r0["applied_sale"],
            "my_regular_price": r0["applied_regular"],
            "status": "restore",
            "reason": "inactive",
            "excluded": pid in excluded_pids,
            "is_pack": False,
            "outliers": 0,
            "n_offers": 0,
            "target": None,
            "current": {
                "regular_price": r0["applied_regular"],
                "sale_price": r0["applied_sale"],
                "discount_pct": r0["discount_pct"],
                "source_site": r0["source_site"],
                "applied_at": r0["applied_at"],
                "variations": len(m_rows) if any(r["variation_id"] for r in m_rows) else 0,
            },
        })

    order = {"apply": 0, "update": 1, "restore": 2, "active": 3, "manual_sale": 4, "excluded": 5, "skip": 6}
    items.sort(key=lambda r: (order.get(r["status"], 9), -(r["target"]["discount_pct"] if r["target"] else 0), r["name"]))

    return {
        "settings": cfg,
        "configured": integrations.woo_configured(),
        "running": is_syncing(),
        "last_run": db.get_setting("discount_last_run"),
        "site_names": sources.SITE_NAMES,
        "summary": {
            **counts,
            "total": len(items),
            "managed": len(managed),
            "pending_changes": counts["apply"] + counts["update"] + counts["restore"],
            "avg_discount_pct": round(sum(discount_pcts) / len(discount_pcts), 1) if discount_pcts else None,
        },
        "items": items,
    }


# ------------------------------------------------------------------ WooCommerce REST client
def _to_toman(value, currency: str) -> int:
    try:
        return int(round(float(value or 0) * CURRENCY_FACTOR.get((currency or "IRT").upper(), 1)))
    except (TypeError, ValueError):
        return 0


def _from_toman(toman: int, currency: str) -> str:
    factor = CURRENCY_FACTOR.get((currency or "IRT").upper(), 1)
    raw = int(round(toman / factor))
    return str(raw)


class _WooClient:
    """Minimal retry-safe WooCommerce v3 REST client using the shared core connection."""

    def __init__(self, conn: dict | None = None):
        s = conn or integrations.woo()
        if not integrations.woo_configured(s):
            raise DiscountError("اتصال ووکامرس در تنظیمات → اتصالات پیکربندی نشده است")
        self.base = s["url"].rstrip("/")
        self.key = s["key"]
        self.secret = s["secret"]
        self.query_auth = bool(s["query_auth"])
        self.currency = (s.get("currency") or "IRT").upper()
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        proxy = (os.environ.get("IRAN_PROXY_URL") or os.environ.get("HTTP_PROXY_URL") or "").strip() or None
        self._client = httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(45, connect=15),
            follow_redirects=True,
            trust_env=False,
            headers={"User-Agent": integrations.UA},
        )
        return self

    async def __aexit__(self, *exc):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def request(self, method: str, path: str, params: dict | None = None, json=None):
        assert self._client is not None
        url = f"{self.base}/wp-json/wc/v3/{path.lstrip('/')}"
        params = dict(params or {})
        auth = None
        if self.query_auth:
            params.update(consumer_key=self.key, consumer_secret=self.secret)
        else:
            auth = (self.key, self.secret)
        last = None
        for attempt in range(3):
            try:
                r = await self._client.request(method, url, params=params, json=json, auth=auth)
            except httpx.HTTPError as exc:
                last = f"ارتباط با سایت برقرار نشد ({exc.__class__.__name__})"
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"پاسخ موقت سایت ({r.status_code})"
                else:
                    try:
                        data = r.json()
                    except ValueError:
                        raise DiscountError(f"پاسخ نامعتبر از سایت ({r.status_code})") from None
                    if r.status_code >= 400:
                        msg = data.get("message") if isinstance(data, dict) else r.status_code
                        raise DiscountError(f"خطای ووکامرس: {msg}")
                    return data, r.headers
            if attempt < 2:
                await asyncio.sleep(2 * (attempt + 1))
        raise DiscountError(last or "ارتباط با سایت برقرار نشد")

    async def get_product(self, pid: int) -> dict:
        data, _ = await self.request(
            "GET", f"products/{pid}",
            params={"_fields": "id,type,status,price,regular_price,sale_price,on_sale,sku"},
        )
        return data

    async def get_variations(self, pid: int) -> list[dict]:
        out, page = [], 1
        while True:
            data, headers = await self.request(
                "GET", f"products/{pid}/variations",
                params={"per_page": 100, "page": page,
                        "_fields": "id,status,price,regular_price,sale_price,on_sale,sku"},
            )
            if not isinstance(data, list) or not data:
                break
            out.extend(data)
            try:
                last = page >= int(headers["x-wp-totalpages"])
            except (KeyError, ValueError):
                last = len(data) < 100
            if last:
                break
            page += 1
        return out

    async def batch_products(self, updates: list[dict]) -> dict[int, dict]:
        results: dict[int, dict] = {}
        for i in range(0, len(updates), 100):
            chunk = updates[i:i + 100]
            data, _ = await self.request("POST", "products/batch", json={"update": chunk})
            for r in data.get("update") or []:
                if r.get("id"):
                    results[int(r["id"])] = r
        return results

    async def batch_variations(self, pid: int, updates: list[dict]) -> dict[int, dict]:
        results: dict[int, dict] = {}
        for i in range(0, len(updates), 100):
            chunk = updates[i:i + 100]
            data, _ = await self.request("POST", f"products/{pid}/variations/batch", json={"update": chunk})
            for r in data.get("update") or []:
                if r.get("id"):
                    results[int(r["id"])] = r
        return results


def _live_prices(obj: dict, currency: str) -> tuple[int, int, int, bool]:
    """Return `(sell_price, regular_price, sale_price, has_sale)` in Toman from a live WC object."""
    reg = _to_toman(obj.get("regular_price"), currency)
    sale = _to_toman(obj.get("sale_price"), currency)
    price = _to_toman(obj.get("price"), currency)
    has_sale = bool(sale > 0 and reg > 0 and sale < reg)
    sell = sale if has_sale else (reg or price)
    return sell, reg or sell, sale, has_sale


# ------------------------------------------------------------------ apply / revert
def _upsert_state(rows: list[tuple], deletes: list[tuple[int, int]], product_regulars: dict[int, int]) -> None:
    with db.tx() as c:
        for row in rows:
            c.execute(
                """INSERT INTO discount_state(product_id, variation_id, original_regular, applied_regular,
                       applied_sale, discount_pct, source_site, source_price, source_url, applied_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(product_id, variation_id) DO UPDATE SET
                       applied_regular=excluded.applied_regular,
                       applied_sale=excluded.applied_sale,
                       discount_pct=excluded.discount_pct,
                       source_site=excluded.source_site,
                       source_price=excluded.source_price,
                       source_url=excluded.source_url,
                       applied_at=excluded.applied_at""",
                row,
            )
        for pid, vid in deletes:
            c.execute("DELETE FROM discount_state WHERE product_id=? AND variation_id=?", (pid, vid))
        for pid, reg in product_regulars.items():
            c.execute("UPDATE products SET regular_price=? WHERE id=?", (reg, pid))


async def apply_discounts(product_ids: list[int] | None = None, trigger: str = "manual",
                          client_factory=_WooClient) -> dict:
    """Push comparative anchor discounts (and clean up stale ones) to WooCommerce."""
    if _sync_lock.locked():
        raise DiscountError("همگام‌سازی تخفیف‌ها هم‌اکنون در حال اجرا است")
    async with _sync_lock:
        cfg = get_settings()
        plan = await asyncio.to_thread(preview)
        target_ids = set(product_ids) if product_ids else None
        actionable = [
            it for it in plan["items"]
            if it["status"] in ("apply", "update", "restore")
            and (target_ids is None or it["id"] in target_ids)
        ]

        stats = {
            "action": "apply",
            "trigger": trigger,
            "applied": 0,
            "updated": 0,
            "restored": 0,
            "skipped_manual": 0,
            "errors": [],
            "ts": db.now_iso(),
        }
        if not actionable:
            db.set_setting("discount_last_run", stats)
            return stats

        excluded_sites = insights.excluded_sites()
        cutoff = insights._cutoff()
        reads = insights.site_reads()
        managed = _managed_by_product()
        managed_map = {(r["product_id"], r["variation_id"]): r for rows in managed.values() for r in rows}

        offers_by_p: dict[int, list[dict]] = defaultdict(list)
        for o in db.q("SELECT * FROM offers WHERE status IN ('auto', 'confirmed')"):
            offers_by_p[o["product_id"]].append(o)
        products_by_id = {p["id"]: p for p in db.q("SELECT * FROM products")}

        simple_updates: list[dict] = []
        simple_meta: dict[int, dict] = {}
        state_upserts: list[tuple] = []
        state_deletes: list[tuple[int, int]] = []
        product_regulars: dict[int, int] = {}
        now = db.now_iso()

        async with client_factory() as woo:
            currency = woo.currency
            for it in actionable:
                pid = it["id"]
                p_row = products_by_id.get(pid) or {"id": pid, "name": it["name"], "price": it["my_price"]}
                valid = _valid_offers(p_row, offers_by_p.get(pid, []), cutoff, excluded_sites, reads)
                try:
                    live = await woo.get_product(pid)
                except DiscountError as exc:
                    stats["errors"].append({"id": pid, "name": it["name"], "error": str(exc)})
                    continue

                ptype = live.get("type") or "simple"
                if ptype == "variable":
                    try:
                        variations = await woo.get_variations(pid)
                    except DiscountError as exc:
                        stats["errors"].append({"id": pid, "name": it["name"], "error": str(exc)})
                        continue
                    v_updates = []
                    v_meta = {}
                    for v in variations:
                        if v.get("status") not in (None, "publish"):
                            continue
                        vid = int(v["id"])
                        sell, reg, _, has_sale = _live_prices(v, currency)
                        if sell <= 0:
                            continue
                        m = managed_map.get((pid, vid))
                        if m is None and has_sale:
                            stats["skipped_manual"] += 1
                            continue
                        want_restore = it["status"] == "restore"
                        anchor = None if want_restore else pick_anchor(sell, valid, cfg)[0]
                        if anchor:
                            if reg == anchor["regular_price"] and has_sale and m is not None:
                                continue
                            v_updates.append({
                                "id": vid,
                                "regular_price": _from_toman(anchor["regular_price"], currency),
                                "sale_price": _from_toman(sell, currency),
                            })
                            v_meta[vid] = ("update" if m else "apply", sell, anchor, m)
                        elif m is not None:
                            v_updates.append({
                                "id": vid,
                                "regular_price": _from_toman(sell, currency),
                                "sale_price": "",
                            })
                            v_meta[vid] = ("restore", sell, None, m)
                    if v_updates:
                        try:
                            res = await woo.batch_variations(pid, v_updates)
                        except DiscountError as exc:
                            stats["errors"].append({"id": pid, "name": it["name"], "error": str(exc)})
                            continue
                        ok_regs = []
                        any_applied = any_updated = any_restored = False
                        for vid, (kind, sell, anchor, m) in v_meta.items():
                            r = res.get(vid, {})
                            if r.get("error"):
                                stats["errors"].append({"id": pid, "name": f"{it['name']} (#{vid})",
                                                        "error": r["error"].get("message", "خطا")})
                                continue
                            if kind == "restore":
                                state_deletes.append((pid, vid))
                                ok_regs.append(sell)
                                any_restored = True
                            else:
                                assert anchor is not None
                                orig = m["original_regular"] if m else sell
                                state_upserts.append((
                                    pid, vid, orig, anchor["regular_price"], sell, anchor["discount_pct"],
                                    anchor["source_site"], anchor["source_price"], anchor["source_url"], now,
                                ))
                                ok_regs.append(anchor["regular_price"])
                                if kind == "apply":
                                    any_applied = True
                                else:
                                    any_updated = True
                        if any_applied:
                            stats["applied"] += 1
                        elif any_updated:
                            stats["updated"] += 1
                        elif any_restored:
                            stats["restored"] += 1
                        if ok_regs:
                            product_regulars[pid] = min(ok_regs)
                else:
                    sell, reg, _, has_sale = _live_prices(live, currency)
                    if sell <= 0:
                        continue
                    m = managed_map.get((pid, 0))
                    if m is None and has_sale:
                        stats["skipped_manual"] += 1
                        continue
                    want_restore = it["status"] == "restore"
                    anchor = None if want_restore else pick_anchor(sell, valid, cfg)[0]
                    if anchor:
                        if reg == anchor["regular_price"] and has_sale and m is not None:
                            continue
                        simple_updates.append({
                            "id": pid,
                            "regular_price": _from_toman(anchor["regular_price"], currency),
                            "sale_price": _from_toman(sell, currency),
                        })
                        simple_meta[pid] = ("update" if m else "apply", sell, anchor, m, it["name"])
                    elif m is not None:
                        simple_updates.append({
                            "id": pid,
                            "regular_price": _from_toman(sell, currency),
                            "sale_price": "",
                        })
                        simple_meta[pid] = ("restore", sell, None, m, it["name"])

            if simple_updates:
                try:
                    res = await woo.batch_products(simple_updates)
                except DiscountError as exc:
                    stats["errors"].append({"id": 0, "name": "بروزرسانی دسته‌ای", "error": str(exc)})
                else:
                    for pid, (kind, sell, anchor, m, name) in simple_meta.items():
                        r = res.get(pid, {})
                        if r.get("error"):
                            stats["errors"].append({"id": pid, "name": name,
                                                    "error": r["error"].get("message", "خطا")})
                            continue
                        if kind == "restore":
                            state_deletes.append((pid, 0))
                            product_regulars[pid] = sell
                            stats["restored"] += 1
                        else:
                            assert anchor is not None
                            orig = m["original_regular"] if m else sell
                            state_upserts.append((
                                pid, 0, orig, anchor["regular_price"], sell, anchor["discount_pct"],
                                anchor["source_site"], anchor["source_price"], anchor["source_url"], now,
                            ))
                            product_regulars[pid] = anchor["regular_price"]
                            stats["applied" if kind == "apply" else "updated"] += 1

        if state_upserts or state_deletes or product_regulars:
            _upsert_state(state_upserts, state_deletes, product_regulars)

        db.set_setting("discount_last_run", stats)
        events.publish({"module": "pricing", "type": "discounts", "stats": stats})
        total_changed = stats["applied"] + stats["updated"] + stats["restored"]
        if total_changed or stats["errors"]:
            detail = (f"اعمال: {stats['applied']} · بروزرسانی: {stats['updated']} · "
                      f"بازگردانی: {stats['restored']} · خطا: {len(stats['errors'])}")
            activity.record(
                None, "pricing", "discounts_sync",
                "🏷 تخفیف‌های مقایسه‌ای روی سایت اعمال شد",
                detail,
                level="warning" if stats["errors"] else "success",
                link="#/pricing/discounts",
                notify=bool(stats["errors"]),
                bot=False,
            )
        return stats


async def revert_discounts(product_ids: list[int] | None = None, client_factory=_WooClient) -> dict:
    """Restore regular_price = live selling price and clear sale_price for managed items."""
    if _sync_lock.locked():
        raise DiscountError("همگام‌سازی تخفیف‌ها هم‌اکنون در حال اجرا است")
    async with _sync_lock:
        managed = _managed_by_product()
        target_ids = set(product_ids) if product_ids else set(managed.keys())
        targets = {pid: rows for pid, rows in managed.items() if pid in target_ids}

        stats = {
            "action": "revert",
            "trigger": "manual",
            "applied": 0,
            "updated": 0,
            "restored": 0,
            "skipped_manual": 0,
            "errors": [],
            "ts": db.now_iso(),
        }
        if not targets:
            return stats

        simple_updates: list[dict] = []
        simple_meta: dict[int, int] = {}
        state_deletes: list[tuple[int, int]] = []
        product_regulars: dict[int, int] = {}

        async with client_factory() as woo:
            currency = woo.currency
            for pid, rows in targets.items():
                has_vars = any(r["variation_id"] > 0 for r in rows)
                if has_vars:
                    try:
                        live_vars = {int(v["id"]): v for v in await woo.get_variations(pid)}
                    except DiscountError as exc:
                        stats["errors"].append({"id": pid, "name": f"#{pid}", "error": str(exc)})
                        continue
                    v_updates = []
                    v_sells = {}
                    for r in rows:
                        vid = r["variation_id"]
                        if vid <= 0:
                            continue
                        lv = live_vars.get(vid)
                        sell = _live_prices(lv, currency)[0] if lv else r["applied_sale"]
                        if sell <= 0:
                            sell = r["applied_sale"]
                        v_updates.append({
                            "id": vid,
                            "regular_price": _from_toman(sell, currency),
                            "sale_price": "",
                        })
                        v_sells[vid] = sell
                    if v_updates:
                        try:
                            res = await woo.batch_variations(pid, v_updates)
                        except DiscountError as exc:
                            stats["errors"].append({"id": pid, "name": f"#{pid}", "error": str(exc)})
                            continue
                        ok_sells = []
                        for vid, sell in v_sells.items():
                            r = res.get(vid, {})
                            if r.get("error"):
                                stats["errors"].append({"id": pid, "name": f"#{pid}/{vid}",
                                                        "error": r["error"].get("message", "خطا")})
                                continue
                            state_deletes.append((pid, vid))
                            ok_sells.append(sell)
                        if ok_sells:
                            product_regulars[pid] = min(ok_sells)
                            stats["restored"] += 1
                else:
                    r0 = rows[0]
                    try:
                        live = await woo.get_product(pid)
                        sell = _live_prices(live, currency)[0] or r0["applied_sale"]
                    except DiscountError as exc:
                        stats["errors"].append({"id": pid, "name": f"#{pid}", "error": str(exc)})
                        continue
                    simple_updates.append({
                        "id": pid,
                        "regular_price": _from_toman(sell, currency),
                        "sale_price": "",
                    })
                    simple_meta[pid] = sell

            if simple_updates:
                try:
                    res = await woo.batch_products(simple_updates)
                except DiscountError as exc:
                    stats["errors"].append({"id": 0, "name": "بازگردانی دسته‌ای", "error": str(exc)})
                else:
                    for pid, sell in simple_meta.items():
                        r = res.get(pid, {})
                        if r.get("error"):
                            stats["errors"].append({"id": pid, "name": f"#{pid}",
                                                    "error": r["error"].get("message", "خطا")})
                            continue
                        state_deletes.append((pid, 0))
                        product_regulars[pid] = sell
                        stats["restored"] += 1

        if state_deletes or product_regulars:
            _upsert_state([], state_deletes, product_regulars)

        db.set_setting("discount_last_run", stats)
        events.publish({"module": "pricing", "type": "discounts", "stats": stats})
        if stats["restored"]:
            activity.record(
                None, "pricing", "discounts_revert",
                "↩️ تخفیف‌های مقایسه‌ای بازگردانی شد",
                f"بازگردانی‌شده: {stats['restored']} محصول · خطا: {len(stats['errors'])}",
                level="warning" if stats["errors"] else "info",
                link="#/pricing/discounts",
                notify=False,
                bot=False,
            )
        return stats
