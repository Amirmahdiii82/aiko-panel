"""SQL behind the ERP screens (lists, details, small record edits). The router parses input, calls one of these, returns.

Role rules (what a seller may see) are not here: callers pass the filters and apply `deps` afterwards."""
import secrets

from fastapi import HTTPException

from . import db, deps, ledger, notify, reports
from .site import history, matching, stock


# ---------------------------------------------------------------- boot data, staff

def boot_data() -> dict:
    with db.read() as con:
        return {
            "accounts": db.rows(con.execute("SELECT id, name, kind, partner_id, user_id, active FROM accounts ORDER BY sort, id")),
            "partners": db.rows(con.execute("SELECT * FROM partners ORDER BY id")),
            "users": db.rows(con.execute("SELECT id, name, role, active FROM users WHERE role != '' ORDER BY id")),
            "settings": {k: db.get_setting(k, None, con) for k in
                         ("shop", "product_categories", "expense_categories", "channel_accounts")},
            "brands": [r[0] for r in con.execute("SELECT DISTINCT brand FROM products WHERE brand IS NOT NULL ORDER BY brand")],
            "suppliers": [r[0] for r in con.execute(
                "SELECT DISTINCT supplier FROM purchases WHERE supplier IS NOT NULL ORDER BY supplier")],
        }


def staff_list() -> list[dict]:
    with db.read() as con:
        return db.rows(con.execute(
            """SELECT u.id, u.username, u.name, u.role, u.active, u.partner_id, u.account_id, u.commission_pct,
                      a.name AS account_name FROM users u LEFT JOIN accounts a ON a.id = u.account_id
               WHERE u.role != '' ORDER BY u.active DESC, u.id"""))


def update_staff(user_id: int, profile: dict) -> None:
    with db.tx() as con:
        u = db.one(con.execute("SELECT * FROM users WHERE id = ?", (user_id,)))
        if not u or not u["role"]:
            raise HTTPException(404, "این کاربر به حسابداری دسترسی ندارد")
        ledger.ledger_profile(con, user_id, u["name"], u["role"], profile)


def dashboard(user: dict, days: int, channel: str) -> dict:
    with db.read() as con:
        if not deps.is_admin(user):
            return reports.seller_home(con, user)
        return reports.dashboard(con, user, days, channel)


# ---------------------------------------------------------------- products

def product_list(q: str, include_inactive: bool) -> list[dict]:
    sql = """SELECT p.*,
                    (SELECT IFNULL(SUM(i.qty), 0) FROM sale_items i JOIN sales s ON s.id = i.sale_id
                      WHERE i.product_id = p.id AND s.status = 'done' AND s.date >= date(?, '-30 day')) AS sold_30,
                    (SELECT IFNULL(SUM(i.qty), 0) FROM sale_items i JOIN sales s ON s.id = i.sale_id
                      WHERE i.product_id = p.id AND s.status = 'done') AS sold_total
             FROM products p WHERE 1 = 1"""
    args: list = [db.today()]
    if not include_inactive:
        sql += " AND p.active = 1"
    if q.strip():
        sql += " AND (p.name LIKE ? OR p.sku LIKE ? OR p.brand LIKE ?)"
        like = f"%{q.strip()}%"
        args += [like, like, like]
    sql += " ORDER BY p.active DESC, p.name"
    with db.read() as con:
        return db.rows(con.execute(sql, args))


def product_detail(product_id: int) -> dict:
    with db.read() as con:
        p = ledger.get_product(con, product_id)
        moves = db.rows(con.execute(
            """SELECT m.*, u.name AS user_name,
                      CASE m.ref_type WHEN 'sale' THEN (SELECT code FROM sales WHERE id = m.ref_id)
                                      WHEN 'purchase' THEN (SELECT code FROM purchases WHERE id = m.ref_id) END AS ref_code
               FROM stock_moves m LEFT JOIN users u ON u.id = m.user_id
               WHERE m.product_id = ? ORDER BY m.id DESC LIMIT 150""", (product_id,)))
        stats = db.one(con.execute(
            f"""SELECT IFNULL(SUM(i.qty), 0) AS qty,
                       CAST(ROUND(IFNULL(SUM(i.line_total - i.discount - {reports.EXTRA_DISCOUNT}), 0)) AS INTEGER) AS revenue,
                       CAST(ROUND(IFNULL(SUM(i.line_total - i.discount - {reports.EXTRA_DISCOUNT} - i.qty * i.unit_cost), 0))
                            AS INTEGER) AS profit, MAX(s.date) AS last_sale
                FROM sale_items i JOIN sales s ON s.id = i.sale_id WHERE i.product_id = ? AND s.status = 'done'""",
            (product_id,)))
    return {"product": p, "moves": moves, "stats": stats}


