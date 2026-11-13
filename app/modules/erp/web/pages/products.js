// Products & stock: list, filters, quick "out of stock", adjustments, product drawer with history and site link.
import { $, api, bindMoney, compact, confirmBox, delegate, drawerRoute, emptyState, fa, formData, html, icon, jdate, listToolbar, loadFailed, moneyField, normFa, num, on,
  parseNum, pct, selectOptions, sequence, setStoreImages, sheet, thumb, timeOf, toast } from "/static/js/kit.js";
import { erp, isAdmin, refreshMe, stockBadge, WOO_STATE, wooBadge } from "../erp.js";

const FILTERS = [
  { key: "all", label: "همه" },
  { key: "low", label: "رو به اتمام", test: (p) => p.stock > 0 && p.stock <= p.low_stock },
  { key: "out", label: "ناموجود در انبار", test: (p) => p.stock <= 0 },
  { key: "unlinked", label: "اتصال سایت ندارد", test: (p) => !p.woo_id, admin: true, site: true },
  { key: "error", label: "خطای سایت", test: (p) => p.woo_state === "error", admin: true, site: true },
  { key: "nocost", label: "بدون قیمت خرید", test: (p) => !p.avg_cost && (p.stock > 0 || p.sold_total > 0), admin: true },
  { key: "archived", label: "بایگانی", admin: true },
];
const MOVE_LABEL = { opening: "موجودی اولیه", purchase: "خرید", sale: "فروش", sale_void: "برگشت فروش", adjust: "اصلاح دستی",
  split: "تفکیک رنگ", purchase_void: "ابطال خرید", site_sync: "تغییر در سایت" };

// ---------------------------------------------------------------- the list: pure pieces (data in, markup out)

const filterCounts = (products) => {
  const c = {};
  FILTERS.forEach((f) => { c[f.key] = f.test ? products.filter((p) => p.active && f.test(p)).length : null; });
  c.all = products.filter((p) => p.active).length;
  return c;
};
function visibleProducts(products, { filter, q, cat }) {
  const f = FILTERS.find((x) => x.key === filter) || FILTERS[0];
  const terms = normFa(q).split(/\s+/).filter(Boolean);
  return products
    .filter((p) => filter === "archived" ? !p.active : p.active)
    .filter((p) => !f.test || f.test(p))
    .filter((p) => !cat || p.category === cat)
    .filter((p) => !terms.length || terms.every((t) => normFa(`${p.name} ${p.brand || ""} ${p.sku || ""}`).includes(t)));
}
function filterChips(products, filter, admin) {
  const c = filterCounts(products);
  return html`${FILTERS.filter((f) => (admin || !f.admin) && (!f.site || erp.me.site?.configured)).map((f) => html`<button type="button" class="chip ${filter === f.key ? "on" : ""}" aria-pressed="${filter === f.key}" data-f="${f.key}">
    ${f.label}${c[f.key] !== null && c[f.key] !== undefined ? html` <span class="c-count">${fa(c[f.key])}</span>` : ""}</button>`)}`;
}
function emptyList(filter, q, admin) {
  return filter !== "all" || q
    ? emptyState("search", "محصولی با این فیلتر نیست", "فیلتر یا جستجو را عوض کنید.")
    : emptyState("package", "هنوز محصولی در انبار نیست", "محصولات را یکی‌یکی اضافه کنید، یا اگر سایت وصل است از «همگام‌سازی» بیاورید.",
      admin ? html`<button class="btn soft mt8" data-new-empty>${icon("plus")} افزودن اولین محصول</button>` : "");
}
function productRow(p, admin, site) {
  const margin = p.price ? (p.price - p.avg_cost) / p.price : 0;
  return html`<tr class="clickable" tabindex="0" data-open="${p.id}">
    <td class="m-full"><div class="prod-cell">${thumb(p)}<div class="min0"><div class="name">${p.name}</div>
      <div class="meta">${[p.sku, p.brand, p.category].filter(Boolean).join("، ")}</div></div></div></td>
    <td class="n" data-l="قیمت:">${num(p.price)}</td>
    ${admin ? html`<td class="n m-hide">${num(p.avg_cost)}</td>
      <td class="n m-hide"><span class="${margin < 0.15 ? "warn-ink" : ""}">${p.avg_cost ? pct(margin) : "—"}</span></td>` : ""}
    <td>${stockBadge(p)}</td>
    ${admin ? html`<td class="n m-hide">${fa(p.sold_30 || 0)}</td>${site ? html`<td>${wooBadge(p)}</td>` : ""}
      <td class="n m-full nowrap">
        <button class="btn xs soft" data-adjust="${p.id}">${icon("pencil", "sm")} موجودی</button></td>` : ""}
  </tr>`;
}
function productTable(list, admin) {
  // no site connected: one note above the table instead of "no site link" on every row
  const site = admin && erp.me.site?.configured;
  const totalUnits = list.reduce((s, p) => s + Math.max(0, p.stock), 0);
  const totalValue = list.reduce((s, p) => s + Math.max(0, p.stock) * (p.avg_cost || 0), 0);
  return html`
    <div class="card-head"><h3>${fa(list.length)} محصول</h3><span class="muted small">، ${fa(totalUnits)} عدد${admin ? html`، ارزش خرید ${compact(totalValue)} تومان` : ""}</span>
      ${admin && !site ? html`<span class="spacer"></span><a class="small muted" href="#/settings/connections">${icon("unlink", "sm")} سایت وصل نیست؛ تنظیم اتصال</a>` : ""}</div>
    <div class="table-wrap"><table class="t responsive">
      <thead><tr><th>محصول</th><th class="n">قیمت فروش</th>${admin ? html`<th class="n">قیمت خرید</th><th class="n">سود</th>` : ""}
        <th>موجودی</th>${admin ? html`<th class="n">فروش ۳۰ روز</th>${site ? html`<th>سایت</th>` : ""}<th></th>` : ""}</tr></thead>
      <tbody>${list.map((p) => productRow(p, admin, site))}</tbody>
    </table></div>`;
}

