"""Audit 2026-11 lane 3: one failing-first test per logic bug in core, pricing and media."""
import asyncio
import time

import httpx
import pytest

from app.core import auth, backup, db
from app.core import router as core_router
from app.modules.media import openrouter, service, validation
from app.modules.pricing import crawler, research

from .conftest import H, as_user, make_user


def _wait_for(cond, tries=60):
    for _ in range(tries):
        if cond():
            return True
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------- BUG-03 / BUG-23 / BUG-25 (pricing)
@pytest.fixture
def ran(monkeypatch):
    calls: list[int] = []

    async def fake_run(np_id):
        calls.append(np_id)
    monkeypatch.setattr(research, "run", fake_run)
    return calls


def test_search_again_for_a_new_product_restarts_the_research(owner, ran):
    r = owner.post("/api/pricing/newproducts", json={"name": "رژ لب تست"}, headers=H)
    assert r.status_code == 200
    np_id = r.json()["id"]
    assert _wait_for(lambda: ran == [np_id])
    research._save(np_id, status="done")
    assert owner.post(f"/api/pricing/newproducts/{np_id}/refresh", headers=H).status_code == 200
    assert _wait_for(lambda: ran == [np_id, np_id])


def test_new_product_keeps_a_target_margin_of_zero(owner, ran):
    zero = owner.post("/api/pricing/newproducts", json={"name": "abc test", "target_margin": 0}, headers=H).json()["id"]
    unset = owner.post("/api/pricing/newproducts", json={"name": "abc other"}, headers=H).json()["id"]
    assert owner.get(f"/api/pricing/newproducts/{zero}").json()["target_margin"] == 0
    assert owner.get(f"/api/pricing/newproducts/{unset}").json()["target_margin"] == 25


def test_a_rejected_crawl_keeps_the_sites_cooldown(owner, monkeypatch):
    crawler._set_cooldown("torob", 5)
    monkeypatch.setattr(crawler, "is_running", lambda: True)
    r = owner.post("/api/pricing/crawl", json={"sites": ["torob"]}, headers=H)
    assert r.status_code == 409
    assert crawler.cooldown_until("torob")


# ---------------------------------------------------------------- BUG-22 (core)
def test_team_update_takes_a_real_boolean_only(owner):
    uid = make_user(owner, "sara", {"media": "viewer"})
    r = owner.put(f"/api/team/{uid}", json={"active": "false"}, headers=H)
    assert r.status_code == 422 and "داده نامعتبر" in r.json()["detail"]
    assert next(u for u in owner.get("/api/team").json()["users"] if u["id"] == uid)["active"] == 1
    assert owner.put(f"/api/team/{uid}", json={"active": False}, headers=H).status_code == 200


# ---------------------------------------------------------------- BUG-29 (core)
def test_a_failed_daily_backup_alerts_the_owners(owner, monkeypatch):
    def boom():
        raise RuntimeError("disk full")
    monkeypatch.setattr(backup, "snapshot", boom)
    backup.daily_job()
    feed = owner.get("/api/activity?only_notify=true").json()
    item = next(a for a in feed if a["kind"] == "backup")
    assert item["level"] == "danger" and "ناموفق" in item["title"] and "disk full" in item["body"]


# ---------------------------------------------------------------- BUG-30 (core stream, media roles)
class _Req:
    def __init__(self, token):
        self.cookies = {auth.COOKIE: token}

    async def is_disconnected(self):
        return False


def test_the_live_stream_stops_for_a_deactivated_user(owner, monkeypatch):
    monkeypatch.setattr(core_router, "STREAM_PING_SECONDS", 0.05)
    token = owner.cookies.get(auth.COOKIE)

    async def go():
        it = (await core_router.stream(_Req(token))).body_iterator
        head = [await anext(it), await anext(it)]                           # connected: retry hint, then a ping
        with db.core.tx() as con:
            con.execute("UPDATE users SET active = 0 WHERE username = 'amir'")
        return head, [chunk async for chunk in it]                          # the stream must now end by itself
    head, rest = asyncio.run(asyncio.wait_for(go(), 3))
    assert head == ["retry: 3000\n\n", ": ping\n\n"] and rest == []


