const MAX_EVENTS = 200;
// this page's own texts, over the shared ones (base.js)
addText({
  en: {
    copyId: id => "copy the content id: " + id, copyIdLabel: id => id.slice(0, 8) + ": copy the whole content id",
    playing: "playing", stalled: "stalled", starting: "starting", buffering: "buffering",
    closed: "closed", opened: "opened", viewers: "viewers", behind: "behind live",
    down: "down", up: "up", gotTotal: "received", sentTotal: "sent", pace: "pace", declared: "declared pace", peers: "peers",
    connecting: "connecting", known: "known",
    repeats: "repeats", remux: "remux", repeated: "repeated", age: "video age",
    noStall: "no stall", stopped: "stopped", notPlaying: "not playing",
    noPeer: "no peer connected", peer: "peer", left: a => "left " + a + " ago",
    emitter: "emitter", support: "support", bootstrap: "bootstrap",
    incoming: "incoming", choked: "choked", lagging: "time shift",
    downCol: "down KB/s", upCol: "up KB/s", got: "got MB", sent: "sent MB", pieces: "pieces",
    pending: "pending", kind: "kind", events: "events", eventsOf: n => "events of " + n,
    noneYet: "none yet", noChannels: "no channels open",
    hideEarlier: "hide the channels closed before this page was loaded",
    showEarlier: n => "show " + n + " channel" + (n > 1 ? "s" : "") +
      " closed before this page was loaded",
    open: n => n + " open", stalledN: n => n + " stalled",
  },
  es: {
    copyId: id => "copiar el content id: " + id, copyIdLabel: id => id.slice(0, 8) + ": copiar el content id entero",
    playing: "reproduciendo", stalled: "parado", starting: "abriendo", buffering: "cargando",
    closed: "cerrado", opened: "abierto", viewers: "espectadores", behind: "retraso",
    down: "bajada", up: "subida", gotTotal: "recibido", sentTotal: "enviado", pace: "ritmo", declared: "ritmo declarado", peers: "peers",
    connecting: "conectando", known: "conocidos",
    repeats: "repeticiones", remux: "remux", repeated: "repetido", age: "antigüedad",
    noStall: "sin parones", stopped: "parado", notPlaying: "no se reproduce",
    noPeer: "ningún peer conectado", peer: "peer", left: a => "se fue hace " + a,
    emitter: "emisor", support: "soporte", bootstrap: "arranque",
    incoming: "entrante", choked: "choked", lagging: "atrasado",
    downCol: "bajada KB/s", upCol: "subida KB/s", got: "recibido MB", sent: "enviado MB", pieces: "piezas",
    pending: "pendientes", kind: "tipo", events: "eventos", eventsOf: n => "eventos de " + n,
    noneYet: "ninguno todavía", noChannels: "ningún canal abierto",
    hideEarlier: "ocultar los canales cerrados antes de cargar la página",
    showEarlier: n => "mostrar " + (n > 1 ? "los " + n + " canales cerrados" : "el canal cerrado") +
      " antes de cargar la página",
    open: n => n + (n === 1 ? " abierto" : " abiertos"),
    stalledN: n => n + (n === 1 ? " parado" : " parados"),
  },
});

// each state's shape, in its color (currentColor), 12x12
const SHAPE = {
  playing: '<path d="M3 1.5v9l7.5-4.5z" fill="currentColor"/>',
  stalled: '<path d="M2.5 1.5h2.5v9H2.5zM7 1.5h2.5v9H7z" fill="currentColor"/>',
  starting: '<circle cx="2" cy="6" r="1.3" fill="currentColor"/><circle cx="6" cy="6" r="1.3" fill="currentColor"/><circle cx="10" cy="6" r="1.3" fill="currentColor"/>',
  buffering: '<circle cx="6" cy="6" r="4.75" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M6 6V1.25A4.75 4.75 0 0 1 10.75 6z" fill="currentColor"/>',
  closed: '<path d="M2 2h8v8H2z" fill="currentColor"/>',
};

