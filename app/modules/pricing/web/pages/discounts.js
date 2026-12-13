// Comparative anchor discounts: raise WooCommerce regular_price to a realistic high competitor price
// while keeping our real selling price as sale_price, with preview, per-product control, and one-click revert.
import { $, api, confirmBox, debounce, delegate, emptyState, fa, html, icon, kpi, normFa, toast } from "/static/js/kit.js";
import { canEdit, faDate, img, n, nf1, openProduct, safeUrl, siteName } from "../pricing.js";

const STATUS = {
  apply: { label: "اعمال جدید", cls: "ok", mark: "+" },
  update: { label: "بروزرسانی", cls: "info", mark: "↻" },
  restore: { label: "بازگردانی", cls: "warn", mark: "↩" },
  active: { label: "فعال روی سایت", cls: "ok", mark: "✓" },
  manual_sale: { label: "تخفیف دستی", cls: "", mark: "🔒" },
  excluded: { label: "مستثنا", cls: "", mark: "–" },
  skip: { label: "بدون تخفیف", cls: "", mark: "–" },
};

const REASONS = {
  no_competitors: "رقیب معتبر ندارد",
  no_higher_competitor: "رقیبی گران‌تر از ما نیست",
  below_min_discount: "اختلاف کمتر از حداقل تخفیف",
  only_outliers: "فقط قیمت پرت/تخیلی",
  out_of_stock: "ناموجود",
  manual_sale: "تخفیف دستی دارد — دست نمی‌خورد",
  excluded: "توسط شما مستثنا شده",
  pack: "پک آیکو (محاسبه از اجزا)",
  inactive: "دیگر در فهرست فعال نیست",
};

const TABS = [
  ["actionable", "آماده تغییر"],
  ["active", "فعال روی سایت"],
  ["all", "همه"],
  ["manual_sale", "تخفیف دستی"],
  ["excluded", "مستثنا"],
  ["skip", "بدون تخفیف"],
];

