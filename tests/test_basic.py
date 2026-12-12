"""Test rapidi (nessuna rete): python -m pytest -q"""
from core.captions import format_caption
from core.i18n import languages, normalize, t
from core.platforms import BY_KEY, detect


def test_detect():
    assert detect("https://vm.tiktok.com/abc").key == "tiktok"
    assert detect("https://x.com/a/status/1").key == "x"
    assert detect("https://pin.it/abc").key == "pinterest"
    assert detect("https://www.youtube.com/shorts/abc").key == "youtube"
    assert detect("https://www.netflix.com/title/1") is None


def test_caption_html_safe():
    out = format_caption("a_b *c* <x> @user #tag", BY_KEY["tiktok"])
    assert "&lt;x&gt;" in out and 'href="https://www.tiktok.com/@user"' in out and "#" not in out


def test_i18n_complete():
    keys = set(t.__globals__["_catalog"]()["en"]["bot"])
    for code, _, _ in languages():
        assert keys <= set(t.__globals__["_catalog"]()[code]["bot"]), code
    assert normalize("pt-br") == "pt"