// ---------------------------------------------------------------- the page: render, load, draw, events

export async function render(view, params, { setTitle, query }) {
  const admin = isAdmin();
  setTitle(admin ? "انبار" : "موجودی محصولات", admin ? "موجودی فقط اینجا عوض می‌شود و سایت همان عدد را می‌گیرد" : "");
  let filter = query.get("f") || "all", q = "", cat = "";
  let products = [];

  view.innerHTML = String(html`<div class="stack">
    <div class="card tight">
      ${listToolbar({ placeholder: "جستجو در نام، برند، کد…", action: html`<select class="select auto" id="cat" aria-label="دسته‌بندی"></select>
        ${admin ? html`<button class="btn primary" id="new">${icon("plus")} محصول جدید</button>` : ""}` })}
      <div class="chips scroll mt12 hidden" id="filters" role="group" aria-label="فیلتر موجودی"></div>
    </div>
    <section class="card" id="list"><div class="skeleton h300"></div></section>
  </div>`);

  // a response that is no longer the newest (filter changed again) is dropped; a failed load says so instead of keeping old rows
  const next = sequence();
  const load = async () => {
    const fresh = next();
    let data;
    try { data = await api(`/api/erp/products${filter === "archived" ? "?include_inactive=true" : ""}`, { quiet: true }); } catch (e) {
      if (fresh()) loadFailed($("#list", view));
      return false;
    }
    if (!fresh()) return false;
    products = data;
    setStoreImages(products);
    return true;
  };
  function drawFilters() {
    $("#filters", view).classList.toggle("hidden", !products.length);
    $("#filters", view).innerHTML = String(filterChips(products, filter, admin));
    const cats = [...new Set(products.map((p) => p.category).filter(Boolean))].sort();
    $("#cat", view).innerHTML = String(selectOptions(cats.map((c2) => ({ value: c2, label: c2 })), cat, "همه دسته‌ها"));
  }
  function drawList() {
    const list = visibleProducts(products, { filter, q, cat });
    $("#list", view).innerHTML = String(list.length ? productTable(list, admin) : emptyList(filter, q, admin));
  }
  const redraw = () => { drawFilters(); drawList(); };
  const reload = async () => { if (await load()) redraw(); };

  $("#q", view).addEventListener("input", (e) => { q = e.target.value; drawList(); });
  $("#cat", view).addEventListener("change", (e) => { cat = e.target.value; drawList(); });
  delegate(view, "click", "[data-f]", async (e, el) => {
    const prev = filter;
    filter = el.dataset.f;
    if ((prev === "archived") !== (filter === "archived")) { if (!(await load())) return; }
    redraw();
  });
  delegate(view, "click", "[data-retry]", reload);
  delegate(view, "click", "[data-adjust]", (e, el) => {
    e.stopPropagation();
    openAdjust(products.find((x) => x.id === Number(el.dataset.adjust)), reload);
  });
  delegate(view, "click", "[data-open]", (e, el) => { location.hash = `#/erp/products/${el.dataset.open}`; });
  delegate(view, "click", "[data-new-empty]", () => $("#new", view)?.click());
  $("#new", view)?.addEventListener("click", () => openProductForm(null, async (id) => { await reload(); location.hash = `#/erp/products/${id}`; }));
  await reload();

  const drawer = drawerRoute((p) => (p[0] ? openProduct(Number(p[0]), reload) : null));
  drawer.onParams(params);

  let timer;
  const off = on("live:erp", (ev) => {
    if (ev.type === "product") {
      const p = products.find((x) => x.id === ev.id);
      if (p) {
        if (ev.stock !== undefined) p.stock = ev.stock;
        if (ev.woo_state) p.woo_state = ev.woo_state;
        clearTimeout(timer);
        timer = setTimeout(redraw, 300);
      }
    }
    if (ev.type === "refresh" && (ev.scope === "products" || ev.scope === "purchases")) {
      clearTimeout(timer);
      timer = setTimeout(reload, 600);
    }
  });
  return { cleanup: () => { clearTimeout(timer); off(); drawer.close(); }, onParams: drawer.onParams };
}

