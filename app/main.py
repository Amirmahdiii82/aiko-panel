"""Application factory: core + the modules listed in MODULES, as one FastAPI app.

Run with `python -m app serve` (uvicorn factory mode: `app.main:create_app`)."""
import asyncio
import hashlib
import logging
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .core import auth, backup, bot, config, db, drive, events, jobs, modules
from .core.router import router as core_router

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("aiko")
# httpx logs every request URL at INFO; bot API URLs contain the bot token, which must never reach the logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
WEB = Path(__file__).resolve().parent / "core" / "web"
# No inline scripts anywhere; styles may be inline (style="" attributes). Remote https images are product
# photos (the shop, competitors); camera uploads go through our own /api/uploads.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; "
       "media-src 'self' blob:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self'; object-src 'none'")


def init_storage() -> None:
    """Create folders and bring every database to the latest schema (safe to run repeatedly)."""
    for d in (config.DATA_DIR, config.UPLOAD_DIR, config.BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)
    db.core.migrate()
    for mod in modules.loaded.values():
        for database in mod.databases:
            db.register(database)
            database.migrate()


def asset_version() -> str:
    """Cache-busting token for the shell: the deployed commit, or a hash of the web files in development."""
    if config.VERSION:
        return config.VERSION[:12]
    h = hashlib.sha1()
    dirs = [WEB] + [m.web_dir for m in modules.loaded.values() if m.web_dir]
    for d in dirs:
        for f in sorted(d.rglob("*")):
            if f.is_file():
                h.update(f"{f}:{f.stat().st_mtime_ns}".encode())
    return h.hexdigest()[:12]


