import pytest

from aceclient import web


@pytest.mark.parametrize("name", web.PAGES)
def test_a_page_is_one_document_with_all_it_needs(name):
    html = web.render(name)
    assert html.startswith("<!doctype html>") and html.endswith("</html>\n")
    assert "<title>aceclient</title>" in html
    assert f'const PAGE = "{name}";' in html
    for slot in ("PAGE", "BASE_CSS", "PAGE_CSS", "BASE_JS", "PAGE_JS"):
        assert f"/*{slot}*/" not in html
    assert "<!--BODY-->" not in html
    # nothing else to ask for, and one script of its own besides the <head>'s
    assert "<link" not in html and "src=" not in html
    assert html.count("<script>") == html.count("</script>") == 2


@pytest.mark.parametrize("name", web.PAGES)
def test_the_pages_share_their_look_and_header(name):
    html = web.render(name)
    assert ':root[data-theme="dark"]' in html and "scrollbar-gutter: stable" in html
    header = html[html.index("<header>") : html.index("</header>")]
    for page in web.PAGES:
        assert f'<a href="{page}" data-page="{page}"></a>' in header
    for part in ("announced", "updated", "lang", "theme"):
        assert f'id="{part}"' in header
    # drawn in the saved theme and language from the start
    assert html.index('localStorage.getItem("theme")') < html.index("<style>")


def test_each_page_has_only_its_own():
    live, stats = web.render("live"), web.render("stats")
    assert '<div id="channels">' in live and '"live.json"' in live
    for gone in ("totals", "history", "stats.json"):
        assert gone not in live
    assert "live.json" not in stats and '"stats.json"' in stats
    for part in ("summary", "peaks", "filter", "table", "more"):
        assert part in stats and f'id="{part}"' not in live
    assert '<input type="search" id="filter"' in stats


@pytest.mark.parametrize(
    "name", ["", "shell", "base", "../config", "status", "live.html"]
)
def test_an_unknown_page_is_an_error(name):
    with pytest.raises(ValueError):
        web.render(name)