// ---------------------------------------------------------------- dialogs

export function openAdjust(p, done) {
  const s = sheet({
    title: `اصلاح موجودی «${p.name}»`,
    body: html`<div class="stack s12">
      <div class="inset row between"><span>موجودی فعلی</span><b class="num" style="font-size:var(--fs-figure-sm)">${fa(p.stock)}</b></div>
      <div class="field" role="group" aria-labelledby="adj-label"><span class="label" id="adj-label">موجودی درست (شمارش واقعی)</span>
        <div class="row nowrap"><div class="stepper"><button type="button" data-d="1" aria-label="یکی بیشتر">${icon("plus", "sm")}</button>
          <input name="set_to" value="${fa(p.stock)}" inputmode="numeric" aria-labelledby="adj-label" class="w64 lead">
          <button type="button" data-d="-1" aria-label="یکی کمتر">${icon("minus", "sm")}</button></div>
          <button class="btn sm danger" type="button" data-zero>${icon("ban", "sm")} صفر (ناموجود)</button></div></div>
      <div class="field" role="group" aria-labelledby="rsn-label"><span class="label" id="rsn-label">دلیل</span>
        <div class="chips" id="reasons">${["شمارش انبار", "فروش خارج از سیستم", "خراب / تاریخ گذشته", "هدیه / تستر", "پیدا شد"].map((r) =>
          html`<button type="button" class="chip" data-r="${r}">${r}</button>`)}</div>
        <input class="input mt8" name="reason" placeholder="یا دلیل را بنویسید" aria-labelledby="rsn-label"></div>
      ${p.woo_id ? html`<div class="callout">${icon("globe")}<div>این محصول به سایت وصل است؛ موجودی جدید به سایت هم فرستاده می‌شود.</div></div>` : ""}
    </div>`,
    foot: html`<button class="btn primary" id="save">${icon("check")} ثبت</button><button class="btn ghost" data-close>انصراف</button>`,
  });
  const input = s.root.querySelector("[name=set_to]");
  delegate(s.root, "click", "[data-d]", (e, b) => { input.value = fa(Math.max(0, Math.round(parseNum(input.value)) + Number(b.dataset.d))); });
  s.root.querySelector("[data-zero]").onclick = () => { input.value = fa(0); };
  delegate(s.root, "click", "[data-r]", (e, b) => {
    s.root.querySelectorAll("[data-r]").forEach((c) => { c.classList.toggle("on", c === b); c.setAttribute("aria-pressed", String(c === b)); });
    s.root.querySelector("[name=reason]").value = b.dataset.r;
  });
  s.root.querySelector("#save").onclick = async () => {
    const set_to = Math.round(parseNum(input.value));
    await api(`/api/erp/products/${p.id}/adjust`, { method: "POST", body: { set_to, reason: s.root.querySelector("[name=reason]").value } });
    s.close();
    toast("موجودی ثبت شد");
    done && done();
  };
}