def create_app() -> FastAPI:
    modules.load(config.MODULES)
    init_storage()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        events.attach_loop(asyncio.get_running_loop())
        jobs.reset()
        created = auth.bootstrap()
        if created:
            log.warning("created owner accounts %s with INITIAL_PASSWORD — change it after logging in", created)
        for mod in modules.loaded.values():
            if mod.startup:
                await mod.startup()
        if config.BACKUP_TIME:
            jobs.daily("core.backup", config.BACKUP_TIME, backup.daily_job)
        jobs.every("core.backup.channel", 300, backup.channel_tick)       # sends when due (Telegram or Bale channel)
        jobs.supervise("core.bot", bot.loop)                               # the owners' bot answers commands
        jobs.supervise("core.drive", drive.worker)                         # receipts → the owners' Google Drive
        jobs.start()
        log.info("ready: modules=%s data=%s", ",".join(modules.loaded), config.DATA_DIR)
        yield
        await jobs.stop()          # first: jobs may still use what the modules' shutdown hooks close (the Woo HTTP client)
        for mod in modules.loaded.values():
            if mod.shutdown:
                await mod.shutdown()

    app = FastAPI(title=config.APP_NAME, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(sqlite3.IntegrityError)
    async def integrity_error(_: Request, exc: sqlite3.IntegrityError):
        return JSONResponse({"detail": f"این رکورد با داده‌های دیگر تداخل دارد ({exc})"}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        msgs = "، ".join(f"{'.'.join(str(p) for p in e.get('loc', [])[1:])}: {e.get('msg')}" for e in exc.errors())
        return JSONResponse({"detail": f"داده نامعتبر: {msgs}"}, status_code=422)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), payment=()")
        response.headers.setdefault("Content-Security-Policy", CSP)
        path = request.url.path
        if path.startswith(("/static/", "/m/")):
            # Scripts import each other without a version in the URL (kit.js → widgets.js), so the browser must
            # re-check them on every load (an unchanged file is a tiny 304) — otherwise it keeps an old copy for hours
            # after a deploy. Versioned URLs (?v=…) and fonts/images may stay cached.
            if request.url.query.startswith("v=") or path.startswith(("/static/fonts/", "/static/img/")):
                response.headers.setdefault("Cache-Control", "public, max-age=604800")
            else:
                response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def domain_error(status: int):
        async def handler(_: Request, exc: Exception):
            return JSONResponse({"detail": str(exc)}, status_code=status)
        return handler

    app.include_router(core_router)
    for mod in modules.loaded.values():
        for exc_class, status in mod.exception_handlers.items():
            app.add_exception_handler(exc_class, domain_error(status))
        if mod.router:
            app.include_router(mod.router, prefix=f"/api/{mod.id}")
        if mod.web_dir:
            app.mount(f"/m/{mod.id}", StaticFiles(directory=mod.web_dir), name=f"web-{mod.id}")

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    def api_not_found(rest: str):
        raise HTTPException(404, "این مسیر API وجود ندارد")

    app.mount("/static", StaticFiles(directory=WEB), name="static")
    version = asset_version()
    shell = (WEB / "index.html").read_text(encoding="utf-8").replace("__V__", version).replace("__APP__", config.APP_NAME)

    @app.get("/", include_in_schema=False)
    def index():
        return HTMLResponse(shell, headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        body = (WEB / "sw.js").read_text(encoding="utf-8").replace("__V__", version)
        return Response(body, media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        return FileResponse(WEB / "manifest.webmanifest", media_type="application/manifest+json")

    @app.post("/tg-relay/{method}", include_in_schema=False)
    async def tg_relay(method: str, request: Request):
        import json as _json
        import os

        import httpx

        secret = request.headers.get("x-aiko-secret", "")
        if not secret:
            raise HTTPException(401, "missing secret")
        body = await request.json()
        proxy = (os.environ.get("IRAN_PROXY_URL") or "").strip() or None
        tg_url = f"http://caddy:8081/tg-bot/{method}"
        headers = {"X-Aiko-Secret": secret}

        async def fetch_img(url: str) -> tuple[str, bytes, str]:
            use_proxy = proxy if ("aikocosmetics.ir" in url or "aiko.infinitcode.ir" in url) else None
            real_url = url.replace(
                "https://aiko.infinitcode.ir/wp-uploads/",
                "https://aikocosmetics.ir/wp-content/uploads/",
            )
            async with httpx.AsyncClient(proxy=use_proxy, trust_env=False, follow_redirects=True, timeout=25) as dl:
                r = await dl.get(real_url)
            if r.status_code != 200 or not r.content:
                raise HTTPException(502, f"image download failed ({r.status_code}) for {real_url}")
            ct = (r.headers.get("content-type") or "image/jpeg").split(";")[0].strip()
            ext = "jpg" if "jpeg" in ct else (ct.split("/")[-1] if "/" in ct else "jpg")
            return f"image.{ext}", r.content, ct

        async with httpx.AsyncClient(trust_env=False, timeout=45) as tg:
            if method == "sendPhoto" and isinstance(body.get("photo"), str) and body["photo"].startswith("http"):
                fname, content, ct = await fetch_img(body["photo"])
                data = {}
                for k, v in body.items():
                    if k == "photo" or v is None:
                        continue
                    if isinstance(v, (dict, list)):
                        data[k] = _json.dumps(v, ensure_ascii=False)
                    elif isinstance(v, bool):
                        data[k] = "true" if v else "false"
                    else:
                        data[k] = str(v)
                resp = await tg.post(tg_url, headers=headers, data=data, files={"photo": (fname, content, ct)})
            elif method == "sendMediaGroup" and isinstance(body.get("media"), list):
                files = {}
                media_out = []
                for idx, item in enumerate(body["media"]):
                    item = dict(item)
                    m = item.get("media")
                    if isinstance(m, str) and m.startswith("http"):
                        fname, content, ct = await fetch_img(m)
                        attach_key = f"photo{idx}"
                        ext = fname.split(".")[-1]
                        files[attach_key] = (f"{attach_key}.{ext}", content, ct)
                        item["media"] = f"attach://{attach_key}"
                    media_out.append(item)
                data = {"chat_id": str(body["chat_id"]), "media": _json.dumps(media_out, ensure_ascii=False)}
                resp = await tg.post(tg_url, headers=headers, data=data, files=files)
            else:
                resp = await tg.post(tg_url, headers=headers, json=body)
        return Response(
            resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    return app