function peerTags(p, t) {
  if (p.gone != null) return t("left", ago(p.gone));
  const out = [];
  if (p.emitter) out.push(t("emitter"));
  if (p.support) out.push(t("support"));
  if (p.bootstrap) out.push(t("bootstrap"));
  if (p.incoming) out.push(t("incoming"));
  if (p.choked) out.push(t("choked"));
  if (p.lagging) out.push(t("lagging"));
  return out.join(", ");
}

// column definitions: [heading (units go there, not in every cell), class,
// reasonable widest values in the language of t]
const PEER_COLS = [
  ["peer", "addr", () => ["255.255.255.255:65535"]],
  [null, "tags", t => [t("emitter"), t("support"), t("bootstrap"), t("incoming"),
    t("choked"), t("lagging"), t("left", ago(59 * 60))]],
  ["downCol", "num", () => [fmt(99999, 0)]],
  ["upCol", "num", () => [fmt(99999, 0)]],
  ["got", "num", () => [fmt(99999.9, 1)]],
  ["sent", "num", () => [fmt(99999.9, 1)]],
  ["pieces", "num", () => [fmt(9999, 0)]],
  ["pending", "num", () => [fmt(999, 0)]],
  ["age", "num", () => [ago(59 * 60)]],
];

// the peers table's column widths, measured once with the page's fonts: each
// column needs its heading in any language or its reasonable widest value,
// whichever is wider, and gets that share of the table's width (as an automatic
// layout would, but never changing). Rarer, wider values wrap (an IPv6 address,
// several tags) or spill over, rather than move every column
let peerWidthsDone;
function peerWidths() {
  if (!peerWidthsDone) {
    const need = colWidths(PEER_COLS), sum = need.reduce((a, w) => a + w, 0);
    peerWidthsDone = need.map(w => w / sum * 100);
  }
  return peerWidthsDone;
}

// persistent peer table row: mutated in place so refreshes never rebuild the table
class PeerRow {
  constructor(addr) {
    this.addr = addr;
    this.tr = el("tr");
    this.tds = PEER_COLS.map(([hKey, cls]) => {
      const td = el("td", cls);
      if (hKey) td.dataset.label = T(hKey);
      this.tr.append(td);
      return td;
    });
    setText(this.tds[0], addr);
    this.tagsBoth = makeBoth(this.tds[1]);
    this.tagsKey = null;
  }

  update(p) {
    const isGone = p.gone != null;
    setClass(this.tr, isGone ? "gone" : "");
    const tagsKey = isGone
      ? "g:" + ago(p.gone)
      : (p.emitter ? 1 : 0) | (p.support ? 2 : 0) | (p.bootstrap ? 4 : 0) |
        (p.incoming ? 8 : 0) | (p.choked ? 16 : 0) | (p.lagging ? 32 : 0);
    if (tagsKey !== this.tagsKey) {
      this.tagsKey = tagsKey;
      LANGS.forEach((l, i) => setText(this.tagsBoth.children[i], peerTags(p, In(l))));
    }
    setText(this.tds[2], isGone ? DASH : fmt(kb(p.rate), 0));
    setText(this.tds[3], isGone ? DASH : fmt(kb(p.up), 0));
    setText(this.tds[4], fmt(p.got / 1e6, 1));
    setText(this.tds[5], fmt(p.sent / 1e6, 1));
    setText(this.tds[6], isGone ? DASH : fmt(p.pieces, 0));
    setText(this.tds[7], isGone ? DASH : fmt(p.pending, 0));
    setText(this.tds[8], isGone ? DASH : ago(p.age));
  }

  setLang() {
    PEER_COLS.forEach(([hKey], i) => {
      if (hKey) this.tds[i].dataset.label = T(hKey);
    });
  }
}

const FACT_KEYS = [
  "opened", "viewers", "down", "up", "gotTotal", "sentTotal", "pace", "declared",
  "peers", "connecting", "known", "repeats", "remux", "repeated", "behind", "age",
];

let serverNow = 0, goneFor = 30;

