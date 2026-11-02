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
    rs = sorted(records.values(), key=lambda r: (r.closed is not None, -r.opened))
    return {"refresh": cfg.server.status_refresh, "channels": [r.view(now) for r in rs]}


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>aceclient status</title>
<style>
:root { --bg: #fafafa; --fg: #1b1b1b; --muted: #6b6b6b; --card: #fff; --line: #e3e3e3;
  --ok: #1a7f37; --warn: #b26a00; --bad: #c62828; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #161616; --fg: #e8e8e8; --muted: #9a9a9a; --card: #202020;
    --line: #333; --ok: #4cc26b; --warn: #e3a33a; --bad: #ef6b6b; }
}
body { margin: 0; padding: 16px; background: var(--bg); color: var(--fg);
  font: 14px/1.4 system-ui, sans-serif; }
h1 { font-size: 18px; margin: 0 0 12px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  padding: 12px; margin-bottom: 12px; }
.head { display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: baseline; }
.name { font-weight: 600; font-size: 16px; overflow-wrap: anywhere; }
.id, .muted { color: var(--muted); font-family: ui-monospace, monospace; font-size: 12px; }
.badge { font-size: 12px; padding: 1px 8px; border-radius: 10px; border: 1px solid; }
.playing { color: var(--ok); } .stalled { color: var(--bad); }
.starting, .closed { color: var(--muted); }
.facts { display: flex; flex-wrap: wrap; gap: 4px 16px; margin: 8px 0; }
.facts b { font-weight: 600; }
.cause { color: var(--bad); margin: 4px 0; }
h2 { font-size: 12px; font-weight: 500; color: var(--muted); margin: 10px 0 2px; }
.scroll { overflow-x: auto; }
.events { max-height: 16em; overflow-y: auto; border: 1px solid var(--line);
  border-radius: 6px; padding: 0 8px; }
table { border-collapse: collapse; font-size: 12px; width: 100%; }
td, th { text-align: left; padding: 2px 8px 2px 0; white-space: nowrap; }
th { color: var(--muted); font-weight: 500; }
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
const clock = s => new Date(s * 1000).toLocaleTimeString();
const kb = b => b == null ? "-" : (b / 1000).toFixed(0) + " KB/s";
// each channel's event box across refreshes: where it was scrolled to, and
// whether it was at the bottom (then it keeps following the newest events)
const scrolled = {};

function card(c) {
  const box = el("div", "card");
  const head = el("div", "head");
  const state = c.closed ? "closed" : c.state;
  head.append(el("span", "name", c.name), el("span", "id", c.id.slice(0, 8)),
              el("span", "badge " + state, state));
  box.append(head);
  const facts = el("div", "facts");
  const fact = (k, v) => { const s = el("span"); s.append(el("b", "", k + " "), v); facts.append(s); };
  if (c.closed) {
    fact("opened", clock(c.opened)); fact("closed", clock(c.closed));
  } else {
    fact("since", clock(c.opened));
    fact("viewers", String(c.viewers ?? 0));
    if (c.behind_live != null) fact("behind live", c.behind_live.toFixed(0) + " s");
    fact("down", kb(c.down)); fact("up", kb(c.up));
    if (c.pace) fact("pace", c.pace.toFixed(2) + " s/piece" +
      (c.declared_pace ? " (declared " + c.declared_pace.toFixed(2) + ")" : ""));
    fact("peers", c.peers.length + " (" + c.connecting + " connecting, " + c.known + " known)");
    if (c.repeating_for > 5) fact("repeating", c.repeating_for.toFixed(0) + " s");
  }
  box.append(facts);
  if (c.end) box.append(el("div", "cause", c.end));
  if (c.stall) box.append(el("div", "cause",
    "stopped " + c.stall.for.toFixed(0) + " s: " + c.stall.cause));
  if (c.peers && c.peers.length) {
    const t = el("table");
    const hr = el("tr");
    for (const h of ["peer", "", "down", "got", "sent", "pieces", "pending"]) hr.append(el("th", "", h));
    t.append(hr);
    for (const p of c.peers) {
      const r = el("tr");
      const tags = [p.emitter && "emitter", p.incoming && "incoming", p.choked && "choked",
                    p.lagging && "time shift"].filter(Boolean).join(", ");
      for (const v of [p.addr, tags, kb(p.rate), (p.got / 1e6).toFixed(1) + " MB",
                       (p.sent / 1e6).toFixed(1) + " MB", String(p.pieces), String(p.pending)])
        r.append(el("td", "", v));
      t.append(r);
    }
    const s = el("div", "scroll"); s.append(t);
    box.append(el("h2", "", "peers"), s);
  }
  const ul = el("ul");
  for (const e of c.events) {
    const li = el("li", e.level);
    li.append(el("span", "t", clock(e.at)), e.text);
    ul.append(li);
  }
  const events = el("div", "events");
  events.append(ul);
  events.onscroll = () => {
    scrolled[c.id] = {top: events.scrollTop,
      bottom: events.scrollTop + events.clientHeight >= events.scrollHeight - 4};
  };
  box.append(el("h2", "", "events (" + c.events.length + ")"), events);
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
    document.getElementById("channels").replaceChildren(el("p", "cause", "can't reach aceclient: " + e));
  }
  setTimeout(refresh, wait * 1000);
}
refresh();
</script>
</body>
</html>
"""
