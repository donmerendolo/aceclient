const PAGE_SIZE = 200;  // channels drawn at first, and more with each "show more"

// this page's own texts, over the shared ones (base.js)
addText({
  en: {
    got: "received", sent: "sent", timeOpen: "time open", time: "time", opens: "opens",
    stalls: "stalls", repeats: "repeats", since: "since",
    peakDown: "peak down", peakUp: "peak up", channel: "channel", lastSeen: "last seen",
    now: "now", filter: "filter", filterLabel: "filter by name or infohash",
    count: n => fmt(n, 0) + (n === 1 ? " channel" : " channels"),
    countOf: (n, all) => fmt(n, 0) + " of " + T("count", all),
    noStats: "no stats yet", noMatch: "no matching channels", more: "show more",
    stallsTitle: t => "stalled for " + t + " in all",
    repeatsTitle: (n, remux, t) => `normal ${n}, remux ${remux}, ${t} in all`,
  },
  es: {
    got: "recibido", sent: "enviado", timeOpen: "tiempo abierto", time: "tiempo", opens: "aperturas",
    stalls: "parones", repeats: "repeticiones", since: "desde",
    peakDown: "pico bajada", peakUp: "pico subida", channel: "canal", lastSeen: "última vez",
    now: "ahora", filter: "filtrar", filterLabel: "filtrar por nombre o infohash",
    count: n => fmt(n, 0) + (n === 1 ? " canal" : " canales"),
    countOf: (n, all) => fmt(n, 0) + " de " + T("count", all),
    noStats: "todavía no hay estadísticas", noMatch: "ningún canal coincide", more: "mostrar más",
    stallsTitle: t => "parado " + t + " en total",
    repeatsTitle: (n, remux, t) => `normales ${n}, remux ${remux}, ${t} en total`,
  },
});

let snap = null;  // the last answer
const nameOf = c => c.name || c.infohash.slice(0, 8);
const when = s => day(s) + " " + clock(s).slice(0, 5);
const kbs = rate => unit(kb(rate), 0, "KB/s");
const repeats = s => s.repeats + s.remux_repeats;
const seen = c => c.open ? Infinity : c.last_seen;
const stallsTitle = s => s.stall_secs > 0 ? T("stallsTitle", ago(s.stall_secs)) : "";
const repeatsTitle = s => repeats(s)
  ? T("repeatsTitle", fmt(s.repeats, 0), fmt(s.remux_repeats, 0), ago(s.repeat_secs)) : "";

// the totals: [key, value, title]
const FACTS = [
  ["got", t => fmtBytes(t.got)],
  ["sent", t => fmtBytes(t.sent)],
  ["ratio", ratio],
  ["timeOpen", t => ago(t.secs)],
  ["opens", t => fmt(t.opens, 0)],
  ["stalls", t => fmt(t.stalls, 0), stallsTitle],
  ["repeats", t => fmt(repeats(t), 0), repeatsTitle],
  ["since", t => day(t.since)],
];
// the table: [heading, class, reasonable widest values in the language of t, what
// it sorts by, what it says, title]
const COLS = [
  ["channel", "chan", () => [], nameOf],
  ["got", "num", () => [fmtBytes(999.99e9)], c => c.got, c => fmtBytes(c.got)],
  ["sent", "num", () => [fmtBytes(999.99e9)], c => c.sent, c => fmtBytes(c.sent)],
  ["ratio", "num", () => [fmt(999.99, 2)], c => c.got > 0 ? c.sent / c.got : -1, ratio],
  ["time", "num", () => [ago(59 * 60)], c => c.secs, c => ago(c.secs)],
  ["opens", "num", () => [fmt(9999, 0)], c => c.opens, c => fmt(c.opens, 0)],
  ["stalls", "num", () => [fmt(9999, 0) + " (" + ago(59 * 60) + ")"], c => c.stalls,
    c => fmt(c.stalls, 0) + (c.stalls > 0 ? " (" + ago(c.stall_secs) + ")" : ""), stallsTitle],
  ["repeats", "num", () => [fmt(9999, 0)], repeats, c => fmt(repeats(c), 0), repeatsTitle],
  ["lastSeen", "num", t => [t("now"), ago(59 * 60)], seen,
    c => c.open ? T("now") : ago(snap.now - c.last_seen), c => c.open ? "" : when(c.last_seen)],
];

const facts = makeFacts($("facts"), FACTS.map(([key]) => key));
const peaks = makeFacts($("peaks"), ["peakDown", "peakUp"]);
for (const p of peaks) {
  p.el.classList.add("peak");
  p.metaEl = el("div", "meta");
  p.el.append(p.metaEl);
}
makeBoth($("more"), "more");
const filterEl = $("filter"), tbody = $("rows");

let sortCol = COLS.length - 1, down = true, limit = PAGE_SIZE;
// fixed widths, so that nothing a cell says moves a column: the figures', what they
// need, and the channel's the rest
const ARROW = 12;  // px, .arrow's width
const heads = colWidths(COLS, ARROW).map((width, i) => {
  const [key, cls] = COLS[i];
  const col = el("col"), th = el("th", cls), b = el("button"), arrow = el("span", "arrow");
  if (i) col.style.width = width + "px";
  $("cols").append(col);
  th.scope = "col";
  b.type = "button";
  arrow.setAttribute("aria-hidden", "true");
  makeBoth(b, key);
  b.append(arrow);
  b.onclick = () => {  // a name goes from A to Z first; a figure, from the most
    down = sortCol === i ? !down : i > 0;
    sortCol = i;
    draw();
  };
  th.append(b);
  $("head").append(th);
  return {th, arrow};
});

