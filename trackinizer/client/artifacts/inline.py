"""Fold a built site into one self-contained HTML page.

A Trackinizer HTML Artifact is one stored HTML string, and the browser asks
for its subresources from a sandboxed (opaque-origin) page that carries no
session cookie, so a site cannot fetch its own files. Every local file the
page references is therefore inlined: a ``<script src>`` becomes an inline
script, a stylesheet ``<link>`` an inline ``<style>``, and any other local
``src``/``href``/``poster`` or CSS ``url()`` a ``data:`` URI. Remote URLs,
fragments, and ``data:`` URIs are left as written.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, override
from urllib.parse import unquote, urlsplit

import base64
import html
import mimetypes
import re


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


class InlineError(ValueError):
    """The site cannot be folded into one page."""


def inline_site(
    page: str,
    *,
    files: Mapping[str, Path],
    max_bytes: int = 30_000_000,
) -> str:
    """Return ``page`` with every referenced published file inlined.

    Args:
      page: The page's HTML.
      files: Each supporting file's published path (as the page references
        it) mapped to the file on disk.
      max_bytes: Largest inlined page, in UTF-8 bytes; the server's limit.

    Returns:
      document: The page with no local references left.

    Raises:
      InlineError: A reference names no published file, a published file is
        never referenced, or the result exceeds ``max_bytes``.

    """
    published = {_normalize(path): source for path, source in files.items()}
    used: set[str] = set()
    document = _Inliner(published=published, used=used).rewrite(page)
    if unused := sorted(set(published) - used):
        raise InlineError(
            f"Published files the page never references: {', '.join(unused)}. "
            "Code-split chunks are named only by JavaScript, so build the site "
            "as one bundle (Vite: build.rollupOptions.output.inlineDynamicImports "
            "and a large build.assetsInlineLimit).",
        )
    size = len(document.encode())
    if size > max_bytes:
        raise InlineError(
            f"The inlined page is {size} bytes, over the {max_bytes}-byte limit.",
        )
    return document


class _Inliner(HTMLParser):
    """Copy markup through, rewriting the tags that reference local files."""

    def __init__(self, *, published: dict[str, Path], used: set[str]) -> None:
        super().__init__()
        self._published = published
        self._used = used
        self._out: list[str] = []
        self._inlined_script: list[str] = []

    def rewrite(self, page: str) -> str:
        """Return ``page`` rewritten."""
        self.feed(page)
        self.close()
        return "".join(self._out)

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Inline a script or stylesheet, or rewrite a tag's local URLs."""
        values = dict(attrs)
        source = values.get("src") or ""
        if tag == "script" and self._is_local(source):
            kept = [(k, v) for k, v in attrs if k not in {"src", "crossorigin"}]
            body = self._read(source).decode()
            self._out.append(f"<script{_attrs(kept)}>{_escape(body, 'script')}")
            # Whatever the source tag held between <script src> and </script>
            # is dropped: the browser never runs it.
            self._inlined_script.append(tag)
            return
        href = values.get("href") or ""
        rel = (values.get("rel") or "").lower().split()
        if tag == "link" and "stylesheet" in rel and self._is_local(href):
            css = self._css(
                self._read(href).decode(),
                directory=PurePosixPath(_normalize(href)).parent,
            )
            self._out.append(f"<style>{_escape(css, 'style')}</style>")
            return
        rewritten = [(k, self._rewrite_attr(k, v)) for k, v in attrs]
        # An untouched tag is copied exactly as written, quotes and all.
        self._out.append(
            f"<{tag}{_attrs(rewritten)}>"
            if rewritten != attrs
            else self.get_starttag_text() or "",
        )

    @override
    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Rewrite ``<tag/>`` without the end tag the base class would add."""
        self.handle_starttag(tag, attrs)

    @override
    def handle_endtag(self, tag: str) -> None:
        """Copy an end tag; an inlined script ends where its tag did."""
        if tag == "script":
            self._inlined_script.clear()
        self._out.append(f"</{tag}>")

    @override
    def handle_data(self, data: str) -> None:
        """Copy text, rewriting ``url()`` inside an inline ``<style>``."""
        if self._inlined_script:
            return
        if self.cdata_elem == "style":
            data = self._css(data, directory=PurePosixPath())
        elif self.cdata_elem not in self.CDATA_CONTENT_ELEMENTS:
            # The parser decoded character references in text, ``<title>``,
            # and ``<textarea>``, so re-escape them, or ``&lt;script&gt;``
            # would become a live tag. Raw text (scripts, styles) is literal.
            data = html.escape(data, quote=False)
        self._out.append(data)

    @override
    def handle_comment(self, data: str) -> None:
        """Copy a comment."""
        self._out.append(f"<!--{data}-->")

    @override
    def handle_decl(self, decl: str) -> None:
        """Copy a declaration such as the doctype."""
        self._out.append(f"<!{decl}>")

    @override
    def handle_pi(self, data: str) -> None:
        """Copy a processing instruction."""
        self._out.append(f"<?{data}>")

    @override
    def unknown_decl(self, data: str) -> None:
        """Copy a CDATA section, which the parser hands over without its ``]]>``."""
        self._out.append(f"<![{data}]]>")

    def _rewrite_attr(self, name: str, value: str | None) -> str | None:
        """Inline a local URL attribute, or the ``url()``s of a ``style``."""
        if value is None:
            return value
        if name in {"src", "href", "poster"} and self._is_local(value):
            return self._data_uri(value)
        if name == "style":
            return self._css(value, directory=PurePosixPath())
        return value

    def _css(self, css: str, *, directory: PurePosixPath) -> str:
        """Replace each local ``url()`` in ``css``, relative to ``directory``, inline."""
        return re.sub(
            r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""",
            lambda match: self._css_url(match, directory),
            css,
        )

    def _css_url(self, match: re.Match[str], directory: PurePosixPath) -> str:
        """Return one ``url()`` with a local target replaced by its data."""
        url = match.group(2)
        if not self._is_local(url):
            return match.group(0)
        return f"url({self._data_uri((directory / url).as_posix())})"

    def _data_uri(self, url: str) -> str:
        """Return the published file at ``url`` as a ``data:`` URI."""
        path = _normalize(url)
        media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        encoded = base64.b64encode(self._read(url)).decode()
        return f"data:{media_type};base64,{encoded}"

    def _read(self, url: str) -> bytes:
        """Return the bytes of the published file ``url`` names."""
        path = _normalize(url)
        source = self._published.get(path)
        if source is None:
            raise InlineError(
                f"The page references {path!r}, which is not among the published "
                "files. Write it into the page: an image as a data: URI or inline "
                "SVG, a script or stylesheet inside its tag.",
            )
        self._used.add(path)
        return source.read_bytes()

    def _is_local(self, url: str) -> bool:
        """Return whether ``url`` names a file of the site, not a remote one."""
        parts = urlsplit(url.strip())
        return not (parts.scheme or parts.netloc) and bool(parts.path)


def _normalize(url: str) -> str:
    """Return the published path a relative URL names."""
    path = PurePosixPath(unquote(urlsplit(url.strip()).path))
    parts = [part for part in path.parts if part not in {".", "/"}]
    if ".." in parts:
        raise InlineError(f"Reference {url!r} leaves the site's root.")
    return "/".join(parts)


def _attrs(attrs: list[tuple[str, str | None]]) -> str:
    """Render attributes, quoting each value."""
    return "".join(
        f" {name}" if value is None else f' {name}="{_quote(value)}"'
        for name, value in attrs
    )


def _quote(value: str) -> str:
    """Escape an attribute value for double quotes."""
    return value.replace("&", "&amp;").replace('"', "&quot;")


def _escape(text: str, tag: str) -> str:
    """Keep inlined text from closing its own ``<script>`` or ``<style>``."""
    return re.sub(rf"</({tag})", r"<\\/\1", text, flags=re.IGNORECASE)
