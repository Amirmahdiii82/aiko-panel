"""Lane 3 review round: live stream re-checks, backup alerts reaching the bot, Torob blocks, content stream codes, research failure."""
import asyncio
import time

import httpx
import pytest

from app.core import activity, auth, backup, db, events
from app.core import router as core_router
from app.modules.media import openrouter, service
from app.modules.pricing import research, sources
from app.modules.pricing.matching import Candidate
from app.modules.pricing.sources.torob import TorobSource

from .conftest import H


def _wait_for(cond, tries=60):
    for _ in range(tries):
        if cond():
            return True
        time.sleep(0.05)
    return False


class _Req:
    def __init__(self, token):
        self.cookies = {auth.COOKIE: token}

    async def is_disconnected(self):
        return False


# ---------------------------------------------------------------- 1. live stream
def test_an_event_before_the_first_ping_is_delivered(owner):
    token = owner.cookies.get(auth.COOKIE)

    async def go():
        it = (await core_router.stream(_Req(token))).body_iterator
        head = await anext(it)
        events._deliver({"module": "core", "type": "hello"})
        data = await anext(it)
        await it.aclose()
        return head, data
    head, data = asyncio.run(asyncio.wait_for(go(), 3))
    assert head.startswith("retry") and data.startswith("data: ") and "hello" in data


def test_a_busy_stream_still_ends_for_a_deactivated_user(owner, monkeypatch):
    monkeypatch.setattr(core_router, "STREAM_PING_SECONDS", 0.05)
    token = owner.cookies.get(auth.COOKIE)

    async def go():
        stop = False

        async def flood():
            while not stop:
                events._deliver({"module": "core", "type": "tick"})
                await asyncio.sleep(0.005)
        task = asyncio.create_task(flood())
        it = (await core_router.stream(_Req(token))).body_iterator
        await anext(it)
        with db.core.tx() as con:
            con.execute("UPDATE users SET active = 0 WHERE username = 'amir'")
        async for _ in it:                  # events never stop arriving, yet the stream must end
            pass
        stop = True
        await task
    asyncio.run(asyncio.wait_for(go(), 3))


# ---------------------------------------------------------------- 2. backup alerts reach the bot
@pytest.fixture
def bot_calls(owner, monkeypatch):
    sent = []

    async def fake_send(text, settings=None):
        sent.append(text)
        return True, "ok"
    monkeypatch.setattr(activity, "send_bot", fake_send)
    assert owner.put("/api/notify", json={"bot": "bale", "token": "t0ken", "chat_ids": "1"}, headers=H).status_code == 200
    return sent


def test_a_failed_daily_backup_is_sent_to_the_bot(bot_calls, monkeypatch):
    def boom():
        raise RuntimeError("disk full")
    monkeypatch.setattr(backup, "snapshot", boom)
    backup.daily_job()
    assert _wait_for(lambda: bot_calls) and "disk full" in bot_calls[0]


def test_offsite_send_failures_alert_once_and_recovery_once(owner, bot_calls, monkeypatch):
    state = {"status": 500}

    def handler(req):
        return httpx.Response(state["status"], json={"ok": state["status"] == 200})
    monkeypatch.setattr(activity, "bot_client", lambda via, timeout=None: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    backup._save_channel({"enabled": True, "via": "bale", "chat_id": "-1", "token": "tok"})
    for _ in range(3):
        assert asyncio.run(backup.send_to_channel())["ok"] is False
    assert _wait_for(lambda: len(bot_calls) == 1)
    time.sleep(0.2)
    assert len(bot_calls) == 1                                          # three failed retries, one alert
    state["status"] = 200
    assert asyncio.run(backup.send_to_channel())["ok"] is True
    assert _wait_for(lambda: len(bot_calls) == 2)                       # and one when it works again
    assert asyncio.run(backup.send_to_channel())["ok"] is True
    time.sleep(0.2)
    assert len(bot_calls) == 2


# ---------------------------------------------------------------- 3. Torob block during enrich
def test_torob_enrich_lets_a_block_end_the_site_run(monkeypatch):
    from app.modules.pricing import config
    monkeypatch.setattr(config, "TOROB_SELLERS", True)
    src = TorobSource()

    async def blocked(*a, **kw):
        raise sources.SiteBlocked("captcha")
    monkeypatch.setattr(src, "get", blocked)
    cand = Candidate("torob", "1", "t", "https://torob.com/p/1", 100, extra={"shops": 3})
    with pytest.raises(sources.SiteBlocked):
        asyncio.run(src.enrich(cand))


# ---------------------------------------------------------------- 4. content stream keeps its own codes
@pytest.mark.parametrize("code", [403, 404])
def test_video_content_stream_keeps_retention_codes(owner, monkeypatch, code):
    owner.put("/api/media/settings", json={"api_key": "sk-or-test-1"}, headers=H)
    with service.db.database.tx() as con:
        gid = con.execute("INSERT INTO generations (batch_id, kind, model_id, prompt, request, status, job_id, created_at, updated_at) "
                          "VALUES ('b', 'video', 'a/b', 'p', '{}', 'completed', 'job_1', ?, ?)", (db.now(), db.now())).lastrowid
    real = openrouter._client

    def fake(timeout):
        c = real(timeout)
        return httpx.AsyncClient(base_url=openrouter.ORIGIN, headers=c.headers,
                                 transport=httpx.MockTransport(lambda r: httpx.Response(code)))
    monkeypatch.setattr(openrouter, "_client", fake)
    assert owner.get(f"/api/media/generations/{gid}/files/0").status_code == code


# ---------------------------------------------------------------- 5. research failure leaves no stuck row
def test_research_that_blows_up_early_ends_as_failed(owner, monkeypatch):
    with research.db.tx() as c:
        np_id = c.execute(
            "INSERT INTO new_products (name, status, created_at, updated_at) VALUES ('abc test', 'running', 'x', 'x')").lastrowid

    def boom(_):
        raise RuntimeError("brands broke")
    monkeypatch.setattr(research, "learn_brands", boom)
    asyncio.run(research.run(np_id))
    row = research._row(np_id)
    assert row["status"] == "failed" and "brands broke" in str(row["site_status"])
