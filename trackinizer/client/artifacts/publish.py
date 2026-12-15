"""Publish a page file as one HTML Artifact revision produced by an Issue.

The one path every publisher takes: the page is rendered (``page.py``), the files
it references are folded into it (``inline.py``), and the document is posted as a
revision. Each revision is a new Artifact; ``replaces`` names the one it supersedes.
Everything local is checked before the first request, so a page that cannot be
published sends nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import re
import uuid

from trackinizer.client.artifacts.inline import inline_site
from trackinizer.client.artifacts.page import render_page


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from trackinizer.client.client import ArtifactRevision, Client
    from trackinizer.wire.refs import Ref


def publish_page(
    client: Client,
    page: Path,
    *,
    issue: Ref,
    files: Mapping[str, Path],
    replaces: str = "",
    title: str = "",
    summary: str = "",
) -> ArtifactRevision:
    """Publish ``page`` as an HTML Artifact revision produced by ``issue``.

    Args:
      client: Trackinizer client, signed in as the publisher.
      page: The page file, ``.html``, ``.htm`` or ``.md``.
      issue: The Issue that produces the Artifact.
      files: Each file the page references, by the path it is referenced as, mapped
        to the file on disk; any other local reference is refused.
      replaces: The revision this one supersedes: its UUID, or any link holding it;
        empty starts a new Artifact.
      title: The title of a page that declares none; empty names it after the file.
      summary: One sentence shown above the page; empty repeats the title.

    Returns:
      revision: The Artifact and revision number the server stored.

    Raises:
      ValueError: The page cannot be published (``PageError``, ``InlineError``),
        ``replaces`` holds no single UUID, or ``issue`` names another kind of row.

    """
    document, title = render_page(
        page.read_bytes(),
        suffix=page.suffix.lower(),
        title=title or page.stem,
    )
    document = inline_site(document, files=files)
    previous_id = _artifact_id(replaces) if replaces else None
    kind, issue_id = client.resolve_id(issue)
    if kind != "Issue":
        raise ValueError(f"{issue} is a {kind}, not an Issue; publish under an Issue.")
    return client.publish_artifact_content(
        issue_id,
        title=title,
        summary=summary or title,
        html=document,
        previous_id=previous_id,
    )


def _artifact_id(text: str) -> uuid.UUID:
    """Return the Artifact UUID in a bare id or in a link."""
    found = [
        match.group(0)
        for match in re.finditer(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            text,
            flags=re.IGNORECASE,
        )
    ]
    if len(found) != 1:
        raise ValueError(f"{text!r} must hold exactly one Artifact UUID.")
    return uuid.UUID(found[0])
