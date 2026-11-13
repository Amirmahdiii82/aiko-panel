// Date range presets in Jalali months, shared by the list pages; plus the list-page toolbar, loader and filter wiring.
import { $, delegate, html, icon, sequence, state } from "./core.js";
import { addDays, isoToJ, jToIso, monthLength } from "./jalali.js";

export const PERIODS = [
  { key: "today", label: "امروز" },
  { key: "7d", label: "۷ روز اخیر" },
  { key: "month", label: "این ماه" },
  { key: "last_month", label: "ماه قبل" },
  { key: "3m", label: "سه ماه اخیر" },
  { key: "year", label: "امسال" },
  { key: "all", label: "همه" },
];

export function periodRange(key) {
  const today = state.me.today;
  const [jy, jm] = isoToJ(today);
  switch (key) {
    case "today": return { start: today, end: today };
    case "7d": return { start: addDays(today, -6), end: today };
    case "month": return { start: jToIso(jy, jm, 1), end: jToIso(jy, jm, monthLength(jy, jm)) };
    case "last_month": {
      const [y, m] = jm > 1 ? [jy, jm - 1] : [jy - 1, 12];
      return { start: jToIso(y, m, 1), end: jToIso(y, m, monthLength(y, m)) };
    }
    case "3m": {
      let y = jy, m = jm - 2;
      if (m < 1) { m += 12; y -= 1; }
      return { start: jToIso(y, m, 1), end: jToIso(jy, jm, monthLength(jy, jm)) };
    }
    case "year": return { start: jToIso(jy, 1, 1), end: jToIso(jy, 12, monthLength(jy, 12)) };
    default: return { start: "", end: "" };
  }
}

export function periodChips(selected) {
  return html`<div class="chips scroll" data-periods role="group" aria-label="بازه زمانی">${PERIODS.map((p) =>
    html`<button type="button" class="chip ${p.key === selected ? "on" : ""}" data-period="${p.key}" aria-pressed="${p.key === selected}">${p.label}</button>`)}</div>`;
}

// ---------------------------------------------------------------- the list-page toolbar, loader and filters
// Sales, purchases and expenses all open with the same card: a search box next to the page's main action, then the
// period chips. `listToolbar` is the first row, `listLoader` the stale-safe loading, `bindListFilters` the wiring.

/** The first row of a list page's filter card: the search box (id "q") and the page's main action. */
export function listToolbar({ placeholder, action = "" }) {
  return html`<div class="row">
    <div class="input-wrap search-grow">${icon("search")}<input class="input" id="q" enterkeyhint="search" placeholder="${placeholder}" aria-label="${placeholder}" autocomplete="off"></div>
    ${action}
  </div>`;
}

/** A callout that says the list could not be loaded, with a retry button (`[data-retry]`, wired by bindListFilters). */
export function loadFailed(el, text = "بارگذاری نشد. اتصال را بررسی کنید.") {
  el.innerHTML = String(html`<div class="callout bad" role="alert">${icon("cloud-off")}<div>${text}
    <button type="button" class="btn xs soft" data-retry>دوباره</button></div></div>`);
}

/** The loader of a list page. `fetcher()` returns the data, `apply(data)` draws it. A response that is no longer the
 *  newest (search typed or period changed again meanwhile) is dropped; while loading the list dims; a failed load shows
 *  an error with a retry instead of stale rows. */
export function listLoader(view, fetcher, apply, target = "#list") {
  const next = sequence();
  return async function load() {
    const fresh = next();
    const el = $(target, view);
    el?.classList.add("busy");
    let data;
    try { data = await fetcher(); } catch (e) {
      if (fresh() && el) { el.classList.remove("busy"); loadFailed(el); }
      return;
    }
    if (!fresh()) return;
    el?.classList.remove("busy");
    apply(data);
  };
}

/** Wire the search box (debounced), the period chips and the retry button of a list page; returns the cancel for the pending search. `f` is the page's filter
 *  state (`f.q`, `f.period`); `onPeriod(period)` runs when the period changes (redraw chips, remember the choice). */
export function bindListFilters(view, f, load, { onPeriod } = {}) {
  let timer;
  $("#q", view).addEventListener("input", (e) => { clearTimeout(timer); timer = setTimeout(() => { f.q = e.target.value; load(); }, 300); });
  delegate(view, "click", "[data-period]", (e, el) => { f.period = el.dataset.period; onPeriod && onPeriod(f.period); load(); });
  delegate(view, "click", "[data-retry]", () => load());
  return () => clearTimeout(timer);                  // the page's cleanup
}
