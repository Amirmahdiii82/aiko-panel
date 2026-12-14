// Editorial workflow UI for Aiko Cosmetics blog automation (mobile-first & desktop, follows .interface-design/system.md)
import { $, api, delegate, emptyState, fa, html, icon, isOwner, loadFailed, sheet, toast } from "/static/js/kit.js";

const STATUS = {
  pending_topic:      { label: "پیشنهاد موضوع", cls: "info", step: 0, mark: "◦" },
  producing:          { label: "در حال نگارش", cls: "info", step: 1, mark: "◌" },
  pending_approval:   { label: "منتظر تأیید شما", cls: "warn", step: 2, mark: "●" },
  revision_requested: { label: "در حال اصلاح", cls: "warn", step: 1, mark: "↻" },
  published:          { label: "منتشر شده", cls: "ok", step: 4, mark: "✓" },
  rejected:           { label: "رد شده", cls: "", step: -1, mark: "×" },
  failed:             { label: "نیازمند بررسی", cls: "bad", step: -2, mark: "!" },
};

const FILTERS = [
  { key: "", label: "همه" },
  { key: "pending_approval", label: "منتظر تأیید", ico: "eye" },
  { key: "pending_topic", label: "پیشنهادها", ico: "sparkles" },
  { key: "in_progress", label: "در حال نگارش", ico: "pencil" },
  { key: "published", label: "منتشرشده", ico: "check" },
  { key: "attention", label: "خطا / ردشده", ico: "circle-alert" },
];

const STAGES = ["۱. موضوع", "۲. نگارش و سئو", "۳. پیش‌نویس", "۴. انتشار"];

function stepClass(status, idx) {
  const s = STATUS[status] || { step: 0 };
  if (s.step === 4) return "done";
  if (s.step === -2) return idx === 1 ? "fail" : idx === 0 ? "done" : "";
  if (s.step === -1) return idx === 0 ? "done" : "";
  if (idx < s.step) return "done";
  if (idx === s.step) return "active";
  return "";
}

function matchesFilter(item, key) {
  if (!key) return true;
  if (key === "in_progress") return item.status === "producing" || item.status === "revision_requested";
  if (key === "attention") return item.status === "failed" || item.status === "rejected";
  return item.status === key;
}