def mark_product_pending(product_id: int) -> None:
    """Flag a site-linked product so its stock is sent to the site again."""
    with db.tx() as con:
        p = ledger.get_product(con, product_id)
        if not p["woo_id"]:
            raise ledger.LedgerError("این محصول به سایت وصل نیست")
        con.execute("UPDATE products SET woo_state = 'pending' WHERE id = ?", (product_id,))


def unlink_product(product_id: int) -> None:
    with db.tx() as con:
        con.execute("""UPDATE products SET woo_id = NULL, woo_variation_id = NULL, woo_name = NULL, woo_state = NULL,
                       woo_error = NULL, woo_stock = NULL WHERE id = ?""", (product_id,))
        notify.publish_after(con, {"type": "refresh", "scope": "products"})


# ---------------------------------------------------------------- sales

def sale_list(start: str, end: str, channel: str, q: str, status: str, seller_id: int, unpaid: bool, limit: int) -> list[dict]:
    sql = """SELECT s.*, u.name AS seller_name, a.name AS account_name,
                    (SELECT GROUP_CONCAT(i.qty || '× ' || i.name, ' ، ') FROM sale_items i WHERE i.sale_id = s.id) AS items_text,
                    (SELECT SUM(i.qty) FROM sale_items i WHERE i.sale_id = s.id) AS items_count
             FROM sales s LEFT JOIN users u ON u.id = s.seller_id LEFT JOIN accounts a ON a.id = s.account_id WHERE 1 = 1"""
    args: list = []
    if start:
        sql += " AND s.date >= ?"
        args.append(start)
    if end:
        sql += " AND s.date <= ?"
        args.append(end)
    if channel:
        sql += " AND s.channel = ?"
        args.append(channel)
    if status:
        sql += " AND s.status = ?"
        args.append(status)
    if unpaid:
        sql += " AND s.paid = 0 AND s.status = 'done'"
    if seller_id:
        sql += " AND s.seller_id = ?"
        args.append(seller_id)
    if q.strip():
        like = f"%{q.strip()}%"
        sql += """ AND (s.code LIKE ? OR s.customer_name LIKE ? OR s.customer_phone LIKE ? OR s.note LIKE ?
                   OR EXISTS (SELECT 1 FROM sale_items i WHERE i.sale_id = s.id AND i.name LIKE ?))"""
        args += [like] * 5
    sql += " ORDER BY s.date DESC, s.id DESC LIMIT ?"
    args.append(min(limit, 2000))
    with db.read() as con:
        return db.rows(con.execute(sql, args))


def sale_detail(sale_id: int) -> tuple[dict | None, list[dict]]:
    """(sale or None, items): the caller decides who may see it."""
    with db.read() as con:
        sale = db.one(con.execute(
            """SELECT s.*, u.name AS seller_name, a.name AS account_name, c.name AS created_by_name
               FROM sales s LEFT JOIN users u ON u.id = s.seller_id LEFT JOIN accounts a ON a.id = s.account_id
               LEFT JOIN users c ON c.id = s.created_by WHERE s.id = ?""", (sale_id,)))
        items = db.rows(con.execute(
            """SELECT i.*, p.image, p.sku, p.stock FROM sale_items i LEFT JOIN products p ON p.id = i.product_id
               WHERE i.sale_id = ? ORDER BY i.id""", (sale_id,))) if sale else []
    return sale, items


def get_sale(sale_id: int) -> dict:
    with db.read() as con:
        sale = db.one(con.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)))
    if not sale:
        raise HTTPException(404, "فروش پیدا نشد")
    return sale


# ---------------------------------------------------------------- purchases

def purchase_list(start: str, end: str, q: str) -> list[dict]:
    sql = """SELECT p.*, a.name AS account_name,
                    (SELECT GROUP_CONCAT(i.qty || '× ' || pr.name, ' ، ') FROM purchase_items i
                       JOIN products pr ON pr.id = i.product_id WHERE i.purchase_id = p.id) AS items_text,
                    (SELECT SUM(i.qty) FROM purchase_items i WHERE i.purchase_id = p.id) AS items_count
             FROM purchases p LEFT JOIN accounts a ON a.id = p.account_id WHERE 1 = 1"""
    args: list = []
    if start:
        sql += " AND p.date >= ?"
        args.append(start)
    if end:
        sql += " AND p.date <= ?"
        args.append(end)
    if q.strip():
        like = f"%{q.strip()}%"
        sql += """ AND (p.code LIKE ? OR p.supplier LIKE ? OR p.note LIKE ? OR EXISTS (SELECT 1 FROM purchase_items i
                   JOIN products pr ON pr.id = i.product_id WHERE i.purchase_id = p.id AND pr.name LIKE ?))"""
        args += [like] * 4
    sql += " ORDER BY p.date DESC, p.id DESC LIMIT 1000"
    with db.read() as con:
        return db.rows(con.execute(sql, args))