@pytest.fixture
def viewer_and_generation(owner):
    with service.db.database.tx() as con:
        gid = con.execute(
            "INSERT INTO generations (batch_id, kind, model_id, prompt, request, status, job_id, created_at, updated_at) "
            "VALUES ('b', 'video', 'a/b', 'p', '{}', 'pending', 'job_1', ?, ?)", (db.now(), db.now())).lastrowid
    make_user(owner, "vera", {"media": "viewer"})
    as_user(owner, "vera")
    return gid


def test_the_media_viewer_role_cannot_favourite_or_refresh(owner, viewer_and_generation):
    gid = viewer_and_generation
    assert owner.patch(f"/api/media/generations/{gid}", json={"favorite": True}, headers=H).status_code == 403
    assert owner.post(f"/api/media/generations/{gid}/refresh", headers=H).status_code == 403
    assert owner.get(f"/api/media/generations/{gid}").status_code == 200       # viewing stays open


# ---------------------------------------------------------------- BUG-10 / BUG-20 / BUG-24 (media)
def _pending_job(cost=None, status="pending"):
    with service.db.database.tx() as con:
        con.execute("INSERT INTO generations (batch_id, kind, model_id, prompt, request, status, cost, created_at, updated_at) "
                    "VALUES ('b', 'video', 'a/b', 'p', '{}', ?, ?, ?, ?)", (status, cost, db.now(), db.now()))


def test_the_monthly_cap_counts_jobs_that_are_still_running(owner):
    service.db.database.set_setting("openrouter", {"monthly_limit_usd": 0.4})
    assert service.month_spend() == 0
    _pending_job()                                                          # in flight, cost not known yet
    with pytest.raises(validation.ValidationError, match="سقف"):
        service.create_batch("image", [{"id": "a/b"}], {"prompt": "p"}, {"id": 1})


def test_finished_jobs_are_not_counted_twice_against_the_cap(owner):
    _pending_job(cost=0.1, status="completed")                              # real cost only, no flat estimate on top
    assert service.month_committed() == pytest.approx(0.1)


def test_an_openrouter_auth_failure_is_not_passed_through_as_a_session_expiry(owner, monkeypatch):
    owner.put("/api/media/settings", json={"api_key": "sk-or-test-1"}, headers=H)
    real = openrouter._client

    def fake(timeout):
        c = real(timeout)
        return httpx.AsyncClient(base_url=openrouter.ORIGIN, headers=c.headers,
                                 transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}})))
    monkeypatch.setattr(openrouter, "_client", fake)
    r = owner.post("/api/media/settings/test", headers=H)
    assert r.status_code == 502 and "OpenRouter" in r.json()["detail"]
    assert owner.get("/api/media/models").status_code == 502


def test_two_polls_of_a_finished_video_download_it_once(owner, monkeypatch):
    with service.db.database.tx() as con:
        gid = con.execute(
            "INSERT INTO generations (batch_id, kind, model_id, model_name, prompt, request, status, job_id, created_at, updated_at) "
            "VALUES ('b', 'video', 'a/b', 'M', 'p', '{}', 'in_progress', 'job_1', ?, ?)", (db.now(), db.now())).lastrowid
    downloads = []

    async def fake_request(method, path, **kw):
        return {"status": "completed", "usage": {"cost": 0.5}}

    async def fake_download(path, dest, **kw):
        downloads.append(path)
        await asyncio.sleep(0.05)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"v")
        return "video/mp4", 1
    monkeypatch.setattr(openrouter, "request_json", fake_request)
    monkeypatch.setattr(openrouter, "download", fake_download)

    async def both():
        return await asyncio.gather(service.poll(gid), service.poll(gid))
    a, b = asyncio.run(both())
    assert len(downloads) == 1
    assert service.get(gid)["status"] == "completed" and a["id"] == b["id"] == gid
