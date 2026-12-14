// Settings tab for blog content automation (Settings → مجله و محتوا)
import { $, api, html, icon, toast } from "/static/js/kit.js";

export async function render(view, params, { setTitle }) {
  setTitle("تنظیمات مجله و محتوا", "اتصال امن پنل آیکو و ربات تلگرام به ورک‌فلو یکپارچه n8n روی سرور سوئد");

  const draw = async () => {
    const s = await api("/api/content/settings");
    view.innerHTML = String(html`<div class="grid side">
      <section class="card">
        <div class="card-head">
          <h2>${icon("link")} اتصال به n8n (سرور سوئد)</h2>
          <p>این آدرس‌ها و کلید مشترک، پنل و ربات تلگرام را به ورک‌فلو واحد n8n وصل می‌کنند.</p>
        </div>
        <div class="list">
          <div class="list-item"><div class="grow">وضعیت کلید امنیتی مشترک (n8n)</div>
            ${s.secret_set ? html`<span class="badge ok">${icon("check")} ذخیره شده</span>` : html`<span class="badge warn">تنظیم نشده</span>`}
          </div>
          <div class="list-item"><div class="grow">وضعیت اتصال مستقیم رسانه وردپرس (Easy MCP)</div>
            ${s.wp_mcp_configured ? html`<span class="badge ok">${icon("check")} متصل</span>` : html`<span class="badge warn">تنظیم نشده</span>`}
          </div>
        </div>
        <div class="divider"></div>
        <form class="stack s12" id="content-settings-form">
          <label class="field"><span class="label">آدرس پنل n8n</span>
            <input class="input ltr" name="n8n_base_url" value="${s.n8n_base_url || ""}"></label>
          <label class="field"><span class="label">وب‌هوک کشف موضوع (Section 01)</span>
            <input class="input ltr" name="trigger_webhook" value="${s.trigger_webhook || ""}"></label>
          <label class="field"><span class="label">وب‌هوک شروع نگارش مقاله (Section 02)</span>
            <input class="input ltr" name="produce_webhook" value="${s.produce_webhook || ""}"></label>
          <label class="field"><span class="label">وب‌هوک تصمیم انتشار / اصلاح (Section 04)</span>
            <input class="input ltr" name="publish_webhook" value="${s.publish_webhook || ""}"></label>
          <label class="field"><span class="label">آدرس MCP وردپرس</span>
            <input class="input ltr" name="wp_mcp_url" value="${s.wp_mcp_url || ""}"></label>
          <label class="field"><span class="label">توکن وردپرس (Easy MCP Bearer) — خالی بگذارید تا تغییر نکند</span>
            <input class="input ltr" type="password" name="wp_mcp_token" placeholder="توکن آپلود مستقیم عکس در وردپرس"></label>
          <label class="field"><span class="label">کلید مشترک (X-Aiko-Secret) — خالی بگذارید تا تغییر نکند</span>
            <input class="input ltr" type="password" name="bridge_secret" placeholder="کلید مشترک بین پنل و Credential در n8n"></label>
          <div class="row"><button class="btn primary" type="submit">${icon("check")} ذخیره تنظیمات</button></div>
        </form>
      </section>
      <section class="card">
        <div class="card-head"><h2>${icon("shield-check")} راهنمای اتصال در n8n</h2></div>
        <ul class="small prose loose prose-list">
          <li>تمام کلیدها در سیستم رمزنگاری‌شده <b>Credentials</b> خود n8n ذخیره می‌شوند (هیچ رمزی داخل متن ورک‌فلو نیست).</li>
          <li>در n8n یک Credential از نوع <code>Header Auth</code> با نام هدر <code>X-Aiko-Secret</code> و مقدار کلید مشترک بسازید.</li>
          <li>برای هوش مصنوعی یک Credential از نوع <code>OpenRouter API</code> و برای وردپرس یک <code>Basic Auth</code> (Application Password) بسازید.</li>
        </ul>
      </section>
    </div>`);

    $("#content-settings-form", view).onsubmit = async (e) => {
      e.preventDefault();
      const body = Object.fromEntries(new FormData(e.target).entries());
      await api("/api/content/settings", { method: "PUT", body });
      toast("تنظیمات اتصال n8n ذخیره شد");
      draw();
    };
  };

  await draw();
}