export function openProductForm(p, done) {
  const cats = erp.me.settings.product_categories || [];
  const s = sheet({
    title: p ? "ویرایش محصول" : "محصول جدید",
    size: "wide",
    body: html`<form class="form-grid" id="pf" autocomplete="off">
      <label class="field full"><span class="label">نام محصول *</span><input class="input" name="name" value="${p?.name || ""}" required></label>
      <label class="field"><span class="label">برند</span><input class="input" name="brand" value="${p?.brand || ""}" list="brand-list">
        <datalist id="brand-list">${erp.me.brands.map((b) => html`<option value="${b}">`)}</datalist></label>
      <label class="field"><span class="label">دسته</span><select class="select" name="category">${selectOptions(cats.map((c) => ({ value: c, label: c })), p?.category, "—")}</select></label>
      ${moneyField({ name: "price", label: "قیمت فروش", value: p?.price || "" })}
      ${p ? moneyField({ name: "avg_cost", label: "میانگین قیمت خرید", value: Math.round(p.avg_cost) || "", hint: "با هر خرید خودکار حساب می‌شود" })
        : moneyField({ name: "avg_cost", label: "قیمت خرید هر عدد", value: "" })}
      ${p ? "" : html`<label class="field"><span class="label">موجودی اولیه</span><input class="input" name="stock" data-num inputmode="numeric" placeholder="۰"></label>`}
      <label class="field"><span class="label">هشدار وقتی موجودی به این عدد رسید</span><input class="input" name="low_stock" data-num inputmode="numeric" value="${fa(p?.low_stock ?? erp.me.settings.shop?.low_stock ?? 2)}"></label>
      <label class="field"><span class="label">کد محصول</span><input class="input ltr" name="sku" value="${p?.sku || ""}" placeholder="خودکار"></label>
      <label class="field full"><span class="label">یادداشت</span><input class="input" name="notes" value="${p?.notes || ""}"></label>
    </form>`,
    foot: html`<button class="btn primary" id="save">${icon("check")} ذخیره</button><button class="btn ghost" data-close>انصراف</button>
      ${p ? html`<span class="spacer"></span><button class="btn ghost" id="archive">${icon(p.active ? "box" : "rotate-ccw")} ${p.active ? "بایگانی" : "فعال‌سازی دوباره"}</button>` : ""}`,
  });
  bindMoney(s.root);
  s.root.querySelector("#save").onclick = async () => {
    const f = formData(s.root.querySelector("#pf"));
    if (!f.name.trim()) return toast("نام محصول را وارد کنید", "error");
    if (p) {
      await api(`/api/erp/products/${p.id}`, { method: "PUT", body: f });
      toast("ذخیره شد");
      s.close();
      done && done(p.id);
    } else {
      const res = await api("/api/erp/products", { method: "POST", body: f });
      toast("محصول ساخته شد");
      s.close();
      refreshMe();
      done && done(res.id);
    }
  };
  s.root.querySelector("#archive")?.addEventListener("click", async () => {
    await api(`/api/erp/products/${p.id}`, { method: "PUT", body: { active: !p.active } });
    toast(p.active ? "بایگانی شد" : "فعال شد");
    s.close();
    done && done(p.id);
  });
}