// a channel's card: its elements are created once and a refresh only changes the
// texts that differ. Rebuilding them every second is what made a page left open
// grow, and an element taken out, even for a moment, loses its scroll, a text
// selection and a middle-click autoscroll.
class CardView {
  constructor(cid) {
    this.cid = cid;
    this.opened = null;
    this.closed = null;
    this.isOld = false;
    this.foldKey = null;
    this.state = null;
    this.rawName = "";
    this.idsKey = "";
    this.idButtons = [];
    this.seen = {};
    this.gone = {};
    this.listed = [];
    this.peerRows = new Map();
    this.atBottom = true;
    this.savedTop = 0;
    this.needsPlace = false;
    this.lastSeq = -1;
    this.lineState = null;  // {live, end, stallFor, stallCause, held}

    this.el = el("section");
    this.head = el("div", "head");
    this.toggle = el("button", "toggle");
    this.toggle.type = "button";
    this.toggle.innerHTML = '<svg class="chevron" viewBox="0 0 24 24" fill="none" ' +
      'stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
      'stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';
    this.titleEl = el("h2");
    this.toggle.append(this.titleEl);

    this.badge = el("span", "badge");
    this.badgeSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    this.badgeSvg.setAttribute("viewBox", "0 0 12 12");
    this.badgeSvg.setAttribute("aria-hidden", "true");
    this.badgeText = document.createTextNode("");
    this.badge.append(this.badgeSvg, this.badgeText);
    this.head.append(this.toggle, this.badge);

    this.body = el("div", "body");
    this.factsEl = el("div", "facts");
    this.facts = makeFacts(this.factsEl, FACT_KEYS);

    this.lineEl = el("div", "line");
    this.peersHeading = el("h3", "", T("peers"));
    this.peersSlot = el("div", "peers");
    this.peersEmpty = el("p", "empty", T("noPeer"));
    this.peersTable = el("table");
    this.peersTable.hidden = true;
    const thead = el("thead"), hr = el("tr");
    const widths = peerWidths();
    PEER_COLS.forEach(([hKey, cls], i) => {
      const th = el("th", cls === "tags" ? "" : cls);
      th.style.width = widths[i] + "%";
      th.scope = "col";
      makeBoth(th, hKey);
      // the tags have no heading to see (it would only take room), but one to hear
      if (cls === "tags") {
        const sr = el("span", "sr");
        makeBoth(sr, "kind");
        th.append(sr);
      }
      hr.append(th);
    });
    thead.append(hr);
    this.peersTbody = el("tbody");
    this.peersTable.append(thead, this.peersTbody);
    this.peersSlot.append(this.peersEmpty, this.peersTable);

    this.eventsHeading = el("h3", "", T("events"));
    this.eventsEl = el("div", "events");
    this.eventsEl.tabIndex = 0;  // scrollable with the keyboard
    this.eventsEmpty = el("p", "empty", T("noneYet"));
    this.eventsUl = el("ul");
    this.eventsUl.hidden = true;
    this.eventsEl.append(this.eventsEmpty, this.eventsUl);

    this.body.append(
      this.factsEl, this.lineEl,
      this.peersHeading, this.peersSlot,
      this.eventsHeading, this.eventsEl,
    );
    this.el.append(this.head, this.body);

    const flip = () => {
      const next = !this.body.hidden;
      this.body.hidden = next;
      this.toggle.setAttribute("aria-expanded", String(!next));
      if (!next) this.place();
    };
    this.head.onclick = flip;  // anywhere on the header
    this.toggle.onclick = e => { e.stopPropagation(); flip(); };
    this.eventsEl.onscroll = () => {
      this.savedTop = this.eventsEl.scrollTop;
      this.atBottom = this.eventsEl.scrollTop + this.eventsEl.clientHeight >=
        this.eventsEl.scrollHeight - 4;
    };
  }

  resetSession() {
    this.seen = {};
    this.gone = {};
    this.listed = [];
    this.peerRows.clear();
    this.peersTbody.replaceChildren();
    this.peersSlot.scrollTop = 0;
    this.eventsUl.replaceChildren();
    this.eventsUl.hidden = true;
    this.eventsEmpty.hidden = false;
    this.atBottom = true;
    this.savedTop = 0;
    this.needsPlace = false;
    this.lastSeq = -1;
  }

