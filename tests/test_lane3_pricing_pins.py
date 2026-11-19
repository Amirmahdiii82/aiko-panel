"""Characterisation tests written BEFORE splitting Matcher.score and crawl_site (audit BL-06): they pin today's output."""
import asyncio
import json

import pytest

from app.modules.pricing import config, crawler, sources
from app.modules.pricing import db as pdb
from app.modules.pricing.matching import Candidate, Matcher, Own

CATALOG = ["خط چشم ماژیکی قهوه ای هدی بیوتی", "ریمل قهوه ای آرت اسکین مدل Sky High", "لیپ تینت پپتاید روود Rhode",
           "کرم مرطوب کننده سراوی 50 میل", "شامپو ضد شوره", "پالت سایه 12 رنگ"]
HUDA = Own(1, "خط چشم ماژیکی قهوه‌ای هدی بیوتی Huda Beauty", "Huda Beauty")
ARTSKIN = Own(2, "ریمل قهوه‌ای آرت اسکین (Artskin) مدل Sky High", "Artskin")
CERAVE = Own(3, "CeraVe moisturizing cream 50 ml", "CeraVe")
MAYBELLINE = Own(4, "Maybelline lipstick 120 red", "Maybelline")
NIVEA = Own(7, "Nivea face cream oily skin", "Nivea")
MASCARA = Own(8, "Maybelline mascara", "Maybelline")

SCORE_TABLE = [
    (HUDA, "خط چشم ماژیکی قهوه ای هدی بیوتی Huda Beauty", None, 1.0, ["برند یکسان"]),
    (HUDA, "خط چشم ماژیکی مشکی هدی بیوتی Huda Beauty", None, 0.674, ["برند یکسان", "رنگ متفاوت"]),
    (ARTSKIN, "ریمل قهوه ای sky high", None, 0.79, ["برند در عنوان رقیب نیامده"]),
    (ARTSKIN, "ریمل قهوه ای حجم دهنده", None, 0.229, ["کلمات متفاوت: sky، high", "برند در عنوان رقیب نیامده"]),
    (CERAVE, "CeraVe moisturizing cream 100 ml", None, 0.5, ["برند یکسان", "حجم متفاوت"]),
    (CERAVE, "La Roche-Posay moisturizing cream 50 ml", None, 0.154,
     ["کلمات متفاوت: la، roche، posay", "برند متفاوت (la roche posay)", "حجم یکسان"]),
    (MAYBELLINE, "Maybelline lipstick 130 pink", None, 0.048,
     ["کلمات متفاوت: pink، red", "برند یکسان", "شماره/کد رنگ متفاوت", "رنگ متفاوت"]),
    (MAYBELLINE, "Maybelline lipstick", None, 0.404, ["کلمات متفاوت: red", "برند یکسان", "شماره رنگ در عنوان رقیب نیست"]),
    (Own(5, "پالت سایه 12 رنگ نیکس", "NYX"), "پالت سایه 9 رنگ نیکس NYX", None, 0.537, ["برند یکسان", "تعداد تکه/رنگ متفاوت"]),
    (Own(6, "Nivea shampoo", "Nivea"), "Nivea hair mask", None, 0.017, ["برند یکسان", "نوع محصول متفاوت"]),
    (NIVEA, "Nivea face cream dry skin", None, 0.496, ["برند یکسان", "نوع پوست متفاوت"]),
    (MASCARA, "Maybelline mascara waterproof", None, 0.578, ["برند یکسان", "نوع متفاوت: waterproof"]),
    (MASCARA, "Maybelline mascara mini tester set", None, 0.134,
     ["کلمات متفاوت: mini، tester، set", "برند یکسان", "نوع متفاوت: mini، set، tester"]),
    (Own(9, "x", "Brand", "6001234567890"), "something else", "6001234567890", 1.0, ["بارکد یکسان"]),
    (Own(9, "Brand serum", "Brand", "123"), "Brand serum", "123", 1.0, ["برند یکسان"]),     # barcode under 8 digits: judged by title
    (Own(10, "", "X"), "", None, 0.0, ["عنوان خالی"]),
    (Own(11, "لیپ تینت پپتاید روود Rhode", "Rhode"), "ایپک لیپ تینت پپتاید", None, 0.27, ["کلمات متفاوت: ایپک", "برند متفاوت (ipek)"]),
]


@pytest.mark.parametrize("own,title,barcode,score,reasons", SCORE_TABLE)
def test_matcher_score_is_pinned(own, title, barcode, score, reasons):
    got = Matcher(CATALOG).score(own, Candidate("basalam", "1", title, "", 100000, barcode=barcode))
    assert got == (score, reasons)