def purchase_detail(purchase_id: int) -> tuple[dict, list[dict]]:
    with db.read() as con:
        pur = db.one(con.execute("""SELECT p.*, a.name AS account_name, u.name AS created_by_name FROM purchases p
                                    LEFT JOIN accounts a ON a.id = p.account_id LEFT JOIN users u ON u.id = p.created_by
                                    WHERE p.id = ?""", (purchase_id,)))
        if not pur:
            raise HTTPException(404, "خرید پیدا نشد")
        items = db.rows(con.execute("""SELECT i.*, pr.name, pr.image, pr.sku FROM purchase_items i
                                       JOIN products pr ON pr.id = i.product_id WHERE i.purchase_id = ?""", (purchase_id,)))
    return pur, items


# ---------------------------------------------------------------- expenses

def expense_list(start: str, end: str, category: str, account_id: int, q: str, include_inventory: bool) -> list[dict]:
    sql = """SELECT e.*, a.name AS account_name, u.name AS created_by_name FROM expenses e
             LEFT JOIN accounts a ON a.id = e.account_id LEFT JOIN users u ON u.id = e.created_by WHERE 1 = 1"""
    args: list = []
    for cond, val in (("e.date >= ?", start), ("e.date <= ?", end), ("e.category = ?", category)):
        if val:
            sql += f" AND {cond}"
            args.append(val)
    if account_id:
        sql += " AND e.account_id = ?"
        args.append(account_id)
    if not include_inventory:
        sql += " AND e.is_inventory = 0"
    if q.strip():
        like = f"%{q.strip()}%"
        sql += " AND (e.description LIKE ? OR e.note LIKE ? OR e.category LIKE ? OR e.code LIKE ?)"
        args += [like] * 4
    sql += " ORDER BY e.date DESC, e.id DESC LIMIT 2000"
    with db.read() as con:
        return db.rows(con.execute(sql, args))


def delete_expense(expense_id: int, user: dict) -> None:
    with db.tx() as con:
        e = db.one(con.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)))
        if not e:
            raise HTTPException(404, "هزینه پیدا نشد")
        if e["sale_id"]:
            raise ledger.LedgerError("این پورسانت خودکار است؛ با ابطال فروش حذف می‌شود")
        con.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
        notify.activity(con, "expense_delete", f"هزینه حذف شد: {e['category']}",
                        f"{ledger.toman(e['amount'])} — {e['description'] or ''} ({user['name']})", user_id=user["id"],
                        level="warning")
        notify.publish_after(con, {"type": "refresh", "scope": "expenses"})


# ---------------------------------------------------------------- money, accounts, partners

def money_overview() -> dict:
    with db.read() as con:
        return {
            **ledger.summary_money(con),
            "partners": ledger.partner_positions(con),
            "capital": db.rows(con.execute("""SELECT c.*, p.name AS partner_name, a.name AS account_name FROM capital c
                                              JOIN partners p ON p.id = c.partner_id LEFT JOIN accounts a ON a.id = c.account_id
                                              ORDER BY c.date DESC, c.id DESC LIMIT 200""")),
            "transfers": db.rows(con.execute("""SELECT t.*, fa.name AS from_name, ta.name AS to_name FROM transfers t
                                                JOIN accounts fa ON fa.id = t.from_account JOIN accounts ta ON ta.id = t.to_account
                                                ORDER BY t.date DESC, t.id DESC LIMIT 200""")),
        }