  update(c, isOld) {
    this.isOld = isOld;
    if (this.opened !== c.opened) {
      this.opened = c.opened;
      this.resetSession();
    }
    this.closed = c.closed;
    const live = !c.closed;
    const state = c.closed ? "closed" : c.state;

    // header: name, id buttons, state badge, fold
    if (c.name !== this.rawName) {
      this.rawName = c.name;
      setText(this.titleEl, wholeArrows(c.name));
      setAttr(this.eventsEl, "aria-label", T("eventsOf", c.name));
    }
    const ids = c.ids || [c.id];
    const idsKey = ids.join(",");
    if (idsKey !== this.idsKey) {
      this.idsKey = idsKey;
      for (const b of this.idButtons) { clearTimeout(b._copyTimer); b.remove(); }
      this.idButtons = ids.map(cid => {
        const b = el("button", "id", cid.slice(0, 8));
        b.type = "button";
        b._cid = cid;
        b._kind = cid === c.infohash ? "copyIh" : "copyId";
        b.title = T(b._kind, cid);
        b.setAttribute("aria-label", T(b._kind + "Label", cid));
        b.onclick = e => { e.stopPropagation(); copyText(cid, b, cid.slice(0, 8)); };
        this.head.insertBefore(b, this.badge);
        return b;
      });
    }
    if (state !== this.state) {
      this.state = state;
      setClass(this.badge, "badge " + state);
      this.badgeSvg.innerHTML = SHAPE[state] || "";
      setText(this.badgeText, T(state));
    }
    // folded: as you left it while it stays open (or closed), else once closed
    const foldKey = c.opened + ":" + (c.closed ? 1 : 0);
    if (foldKey !== this.foldKey) {
      this.foldKey = foldKey;
      this.body.hidden = !live;
      setAttr(this.toggle, "aria-expanded", String(live));
    }

    // facts: a closed one keeps its last figures, greyed out; a dash if it never
    // had any
    const has = c.state != null;
    setClass(this.factsEl, live ? "facts" : "facts old");
    const secondKey = live ? "viewers" : "closed";
    if (this.facts[1].key !== secondKey) {
      this.facts[1].key = secondKey;
      setText(this.facts[1].labelEl, T(secondKey));
    }
    const vals = [
      clock(c.opened),
      live ? fmt(c.viewers ?? 0, 0) : clock(c.closed),
      has ? unit(kb(c.down), 0, "KB/s") : DASH,
      has ? unit(kb(c.up), 0, "KB/s") : DASH,
      has ? unit(c.got / 1e6, 1, "MB") : DASH,
      has ? unit(c.sent / 1e6, 1, "MB") : DASH,
      has ? unit(c.pace, 2, "s") : DASH,
      has ? unit(c.declared_pace, 2, "s") : DASH,
      has ? fmt(c.peers.length, 0) : DASH,
      has ? fmt(c.connecting, 0) : DASH,
      has ? fmt(c.known, 0) : DASH,
      has ? fmt(c.repeats ?? 0, 0) : DASH,
      has ? fmt(c.remux_repeats ?? 0, 0) : DASH,
      has ? unit(c.repeat_secs ?? 0, 0, "s") : DASH,
      has ? unit(c.behind_live, 0, "s") : DASH,
      has ? ago(c.video_age) : DASH,
    ];
    for (let i = 0; i < vals.length; i++) setText(this.facts[i].valueEl, vals[i]);

    // always there, at least two lines: a stall or an end doesn't push the rest
    this.lineState = {
      live,
      end: c.end || null,
      stallFor: c.stall ? c.stall.for : null,
      stallCause: c.stall ? c.stall.cause : null,
      held: c.held || null,
    };
    this.renderLine();

    // each peer keeps its row; rows only move when their order changes
    const peers = live ? this.computePeers(c.peers || []) : [];
    if (!peers.length) {
      setText(this.peersEmpty, live ? T("noPeer") : DASH);
      this.peersEmpty.hidden = false;
      this.peersTable.hidden = true;
      if (this.peerRows.size) {
        this.peerRows.clear();
        this.peersTbody.replaceChildren();
      }
    } else {
      this.peersEmpty.hidden = true;
      this.peersTable.hidden = false;
      const keep = new Set();
      for (const p of peers) keep.add(p.addr);
      for (const [addr, row] of this.peerRows) {
        if (!keep.has(addr)) {
          row.tr.remove();
          this.peerRows.delete(addr);
        }
      }
      for (let i = 0; i < peers.length; i++) {
        const p = peers[i];
        let row = this.peerRows.get(p.addr);
        if (!row) {
          row = new PeerRow(p.addr);
          this.peerRows.set(p.addr, row);
        }
        row.update(p);
        const at = this.peersTbody.children[i];
        if (at !== row.tr) this.peersTbody.insertBefore(row.tr, at || null);
      }
    }

    this.updateEvents(c.events, c.events_delta);
  }