// a channel's row: changed in place, so a refresh loses no text selection or focus
class Row {
  constructor(ih) {
    this.tr = el("tr");
    this.tds = COLS.map(([, cls]) => el("td", cls));
    this.tr.append(...this.tds);
    this.dot = el("span", "dot");
    this.dot.setAttribute("aria-hidden", "true");
    this.nameEl = el("span", "name");
    this.id = el("button", "id", ih.slice(0, 8));
    this.id.type = "button";
    this.id.onclick = () => copyText(ih, this.id, ih.slice(0, 8));
    const box = el("div");
    box.append(this.dot, this.nameEl, this.id);
    this.tds[0].append(box);
  }

  update(c) {
    setClass(this.tr, c.open ? "open" : "");
    setText(this.dot, c.open ? "●" : "");
    setText(this.nameEl, c.name ? wholeArrows(c.name) : DASH);
    setAttr(this.id, "title", T("copyIh", c.infohash));
    setAttr(this.id, "aria-label", T("copyIhLabel", c.infohash));
    for (let i = 1; i < COLS.length; i++) {
      const [key, , , , text, title] = COLS[i], td = this.tds[i];
      setText(td, text(c));
      setAttr(td, "data-label", T(key));
      if (title) setAttr(td, "title", title(c));
    }
  }
}
const rows = new Map();  // infohash -> Row, of the channels drawn

const names = new Intl.Collator(undefined, {numeric: true, sensitivity: "base"});
const compare = (a, b) => typeof a === "string" ? names.compare(a, b) : a < b ? -1 : a > b ? 1 : 0;

function drawTotals(t) {
  FACTS.forEach(([key, value, title], i) => {
    setText(facts[i].labelEl, T(key));
    if (!t) return;
    setText(facts[i].valueEl, value(t));
    if (title) setAttr(facts[i].el, "title", title(t));
  });
  peaks.forEach((f, i) => {
    setText(f.labelEl, T(f.key));
    const p = t && (i ? t.peak_up : t.peak_down);
    if (!p) {
      setText(f.valueEl, DASH);
      setText(f.metaEl, "");
      setAttr(f.el, "title", "");
      return;
    }
    const [first, second, ...rest] = p.channels.map(c => nameOf(c) + " (" + kbs(c.rate) + ")");
    setText(f.valueEl, kbs(p.rate));
    setText(f.metaEl, when(p.at) + " · " + first + (second ? ", " + second : "") +
      (rest.length ? " (+" + rest.length + ")" : ""));
    setAttr(f.el, "title", [when(p.at),
      ...p.channels.map(c => nameOf(c) + ": " + kbs(c.rate))].join("\n"));
  });
}

function draw() {
  document.title = "aceclient · " + T("navStats");
  filterEl.placeholder = T("filter");
  filterEl.setAttribute("aria-label", T("filterLabel"));
  drawTotals(snap?.totals);
  heads.forEach(({th, arrow}, i) => {
    if (i === sortCol) setAttr(th, "aria-sort", down ? "descending" : "ascending");
    else th.removeAttribute("aria-sort");
    setText(arrow, i !== sortCol ? "" : down ? "▾" : "▴");
  });
  if (!snap) return setText($("empty"), T("loading"));

  const all = snap.channels, want = filterEl.value.trim().toLowerCase();
  const found = all.filter(c =>
    c.name.toLowerCase().includes(want) || c.infohash.startsWith(want));
  const key = COLS[sortCol][3], way = down ? -1 : 1;
  found.sort((a, b) => way * compare(key(a), key(b)) ||
    -compare(seen(a), seen(b)) || (a.infohash < b.infohash ? -1 : 1));
  setText($("count"), want ? T("countOf", found.length, all.length) : T("count", all.length));
  $("table").hidden = !all.length;
  $("empty").hidden = found.length > 0;
  setText($("empty"), all.length ? T("noMatch") : T("noStats"));
  $("more").hidden = found.length <= limit;

  const page = found.slice(0, limit), keep = new Set(page.map(c => c.infohash));
  for (const [ih, row] of rows) {
    if (keep.has(ih)) continue;
    row.tr.remove();
    rows.delete(ih);
  }
  let at = tbody.firstChild;  // where the next row goes: moved only if it isn't there
  for (const c of page) {
    let row = rows.get(c.infohash);
    if (!row) rows.set(c.infohash, row = new Row(c.infohash));
    row.update(c);
    if (row.tr === at) at = at.nextSibling;
    else tbody.insertBefore(row.tr, at);
  }
}

filterEl.oninput = draw;
$("more").onclick = () => { limit += PAGE_SIZE; draw(); };
initShell({onLang: draw});
draw();
poll({
  url: () => "stats.json",
  render: s => { snap = s; draw(); },
  hidden: 30,
});
