"""What the open channels are doing, for the /status page.

Each channel's tasks run with `current` set to its Record, so whatever they log
(the swarm, its peers, the output) is kept with that channel too, with no need
to tell one channel's lines from another's afterwards. The live figures come
from the swarm itself (Swarm.status)."""

import collections
import contextvars
import logging
import time

from .config import cfg

current = contextvars.ContextVar("channel", default=None)
records = {}  # content id -> Record: the open channels and the last closed ones


class Record:
    def __init__(self, t):
        self.cid, self.name = t.content_id, t.name.strip()
        self.opened, self.closed, self.end = time.time(), None, None
        self.events = collections.deque(maxlen=max(1, cfg.server.status_events))
        self.swarm = self.out = None  # set once they exist

    def close(self, end):
        self.closed, self.end = time.time(), end
        self.swarm = self.out = None  # their memory goes with them
        closed = sorted(
            (r for r in records.values() if r.closed), key=lambda r: r.closed
        )
        for r in closed[: max(0, len(closed) - cfg.server.status_closed)]:
            del records[r.cid]

    def view(self, now):
        d = {
            "id": self.cid,
            "name": self.name,
            "opened": self.opened,
            "closed": self.closed,
            "end": self.end,
            "events": [
                {"at": at, "level": level, "text": text}
                for at, level, text in self.events  # oldest first
            ],
        }
        if self.swarm:
            d |= self.swarm.status(now)
        if self.out:
            d["viewers"] = len(self.out.queues)
            d["repeating_for"] = round(self.out.repeating_for(now), 1)
        return d


def opened(t):
    """A channel opens: (its Record, a context for its tasks). What runs in that
    context, and the tasks started from it, log into the Record; whoever opened
    the channel (the HTTP server...) keeps its own context."""
    old = records.pop(t.content_id, None)
    record = records[t.content_id] = Record(t)
    if old:  # reopened: what happened last time is still worth seeing
        record.events.extend(old.events)
    context = contextvars.copy_context()
    context.run(current.set, record)
    return record, context


class Capture(logging.Handler):
    """Keeps each channel's log lines (info and up) with its Record."""

    for_status = True  # its level is not log.level (see config.apply)

    def emit(self, record):
        if (r := current.get()) is not None:
            r.events.append((record.created, record.levelname, record.getMessage()))


capture = Capture(logging.INFO)


def view():
    now = time.monotonic()
    # in a stable order: open ones as they were opened (a new one goes last),
    # then the closed ones, the latest first
    rs = sorted(
        records.values(),
        key=lambda r: (r.closed is not None, -r.closed if r.closed else r.opened),
    )
    return {"refresh": cfg.server.status_refresh, "channels": [r.view(now) for r in rs]}


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>aceclient status</title>
<style>
/* nothing moves when the data changes: fixed slots, fixed column widths, tabular
   figures, numbers right-aligned in a constant format, rows in a stable order */
:root { --bg: #fafafa; --fg: #1b1b1b; --muted: #6b6b6b; --card: #fff; --line: #e3e3e3;
  --ok: #1a7f37; --warn: #b26a00; --bad: #c62828; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #161616; --fg: #e8e8e8; --muted: #9a9a9a; --card: #202020;
    --line: #333; --ok: #4cc26b; --warn: #e3a33a; --bad: #ef6b6b; }
}
body { margin: 0; padding: 16px; background: var(--bg); color: var(--fg);
  font: 14px/1.4 system-ui, sans-serif; font-variant-numeric: tabular-nums; }
h1 { font-size: 18px; margin: 0 0 12px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  padding: 12px; margin-bottom: 12px; }
.head { display: flex; gap: 12px; align-items: baseline; min-width: 0; }
.name { font-weight: 600; font-size: 16px; flex: 1; min-width: 0;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mono, .id { font-family: ui-monospace, monospace; }
.id, .muted { color: var(--muted); font-size: 12px; }
.badge { flex: none; width: 5.5em; text-align: center; font-size: 12px;
  padding: 1px 0; border-radius: 10px; border: 1px solid; }
.playing { color: var(--ok); } .stalled { color: var(--bad); }
.starting, .closed { color: var(--muted); }
.facts { display: grid; grid-template-columns: repeat(auto-fill, minmax(6rem, 1fr));
  gap: 6px 12px; margin: 10px 0 6px; }
.fact span { display: block; font-size: 11px; color: var(--muted); }
.fact b { display: block; font-weight: 600; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }
.line { height: 2.8em; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2;
  -webkit-box-orient: vertical; color: var(--muted); }
.line.bad { color: var(--bad); }
h2 { font-size: 12px; font-weight: 500; color: var(--muted); margin: 8px 0 2px; }
.box { border: 1px solid var(--line); border-radius: 6px; overflow: auto; }
.peers { height: 9.6em; } .events { height: 16em; padding: 0 8px; }
table { border-collapse: collapse; font-size: 12px; table-layout: fixed; width: 100%;
  min-width: 46rem; }
th { position: sticky; top: 0; background: var(--card); color: var(--muted);
  font-weight: 500; }
td, th { padding: 2px 8px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  text-align: left; }
.num { text-align: right; }
ul { list-style: none; padding: 0; margin: 0; font-size: 12px; }
li { padding: 2px 0; border-top: 1px solid var(--line); overflow-wrap: anywhere; }
li:first-child { border-top: none; }
li .t { color: var(--muted); font-family: ui-monospace, monospace; margin-right: 6px; }
.WARNING { color: var(--warn); } .ERROR, .CRITICAL { color: var(--bad); }
</style>
</head>
<body>
<h1>aceclient</h1>
<div id="channels"><p class="muted">loading...</p></div>
<script>
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
};
const pad = n => String(n).padStart(2, "0");
const clock = s => {  // always HH:MM:SS: a 12 h clock changes width
  const d = new Date(s * 1000);
  return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
};
const DASH = "\\u2013";  // en dash
const num = (v, digits, unit) => v == null ? DASH : v.toFixed(digits) + (unit ? " " + unit : "");
const kb = b => num(b == null ? null : b / 1000, 0, "KB/s");
const mb = b => num(b / 1e6, 1, "MB");
// each channel's event box across refreshes: where it was scrolled to, and
// whether it was at the bottom (then it keeps following the newest events)
const scrolled = {};

