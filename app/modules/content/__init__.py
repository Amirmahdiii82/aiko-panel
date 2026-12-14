"""Blog content automation module: Iran crawler bridge, n8n state, and Telegram human approval."""
from pathlib import Path

from ...core.modules import Module
from . import approval, bridge, db, media_slots
from .router import router


def summary(user: dict) -> dict:
    st = db.stats()
    return {
        "configured": bridge.public_settings()["configured"],
        "n8n_url": bridge.public_settings()["n8n_base_url"],
        **st,
    }


module = Module(
    id="content",
    name="مجله و محتوا",
    short="مجله",
    settings_role=None,
    icon="file-text",
    description="اتوماسیون تولید مقالات بلاگ (n8n)، تحقیق وب فارسی و تأیید انسانی در تلگرام",
    roles={"editor": "ویراستار محتوا", "viewer": "فقط مشاهده"},
    router=router,
    web_dir=Path(__file__).resolve().parent / "web",
    databases=[db.database],
    notify={
        "approve": "تأیید و انتشار مقاله",
        "request_changes": "درخواست اصلاح مقاله",
        "reject": "رد پیش‌نویس مقاله",
    },
    summary=summary,
    bot=approval.BOT_COMMANDS,
    bot_callback=approval.handle_inline_callback,
    exception_handlers={bridge.BridgeError: 400, media_slots.MediaSlotError: 400},
)
