"""Turn a published page's source into the HTML document that gets served.

Mirrors the Claude Sites (Claude Code artifact) publish contract: the page is
``.html`` or ``.md``, must be valid UTF-8 (or UTF-16LE with its byte-order
mark) with no U+FFFD, is wrapped in a document skeleton when it lacks one,
and Markdown renders as a styled document page. Supporting files are served
as published, never wrapped.
"""

from __future__ import annotations

from html.parser import HTMLParser
from itertools import pairwise
from typing import override

import codecs
import html


class PageError(ValueError):
    """The page source cannot be published."""


def render_page(source: bytes, *, suffix: str, title: str) -> tuple[str, str]:
    """Return the served document for a page and the title it declares.

    Args:
      source: The page file's bytes.
      suffix: The page file's suffix, ``.html``, ``.htm``, or ``.md``.
      title: Fallback title for a page that declares none.

    Returns:
      document: The complete HTML document to serve as ``index.html``.
      title: The page's own ``<title>`` (or Markdown ``# heading``), else
        ``title``.

    Raises:
      PageError: The suffix is unsupported or the text does not decode.

    """
    text = _decode(source)
    if suffix == ".md":
        headings = (
            line[2:].strip() for line in text.splitlines() if line.startswith("# ")
        )
        title = next(headings, title)
        # The browser renders the Markdown with marked from cdnjs, which the
        # site CSP allows. A <textarea> holds the source verbatim: its content
        # is text, so escaped Markdown cannot open or close any tag.
        body = (
            '<main id="doc"></main>\n'
            f'<textarea id="source" hidden>{html.escape(text)}</textarea>\n'
        )
        # The site CSP allows scripts from cdnjs but stylesheets only from
        # Google Fonts, so the highlight.js theme is inline, not a CDN <link>.
        head = """<style>
:root { --bg: #fbfaf7; --fg: #1d1d1b; --muted: #6b6a66; --code-bg: #efede7;
  --accent: #2f5d8a; --kw: #8a3b8f; --str: #3f7a3a; --num: #a4562a; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --bg: #161614; --fg: #e8e6e1; --muted: #a09d96; --code-bg: #24231f;
  --accent: #8fb6de; --kw: #d49ad8; --str: #9ccc92; --num: #e0a070; } }
:root[data-theme="dark"] { --bg: #161614; --fg: #e8e6e1; --muted: #a09d96;
  --code-bg: #24231f; --accent: #8fb6de; --kw: #d49ad8; --str: #9ccc92; --num: #e0a070; }
body { background: var(--bg); color: var(--fg); margin: 0 auto; max-width: 46rem;
  padding: 2rem 16px 4rem; font: 16px/1.6 system-ui, sans-serif; }
a { color: var(--accent); }
pre, code { background: var(--code-bg); border-radius: 4px; font-size: 0.9em; }
pre { padding: 0.8rem 1rem; overflow-x: auto; } code { padding: 0.1em 0.3em; }
pre code { padding: 0; }
table { border-collapse: collapse; display: block; overflow-x: auto; }
th, td { border: 1px solid var(--muted); padding: 0.3rem 0.6rem; }
blockquote { color: var(--muted); border-left: 3px solid var(--muted); margin-left: 0;
  padding-left: 1rem; }
.hljs-keyword, .hljs-built_in { color: var(--kw); } .hljs-string { color: var(--str); }
.hljs-number, .hljs-literal { color: var(--num); } .hljs-comment { color: var(--muted); }
</style>
<script src="https://cdnjs.cloudflare.com/ajax/libs/marked/12.0.2/marked.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
<script>addEventListener("DOMContentLoaded", () => {
  const source = document.getElementById("source").value;
  document.getElementById("doc").innerHTML = marked.parse(source);
  window.hljs && hljs.highlightAll();
});</script>
"""
        return _skeleton(body, title=title, head=head), title
    if suffix not in {".html", ".htm"}:
        raise PageError(f"Page must be .html, .htm, or .md, not {suffix!r}.")
    outline = _Outline()
    outline.feed(text)
    events = outline.events
    declared = next(
        (
            b[1]
            for a, b in pairwise(events)
            if a == ("start", "title") and b[0] == "data"
        ),
        "",
    )
    title = html.unescape(declared).strip() or title
    significant = [
        (kind, value) for kind, value in events if kind != "data" or value.strip()
    ]
    if significant[:1] in ([("decl", "doctype")], [("start", "html")]):
        return text, title
    return _skeleton(text, title=title, head=""), title


class _Outline(HTMLParser):
    """Record a page's markup as ``(kind, value)`` events, in document order."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, str]] = []

    @override
    def handle_decl(self, decl: str) -> None:
        """Record a declaration such as ``<!doctype html>`` by its keyword."""
        self.events.append(("decl", decl.split(maxsplit=1)[0].lower()))

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record an opening tag; the parser lowercases its name."""
        del attrs
        self.events.append(("start", tag))

    @override
    def handle_data(self, data: str) -> None:
        """Record text between tags."""
        self.events.append(("data", data))


def _decode(source: bytes) -> str:
    """Decode page bytes, naming the line and column of any invalid text."""
    if source.startswith(codecs.BOM_UTF16_LE):
        text = codecs.utf_16_decode(source)[0]
    else:
        try:
            text = source.decode()
        except UnicodeDecodeError as error:
            text = source[: error.start].decode()
            raise PageError(
                f"Page is not valid UTF-8 at {_where(text, len(text))}.",
            ) from error
    bad = text.find("�")
    if bad >= 0:
        raise PageError(f"Page contains U+FFFD at {_where(text, bad)}.")
    return text


def _where(text: str, index: int) -> str:
    """Return ``line L, column C`` (1-based) of ``index`` in ``text``."""
    before = text[:index]
    return f"line {before.count(chr(10)) + 1}, column {index - before.rfind(chr(10))}"


def _skeleton(body: str, *, title: str, head: str) -> str:
    """Wrap a page fragment in a complete HTML document."""
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n{head}</head>\n<body>\n{body}</body>\n</html>\n"
    )