function card(c) {
  const box = el("div", "card");
  const head = el("div", "head");
  const state = c.closed ? "closed" : c.state;
  const name = el("span", "name", c.name);
  name.title = c.name;
  head.append(name, el("span", "id", c.id.slice(0, 8)), el("span", "badge " + state, state));
  box.append(head);

  const facts = el("div", "facts");
  const fact = (k, v) => {
    const f = el("div", "fact");
    f.append(el("span", "", k), el("b", "", v));
    facts.append(f);
  };
  const live = !c.closed;
  fact("opened", clock(c.opened));
  fact(live ? "viewers" : "closed", live ? String(c.viewers ?? 0) : clock(c.closed));
  fact("behind live", live ? num(c.behind_live, 0, "s") : DASH);
  fact("down", live ? kb(c.down) : DASH);
  fact("up", live ? kb(c.up) : DASH);
  fact("pace", live ? num(c.pace, 2, "s") : DASH);
  fact("declared pace", live ? num(c.declared_pace, 2, "s") : DASH);
  fact("peers", live ? String(c.peers.length) : DASH);
  fact("connecting", live ? String(c.connecting) : DASH);
  fact("known", live ? String(c.known) : DASH);
  fact("repeating", live && c.repeating_for > 5 ? num(c.repeating_for, 0, "s") : DASH);
  box.append(facts);

  // always there, always the same height: a stall or an end doesn't push the rest
  let text = live ? "no stall" : "", bad = false;
  if (c.end) { text = c.end; bad = true; }
  else if (c.stall) { text = "stopped " + c.stall.for.toFixed(0) + " s: " + c.stall.cause; bad = true; }
  const line = el("div", "line" + (bad ? " bad" : ""), text);
  line.title = text;
  box.append(line);

  const cols = [["peer", "16rem"], ["", "9rem"], ["down", "6rem", 1], ["got", "6rem", 1],
                ["sent", "6rem", 1], ["pieces", "4.5rem", 1], ["pending", "4.5rem", 1]];
  const t = el("table");
  const cg = el("colgroup");
  for (const [, w] of cols) { const col = el("col"); col.style.width = w; cg.append(col); }
  const hr = el("tr");
  for (const [h, , n] of cols) hr.append(el("th", n ? "num" : "", h));
  t.append(cg, hr);
  for (const p of c.peers || []) {
    const r = el("tr");
    const tags = [p.emitter && "emitter", p.incoming && "incoming", p.choked && "choked",
                  p.lagging && "time shift"].filter(Boolean).join(", ");
    const cells = [p.addr, tags, kb(p.rate), mb(p.got), mb(p.sent), String(p.pieces), String(p.pending)];
    cells.forEach((v, i) => {
      const td = el("td", (cols[i][2] ? "num" : "") + (i === 0 ? " mono" : ""), v);
      td.title = v;
      r.append(td);
    });
    t.append(r);
  }
  const peers = el("div", "box peers");
  peers.append(t);
  box.append(el("h2", "", "peers"), peers);

  const ul = el("ul");
  for (const e of c.events) {
    const li = el("li", e.level);
    li.append(el("span", "t", clock(e.at)), e.text);
    ul.append(li);
  }
  const events = el("div", "box events");
  events.append(ul);
  events.onscroll = () => {
    scrolled[c.id] = {top: events.scrollTop,
      bottom: events.scrollTop + events.clientHeight >= events.scrollHeight - 4};
  };
  box.append(el("h2", "", "events"), events);
  box.events = events;
  return box;
}

function place(c, box) {  // once in the page, where it has sizes
  const e = box.events, was = scrolled[c.id];
  e.scrollTop = !was || was.bottom ? e.scrollHeight : was.top;
}

async function refresh() {
  let wait = 5;
  try {
    const r = await fetch("status.json", {cache: "no-store"});
    const s = await r.json();
    wait = s.refresh;
    const root = document.getElementById("channels");
    const boxes = s.channels.map(card);
    root.replaceChildren(...(boxes.length ? boxes : [el("p", "muted", "no channels open")]));
    s.channels.forEach((c, i) => place(c, boxes[i]));
  } catch (e) {
    document.getElementById("channels").replaceChildren(el("p", "line bad", "can't reach aceclient: " + e));
  }
  setTimeout(refresh, wait * 1000);
}
refresh();
</script>
</body>
</html>
"""