export async function render(view, params, { setTitle }) {
  setTitle("تخفیف مقایسه‌ای", "قیمت خط‌خورده از بالاترین قیمت منطقی رقبا و قیمت فروش فعلی آیکو به‌عنوان قیمت با تخفیف");
  const edit = canEdit();
  let data = null;
  let tab = "actionable";
  let q = "";
  let busy = false;

  const badge = (st) => {
    const m = STATUS[st] || { label: st, cls: "", mark: "" };
    return html`<span class="badge ${m.cls}">${m.mark ? `${m.mark} ` : ""}${m.label}</span>`;
  };

  const filtered = () => {
    if (!data) return [];
    let rows = data.items;
    if (tab === "actionable") rows = rows.filter((r) => r.status === "apply" || r.status === "update" || r.status === "restore");
    else if (tab !== "all") rows = rows.filter((r) => r.status === tab);
    if (q) {
      const nq = normFa(q);
      rows = rows.filter((r) => normFa(r.name).includes(nq) || normFa(r.brand || "").includes(nq) || String(r.id) === q);
    }
    return rows;
  };

  const draw = () => {
    if (!data) {
      view.innerHTML = String(html`<div class="stack pricing"><div class="skeleton h300"></div></div>`);
      return;
    }
    const s = data.summary;
    const cfg = data.settings;
    const rows = filtered();
    const thumbs = rows.some((r) => r.image);
    const last = data.last_run;

    view.innerHTML = String(html`<div class="stack pricing">
      ${!data.configured ? html`<div class="callout warn">${icon("triangle-alert", "sm")}
        <div class="grow">اتصال ووکامرس تنظیم نشده است. برای اعمال تخفیف روی سایت، ابتدا کلید ووکامرس را در
          <a href="#/settings/connections">تنظیمات ← اتصالات</a> وارد کنید.</div></div>` : ""}

      <div class="kpi-strip">
        ${kpi({ label: "آماده اعمال / بروزرسانی", value: n(s.pending_changes), unit: "محصول", hero: true,
                foot: `${n(s.apply)} جدید · ${n(s.update)} بروزرسانی · ${n(s.restore)} بازگردانی` })}
        ${kpi({ label: "فعال روی سایت", value: n(s.managed), unit: "محصول", foot: "تحت مدیریت تخفیف مقایسه‌ای" })}
        ${kpi({ label: "میانگین تخفیف", value: s.avg_discount_pct == null ? "—" : `${nf1.format(s.avg_discount_pct)}٪`,
                foot: `بازه مجاز ${fa(cfg.min_discount_pct)} تا ${fa(cfg.max_discount_pct)} درصد` })}
        ${kpi({ label: "تخفیف دستی", value: n(s.manual_sale), unit: "محصول", foot: "محافظت‌شده — دست نمی‌خورد" })}
      </div>

      ${edit ? html`<section class="card">
        <div class="row wrap gap12">
          <button type="button" class="btn primary" id="apply-all" ${busy || !data.configured || !s.pending_changes ? "disabled" : ""}>
            ${icon("check", "sm")} ${busy ? "در حال همگام‌سازی…" : `اعمال تغییرات روی سایت (${n(s.pending_changes)})`}
          </button>
          <button type="button" class="btn soft" id="revert-all" ${busy || !data.configured || !s.managed ? "disabled" : ""}>
            ${icon("rotate-ccw", "sm")} بازگردانی همه (${n(s.managed)})
          </button>
          <span class="spacer"></span>
          ${last ? html`<span class="small muted">آخرین اجرا: ${faDate(last.ts)} — اعمال ${n(last.applied)} · بروزرسانی ${n(last.updated)} · بازگردانی ${n(last.restored)}${last.errors?.length ? ` · ${n(last.errors.length)} خطا` : ""}</span>` : ""}
        </div>

        <form class="p-disc-form mt16" id="disc-settings">
          <label class="p-disc-field"><span class="small muted">حداقل تخفیف (٪)</span>
            <input class="input sm num" type="number" name="min_discount_pct" min="1" max="60" step="1" value="${cfg.min_discount_pct}">
          </label>
          <label class="p-disc-field"><span class="small muted">حداکثر تخفیف (٪)</span>
            <input class="input sm num" type="number" name="max_discount_pct" min="5" max="80" step="1" value="${cfg.max_discount_pct}">
          </label>
          <label class="p-disc-field"><span class="small muted">گرد کردن قیمت خط‌خورده</span>
            <select class="select sm" name="round_step">
              ${[[0, "بدون گرد کردن"], [1000, "۱٬۰۰۰ تومان"], [5000, "۵٬۰۰۰ تومان"], [10000, "۱۰٬۰۰۰ تومان"]].map(([v, l]) =>
                html`<option value="${v}" ${cfg.round_step === v ? "selected" : ""}>${l}</option>`)}
            </select>
          </label>
          <label class="p-disc-check"><input type="checkbox" name="auto_sync" ${cfg.auto_sync ? "checked" : ""}>
            <span class="small">اعمال خودکار بعد از هر بروزرسانی قیمت رقبا</span></label>
          <label class="p-disc-check"><input type="checkbox" name="skip_packs" ${cfg.skip_packs ? "checked" : ""}>
            <span class="small">نادیده گرفتن پک‌های آیکو</span></label>
          <button type="submit" class="btn sm soft" ${busy ? "disabled" : ""}>${icon("save", "sm")} ذخیره تنظیمات</button>
        </form>
      </section>` : ""}

      ${data.items.length ? html`<div class="card tight"><div class="stack s12">
        <div class="row">
          <div class="input-wrap" style="flex:1 1 260px">${icon("search")}
            <input enterkeyhint="search" class="input" type="search" id="dq" placeholder="جستجوی محصول یا برند…" aria-label="جستجوی محصول" value="${q}">
          </div>
        </div>
        <div class="chips scroll" id="dtabs">
          ${TABS.map(([k, l]) => {
            const cnt = k === "all" ? s.total : k === "actionable" ? s.pending_changes : (s[k] || 0);
            return html`<button type="button" class="chip ${tab === k ? "on" : ""}" aria-pressed="${tab === k}" data-tab="${k}">${l} <span class="muted">(${n(cnt)})</span></button>`;
          })}
        </div>
      </div></div>` : ""}

      <section class="card"><div class="table-wrap">${renderRows(rows, thumbs)}</div></section>
    </div>`);

    const searchInput = $("#dq", view);
    if (searchInput) {
      searchInput.oninput = debounce((e) => { q = e.target.value.trim(); draw(); }, 200);
    }
  };

  const renderRows = (rows, thumbs) => {
    if (!data.items.length) {
      return emptyState("percent", "هنوز محصولی خوانده نشده", "ابتدا با «بروزرسانی قیمت‌ها» محصولات سایت و قیمت رقبا را بخوانید.");
    }
    if (!rows.length) {
      return emptyState("search", "محصولی در این دسته نیست", "فیلتر یا جستجو را تغییر دهید.");
    }
    const targetCell = (r) => {
      if (r.target) {
        return html`<span class="p-strike num">${n(r.target.regular_price)}</span>
          <div class="small muted">${r.current ? `فعلی: ${n(r.current.regular_price)}` : "قیمت خط‌خورده جدید"}</div>`;
      }
      if (r.current) {
        return html`<span class="num muted">${n(r.current.regular_price)} ← حذف</span>`;
      }
      return html`<span class="small muted">${REASONS[r.reason] || "—"}</span>`;
    };
    const sourceCell = (r) => {
      const src = r.target || r.current;
      if (!src || !src.source_site) return html`<span class="muted">—</span>`;
      const name = siteName(src.source_site);
      return r.target?.source_url
        ? html`<a href="${safeUrl(r.target.source_url)}" target="_blank" rel="noopener">${name}</a>
            ${r.outliers ? html`<div class="small muted">${n(r.outliers)} پرت حذف شد</div>` : ""}`
        : html`${name}`;
    };
    const pctCell = (r) => {
      const p = r.target?.discount_pct ?? r.current?.discount_pct;
      return p != null ? html`<b class="num">${nf1.format(p)}٪</b>` : html`<span class="muted">—</span>`;
    };
    const rowActions = (r) => {
      if (!edit) return "";
      const btns = [];
      if ((r.status === "apply" || r.status === "update" || r.status === "restore") && data.configured) {
        btns.push(html`<button type="button" class="btn xs soft" data-apply-one="${r.id}" ${busy ? "disabled" : ""}>${r.status === "restore" ? "بازگردانی" : "اعمال"}</button>`);
      } else if (r.current && data.configured) {
        btns.push(html`<button type="button" class="btn xs ghost" data-revert-one="${r.id}" ${busy ? "disabled" : ""}>حذف تخفیف</button>`);
      }
      if (!r.is_pack && r.status !== "manual_sale") {
        btns.push(html`<button type="button" class="btn xs ghost" data-exclude="${r.id}" data-val="${r.excluded ? "0" : "1"}">${r.excluded ? "شامل کردن" : "مستثنا"}</button>`);
      }
      return html`<div class="row gap6">${btns}</div>`;
    };

    return html`<table class="t desk-only"><thead><tr>
        <th>محصول</th><th class="n">قیمت فروش ما</th><th class="n">قیمت خط‌خورده</th><th class="n">تخفیف</th>
        <th>منبع رقیب</th><th>وضعیت</th>${edit ? html`<th>عملیات</th>` : ""}</tr></thead><tbody>
      ${rows.map((r) => html`<tr>
        <td><div class="prod-cell clickable" tabindex="0" data-pid="${r.id}">${thumbs ? img(r.image) : ""}<div class="min0">
          <div class="name">${r.name}</div><div class="meta">${r.brand || ""}${r.current?.variations ? ` · ${n(r.current.variations)} رنگ` : ""}</div></div></div></td>
        <td class="n"><b class="num">${n(r.my_price)}</b></td>
        <td class="n">${targetCell(r)}</td>
        <td class="n">${pctCell(r)}</td>
        <td>${sourceCell(r)}</td>
        <td>${badge(r.status)}</td>
        ${edit ? html`<td>${rowActions(r)}</td>` : ""}
      </tr>`)}
      </tbody></table>
      <div class="p-mlist phone-only">${rows.map((r) => html`<div class="list-item">
        ${thumbs ? img(r.image) : ""}
        <div class="grow min0" data-pid="${r.id}">
          <div class="title">${r.name}</div>
          <div class="sub">فروش <b class="num">${n(r.my_price)}</b>${r.target ? html` · خط‌خورده <span class="p-strike num">${n(r.target.regular_price)}</span> (${nf1.format(r.target.discount_pct)}٪)` : html` · ${REASONS[r.reason] || ""}`}</div>
          <div class="row mt8 gap6">${badge(r.status)}${rowActions(r)}</div>
        </div>
      </div>`)}</div>
      <p class="small muted mt8">${n(rows.length)} محصول، قیمت‌ها به تومان</p>`;
  };

  const load = async () => {
    data = await api("/api/pricing/discounts");
    draw();
  };

  delegate(view, "click", "#dtabs .chip", (e, b) => { tab = b.dataset.tab; draw(); });
  delegate(view, "click", "[data-pid]", (e, el) => {
    if (e.target.closest("button, a")) return;
    openProduct(+el.dataset.pid, { onChange: load });
  });

  delegate(view, "submit", "#disc-settings", async (e, form) => {
    e.preventDefault();
    try {
      await api("/api/pricing/discounts/settings", {
        method: "PUT",
        body: {
          min_discount_pct: Number(form.min_discount_pct.value),
          max_discount_pct: Number(form.max_discount_pct.value),
          round_step: Number(form.round_step.value),
          auto_sync: form.auto_sync.checked,
          skip_packs: form.skip_packs.checked,
        },
      });
      toast("تنظیمات تخفیف مقایسه‌ای ذخیره شد");
      await load();
    } catch (err) {
      toast(err.message || "خطا در ذخیره تنظیمات", "error");
    }
  });

  delegate(view, "click", "#apply-all", async () => {
    const cnt = data?.summary?.pending_changes || 0;
    if (!cnt) return;
    const ok = await confirmBox(
      `تغییرات تخفیف مقایسه‌ای برای ${n(cnt)} محصول روی سایت اعمال می‌شود. قیمت فروش واقعی مشتریان تغییر نمی‌کند و تخفیف‌های دستی فعلی دست نمی‌خورند.`,
      { title: "اعمال تخفیف‌های مقایسه‌ای؟", okText: "اعمال روی سایت" },
    );
    if (!ok) return;
    busy = true;
    draw();
    try {
      const res = await api("/api/pricing/discounts/apply", { method: "POST", body: {} });
      toast(`انجام شد: ${n(res.applied)} اعمال · ${n(res.updated)} بروزرسانی · ${n(res.restored)} بازگردانی${res.errors?.length ? ` · ${n(res.errors.length)} خطا` : ""}`,
        res.errors?.length ? "error" : "success");
    } catch (err) {
      toast(err.message || "خطا در همگام‌سازی", "error");
    } finally {
      busy = false;
      await load();
    }
  });

  delegate(view, "click", "#revert-all", async () => {
    const cnt = data?.summary?.managed || 0;
    if (!cnt) return;
    const ok = await confirmBox(
      `تخفیف مقایسه‌ای ${n(cnt)} محصول از سایت حذف می‌شود و قیمت عادی آن‌ها به قیمت فروش فعلی بازمی‌گردد.`,
      { title: "بازگردانی همه تخفیف‌های مقایسه‌ای؟", okText: "بازگردانی همه", danger: true },
    );
    if (!ok) return;
    busy = true;
    draw();
    try {
      const res = await api("/api/pricing/discounts/revert", { method: "POST", body: {} });
      toast(`${n(res.restored)} محصول بازگردانی شد${res.errors?.length ? ` · ${n(res.errors.length)} خطا` : ""}`,
        res.errors?.length ? "error" : "success");
    } catch (err) {
      toast(err.message || "خطا در بازگردانی", "error");
    } finally {
      busy = false;
      await load();
    }
  });

  delegate(view, "click", "[data-apply-one]", async (e, b) => {
    const pid = Number(b.dataset.applyOne);
    busy = true;
    draw();
    try {
      const res = await api("/api/pricing/discounts/apply", { method: "POST", body: { product_ids: [pid] } });
      toast(res.errors?.length ? res.errors[0].error : "روی سایت اعمال شد", res.errors?.length ? "error" : "success");
    } catch (err) {
      toast(err.message || "خطا در اعمال", "error");
    } finally {
      busy = false;
      await load();
    }
  });

  delegate(view, "click", "[data-revert-one]", async (e, b) => {
    const pid = Number(b.dataset.revertOne);
    busy = true;
    draw();
    try {
      const res = await api("/api/pricing/discounts/revert", { method: "POST", body: { product_ids: [pid] } });
      toast(res.errors?.length ? res.errors[0].error : "تخفیف مقایسه‌ای حذف شد", res.errors?.length ? "error" : "success");
    } catch (err) {
      toast(err.message || "خطا در بازگردانی", "error");
    } finally {
      busy = false;
      await load();
    }
  });

  delegate(view, "click", "[data-exclude]", async (e, b) => {
    const pid = Number(b.dataset.exclude);
    const excluded = b.dataset.val === "1";
    await api(`/api/pricing/discounts/products/${pid}/exclude`, { method: "POST", body: { excluded } });
    toast(excluded ? "محصول از تخفیف مقایسه‌ای مستثنا شد" : "محصول دوباره شامل شد");
    await load();
  });

  draw();
  await load();
}
