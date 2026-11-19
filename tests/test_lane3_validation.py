"""BL-04: malformed JSON bodies in the core and media routers answer 422 (Persian), never 500; good bodies still work."""
import pytest

from .conftest import H

BAD = [
    ("post", "/api/login", b"{not json"),
    ("post", "/api/login", [1]),
    ("post", "/api/login", {"username": 5}),
    ("post", "/api/me/password", {"new": 123}),
    ("post", "/api/activity/seen", {"id": "abc"}),
    ("post", "/api/team", [1]),
    ("post", "/api/team", {"username": "x", "name": "y", "password": "secret1", "grants": ["media"]}),
    ("put", "/api/team/1", {"active": "false"}),
    ("put", "/api/team/1", {"is_admin": "yes"}),
    ("put", "/api/notify", {"token": 123}),
    ("put", "/api/notify", {"kinds": [1]}),
    ("put", "/api/integrations", {"woo": "x"}),
    ("put", "/api/drive", {"cap_mb": "x"}),
    ("put", "/api/backup/channel", {"enabled": "maybe"}),
    ("put", "/api/media/settings", [1]),
    ("put", "/api/media/settings", {"api_key": {"a": 1}}),
    ("post", "/api/media/generate", [1]),
    ("post", "/api/media/generate", {"kind": "image", "models": "a/b"}),
    ("post", "/api/media/generate", {"kind": "image", "models": [{"id": "a/b"}], "fields": [1]}),
    ("patch", "/api/media/generations/1", {"favorite": [1]}),
]


@pytest.mark.parametrize("method,path,body", BAD)
def test_malformed_bodies_are_422_not_500(owner, method, path, body):
    kw = ({"content": body, "headers": {**H, "content-type": "application/json"}} if isinstance(body, bytes)
          else {"json": body, "headers": H})
    r = getattr(owner, method)(path, **kw)
    assert r.status_code == 422, (path, r.text)
    assert "داده نامعتبر" in r.json()["detail"]


def test_good_bodies_keep_their_shapes(owner):
    assert owner.post("/api/activity/seen", json={"id": 3}, headers=H).json() == {"ok": True}
    assert owner.post("/api/activity/seen", json={}, headers=H).json() == {"ok": True}
    body = {"bot": "bale", "chat_ids": " 1,2 ", "kinds": {"media.video_done": False}}
    assert owner.put("/api/notify", json=body, headers=H).json() == {"ok": True}
    n = owner.get("/api/notify").json()
    assert n["chat_ids"] == "1,2" and next(k for k in n["kinds"] if k["key"] == "media.video_done")["on"] is False
    assert owner.put("/api/drive", json={"cap_mb": 50}, headers=H).status_code == 200            # clamped, not rejected
    assert owner.put("/api/backup/channel", json={"hours": "abc"}, headers=H).status_code == 400   # still the old, specific 400
    assert owner.put("/api/backup/channel", json={"hours": 3, "chat_id": -1001}, headers=H).json()["hours"] == 3
    assert owner.put("/api/integrations", json={"proxy_url": ""}, headers=H).status_code == 200
    assert owner.put("/api/media/settings", json={"monthly_limit_usd": "5"}, headers=H).json()["monthly_limit_usd"] == 5
    assert owner.put("/api/media/settings", json={"monthly_limit_usd": "abc"}, headers=H).status_code == 400
