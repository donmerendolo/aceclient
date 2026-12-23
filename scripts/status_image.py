# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.63.0"]
# ///
"""Draws the /status images at the top of the READMEs, from the real page
(src/aceclient/web/) and invented data (docs/img/status.json), so they
follow every change to the page (and checks that switching its language moves
nothing):

    uv run scripts/status_image.py

The first time, Playwright needs its browser:
`uv run --with playwright==1.63.0 playwright install chromium`.

status.json holds the answers the page gets, in order, one per refresh: the
second one drops a peer, which the third shows as gone a few seconds ago. Every id and
address in it is made up (the addresses come from reserved ranges)."""

import importlib.util
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
# aceclient.web alone: importing aceclient would need its dependencies
spec = importlib.util.spec_from_file_location(
    "aceclient_web", ROOT / "src/aceclient/web/__init__.py"
)
web = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
PAGE = web.render("status")
DATA = (ROOT / "docs/img/status.json").read_text("utf-8")
# the channel's name in each image's language (the log stays in English, as it does)
NAMES = {"es": "Canal de ejemplo", "en": "Example channel"}
URL = "http://aceclient.invalid/status"  # never reached: every request is answered here
# the image's corners: concentric with the cards' (their 8px radius + main's 16px
# padding), so both curves run parallel; transparent outside them
RADIUS = 8 + 16


def draw(browser, lang, scheme):
    page = browser.new_page(
        viewport={"width": 1040, "height": 900},
        device_scale_factor=2,
        color_scheme=scheme,
        locale={"es": "es-ES", "en": "en-US"}[lang],
        timezone_id="Europe/Madrid",
    )
    snapshots = json.loads(DATA.replace(NAMES["es"], NAMES[lang]))
    answers = iter(snapshots)
    last = snapshots[-1]

    def status(route):
        route.fulfill(json=next(answers, last))

    page.route("**/status.json*", status)
    page.route(URL, lambda r: r.fulfill(body=PAGE, content_type="text/html"))
    # the page's clock at the time of the first answer, then one refresh per answer
    page.clock.install(time=snapshots[0]["now"])
    page.goto(URL)
    for i, snap in enumerate(snapshots):
        if i:
            page.clock.run_for(int(snap["refresh"] * 1000))
        # drawn before the next refresh: its fetch is not on the page's clock
        page.wait_for_function("now => shown && shown.now === now", arg=snap["now"])
    # as much room below the card as above it: the last card's gap goes
    page.add_style_tag(
        content="section:last-of-type { margin-bottom: 0; }"
        # no gutter kept for a scrollbar: main on whole pixels, no seam at its edge
        "html { scrollbar-gutter: auto; } html, body { background: transparent; }"
        f"main {{ background: var(--bg); border-radius: {RADIUS}px; }}"
    )
    out = ROOT / f"docs/img/status-{lang}-{scheme}.png"
    page.locator("main").screenshot(path=out, omit_background=True)
    # while here: switching language must not move a single cell or figure
    before = boxes(page)
    page.click("#lang")
    assert boxes(page) == before, "switching language moves things on /status"
    page.close()
    print(out.relative_to(ROOT))


def boxes(page):
    return page.eval_on_selector_all(
        "th, td, .fact, .badge, .nav a",
        "es => es.map(e => { const r = e.getBoundingClientRect();"
        " return [r.left, r.top, r.width, r.height]; })",
    )


with sync_playwright() as p:
    browser = p.chromium.launch()
    for lang in ("es", "en"):
        for scheme in ("light", "dark"):
            draw(browser, lang, scheme)
    browser.close()