def account_flows(account_id: int) -> list[dict]:
    with db.read() as con:
        rows = db.rows(con.execute(
            """SELECT f.*,
                 CASE f.src
                   WHEN 'sale' THEN (SELECT code || ' — ' || IFNULL(customer_name, '') FROM sales WHERE id = f.ref_id)
                   WHEN 'purchase' THEN (SELECT code || ' — ' || IFNULL(supplier, '') FROM purchases WHERE id = f.ref_id)
                   WHEN 'expense' THEN (SELECT category || ' — ' || IFNULL(description, '') FROM expenses WHERE id = f.ref_id)
                   WHEN 'capital' THEN (SELECT CASE kind WHEN 'in' THEN 'آورده ' ELSE 'برداشت ' END || p.name
                                        FROM capital c JOIN partners p ON p.id = c.partner_id WHERE c.id = f.ref_id)
                   WHEN 'transfer' THEN (SELECT fa.name || ' ← ' || ta.name || IFNULL(' — ' || t.note, '') FROM transfers t
                                         JOIN accounts fa ON fa.id = t.from_account JOIN accounts ta ON ta.id = t.to_account
                                         WHERE t.id = f.ref_id)
                 END AS label
               FROM money_flows f WHERE f.account_id = ? ORDER BY f.date, f.src, f.ref_id""", (account_id,)))
    running = 0
    for r in rows:
        running += r["amount"]
        r["running"] = running
    rows.reverse()
    return rows


def create_account(body: dict) -> int:
    name = (body.get("name") or "").strip()
    if not name or body.get("kind") not in ("shop", "partner"):
        raise ledger.LedgerError("نام و نوع حساب را وارد کنید")
    with db.tx() as con:
        cur = con.execute("INSERT INTO accounts (name, kind, partner_id, note, sort) VALUES (?, ?, ?, ?, 20)",
                          (name, body["kind"], body.get("partner_id") if body["kind"] == "partner" else None,
                           (body.get("note") or "").strip() or None))
    return cur.lastrowid


def update_account(account_id: int, body: dict) -> None:
    with db.tx() as con:
        acc = db.one(con.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)))
        if not acc:
            raise HTTPException(404, "حساب پیدا نشد")
        kind = body.get("kind", acc["kind"])
        if acc["kind"] == "agent":
            kind = "agent"
        con.execute("UPDATE accounts SET name = ?, kind = ?, partner_id = ?, note = ?, active = ? WHERE id = ?",
                    ((body.get("name") or acc["name"]).strip(), kind,
                     body.get("partner_id", acc["partner_id"]) if kind == "partner" else None,
                     body.get("note", acc["note"]), 1 if body.get("active", acc["active"]) else 0, account_id))
        notify.publish_after(con, {"type": "refresh", "scope": "money"})


def delete_capital(capital_id: int, user: dict) -> None:
    with db.tx() as con:
        c = con.execute("SELECT c.*, p.name AS partner FROM capital c JOIN partners p ON p.id = c.partner_id WHERE c.id = ?",
                        (capital_id,)).fetchone()
        if not c:
            raise HTTPException(404, "ردیف پیدا نشد")
        con.execute("DELETE FROM capital WHERE id = ?", (capital_id,))
        notify.activity(con, "capital_delete", "یک ردیف آورده/برداشت حذف شد",
                        f"{c['partner']}، {ledger.toman(c['amount'])}، {c['date']} — توسط {user['name']}",
                        user_id=user["id"], level="warning")
        notify.publish_after(con, {"type": "refresh", "scope": "money"})


def delete_transfer(transfer_id: int, user: dict) -> None:
    with db.tx() as con:
        t = con.execute("""SELECT t.*, fa.name AS f, ta.name AS t_name FROM transfers t JOIN accounts fa ON fa.id = t.from_account
                           JOIN accounts ta ON ta.id = t.to_account WHERE t.id = ?""", (transfer_id,)).fetchone()
        if not t:
            raise HTTPException(404, "انتقال پیدا نشد")
        con.execute("DELETE FROM transfers WHERE id = ?", (transfer_id,))
        notify.activity(con, "transfer_delete", "یک انتقال/تسویه حذف شد",
                        f"{t['f']} ← {t['t_name']}، {ledger.toman(t['amount'])}، {t['date']} — توسط {user['name']}",
                        user_id=user["id"], level="warning")
        notify.publish_after(con, {"type": "refresh", "scope": "money"})


def save_partners(rows: list[dict], user: dict) -> None:
    """All partners at once: their shares must add up to 100, so they cannot be changed one by one."""
    with db.tx() as con:
        for p in rows:
            con.execute("UPDATE partners SET name = ?, share = ? WHERE id = ?",
                        ((p.get("name") or "").strip() or "شریک", float(p.get("share") or 0), int(p["id"])))
        total = con.execute("SELECT SUM(share) FROM partners WHERE active = 1").fetchone()[0]
        if abs((total or 0) - 100) > 0.01:
            raise ledger.LedgerError(f"جمع سهم شرکا باید ۱۰۰ باشد (الان {ledger.fa(round(total or 0, 2))})")
        notify.activity(con, "partners", "سهم شرکا تغییر کرد",
                        "، ".join(f"{p.get('name')}: {ledger.fa(p.get('share'))}٪" for p in rows), user_id=user["id"])
        notify.publish_after(con, {"type": "refresh", "scope": "money"})