/** The product drawer's site section: link state, site stock, and the sync actions. Pure: data in, markup out. */
function siteBlock(p) {
  if (!p.woo_id) {
    return html`<div class="callout">${icon("unlink")}<div>به محصول سایت وصل نیست؛ فروش‌های این محصول موجودی سایت را تغییر نمی‌دهد.
      <a href="#/erp/site" data-close-drawer>وصل کردن از صفحه «اتصال سایت»</a></div></div>`;
  }
  const known = p.woo_stock !== null && p.woo_stock !== undefined;
  const st = WOO_STATE[p.woo_state];
  return html`<div class="inset stack s8">
    <div class="row between"><b>${icon("globe", "sm")} سایت</b>${p.woo_url ? html`<a class="btn xs ghost" href="${p.woo_url}" target="_blank" rel="noopener">${icon("external-link", "sm")} صفحه محصول</a>` : ""}</div>
    <div class="small">${p.woo_name || ""}</div>
    <div class="row small"><span>موجودی سایت: <b>${known ? fa(p.woo_stock) : p.woo_state === "nocount" ? (p.woo_in_stock ? "موجود (بدون عدد)" : "ناموجود") : "نامعلوم"}</b></span>
      ${wooBadge(p)}
      ${p.woo_checked_at ? html`<span class="muted">بررسی ${jdate(p.woo_checked_at.slice(0, 10), { year: false })} ${timeOf(p.woo_checked_at)}</span>` : ""}</div>
    ${st && p.woo_state !== "ok" && p.woo_state !== "error" ? html`<div class="tiny muted">${st.tip}</div>` : ""}
    ${p.woo_error ? html`<div class="small bad-ink">${p.woo_error}</div>` : ""}
    <div class="row">
      ${p.woo_state === "error" ? html`<button class="btn xs soft" data-a="push">${icon("cloud-upload", "sm")} ارسال دوباره</button>` : ""}
      ${!p.woo_variation_id ? html`<button class="btn xs ghost" data-a="split">${icon("split", "sm")} تفکیک به رنگ‌ها</button>` : ""}
      <button class="btn xs ghost" data-a="unlink">${icon("unlink", "sm")} قطع اتصال</button>
    </div>
  </div>`;
}

