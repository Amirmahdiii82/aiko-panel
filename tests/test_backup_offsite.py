"""The off-site (channel) backup zip carries no secrets; the owner's download keeps the full copy."""
import zipfile

from app.core import backup, db

SECRETS = ["WOOKEY-x1", "WOOSECRET-x2", "WHSEC-x3", "ORKEY-x4", "BOTTOK-x5", "CHANTOK-x6", "GCSECRET-x7", "GRTOKEN-x8",
           "OAUTHSTATE-x9", "http://user:PROXYPW-y1@proxy:1080"]


def _plant():
    db.core.set_setting("notify", {"bot": "bale", "token": "BOTTOK-x5", "chat_ids": "42"})
    db.core.set_setting("backup_telegram", {"enabled": True, "token": "CHANTOK-x6", "chat_id": "-100"})
    db.core.set_setting("drive", {"client_id": "cid-keep", "client_secret": "GCSECRET-x7", "refresh_token": "GRTOKEN-x8",
                                  "oauth_state": "OAUTHSTATE-x9"})
    db.core.set_setting("openrouter", {"api_key": "ORKEY-x4"})
    db.core.set_setting("network", {"proxy_url": SECRETS[-1]})
    db.core.set_setting("woo", {"url": "https://shop.example", "key": "WOOKEY-x1", "secret": "WOOSECRET-x2"})
    db.registry["erp"].set_setting("woo", {"url": "https://shop.example", "key": "WOOKEY-x1", "secret": "WOOSECRET-x2",
                                           "webhook_secret": "WHSEC-x3", "pull_minutes": 7})
    db.registry["media"].set_setting("openrouter", {"api_key": "ORKEY-x4", "monthly_limit_usd": 5})
    with db.core.tx() as con:
        con.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES ('SESSHASH-z', 1, 'a', 'b')")


def _blob(path):
    with zipfile.ZipFile(path) as z:
        return z, {n: z.read(n) for n in z.namelist()}


def test_offsite_zip_has_no_secrets_but_keeps_business_data(owner):
    _plant()
    with db.core.read() as con:
        users = con.execute("SELECT username, name, is_admin FROM users ORDER BY id").fetchall()
    path = backup.databases_zip(strip=True)
    _, files = _blob(path)
    for name, data in files.items():
        for secret in [*SECRETS, "SESSHASH-z"]:
            assert secret.encode() not in data, (name, secret)
    extract = path.parent / "x"
    with zipfile.ZipFile(path) as z:
        z.extractall(extract)
    import sqlite3
    core = sqlite3.connect(extract / "core.db")
    assert core.execute("SELECT username, name, is_admin FROM users ORDER BY id").fetchall() == [tuple(u) for u in users]
    assert core.execute("SELECT COUNT(*) FROM users WHERE password_hash != ''").fetchone()[0] == 0
    assert core.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    import json
    drive = json.loads(core.execute("SELECT value FROM settings WHERE key='drive'").fetchone()[0])
    assert drive["client_id"] == "cid-keep" and drive["client_secret"] == ""
    erp = sqlite3.connect(extract / "erp.db")
    woo = json.loads(erp.execute("SELECT value FROM settings WHERE key='woo'").fetchone()[0])
    assert woo["url"] == "https://shop.example" and woo["pull_minutes"] == 7 and woo["key"] == ""
    core.close()
    erp.close()


def test_download_zip_keeps_everything(owner):
    _plant()
    _, files = _blob(backup.databases_zip())
    assert b"WOOKEY-x1" in files["erp.db"] and b"GCSECRET-x7" in files["core.db"]
    with db.core.read() as con:
        assert con.execute("SELECT COUNT(*) FROM users WHERE password_hash != ''").fetchone()[0] > 0