  renderLine() {
    const s = this.lineState;
    if (!s) return;
    let text = s.live ? T("noStall") : "", bad = false;
    if (s.end) { text = s.end; bad = true; }
    else if (s.stallCause != null) {
      text = T("stopped") + " " + fmt(s.stallFor, 0) + " s: " + s.stallCause;
      bad = true;
    } else if (s.held) { text = T("notPlaying") + ": " + s.held; bad = true; }
    setClass(this.lineEl, bad ? "line bad" : "line");
    setText(this.lineEl, text);
  }

  // peers that left stay a while (gone_for s, by aceclient's clock), dimmed, at
  // their rank: you see who left. Ordered by total bytes received (descending),
  // with first-seen order as a stable tiebreaker so 0 MB peers never jump around
  computePeers(list) {
    const here = Object.fromEntries(list.map(p => [p.addr, p]));
    const was = this.seen, g = this.gone;
    for (const a in was) if (!(a in here) && !(a in g)) g[a] = {p: was[a], left: serverNow};
    for (const a in g) if (a in here || serverNow - g[a].left > goneFor) delete g[a];
    this.seen = here;
    const order = this.listed.filter(a => a in here || a in g);
    for (const p of list) if (!order.includes(p.addr)) order.push(p.addr);
    this.listed = order;
    const rank = Object.fromEntries(order.map((a, i) => [a, i]));
    return order
      .map(a => a in here ? here[a] : {...g[a].p, gone: serverNow - g[a].left})
      .sort((a, b) => (b.got - a.got) || (rank[a.addr] - rank[b.addr]));
  }

  appendEvent(e) {
    const li = el("li", e.level);
    const at = el("time", "", clock(e.at));
    at.dateTime = new Date(e.at * 1000).toISOString();
    li.append(at, e.text);
    this.eventsUl.append(li);
    this.lastSeq = e.seq;
  }

  // delta: only the lines since the last answer; if not, all it keeps, and the
  // ones shown are too old to continue from unless the two overlap
  updateEvents(list, delta) {
    if (!delta && !(list.length && list[0].seq <= this.lastSeq)) {
      this.eventsUl.replaceChildren();
      this.lastSeq = -1;
    }
    for (const e of list) {
      if (e.seq <= this.lastSeq) continue;
      this.appendEvent(e);
      this.needsPlace = true;
    }
    while (this.eventsUl.childElementCount > MAX_EVENTS) this.eventsUl.firstChild.remove();
    this.eventsUl.hidden = !this.eventsUl.childElementCount;
    this.eventsEmpty.hidden = !this.eventsUl.hidden;
  }

  place() {  // once in the page, where it has sizes
    if (this.body.hidden) return;
    this.eventsEl.scrollTop = this.atBottom ? this.eventsEl.scrollHeight : this.savedTop;
  }