# ---------------------------------------------------------------- crawl_site with a fake source
def cand(ext, title, price=100000, seller=None, url="https://shop.example/p"):
    return Candidate("fake", ext, title, url, price, seller=seller)


class FakeSource:
    marketplace = True
    supports_refresh = True
    max_queries = None
    cooldown_hours = 0

    def __init__(self):
        self.searches: list[str] = []
        self.enriched: list[str] = []
        self.refreshed: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def search(self, query):
        self.searches.append(query)
        if "boom" in query.lower():
            raise RuntimeError("parser broke")
        if "maybelline" in query.lower():
            return [cand("good", "Maybelline mascara"), cand("good", "Maybelline mascara waterproof"),
                    cand("rej", "Maybelline mascara"), cand("mine", "Maybelline mascara", seller="آیکو کازمتیکس"),
                    cand("weak", "Totally different thing"), cand("", "Maybelline mascara")]
        return []

    async def enrich(self, c):
        self.enriched.append(c.external_id)
        return Candidate(c.site, c.external_id, c.title, c.url, 90000, seller="فروشنده")

    async def refresh(self, ext_id, url):
        self.refreshed.append(ext_id)
        if ext_id == "gone":
            return None
        return cand(ext_id, "Maybelline mascara" if ext_id == "conf" else "Totally different thing", price=95000)


def _seed():
    with pdb.tx() as c:
        c.execute("INSERT INTO crawls (id, started_at, status) VALUES (1, ?, 'running')", (pdb.now_iso(),))
        c.execute("INSERT INTO products (id, name, brand, price, in_stock, active, tracked) "
                  "VALUES (1, 'Maybelline mascara', 'Maybelline', 300000, 1, 1, 1), (2, 'Boom cream', 'Boom', 1, 1, 1, 1)")
        offer = ("INSERT INTO offers (product_id, site, external_id, url, title, score, status, price, in_stock, reasons, extra, "
                 "first_seen, last_seen) VALUES (1, 'fake', ?, 'https://shop.example/x', 't', ?, ?, 1, 1, ?, '{}', 'a', 'a')")
        c.execute(offer, ("rej", 0.9, "rejected", "[]"))
        c.execute(offer, ("conf", 0.7, "confirmed", '["manual"]'))
        c.execute(offer, ("auto1", 0.85, "auto", "[]"))
        c.execute(offer, ("gone", 0.85, "confirmed", "[]"))


def _state():
    offers = {o["external_id"]: (o["status"], o["score"], o["price"], json.loads(o["reasons"]))
              for o in pdb.q("SELECT * FROM offers ORDER BY external_id")}
    run = pdb.q1("SELECT status, searched, found, errors, last_error FROM site_runs WHERE crawl_id=1 AND site='fake'")
    return offers, run


def test_crawl_site_with_a_fake_source_is_pinned(owner, monkeypatch):
    src = FakeSource()
    monkeypatch.setattr(sources, "make", lambda key: src)
    monkeypatch.setattr(config, "SITE_CONCURRENCY", 1)
    _seed()
    products = pdb.q("SELECT * FROM products WHERE active=1 AND tracked=1 ORDER BY id")
    matcher = Matcher(["Maybelline mascara", "Boom cream"])
    asyncio.run(crawler.crawl_site("fake", products, matcher, 1))
    offers, run = _state()
    assert src.enriched == ["good"]                            # only the confident match is read in detail
    assert src.refreshed == ["auto1", "conf", "gone"]          # known offers missing from the search are read directly
    assert offers == {
        "auto1": ("auto", 0.85, 1, []),         # re-judged below the review line: not rewritten
        "conf": ("confirmed", 0.7, 95000, ["manual"]),
        "gone": ("confirmed", 0.85, 1, []),
        "good": ("auto", 1.0, 90000, ["برند یکسان"]),
        "rej": ("rejected", 0.9, 1, []),
    }, (offers, run)
    assert run["status"] == "partial" and run["errors"] == 1 and run["last_error"].startswith("RuntimeError: parser broke")
    assert run["searched"] == 1 and run["found"] == 1


def test_crawl_site_rests_while_a_site_is_in_cooldown(owner, monkeypatch):
    src = FakeSource()
    monkeypatch.setattr(sources, "make", lambda key: src)
    _seed()
    crawler._set_cooldown("fake", 3)
    asyncio.run(crawler.crawl_site("fake", pdb.q("SELECT * FROM products"), Matcher(["x"]), 1))
    run = pdb.q1("SELECT status FROM site_runs WHERE crawl_id=1 AND site='fake'")
    assert run["status"] == "skipped" and src.searches == []
