"""What the server adds to an HTML Artifact page: the app's scrollbar, and the script that lets a canvas take a picture."""

from __future__ import annotations

from pathlib import Path
from typing import Final

import re


_CWD: Final[Path] = Path(__file__).resolve().parent

__all__ = ["with_capture_script", "with_scrollbar_style"]


_SCRIPT: Final = _CWD / "assets" / "artifact_capture.js"
_BODY_END: Final = re.compile(r"</body\s*>(?![\s\S]*</body\s*>)", re.IGNORECASE)
# The page scrolls inside the app's pane, beside the pane's own scrollbar: a thin
# grey thumb on no track, as the app draws its own (src/styles.css), legible on a
# light page or a dark one. A layer loses to every unlayered rule, whatever its
# selector or place, so a page that styles its own scrollbar keeps it.
_SCROLLBAR_STYLE: Final = (
    "<style>@layer trax-artifact{:root{scrollbar-width:thin;"
    "scrollbar-color:rgb(128 128 128/.5) transparent}}</style>"
)


def with_scrollbar_style(html: str) -> str:
    """Return ``html`` with the app's scrollbar as the page's default.

    Without it the page scrolls on the browser's default bar, thick and light
    even on a dark page, beside the pane's thin one.

    Args:
      html: The page as its author published it.

    Returns:
      page: The page with the style added before its closing body tag.

    """
    return _before_body_end(html, _SCROLLBAR_STYLE)


def with_capture_script(html: str) -> str:
    """Return ``html`` with the capture script added, as the last thing in the body.

    The script is inline and has no nonce: the Artifact policy allows inline
    scripts, and a nonce would make browsers ignore that allowance for the page's
    own scripts. The document type is never touched, so the page keeps its mode.

    Args:
      html: The page as its author published it.

    Returns:
      page: The page that is served.

    """
    return _before_body_end(html, f"<script>{_SCRIPT.read_text()}</script>")


def _before_body_end(html: str, added: str) -> str:
    """Put ``added`` just before the last closing body tag, or at the end with none."""
    found = _BODY_END.search(html)
    if found is None:
        return html + added
    return html[: found.start()] + added + html[found.start() :]
