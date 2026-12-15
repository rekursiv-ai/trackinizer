"""Tests for turning a page's source into its served document."""

from __future__ import annotations

import pytest

from trackinizer.client.artifacts.page import PageError, render_page


@pytest.mark.parametrize(
    "source",
    [
        "<!-- c -->\n<!DOCTYPE html><html><TITLE>\nDeploy &amp; Ops\n</TITLE></html>",
        "<HTML><head><title>Deploy &amp; Ops</title></head></HTML>",
    ],
)
def test_full_document_is_served_unchanged(source: str) -> None:
    document, title = render_page(source.encode(), suffix=".html", title="fallback")
    assert (document, title) == (source, "Deploy & Ops")


@pytest.mark.parametrize(
    "source",
    ["<h1>Hi</h1>", "Hi <!doctype html>", "<p>Hi</p><html></html>"],
)
def test_fragment_is_wrapped_in_skeleton_with_fallback_title(source: str) -> None:
    document, title = render_page(source.encode(), suffix=".htm", title="A <b>")
    assert title == "A <b>"
    assert document == (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>A &lt;b&gt;</title>\n</head>\n<body>\n{source}</body>\n</html>\n"
    )


def test_markdown_renders_styled_page_titled_by_heading() -> None:
    source = "# Plan\n\n| a |\n|---|\n| 1 |\n\n```py\nx = 1\n```\n"
    document, title = render_page(source.encode(), suffix=".md", title="fallback")
    assert title == "Plan"
    assert "<title>Plan</title>" in document
    assert (
        '<body>\n<main id="doc"></main>\n<textarea id="source" hidden># Plan\n'
        in document
    )
    assert "marked.parse(source)" in document
    assert "</title>\n<style>\n:root { --bg: #fbfaf7;" in document
    assert "hljs.highlightAll();\n});</script>\n</head>" in document


def test_markdown_source_cannot_break_out_of_its_textarea() -> None:
    document, _ = render_page(
        b"</textarea><script>x()</script>",
        suffix=".md",
        title="t",
    )
    assert "&lt;/textarea&gt;&lt;script&gt;x()" in document


def test_markdown_without_heading_keeps_fallback_title() -> None:
    _, title = render_page(b"Just text.", suffix=".md", title="notes")
    assert title == "notes"


def test_utf16_page_with_bom_decodes() -> None:
    source = "<title>é</title>".encode("utf-16")
    assert render_page(source, suffix=".html", title="")[1] == "é"


@pytest.mark.parametrize(
    ("source", "suffix", "message"),
    [
        (b"<p>\n ok \xff</p>", ".html", "not valid UTF-8 at line 2, column 5"),
        ("<p>�</p>".encode(), ".html", "U\\+FFFD at line 1, column 4"),
        ("\ufffd<p>".encode(), ".html", "U\\+FFFD at line 1, column 1"),
        ("a\ufffd\nb\ufffd".encode(), ".html", "U\\+FFFD at line 1, column 2"),
        ("\n\ufffd".encode(), ".html", "U\\+FFFD at line 2, column 1"),
        ("a\nb\n\ufffd".encode(), ".html", "U\\+FFFD at line 3, column 1"),
        (b"page", ".txt", "must be .html, .htm, or .md, not '.txt'"),
        (b"page", "", "must be .html, .htm, or .md, not ''"),
    ],
)
def test_rejects_bad_pages(source: bytes, suffix: str, message: str) -> None:
    with pytest.raises(PageError, match=message):
        render_page(source, suffix=suffix, title="")


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
