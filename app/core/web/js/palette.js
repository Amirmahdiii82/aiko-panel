// Command palette (Ctrl/⌘ K): jump to any page of any module you can open. Keyboard-first and used often, so it opens
// and closes instantly. The shell (app.js) decides what is in it: `items` is a list of { label, group, ico, href, sub? }.
import { $, html, icon, normFa } from "./core.js";

let closeCurrent = null;   // the open palette's own close(): it also gives focus back to what had it

export const paletteOpen = () => closeCurrent !== null;
export function closePalette() { closeCurrent && closeCurrent(); }
/** ⌘K: close it (focus returns to where it was) when open, open it otherwise. `getItems` is called only on open. */
export function togglePalette(getItems) {
  if (closeCurrent) closeCurrent(); else openPalette(getItems());
}

export function openPalette(all) {
  if (closeCurrent) return;
  const opener = document.activeElement;
  const wrap = document.createElement("div");
  wrap.className = "palette-scrim";
  wrap.innerHTML = String(html`<div class="palette" role="dialog" aria-modal="true" aria-label="رفتن به صفحه">
    <div class="input-wrap">${icon("search")}<input class="input" id="pal-q" placeholder="نام صفحه یا کار…" aria-label="نام صفحه یا کار" autocomplete="off"
      enterkeyhint="go" role="combobox" aria-controls="pal-list" aria-expanded="true" aria-autocomplete="list"></div>
    <div class="palette-list" id="pal-list" role="listbox"></div>
    <div class="palette-foot"><span><kbd class="kbd">↑↓</kbd> انتخاب</span><span><kbd class="kbd">Enter</kbd> رفتن</span><span><kbd class="kbd">Esc</kbd> بستن</span></div>
  </div>`);
  document.body.appendChild(wrap);
  const input = $("#pal-q", wrap), list = $("#pal-list", wrap);
  let shown = all, active = 0;
  const draw = () => {
    const terms = normFa(input.value).split(/\s+/).filter(Boolean);
    shown = all.filter((it) => terms.every((t) => normFa(`${it.label} ${it.group} ${it.sub || ""}`).includes(t)));
    active = Math.min(active, Math.max(0, shown.length - 1));
    list.innerHTML = shown.length ? String(html`${shown.map((it, i) => html`<button type="button" class="palette-item" role="option" tabindex="-1"
        aria-selected="${i === active}" data-i="${i}">${icon(it.ico || "chevron-left")}<span class="grow ellipsis">${it.label}</span>
        <span class="role-pill">${it.group}</span></button>`)}`)
      : `<div class="palette-empty">صفحه‌ای با این نام نیست</div>`;
  };
  const select = (i) => {
    active = i;
    list.querySelectorAll(".palette-item").forEach((b) => b.setAttribute("aria-selected", String(Number(b.dataset.i) === i)));
    list.querySelector(`[data-i="${i}"]`)?.scrollIntoView({ block: "nearest" });
  };
  const close = () => {
    if (closeCurrent !== close) return;
    closeCurrent = null;
    wrap.remove();
    if (opener && opener.isConnected) opener.focus({ preventScroll: true });
  };
  closeCurrent = close;
  const go = (i) => { const it = shown[i]; if (!it) return; close(); location.hash = it.href.replace(/^#?/, "#"); };
  input.addEventListener("input", () => { active = 0; draw(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); select(Math.min(shown.length - 1, active + 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); select(Math.max(0, active - 1)); }
    else if (e.key === "Enter") { e.preventDefault(); go(active); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); }
  });
  // a modal keeps focus inside: the options are picked with the arrows, so Tab has nowhere else to go
  wrap.addEventListener("keydown", (e) => { if (e.key === "Tab") { e.preventDefault(); input.focus(); } });
  list.addEventListener("mousemove", (e) => { const b = e.target.closest("[data-i]"); if (b && Number(b.dataset.i) !== active) select(Number(b.dataset.i)); });
  list.addEventListener("click", (e) => { const b = e.target.closest("[data-i]"); if (b) go(Number(b.dataset.i)); });
  wrap.addEventListener("mousedown", (e) => { if (e.target === wrap) close(); });
  draw();
  input.focus();
}