  setLang() {
    syncBothLang(this.el);  // it may be out of the page (closed before it was loaded)
    for (const b of this.idButtons) {
      b.title = T(b._kind, b._cid);
      b.setAttribute("aria-label", T(b._kind + "Label", b._cid));
    }
    if (this.state) setText(this.badgeText, T(this.state));
    for (const f of this.facts) setText(f.labelEl, T(f.key));
    this.renderLine();
    setText(this.peersHeading, T("peers"));
    setText(this.peersEmpty, this.closed ? DASH : T("noPeer"));
    for (const row of this.peerRows.values()) row.setLang();
    setText(this.eventsHeading, T("events"));
    setText(this.eventsEmpty, T("noneYet"));
    setAttr(this.eventsEl, "aria-label", T("eventsOf", this.rawName));
  }

  destroy() {
    for (const b of this.idButtons) clearTimeout(b._copyTimer);
    this.el.remove();
  }
}

// persistent page-level elements
const root = $("channels");
const emptyEl = root.querySelector(".empty");
const earlierBtn = el("button", "earlier");
earlierBtn.type = "button";
earlierBtn.onclick = () => { earlier = !earlier; syncChannelList(); };

const cards = new Map();  // content id -> CardView
let channelOrder = [];    // content ids, in the order they are shown
// a (re)load starts clean: channels closed before it are left out, unless asked
// for (aceclient's clock: the page's may differ)
let since = null, earlier = false, shown = null;
let openCount = 0, stalledCount = 0, oldCount = 0;

function updateTitle() {
  if (!shown) return;
  document.title = "aceclient · " + T("open", openCount) +
    (stalledCount ? " · " + T("stalledN", stalledCount) : "");
}

function syncChannelList() {
  const visible = [];
  for (const id of channelOrder) {
    const cv = cards.get(id);
    if (cv && (earlier || !cv.isOld)) visible.push(cv.el);
  }
  const desired = visible.length ? visible : [emptyEl];
  setText(emptyEl, T("noChannels"));
  if (oldCount) {
    setText(earlierBtn, earlier ? T("hideEarlier") : T("showEarlier", oldCount));
    desired.push(earlierBtn);
  }
  const desiredSet = new Set(desired);
  for (const child of [...root.children])
    if (!desiredSet.has(child)) child.remove();
  let moved = false;
  desired.forEach((e, i) => {
    if (root.children[i] === e) return;
    root.insertBefore(e, root.children[i] || null);
    moved = true;
  });
  // moving a card loses its log's scroll
  if (moved) for (const cv of cards.values()) cv.place();
}

function render(s) {
  if (since === null) since = s.now;
  serverNow = s.now;
  goneFor = s.gone_for;

  const allIds = new Set();
  channelOrder = [];
  openCount = 0;
  stalledCount = 0;
  oldCount = 0;
  for (const c of s.channels) {
    allIds.add(c.id);
    channelOrder.push(c.id);
    const isOld = Boolean(c.closed && c.closed < since);
    if (isOld) oldCount++;
    if (!c.closed) {
      openCount++;
      if (c.state === "stalled") stalledCount++;
    }
    let cv = cards.get(c.id);
    if (!cv) {
      cv = new CardView(c.id);
      cards.set(c.id, cv);
    }
    cv.update(c, isOld);
  }
  for (const [id, cv] of cards) {
    if (!allIds.has(id)) {
      cv.destroy();
      cards.delete(id);
    }
  }
  syncChannelList();
  for (const cv of cards.values()) {
    if (cv.needsPlace) {
      cv.needsPlace = false;
      cv.place();
    }
  }
  shown = {now: s.now};
  updateTitle();
}

initShell({onLang: () => {
  if (!shown) return setText(emptyEl, T("loading"));
  for (const cv of cards.values()) cv.setLang();
  syncChannelList();
  updateTitle();
}});
setText(emptyEl, T("loading"));

let boot = null, seq = null;  // the last answer's: the next one brings what came after
poll({
  url: () => "status.json" + (boot ? `?after=${seq}&boot=${boot}` : ""),
  render: s => { render(s); ({boot, seq} = s); },
  failed: () => { boot = null; },
  hidden: 15,  // only so its title still says what is stalled
});