function slotProgress(a) {
  const slots = Array.isArray(a.images) ? a.images : [];
  const total = slots.length || (a.wp_post_id ? 3 : 0);
  const done = slots.filter((s) => s && (s.uploaded || s.url || s.media_id)).length;
  return { slots, done, total };
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

export async function render(view, params, { setTitle }) {
  setTitle("مجله و تولید محتوا", "پایپ‌لاین سئو، پرامپت‌های تصویر هوش مصنوعی و تأیید انتشار");
  let filter = "";
  let stateData = null;
  let failed = false;

  const replaceArticleInState = (updated) => {
    if (!stateData || !updated) return;
    const idx = stateData.items.findIndex((x) => x.id === updated.id);
    if (idx >= 0) stateData.items[idx] = updated;
  };

  const draw = () => {
    if (failed) {
      view.innerHTML = String(html`<section class="card" id="ct-err"></section>`);
      loadFailed($("#ct-err", view));
      return;
    }
    const { stats, bridge, items } = stateData;
    const owner = isOwner();
    const visible = items.filter((it) => matchesFilter(it, filter));
    const countOf = (k) => items.filter((it) => matchesFilter(it, k)).length;

    view.innerHTML = String(html`<div class="stack s16">
      <div class="ct-toolbar">
        <div class="ct-toolbar-group">
          <button class="btn primary" type="button" id="btn-custom">${icon("plus", "sm")} مقاله جدید</button>
          <button class="btn soft" type="button" id="btn-discover">${icon("sparkles", "sm")} کشف موضوع خودکار</button>
        </div>
        <div class="ct-toolbar-group">
          <a class="btn ghost sm" href="${bridge.n8n_base_url}" target="_blank" rel="noopener">${icon("external-link", "sm")} گراف n8n</a>
          ${owner ? html`<a class="btn ghost sm" href="#/settings/content">${icon("settings", "sm")} تنظیمات</a>` : ""}
        </div>
      </div>

      <div class="kpi-strip">
        <div class="kpi hero">
          <span class="k-label">منتظر تأیید شما</span>
          <div class="k-value num ${stats.pending_approval ? "" : "zero"}">${fa(stats.pending_approval)}<span class="k-unit">پیش‌نویس</span></div>
          <span class="k-foot">انتشار فقط با تأیید صریح شما</span>
        </div>
        <div class="kpi">
          <span class="k-label">پیشنهاد موضوع</span>
          <div class="k-value num">${fa(stats.pending_topic)}<span class="k-unit">موضوع</span></div>
          <span class="k-foot">آماده شروع نگارش</span>
        </div>
        <div class="kpi">
          <span class="k-label">منتشرشده</span>
          <div class="k-value num">${fa(stats.published)}<span class="k-unit">مقاله</span></div>
          <span class="k-foot">در مجله آیکو</span>
        </div>
        <div class="kpi">
          <span class="k-label">مصرف OpenRouter</span>
          <div class="k-value num ltr" style="text-align:start">$${Number(stats.total_cost_usd || 0).toFixed(3)}</div>
          <span class="k-foot">مدل رایگان در اولویت اول</span>
        </div>
      </div>

      ${items.length ? html`<div class="chips scroll" role="group" aria-label="فیلتر وضعیت مقالات">
        ${FILTERS.map((f) => {
          const c = countOf(f.key);
          return html`<button type="button" class="chip ${f.key === filter ? "on" : ""}" aria-pressed="${f.key === filter}" data-filter="${f.key}">
            ${f.ico ? icon(f.ico, "sm") : ""}${f.label} <span class="num muted">${fa(c)}</span>
          </button>`;
        })}
      </div>` : ""}

      ${visible.length ? html`<div class="ct-list">${visible.map((a) => articleCard(a, owner))}</div>`
        : html`<section class="card">${emptyState(
            "file-text",
            filter ? "موردی در این وضعیت نیست" : "صف تولید محتوا خالی است",
            filter ? "فیلتر را روی «همه» بگذارید یا موضوع جدید بسازید." : "با «کشف موضوع خودکار» یا «مقاله جدید» اولین مقاله سئو را استارت بزنید.",
            filter
              ? html`<button type="button" class="btn soft mt8" data-filter="">نمایش همه</button>`
              : html`<button type="button" class="btn soft mt8" id="empty-discover">${icon("sparkles", "sm")} کشف موضوع خودکار</button>`
          )}</section>`}
    </div>`);
  };

  const articleCard = (a, owner) => {
    const st = STATUS[a.status] || { label: a.status, cls: "", mark: "•" };
    const warnings = (a.qc_report && a.qc_report.warnings) || [];
    const productsCount = (a.products || []).length;
    const img = slotProgress(a);
    return html`<article class="ct-card" data-open="${a.id}" tabindex="0" role="button" aria-label="مشاهده جزئیات ${a.title}">
      <div class="ct-card-top">
        <div class="ct-card-head">
          <div class="ct-card-title">
            <span>${a.title}</span>
          </div>
          <div class="ct-meta">
            <span class="badge ${st.cls}">${st.mark} ${st.label}</span>
            ${a.wp_post_id ? html`<span class="badge ${img.done === img.total && img.total ? "ok" : ""}">${icon("image", "sm")} عکس‌ها: ${fa(img.done)}/${fa(img.total)}</span>` : ""}
            ${a.focus_keyword ? html`<span>${icon("search", "sm")} ${a.focus_keyword}</span>` : ""}
            ${a.slug ? html`<span class="ltr">/${a.slug}/</span>` : ""}
            ${a.revision_count ? html`<span class="badge">ویرایش ${fa(a.revision_count)}</span>` : ""}
          </div>
        </div>
        <span class="small muted num">#${fa(a.id)}</span>
      </div>

      ${a.meta_description ? html`<p class="ct-desc">${a.meta_description}</p>` : ""}

      <div class="ct-steps" aria-label="پیشرفت مراحل">
        ${STAGES.map((label, idx) => html`<div class="ct-step ${stepClass(a.status, idx)}"><span class="ct-step-dot"></span><span>${label}</span></div>`)}
      </div>

      <div class="ct-card-foot">
        <div class="ct-meta">
          ${productsCount ? html`<span>محصولات آیکو: ${fa(productsCount)}</span>` : ""}
          ${warnings.length ? html`<span>⚠️ ${fa(warnings.length)} هشدار کیفی</span>` : ""}
          ${a.status === "failed" && a.feedback ? html`<span>علت: ${a.feedback.slice(0, 70)}</span>` : ""}
        </div>
        <div class="ct-actions" data-stop>
          ${a.status === "pending_topic" ? html`<button class="btn primary sm" type="button" data-produce="${a.id}">${icon("pencil", "sm")} نگارش این مقاله</button>` : ""}
          ${a.wp_post_id ? html`<button class="btn soft sm" type="button" data-images="${a.id}">${icon("wand-sparkles", "sm")} پرامپت و عکس (${fa(img.done)}/${fa(img.total)})</button>` : ""}
          ${a.preview_url ? html`<a class="btn soft sm" href="${a.preview_url}" target="_blank" rel="noopener">${icon("eye", "sm")} پیش‌نمایش</a>` : ""}
          ${owner && a.status === "pending_approval" ? html`
            <button class="btn primary sm" type="button" data-approve="${a.id}">${icon("check", "sm")} تأیید و انتشار</button>
            <button class="btn ghost sm" type="button" data-revise="${a.id}">${icon("message-circle", "sm")} اصلاح</button>
          ` : ""}
          ${a.published_url ? html`<a class="btn soft sm" href="${a.published_url}" target="_blank" rel="noopener">${icon("external-link", "sm")} مشاهده در سایت</a>` : ""}
        </div>
      </div>
    </article>`;
  };

  const openImagesPopup = async (id) => {
    let a = stateData.items.find((x) => x.id === Number(id));
    if (!a) return;
    if (!a.images || !a.images.length || !a.images[0]?.slot) {
      const r = await api(`/api/content/articles/${a.id}/images/init`, { method: "POST" });
      a = r.article;
      replaceArticleInState(a);
      draw();
    }

    const renderPopupBody = (art) => {
      const { slots, done, total } = slotProgress(art);
      const ratioPct = total ? Math.round((done / total) * 100) : 0;
      return html`<div class="stack s16" id="ct-img-popup-body">
        <div class="ct-img-hero">
          <div class="row between wrap" style="gap:8px">
            <strong>این مقاله به ${fa(total)} تصویر نیاز دارد</strong>
            <span class="badge ${done === total && total ? "ok" : "warn"}">${fa(done)} از ${fa(total)} جاگذاری شده</span>
          </div>
          <div class="ct-img-bar"><span style="inline-size:${ratioPct}%"></span></div>
          <p class="small muted">پرامپت هر بخش را کپی کنید و در ChatGPT یا Gemini بسازید (یا از Pinterest بگیرید)، سپس فایل عکس را انتخاب کنید تا خودکار به WebP تبدیل شود و دقیقاً در جای خودش در وردپرس بنشیند.</p>
        </div>

        <div class="ct-slot-list">
          ${slots.map((s, idx) => {
            const isUploaded = Boolean(s.uploaded || s.url);
            const pinUrl = `https://www.pinterest.com/search/pins/?q=${encodeURIComponent(s.pinterest_query || s.alt_fa || art.title)}`;
            return html`<div class="ct-slot-card ${isUploaded ? "is-done" : ""}">
              <div class="ct-slot-head">
                <div class="ct-slot-title">
                  <span class="num">${fa(idx + 1)}.</span>
                  <span>${s.label_fa}</span>
                  <span class="badge ltr">${s.aspect_ratio || "4:3"}</span>
                </div>
                <span class="badge ${isUploaded ? "ok" : ""}">${isUploaded ? "✓ ثبت‌شده در وردپرس" : "منتظر آپلود عکس"}</span>
              </div>

              ${isUploaded && s.url ? html`<img class="ct-slot-thumb" src="${s.url}" alt="${s.alt_fa || ""}" loading="lazy">` : ""}

              <div class="ct-prompt-box">${s.ai_prompt}</div>
              <div class="small muted">متن جایگزین سئو (Alt): ${s.alt_fa || art.title}</div>

              <div class="ct-slot-actions">
                <div class="ct-slot-actions-group">
                  <button type="button" class="btn soft sm" data-copy-prompt="${idx}">${icon("copy", "sm")} کپی پرامپت AI</button>
                  <a class="btn ghost sm" href="${pinUrl}" target="_blank" rel="noopener">${icon("external-link", "sm")} جست‌وجو در Pinterest</a>
                </div>
                <label class="btn ${isUploaded ? "soft" : "primary"} sm" style="cursor:pointer">
                  ${icon("upload", "sm")} <span data-upload-label="${s.slot}">${isUploaded ? "جایگزینی این عکس" : "انتخاب و جاگذاری عکس"}</span>
                  <input type="file" accept="image/*" hidden data-upload-slot="${s.slot}">
                </label>
              </div>
            </div>`;
          })}
        </div>
      </div>`;
    };

    const dlg = sheet({
      title: `پرامپت‌ها و تصاویر مقاله #${fa(a.id)}`,
      body: renderPopupBody(a),
      foot: html`<div class="ct-actions" style="inline-size:100%;justify-content:space-between">
        ${a.preview_url ? html`<a class="btn soft" href="${a.preview_url}" target="_blank" rel="noopener">${icon("eye", "sm")} مشاهده پیش‌نمایش در سایت</a>` : html`<span></span>`}
        <button type="button" class="btn ghost" id="ct-img-close">بستن</button>
      </div>`,
    });

    $("#ct-img-close", dlg.root)?.addEventListener("click", () => dlg.close());

    delegate(dlg.root, "click", "[data-copy-prompt]", async (e, btn) => {
      const idx = Number(btn.dataset.copyPrompt);
      const slot = (a.images || [])[idx];
      if (!slot) return;
      await copyText(slot.ai_prompt);
      toast("پرامپت تولید عکس کپی شد؛ در ChatGPT یا Gemini پیست کنید.");
    });

    delegate(dlg.root, "change", "[data-upload-slot]", async (e, input) => {
      const file = input.files && input.files[0];
      const slotKey = input.dataset.uploadSlot;
      if (!file || !slotKey) return;
      const lbl = $(`[data-upload-label="${slotKey}"]`, dlg.root);
      const prevText = lbl ? lbl.textContent : "";
      if (lbl) lbl.textContent = "در حال تبدیل WebP و جاگذاری…";
      input.disabled = true;
      try {
        const form = new FormData();
        form.append("file", file);
        const res = await api(`/api/content/articles/${a.id}/images/${encodeURIComponent(slotKey)}`, {
          method: "POST",
          form,
        });
        a = res.article;
        replaceArticleInState(a);
        const container = $("#ct-img-popup-body", dlg.root);
        if (container) container.outerHTML = String(renderPopupBody(a));
        draw();
        toast("عکس بهینه‌سازی و در پیش‌نویس وردپرس جاگذاری شد!");
      } finally {
        input.disabled = false;
        if (lbl && lbl.isConnected) lbl.textContent = prevText;
      }
    });
  };

  const openDetail = (id) => {
    const a = stateData.items.find((x) => x.id === Number(id));
    if (!a) return;
    const owner = isOwner();
    const st = STATUS[a.status] || { label: a.status, cls: "", mark: "•" };
    const warnings = (a.qc_report && a.qc_report.warnings) || [];
    const errors = (a.qc_report && a.qc_report.errors) || [];
    const products = a.products || [];
    const sources = a.sources || [];
    const img = slotProgress(a);

    const foot = owner && a.status === "pending_approval"
      ? html`<div class="ct-actions" style="inline-size:100%">
          <button class="btn primary" type="button" id="sh-approve">${icon("check", "sm")} تأیید و انتشار</button>
          <button class="btn soft" type="button" id="sh-revise">${icon("message-circle", "sm")} درخواست اصلاح</button>
          <button class="btn ghost" type="button" id="sh-reject">${icon("trash-2", "sm")} رد</button>
        </div>`
      : a.status === "pending_topic"
        ? html`<button class="btn primary" type="button" id="sh-produce" style="inline-size:100%">${icon("pencil", "sm")} شروع تحقیق و نگارش این موضوع</button>`
        : "";

    const dlg = sheet({
      title: a.title,
      side: true,
      body: html`<div class="stack s16">
        <div class="row wrap" style="gap:8px">
          <span class="badge ${st.cls}">${st.mark} ${st.label}</span>
          ${a.category ? html`<span class="badge">${a.category}</span>` : ""}
          ${a.qc_status ? html`<span class="badge ${a.qc_status === "PASS" ? "ok" : a.qc_status === "FAIL" ? "bad" : "warn"}">QC: ${a.qc_status}</span>` : ""}
        </div>

        <div class="ct-steps">
          ${STAGES.map((label, idx) => html`<div class="ct-step ${stepClass(a.status, idx)}"><span class="ct-step-dot"></span><span>${label}</span></div>`)}
        </div>

        <div class="ct-serp">
          <span class="ct-serp-url">aikocosmetics.ir/${a.slug || "..."}</span>
          <div class="ct-serp-title">${a.seo_title || a.title}</div>
          <div class="ct-serp-desc">${a.meta_description || "توضیحات متا پس از تکمیل نگارش اینجا نمایش داده می‌شود."}</div>
        </div>

        <div class="ct-kv">
          <div class="ct-kv-item"><span class="ct-kv-label">کلمه کلیدی اصلی</span><span class="ct-kv-val">${a.focus_keyword || "—"}</span></div>
          <div class="ct-kv-item"><span class="ct-kv-label">هدف جست‌وجو</span><span class="ct-kv-val">${a.search_intent || "—"}</span></div>
          <div class="ct-kv-item"><span class="ct-kv-label">شناسه پست وردپرس</span><span class="ct-kv-val num">${a.wp_post_id ? fa(a.wp_post_id) : "—"}</span></div>
          <div class="ct-kv-item"><span class="ct-kv-label">تصاویر مقاله</span><span class="ct-kv-val num">${a.wp_post_id ? `${fa(img.done)} از ${fa(img.total)} ثبت شده` : "—"}</span></div>
        </div>

        <div class="stack s8">
          ${a.wp_post_id ? html`<button class="btn primary" type="button" id="sh-images" style="inline-size:100%;justify-content:center">${icon("wand-sparkles", "sm")} پرامپت‌های هوش مصنوعی و آپلود عکس (${fa(img.done)}/${fa(img.total)})</button>` : ""}
          ${a.preview_url ? html`<a class="btn soft" href="${a.preview_url}" target="_blank" rel="noopener" style="inline-size:100%;justify-content:center">${icon("eye", "sm")} مشاهده پیش‌نمایش مقاله در سایت</a>` : ""}
          ${owner && a.wp_post_id ? html`<button class="btn ghost sm" type="button" id="sh-undo" style="inline-size:100%;justify-content:center">${icon("undo-2", "sm")} بازگردانی به نسخه قبلی تاریخچه وردپرس</button>` : ""}
          ${a.published_url ? html`<a class="btn soft" href="${a.published_url}" target="_blank" rel="noopener" style="inline-size:100%;justify-content:center">${icon("external-link", "sm")} مشاهده مقاله منتشرشده</a>` : ""}
        </div>

        ${products.length ? html`<div class="stack s8">
          <h3>محصولات واقعی آیکو در مقاله (${fa(products.length)})</h3>
          <div class="list">${products.map((p) => html`<div class="list-item"><div class="grow">${p.name || p}</div>
            ${p.url ? html`<a class="btn xs ghost" href="${p.url}" target="_blank" rel="noopener">لینک</a>` : ""}</div>`)}</div>
        </div>` : ""}

        ${warnings.length || errors.length ? html`<div class="stack s8">
          <h3>گزارش کنترل کیفیت</h3>
          <div class="list">
            ${errors.map((e) => html`<div class="list-item"><span class="badge bad">خطا</span><div class="grow small">${e}</div></div>`)}
            ${warnings.map((w) => html`<div class="list-item"><span class="badge warn">هشدار</span><div class="grow small">${w}</div></div>`)}
          </div>
        </div>` : ""}

        ${sources.length ? html`<div class="stack s8">
          <h3>منابع تحقیق (${fa(sources.length)})</h3>
          <div class="list">${sources.slice(0, 6).map((s) => html`<div class="list-item"><div class="grow small ellipsis">${s.title || s.url}</div>
            ${s.url ? html`<a class="btn xs ghost" href="${s.url}" target="_blank" rel="noopener">منبع</a>` : ""}</div>`)}</div>
        </div>` : ""}
      </div>`,
      foot,
    });

    $("#sh-images", dlg.root)?.addEventListener("click", () => {
      dlg.close();
      openImagesPopup(a.id);
    });
    $("#sh-undo", dlg.root)?.addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      const res = await api(`/api/content/articles/${a.id}/undo-revision`, { method: "POST" });
      replaceArticleInState(res.article);
      toast("نسخه قبلی پیش‌نویس از تاریخچه وردپرس بازگردانی شد!");
      dlg.close();
      draw();
    });
    $("#sh-produce", dlg.root)?.addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      await api(`/api/content/articles/${a.id}/produce`, { method: "POST" });
      toast("تحقیق و نگارش در n8n شروع شد!");
      dlg.close();
      load();
    });
    $("#sh-approve", dlg.root)?.addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      await api(`/api/content/articles/${a.id}/decision`, { method: "POST", body: { decision: "APPROVE" } });
      toast("تأیید ارسال شد؛ مقاله در وردپرس منتشر می‌شود.");
      dlg.close();
      load();
    });
    $("#sh-reject", dlg.root)?.addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      await api(`/api/content/articles/${a.id}/decision`, { method: "POST", body: { decision: "REJECT" } });
      toast("پیش‌نویس رد شد.");
      dlg.close();
      load();
    });
    $("#sh-revise", dlg.root)?.addEventListener("click", () => {
      dlg.close();
      openReviseSheet(a);
    });
  };

  const openReviseSheet = (a) => {
    const dlg = sheet({
      title: `درخواست اصلاح: ${a.title}`,
      body: html`<form class="stack s12" id="revise-form">
        <label class="field"><span class="label">توضیح اصلاحات مورد نظر شما *</span>
          <textarea class="input" name="feedback" rows="4" required placeholder="مثلاً: مقدمه کوتاه‌تر شود و مقایسه بافت کرمی و پودری اضافه شود."></textarea></label>
        <button class="btn primary" type="submit" style="inline-size:100%">${icon("send", "sm")} ارسال برای ویرایش هوشمند</button>
      </form>`,
    });
    $("#revise-form", dlg.root).onsubmit = async (ev) => {
      ev.preventDefault();
      const feedback = new FormData(ev.target).get("feedback");
      await api(`/api/content/articles/${a.id}/decision`, { method: "POST", body: { decision: "REQUEST_CHANGES", feedback } });
      toast("درخواست اصلاح به n8n ارسال شد.");
      dlg.close();
      load();
    };
  };

  const openCustomSheet = () => {
    const dlg = sheet({
      title: "ساخت مقاله جدید با موضوع دلخواه",
      body: html`<form class="stack s12" id="custom-topic-form">
        <label class="field"><span class="label">عنوان یا موضوع مقاله *</span>
          <input class="input" name="title" required placeholder="مثلاً: راهنمای انتخاب کانسیلر برای پوست خشک"></label>
        <label class="field"><span class="label">کلمه کلیدی اصلی (Focus Keyword)</span>
          <input class="input" name="focus_keyword" placeholder="مثلاً: بهترین کانسیلر پوست خشک"></label>
        <label class="field"><span class="label">هدف جست‌وجو (Search Intent)</span>
          <input class="input" name="search_intent" value="آموزشی / راهنمای انتخاب محصول"></label>
        <button class="btn primary" type="submit" style="inline-size:100%">${icon("sparkles", "sm")} شروع تحقیق و نگارش</button>
      </form>`,
    });
    $("#custom-topic-form", dlg.root).onsubmit = async (ev) => {
      ev.preventDefault();
      const body = Object.fromEntries(new FormData(ev.target).entries());
      await api("/api/content/custom", { method: "POST", body });
      toast("نگارش مقاله در n8n شروع شد!");
      dlg.close();
      load();
    };
  };

  const runDiscover = async (btn) => {
    if (btn) btn.disabled = true;
    try {
      await api("/api/content/trigger", { method: "POST", body: { mode: "discover" } });
      toast("کشف موضوع در n8n شروع شد؛ به‌زودی پیشنهادها اضافه می‌شوند.");
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  const load = async () => {
    try {
      stateData = await api("/api/content/articles", { quiet: true });
      failed = false;
    } catch (e) {
      failed = true;
    }
    draw();
  };

  await load();

  delegate(view, "click", "[data-retry]", () => load());
  delegate(view, "click", "[data-filter]", (e, b) => { filter = b.dataset.filter; draw(); });
  delegate(view, "click", "#btn-discover, #empty-discover", (e, b) => runDiscover(b));
  delegate(view, "click", "#btn-custom", () => openCustomSheet());
  delegate(view, "click", "[data-images]", (e, b) => {
    e.stopPropagation();
    openImagesPopup(b.dataset.images);
  });
  delegate(view, "click", "[data-produce]", async (e, b) => {
    e.stopPropagation();
    b.disabled = true;
    try {
      await api(`/api/content/articles/${b.dataset.produce}/produce`, { method: "POST" });
      toast("تحقیق و نگارش در n8n شروع شد!");
      load();
    } finally { b.disabled = false; }
  });
  delegate(view, "click", "[data-approve]", async (e, b) => {
    e.stopPropagation();
    b.disabled = true;
    try {
      await api(`/api/content/articles/${b.dataset.approve}/decision`, { method: "POST", body: { decision: "APPROVE" } });
      toast("تأیید ارسال شد؛ مقاله در وردپرس منتشر می‌شود.");
      load();
    } finally { b.disabled = false; }
  });
  delegate(view, "click", "[data-revise]", (e, b) => {
    e.stopPropagation();
    const a = stateData.items.find((x) => x.id === Number(b.dataset.revise));
    if (a) openReviseSheet(a);
  });
  delegate(view, "click", "[data-open]", (e, el) => {
    if (e.target.closest("[data-stop]")) return;
    openDetail(el.dataset.open);
  });
}