# ---------------------------------------------------------------- WooCommerce screens

def woo_counts() -> dict:
    """Everything the site page shows from the database: product/sale counts, the log, the review, the count state."""
    with db.read() as con:
        counts = db.one(con.execute(
            """SELECT COUNT(*) AS products, SUM(CASE WHEN woo_id IS NOT NULL THEN 1 ELSE 0 END) AS linked,
                      SUM(CASE WHEN active = 1 AND woo_id IS NULL THEN 1 ELSE 0 END) AS unlinked,
                      SUM(CASE WHEN woo_id IS NOT NULL AND woo_state = 'ok' THEN 1 ELSE 0 END) AS ok,
                      SUM(CASE WHEN woo_id IS NOT NULL AND woo_state = 'pending' THEN 1 ELSE 0 END) AS pending,
                      SUM(CASE WHEN woo_id IS NOT NULL AND woo_state = 'error' THEN 1 ELSE 0 END) AS errors,
                      SUM(CASE WHEN woo_id IS NOT NULL AND woo_state = 'nocount' THEN 1 ELSE 0 END) AS nocount,
                      SUM(CASE WHEN woo_id IS NOT NULL AND woo_state = 'whole' THEN 1 ELSE 0 END) AS whole,
                      SUM(CASE WHEN woo_id IS NOT NULL AND woo_state = 'gone' THEN 1 ELSE 0 END) AS gone,
                      MAX(woo_checked_at) AS checked_at
               FROM products WHERE active = 1"""))
        sales = db.one(con.execute(
            """SELECT SUM(CASE WHEN source = 'site' THEN 1 ELSE 0 END) AS site,
                      SUM(CASE WHEN channel = 'website' AND woo_order_id IS NULL THEN 1 ELSE 0 END) AS manual_web
               FROM sales WHERE status = 'done'"""))
        logs = db.rows(con.execute("SELECT * FROM woo_log ORDER BY id DESC LIMIT 40"))
        review = history.review(con)
        count_state = stock.count_status(con)
    return {"counts": counts, "sales": sales, "log": logs, "review": review, "stock_count": count_state}


def woo_linked_and_suggestions(catalog: dict) -> tuple[list[dict], list]:
    """Products linked to the site (errors first) and, when a catalog was fetched, link suggestions."""
    with db.read() as con:
        linked = db.rows(con.execute(
            """SELECT id, sku, name, stock, price, image, woo_id, woo_variation_id, woo_name, woo_url, woo_state,
                      woo_error, woo_stock, woo_synced_at, woo_manage, woo_in_stock, woo_checked_at
               FROM products WHERE active = 1 AND woo_id IS NOT NULL
               ORDER BY CASE woo_state WHEN 'error' THEN 0 WHEN 'gone' THEN 1 WHEN 'nocount' THEN 3
                        WHEN 'whole' THEN 4 WHEN 'pending' THEN 5 ELSE 6 END, name"""))
        sugg = matching.suggestions(con, catalog) if catalog.get("items") else []
    return linked, sugg


def link_products(links: list[dict], catalog: dict, user: dict) -> tuple[int, list[str]]:
    """Link panel products to site products; with several links a failing one is skipped and reported."""
    done, skipped = 0, []
    with db.tx() as con:
        for link in links:
            try:
                matching.link_product(con, int(link["product_id"]), int(link["woo_id"]),
                                      int(link["variation_id"]) if link.get("variation_id") else None, catalog)
                done += 1
            except ledger.LedgerError as exc:
                if len(links) == 1:
                    raise
                skipped.append(str(exc))
        notify.activity(con, "woo_link", f"{ledger.fa(done)} محصول به سایت وصل شد", f"توسط {user['name']}",
                        user_id=user["id"])
    return done, skipped


def save_woo_options(body: dict) -> None:
    with db.tx() as con:
        s = db.get_setting("woo", {}, con) or {}
        for key in ("pull_minutes", "webhook_secret"):
            if key in body:
                s[key] = body[key].strip() if isinstance(body[key], str) else body[key]
        if not s.get("webhook_secret"):
            s["webhook_secret"] = secrets.token_urlsafe(24)
        db.set_setting("woo", s, con)