export function openProduct(id, changed) {
  let off = () => {};
  const s = sheet({ title: "محصول", side: true, body: '<div class="skeleton h300"></div>',
    onClose: () => { off(); if (location.hash.startsWith(`#/erp/products/${id}`)) history.replaceState(null, "", "#/erp/products"); } });
  const admin = isAdmin();
  const load = async () => {
    const { product: p, moves, stats } = await api(`/api/erp/products/${id}`);
    s.root.querySelector(".sheet-head h2").textContent = p.name;
    const margin = p.price ? (p.price - p.avg_cost) / p.price : 0;
    s.root.querySelector(".sheet-body").innerHTML = String(html`<div class="stack">
      <div class="row nowrap">${thumb(p, "lg")}<div class="min0">
        <div class="small muted">${[p.sku, p.brand, p.category].filter(Boolean).join("، ")}</div>
        <div class="row mt8">${stockBadge(p)} ${admin ? wooBadge(p) : ""} ${p.active ? "" : html`<span class="badge">بایگانی</span>`}</div></div></div>
      <div class="grid g3 gap12">
        <div class="inset"><div class="small muted">موجودی</div><div class="bold num" style="font-size:var(--fs-figure-sm)">${fa(p.stock)}</div></div>
        <div class="inset"><div class="small muted">قیمت فروش</div><div class="bold num">${num(p.price)}</div></div>
        ${admin ? html`<div class="inset"><div class="small muted">قیمت خرید (میانگین)</div><div class="bold num">${num(p.avg_cost)}</div>
          <div class="tiny ${margin < 0.15 ? "warn-ink" : "muted"}">سود ${pct(margin)}</div></div>` : ""}
      </div>
      ${admin && stats ? html`<div class="inset row between small"><span>فروش کل: <b>${fa(stats.qty)}</b> عدد</span><span>درآمد <b class="num">${compact(stats.revenue)}</b></span>
        <span>سود <b class="num">${compact(stats.profit)}</b></span><span>آخرین فروش: ${stats.last_sale ? jdate(stats.last_sale) : "—"}</span></div>` : ""}
      ${admin ? html`<div class="row">
          <button class="btn soft sm" data-a="adjust">${icon("pencil", "sm")} اصلاح موجودی</button>
          ${p.stock > 0 ? html`<button class="btn danger sm" data-a="out">${icon("ban", "sm")} ناموجود کن</button>` : ""}
          <button class="btn ghost sm" data-a="edit">${icon("settings", "sm")} ویرایش</button>
        </div>
        ${siteBlock(p)}` : ""}
      ${admin ? html`<div><h3 class="mt8">${icon("history", "sm")} تاریخچه موجودی</h3>
        <div class="table-wrap mt8"><table class="t">
          <thead><tr><th>تاریخ</th><th>نوع</th><th class="n">تغییر</th><th>شرح</th></tr></thead>
          <tbody>${moves.map((m) => html`<tr>
            <td class="nowrap small">${jdate(m.created_at.slice(0, 10), { year: false })} <span class="muted">${timeOf(m.created_at)}</span></td>
            <td><span class="badge ${m.qty > 0 ? "ok" : "bad"}">${MOVE_LABEL[m.kind] || m.kind}</span></td>
            <td class="n bold ${m.qty > 0 ? "ok-ink" : "bad-ink"}">${m.qty > 0 ? "+" : "−"}${fa(Math.abs(m.qty))}</td>
            <td class="small">${m.ref_code ? html`<a href="#/erp/${m.ref_type === "sale" ? "sales" : "purchases"}/${m.ref_id}">${m.ref_code}</a> ` : ""}${m.note || ""}
              ${m.user_name ? html`<span class="muted">، ${m.user_name}</span>` : ""}</td>
          </tr>`)}</tbody></table></div></div>` : ""}
    </div>`);
    s.p = p;
  };
  load();
  const after = async () => { await load(); changed && changed(); };
  delegate(s.root, "click", "[data-close-drawer]", () => s.close());
  delegate(s.root, "click", "[data-a]", async (e, el) => {
    const p = s.p;
    const a = el.dataset.a;
    if (a === "adjust") openAdjust(p, after);
    if (a === "edit") openProductForm(p, after);
    if (a === "out") {
      if (!(await confirmBox(`موجودی «${p.name}» صفر شود؟`, { okText: "ناموجود کن", danger: true }))) return;
      await api(`/api/erp/products/${p.id}/adjust`, { method: "POST", body: { set_to: 0, reason: "ناموجود کردن سریع" } });
      toast("ناموجود شد"); after();
    }
    if (a === "push") { await api(`/api/erp/products/${p.id}/push`, { method: "POST" }); toast("در حال ارسال به سایت"); setTimeout(after, 2500); }
    if (a === "unlink") {
      if (!(await confirmBox("اتصال این محصول به سایت قطع شود؟ موجودی سایت دیگر خودکار تغییر نمی‌کند.", { danger: true, okText: "قطع اتصال" }))) return;
      await api("/api/erp/woo/unlink", { method: "POST", body: { product_id: p.id } }); after();
    }
    if (a === "split") openSplit(p, () => { s.close(); changed && changed(); });
  });
  off = on("live:erp", (ev) => { if (ev.type === "product" && ev.id === id) load(); });
  return s;
}

