// Every event from every module (filtered to what this user may see), newest first, live.
import { $, api, delegate, emptyState, feedItem, html, icon, loadFailed, mixedModules, on, sequence, state } from "../kit.js";

export async function render(view, params, { setTitle, query }) {
  setTitle("رویدادها", "هر چه در فروشگاه، قیمت‌ها و استودیو اتفاق افتاده");
  let module = query.get("module") || "";
  let items = [], failed = false;
  const next = sequence();
  const mods = [{ id: "", name: "همه" }, ...state.me.modules.map((m) => ({ id: m.id, name: m.name })),
    ...(state.me.user.is_admin ? [{ id: "core", name: "سیستم" }] : [])];

  const draw = () => {
    view.innerHTML = String(html`<div class="stack">
      <div class="chips scroll" role="group" aria-label="بخش">${mods.map((m) => html`<button type="button" class="chip ${m.id === module ? "on" : ""}" aria-pressed="${m.id === module}" data-m="${m.id}">${m.name}</button>`)}</div>
      <section class="card" id="feed-card">
        ${failed ? "" : items.length ? html`<div class="feed" id="feed">${items.map((a) => feedItem(a, { showModule: !module && mixedModules(items) }))}</div>
          <div class="row center mt16"><button class="btn sm ghost" id="more">${icon("chevron-down", "sm")} قدیمی‌تر</button></div>`
          : emptyState("history", "رویدادی نیست", "فروش، خرید، تغییر موجودی و بروزرسانی‌ها اینجا ثبت می‌شوند.")}
      </section></div>`);
    if (failed) loadFailed($("#feed-card", view));
    $("#more", view)?.addEventListener("click", async () => {
      const older = await api(`/api/activity?limit=60&before=${items[items.length - 1].id}${module ? `&module=${module}` : ""}`);
      if (!older.length) { $("#more", view).remove(); return; }
      items = items.concat(older);
      draw();
    });
  };
  const load = async () => {
    const fresh = next();                       // a slower, older response never draws over a newer one
    let data;
    try { data = await api(`/api/activity?limit=60${module ? `&module=${module}` : ""}`, { quiet: true }); } catch (e) {
      if (fresh()) { failed = true; draw(); }
      return;
    }
    if (!fresh()) return;
    failed = false;
    items = data;
    draw();
  };
  await load();
  delegate(view, "click", "[data-m]", (e, b) => { module = b.dataset.m; load(); });
  delegate(view, "click", "[data-retry]", () => load());
  delegate(view, "click", ".feed-item[data-link]", (e, el) => { if (el.dataset.link) location.hash = el.dataset.link; });
  const off = on("live", (ev) => {
    if (ev.type !== "activity" || (module && ev.item.module !== module)) return;
    items.unshift(ev.item);
    draw();
    view.querySelector(".feed-item")?.classList.add("fresh");
  });
  return off;
}
