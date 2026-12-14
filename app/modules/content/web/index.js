// Blog content automation module entry
import { fa, isOwner } from "/static/js/kit.js";

export default {
  id: "content",
  css: ["/m/content/content.css?v=4"],
  nav: () => [{ href: "", label: "صف مقالات", ico: "file-text" }],
  action: () => null,
  pages: {
    "": () => import("./pages/articles.js?v=4"),
  },
  settings: () => import("./pages/settings.js?v=4"),
  quick: () => [{ href: "#/content", label: "صف بلاگ", ico: "file-text" }],

  glance(d) {
    if (!d.configured) {
      return {
        alerts: isOwner()
          ? [{ tone: "info", ico: "link", text: "اتصال n8n برای بلاگ تنظیم نشده", short: "مجله و محتوا", setup: true, sub: "تنظیم کلید n8n", href: "#/settings/content" }]
          : [],
      };
    }
    const alerts = [];
    if (d.pending_approval) {
      alerts.push({ tone: "warn", ico: "file-text", text: `${fa(d.pending_approval)} پیش‌نویس بلاگ منتظر تأیید`, href: "#/content" });
    }
    if (d.pending_topic) {
      alerts.push({ tone: "info", ico: "sparkles", text: `${fa(d.pending_topic)} پیشنهاد موضوع جدید برای بلاگ`, href: "#/content" });
    }
    return {
      alerts,
      stats: [{ label: "مقالات منتشرشده", value: fa(d.published || 0), foot: `$${Number(d.total_cost_usd || 0).toFixed(3)} OpenRouter`, href: "#/content" }],
    };
  },
};
