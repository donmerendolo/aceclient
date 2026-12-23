// What /status and /stats share; shell.html puts the page's own script right after
// this one, and sets PAGE just before and `lang` in its head.
const $ = id => document.getElementById(id);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
};
const setText = (node, text) => { if (node.textContent !== text) node.textContent = text; };
const setClass = (node, cls) => { if (node.className !== cls) node.className = cls; };
const setAttr = (node, k, v) => { if (node.getAttribute(k) !== v) node.setAttribute(k, v); };
// a hyphen is a place to break a line: keep arrows like "-->" whole
const wholeArrows = s => s.replace(/-(?=[->])/g, "-\u2060");
const DASH = "–";

// every text the pages write themselves (each adds its own with addText); what
// comes from aceclient (stall causes, why a channel ended, its log lines) stays
// in English, like its log
const TEXT = {
  en: {
    navStatus: "live", navStats: "stats", navLabel: "views",
    loading: "loading...", copied: "copied", ratio: "ratio",
    copyIh: id => "copy the infohash: " + id, copyIhLabel: id => id.slice(0, 8) + ": copy the whole infohash",
    noAnswer: t => "no answer since " + t,
    announced: a => "announced " + (a || DASH),
    unreachable: "can't reach aceclient",
    system: "system", light: "light", dark: "dark",
    theme: n => "theme: " + n + " (click to change)", themeLabel: n => "theme: " + n + ", change",
    langTitle: "language: English (click for Spanish)", langLabel: "EN: language English, change to Spanish",
    configWarn: "configuration",
  },
  es: {
    navStatus: "directo", navStats: "estadísticas", navLabel: "vistas",
    loading: "cargando...", copied: "copiado", ratio: "ratio",
    copyIh: id => "copiar el infohash: " + id, copyIhLabel: id => id.slice(0, 8) + ": copiar el infohash entero",
    noAnswer: t => "sin respuesta desde " + t,
    announced: a => "anunciado " + (a || DASH),
    unreachable: "aceclient no responde",
    system: "sistema", light: "claro", dark: "oscuro",
    theme: n => "tema: " + n + " (pulsa para cambiarlo)", themeLabel: n => "tema: " + n + ", cambiar",
    langTitle: "idioma: español (pulsa para inglés)", langLabel: "ES: idioma español, cambiar a inglés",
    configWarn: "configuración",
  },
};
const LANGS = Object.keys(TEXT);
const addText = extra => { for (const l of LANGS) Object.assign(TEXT[l], extra[l]); };
const In = l => (key, ...args) => {
  const v = TEXT[l][key];
  return typeof v === "function" ? v(...args) : v;
};
const T = (...a) => In(lang)(...a);

// a text in every language, stacked in one place and only the current one
// shown: as wide as the longest, so switching language moves nothing. Its
// children go in the order of LANGS; without a key they start empty
function makeBoth(parent, key, ...args) {
  const both = el("span", "both");
  for (const l of LANGS)
    both.append(el("span", l === lang ? "" : "off", key ? In(l)(key, ...args) : ""));
  parent.append(both);
  return both;
}
// shows the current language in every such text inside node
function syncBothLang(node) {
  for (const both of node.querySelectorAll(".both"))
    LANGS.forEach((l, i) => setClass(both.children[i], l === lang ? "" : "off"));
}

const pad = n => String(n).padStart(2, "0");
const clock = s => {  // always HH:MM:SS: a 12-hour clock changes width
  const d = new Date(s * 1000);
  return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
};
const day = s => {
  const d = new Date(s * 1000);
  return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
};
// a time span for people: 40 s, 12 min, 23 h, 3 d (DASH if unknown)
function ago(secs) {
  if (secs == null) return DASH;
  for (const [size, name] of [[86400, "d"], [3600, "h"], [60, "min"]])
    if (secs >= size) return fmt(secs / size, 0) + " " + name;
  return fmt(Math.max(0, secs), 0) + " s";
}
// a point for decimals and a thin space between thousands (as the SI does): read
// the same in any language, which a comma for either would not be
const fmt = (v, digits) => {
  if (v == null) return DASH;
  const [whole, frac] = Math.abs(v).toFixed(digits).split(".");
  const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, "\u202f");
  return (v < 0 ? "-" : "") + grouped + (frac ? "." + frac : "");
};
const unit = (v, digits, u) => v == null ? DASH : fmt(v, digits) + " " + u;
const kb = b => b == null ? null : b / 1000;
const fmtBytes = b => b == null ? DASH : b < 1e9 ? unit(b / 1e6, 1, "MB")
  : b < 1e12 ? unit(b / 1e9, 2, "GB") : unit(b / 1e12, 2, "TB");
const ratio = s => s.got > 0 ? fmt(s.sent / s.got, 2) : DASH;

// a grid of labelled figures: [{key, el, labelEl, valueEl}], one per key
const makeFacts = (parent, keys) => keys.map(key => {
  const f = el("div", "fact");
  const labelEl = el("span", "", T(key)), valueEl = el("b", "", DASH);
  f.append(labelEl, valueEl);
  parent.append(f);
  return {key, el: f, labelEl, valueEl};
});