async function openSplit(p, done) {
  const catalog = await api("/api/erp/woo/catalog");
  const variations = (catalog.items || []).filter((e) => e.woo_id === p.woo_id && e.variation_id);
  if (!variations.length) {
    return toast(catalog.items?.length ? "این محصول در سایت رنگ/مدل ندارد" : "اول در صفحه «اتصال سایت» محصولات سایت را بخوانید", "info");
  }
  const s = sheet({
    title: `تفکیک «${p.name}» به رنگ‌ها`,
    size: "wide",
    body: html`<div class="stack s12">
      <div class="callout">${icon("info")}<div>از این به بعد هر رنگ جداگانه شمرده می‌شود و موجودی هر رنگ در سایت جدا تنظیم می‌شود.
        تعداد هر رنگ را از شمارش واقعی وارد کنید. موجودی فعلی: <b>${fa(p.stock)}</b></div></div>
      <div class="list">${variations.map((v) => html`<div class="list-item">${thumb(v, "sm")}
        <div class="grow"><input class="input sm" data-name="${v.variation_id}" aria-label="نام رنگ" value="${p.name} — ${v.variation_label || ""}"></div>
        <div class="stepper"><button type="button" data-inc="${v.variation_id}" aria-label="یکی بیشتر">${icon("plus", "sm")}</button>
          <input data-qty="${v.variation_id}" aria-label="تعداد" value="${fa(typeof v.stock === "number" && v.stock > 0 ? v.stock : 0)}" inputmode="numeric">
          <button type="button" data-dec="${v.variation_id}" aria-label="یکی کمتر">${icon("minus", "sm")}</button></div></div>`)}</div>
      <div class="inset row between"><span>جمع رنگ‌ها</span><b id="sum" class="num"></b></div>
    </div>`,
    foot: html`<button class="btn primary" id="go">${icon("split")} تفکیک کن</button><button class="btn ghost" data-close>انصراف</button>`,
  });
  const sum = () => {
    const total = variations.reduce((t, v) => t + Math.round(parseNum(s.root.querySelector(`[data-qty="${v.variation_id}"]`).value)), 0);
    s.root.querySelector("#sum").textContent = `${fa(total)} از ${fa(p.stock)}`;
    return total;
  };
  sum();
  delegate(s.root, "click", "[data-inc],[data-dec]", (e, b) => {
    const vid = b.dataset.inc || b.dataset.dec;
    const inp = s.root.querySelector(`[data-qty="${vid}"]`);
    inp.value = fa(Math.max(0, Math.round(parseNum(inp.value)) + (b.dataset.inc ? 1 : -1)));
    sum();
  });
  delegate(s.root, "input", "[data-qty]", sum);
  s.root.querySelector("#go").onclick = async () => {
    const total = sum();
    if (total !== p.stock && !(await confirmBox(`جمع رنگ‌ها (${fa(total)}) با موجودی فعلی (${fa(p.stock)}) فرق دارد. ادامه می‌دهید؟`))) return;
    const variants = variations.map((v) => ({
      woo_variation_id: v.variation_id, woo_name: v.name, image: v.image, price: v.price || p.price,
      name: s.root.querySelector(`[data-name="${v.variation_id}"]`).value,
      qty: Math.round(parseNum(s.root.querySelector(`[data-qty="${v.variation_id}"]`).value)),
    }));
    await api(`/api/erp/products/${p.id}/split`, { method: "POST", body: { variants } });
    toast("تفکیک شد");
    s.close();
    done && done();
  };
}
