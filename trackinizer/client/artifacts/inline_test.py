"""Tests for folding a built site into one self-contained HTML page."""

from __future__ import annotations

from typing import TYPE_CHECKING

import base64

import pytest

from trackinizer.client.artifacts.inline import InlineError, inline_site


if TYPE_CHECKING:
    from pathlib import Path


def _files(root: Path, paths: list[str]) -> dict[str, Path]:
    return {path: root / path for path in paths}


def _data_uri(media_type: str, data: bytes) -> str:
    return f"data:{media_type};base64,{base64.b64encode(data).decode()}"


def test_scripts_styles_and_assets_become_inline(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("run('</script>')")
    (tmp_path / "assets" / "app.css").write_text(
        "body{background:url(./bg.png)}</style>",
    )
    (tmp_path / "assets" / "bg.png").write_bytes(b"\x89PNG")
    (tmp_path / "logo.svg").write_text("<svg/>")
    (tmp_path / "clip.mp4").write_bytes(b"\x00mp4")
    page = (
        "<!doctype html><head>"
        '<link rel="stylesheet" href="./assets/app.css">'
        '<link rel="icon" href="logo.svg">'
        '<script type="module" crossorigin src="assets/app.js"></script>'
        "</head><body>"
        '<img src="logo.svg" alt="Logo">'
        '<video src="./clip.mp4" poster="logo.svg"></video>'
        '<a href="#/route">Hash link</a>'
        '<a href="https://example.com/x">Outside</a>'
        '<script src="https://cdnjs.cloudflare.com/lib.js"></script>'
        "</body>"
    )
    document = inline_site(
        page,
        files=_files(
            tmp_path,
            [
                "assets/app.js",
                "assets/app.css",
                "assets/bg.png",
                "logo.svg",
                "clip.mp4",
            ],
        ),
    )

    assert "<script type=\"module\">run('<\\/script>')</script>" in document
    bg = _data_uri("image/png", b"\x89PNG")
    assert f"<style>body{{background:url({bg})}}<\\/style></style>" in document
    svg = _data_uri("image/svg+xml", b"<svg/>")
    assert f'<link rel="icon" href="{svg}">' in document
    assert f'<img src="{svg}" alt="Logo">' in document
    mp4 = _data_uri("video/mp4", b"\x00mp4")
    assert f'<video src="{mp4}" poster="{svg}"></video>' in document
    assert '<a href="#/route">' in document
    assert '<a href="https://example.com/x">' in document
    assert '<script src="https://cdnjs.cloudflare.com/lib.js"></script>' in document
    assert "assets/" not in document


def test_inlined_page_keeps_markup_outside_references(tmp_path: Path) -> None:
    (tmp_path / "a.js").write_text("x()")
    page = "<title>T &amp; U</title><!-- c --><p data-x='1'>Hi</p><script src=a.js></script>"
    document = inline_site(page, files=_files(tmp_path, ["a.js"]))
    assert document == (
        "<title>T &amp; U</title><!-- c --><p data-x='1'>Hi</p><script>x()</script>"
    )


def test_escaped_text_stays_escaped_and_src_script_bodies_are_dropped(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.js").write_text("a()")
    page = (
        "<p>&lt;script&gt;x()&lt;/script&gt; &#60;b&#62; AT&amp;T</p>"
        "<textarea>&lt;/textarea&gt;</textarea>"
        '<script src="a.js">ignored()</script><script>if (a < b && c) {}</script>'
    )
    assert inline_site(page, files=_files(tmp_path, ["a.js"])) == (
        "<p>&lt;script&gt;x()&lt;/script&gt; &lt;b&gt; AT&amp;T</p>"
        "<textarea>&lt;/textarea&gt;</textarea>"
        "<script>a()</script><script>if (a < b && c) {}</script>"
    )


def test_self_closing_tags_and_inline_styles_are_rewritten(tmp_path: Path) -> None:
    (tmp_path / "a.css").write_text("p{color:red}")
    (tmp_path / "dot.png").write_bytes(b"d")
    (tmp_path / "bg.png").write_bytes(b"b")
    page = (
        '<link rel="stylesheet" href="a.css" />'
        '<img hidden src="dot.png"/><br/>'
        "<style>i{background:url('bg.png')}</style>"
        '<b style="background:url(&quot;bg.png&quot;)">x</b>'
    )
    document = inline_site(page, files=_files(tmp_path, ["a.css", "dot.png", "bg.png"]))
    dot = _data_uri("image/png", b"d")
    bg = _data_uri("image/png", b"b")
    assert document == (
        "<style>p{color:red}</style>"
        f'<img hidden src="{dot}"><br/>'
        f"<style>i{{background:url({bg})}}</style>"
        f'<b style="background:url({bg})">x</b>'
    )


def test_declarations_bare_attributes_and_remote_css_urls_are_copied(
    tmp_path: Path,
) -> None:
    page = (
        "<?xml-stylesheet href='a.css'?><svg><![CDATA[x<y]]></svg><input disabled>"
        "<style>i{background:url(https://example.com/bg.png)}</style>"
    )

    assert inline_site(page, files=_files(tmp_path, [])) == page


def test_a_reference_above_the_root_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InlineError, match=r"'\.\./secret\.png' leaves the site's root"):
        inline_site('<img src="../secret.png">', files=_files(tmp_path, []))


def test_unreferenced_file_is_refused_with_a_bundling_hint(tmp_path: Path) -> None:
    (tmp_path / "chunk.js").write_text("lazy()")
    with pytest.raises(
        InlineError,
        match=r"chunk\.js.*one bundle.*inlineDynamicImports",
    ):
        inline_site("<p>x</p>", files=_files(tmp_path, ["chunk.js"]))


def test_missing_local_reference_is_refused(tmp_path: Path) -> None:
    with pytest.raises(
        InlineError,
        match=r"missing\.js.*not among the published files.*data: URI or inline SVG",
    ):
        inline_site('<script src="missing.js"></script>', files=_files(tmp_path, []))


def test_oversized_page_is_refused_before_upload(tmp_path: Path) -> None:
    (tmp_path / "big.png").write_bytes(b"\x00" * 900)
    with pytest.raises(InlineError, match=r"over the 1000-byte limit"):
        inline_site(
            '<img src="big.png">',
            files=_files(tmp_path, ["big.png"]),
            max_bytes=1_000,
        )


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