// the px each column of a table needs, measured with the page's fonts: its heading
// in any language (and headRoom px more) or its reasonable widest value, whichever
// is wider. cols: [heading's key, class, t => widest values in t's language]
function colWidths(cols, headRoom = 0) {
  const t = el("table"), r = el("tr"), th = el("th"), td = el("td");
  t.style.cssText = "position: absolute; visibility: hidden; table-layout: auto; width: auto";
  r.append(th, td);
  t.append(r);
  document.body.append(t);
  const wide = (cell, cls, text) => {
    const s = el("span", cls, text), css = getComputedStyle(cell);
    s.style.whiteSpace = "nowrap";
    cell.append(s);
    const w = s.getBoundingClientRect().width;
    s.remove();
    return w + parseFloat(css.paddingLeft) + parseFloat(css.paddingRight);
  };
  const need = cols.map(([hKey, cls, widest]) => Math.ceil(Math.max(...LANGS.flatMap(l => {
    const fn = In(l);
    return [wide(th, "", hKey ? fn(hKey) : "") + headRoom, ...widest(fn).map(v => wide(td, cls, v))];
  }))));
  t.remove();
  return need;
}

// copies text and says so on the button, which then goes back to restoreLabel
function copyText(text, btn, restoreLabel) {
  const done = () => {
    btn.textContent = T("copied");
    clearTimeout(btn._copyTimer);
    btn._copyTimer = setTimeout(() => { btn.textContent = restoreLabel; }, 1200);
  };
  const fallback = () => {
    const area = el("textarea");
    area.value = text;
    area.style.position = "fixed"; area.style.opacity = "0";
    document.body.append(area);
    area.select();
    if (document.execCommand("copy")) done();
    area.remove();
  };
  // navigator.clipboard only works over https or on localhost; these pages are
  // usually opened over plain http on the LAN, where execCommand still does
  if (navigator.clipboard && window.isSecureContext)
    navigator.clipboard.writeText(text).then(done, fallback);
  else fallback();
}

let announcedAddr = null;
function setAnnounced(addr) {
  announcedAddr = addr || null;
  setText($("announced"), T("announced", announcedAddr));
}

let warnings = [];
function setWarnings(list) {
  const same = list.join("\0") === warnings.join("\0");
  warnings = list;
  const box = $("warnings");
  box.hidden = !list.length;
  if (!box.firstChild) box.append(el("h3"), el("ul"));
  setText(box.firstChild, T("configWarn"));
  if (!same) box.lastChild.replaceChildren(...list.map(w => el("li", "", w)));
}

// aceclient doesn't answer: `last` is when it last did (0: never)
let lastAnswer = null;  // null: it does
function setError(last) {
  lastAnswer = last;
  $("updated").hidden = false;
  setText($("updated"), last ? T("noAnswer", clock(last)) : T("unreachable"));
}
function clearError() {
  lastAnswer = null;
  $("updated").hidden = true;
  setText($("updated"), "");
}

// the theme button: system, light, dark; remembered in this browser if it can
const THEMES = ["system", "light", "dark"];
const ICON = {  // 24x24 strokes: half-filled circle, sun, moon
  system: '<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor"/>',
  light: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
  dark: '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
};
const themeNow = () => document.documentElement.dataset.theme || "system";
function theme(name) {
  if (name === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = name;
  const b = $("theme");
  b.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + ICON[name] + "</svg>";
  b.title = T("theme", T(name));
  b.setAttribute("aria-label", T("themeLabel", T(name)));
  try { localStorage.setItem("theme", name); } catch (e) {}
}

// the language button: English and Spanish; remembered like the theme
function language() {
  document.documentElement.lang = lang;
  const b = $("lang");
  b.textContent = lang.toUpperCase();
  b.title = T("langTitle");
  b.setAttribute("aria-label", T("langLabel"));
  $("nav").setAttribute("aria-label", T("navLabel"));
}

// the header both pages have; onLang redraws the page's own texts in `lang`
function initShell({onLang}) {
  // relative, for a proxy's sub-path: /ace/status and /ace/status/ lead to /ace/stats
  const up = location.pathname.endsWith("/") ? "../" : "";
  for (const a of $("nav").children) {
    const p = a.dataset.page;
    a.href = up + p;
    if (p === PAGE) a.setAttribute("aria-current", "page");
    makeBoth(a, p === "status" ? "navStatus" : "navStats");
  }
  $("theme").onclick = () => theme(THEMES[(THEMES.indexOf(themeNow()) + 1) % THEMES.length]);
  $("lang").onclick = () => {
    lang = lang === "en" ? "es" : "en";
    try { localStorage.setItem("lang", lang); } catch (e) {}
    language();
    theme(themeNow());
    syncBothLang(document);
    setAnnounced(announcedAddr);
    setWarnings(warnings);
    if (lastAnswer !== null) setError(lastAnswer);
    onLang();
  };
  language();
  theme(themeNow());
  setAnnounced(null);
}

// asks for url() every `refresh` seconds (the answer says how many) and draws it.
// hidden: the seconds in a tab nobody is looking at, at least. If it fails, what
// was shown stays, and the header says it may be out of date
function poll({url, render, failed, hidden}) {
  let timer = null, inFlight = false, last = 0;
  async function refresh() {
    if (inFlight) return;
    inFlight = true;
    clearTimeout(timer);
    let wait = 5;
    try {
      const s = await (await fetch(url(), {cache: "no-store"})).json();
      wait = s.refresh;
      last = Date.now() / 1000;
      setAnnounced(s.announced);
      setWarnings(s.warnings || []);
      render(s);
      clearError();
    } catch (e) {
      failed?.();
      setError(last);
    } finally {
      inFlight = false;
    }
    timer = setTimeout(refresh, (document.hidden ? Math.max(wait, hidden) : wait) * 1000);
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  refresh();
}
