"""The web pages, /status and /stats: each is one HTML document with its CSS and
JS inside, put together here from the shell and base files both share and its own.
One request per page: nothing else to serve, nothing older left in a cache after
an upgrade, and it works behind any proxy's sub-path.

Only the standard library here: scripts/status_image.py loads this file alone."""

import functools
from importlib import resources

PAGES = ("status", "stats")


@functools.cache
def render(name):
    """The whole page `name`, one of PAGES."""
    if name not in PAGES:
        raise ValueError(f"no page {name!r}")
    here = resources.files(__package__)
    page = here.joinpath("shell.html").read_text("utf-8")
    for slot, file in (
        ("/*BASE_CSS*/", "base.css"),
        ("/*PAGE_CSS*/", f"{name}.css"),
        ("<!--BODY-->", f"{name}.html"),
        ("/*BASE_JS*/", "base.js"),
        ("/*PAGE_JS*/", f"{name}.js"),
    ):
        page = page.replace(slot, here.joinpath(file).read_text("utf-8").strip())
    return page.replace("/*PAGE*/", name)
