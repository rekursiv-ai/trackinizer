"""Publishing a page file as an HTML Artifact: what reaches the server, and when not."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import uuid

from treekle import json_loads

import httpx2
import pytest

from trackinizer.client.artifacts.inline import InlineError
from trackinizer.client.artifacts.page import PageError
from trackinizer.client.artifacts.publish import publish_page
from trackinizer.client.client import ArtifactRevision, Client
from trackinizer.client.errors import ClientError
from trackinizer.wire.refs import SeqRef, UuidRef


if TYPE_CHECKING:
    from pathlib import Path


_ISSUE: Final = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
_ARTIFACT: Final = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")
_PREVIOUS: Final = uuid.UUID("cccccccc-0000-0000-0000-000000000003")
_BELIEF: Final = uuid.UUID("dddddddd-0000-0000-0000-000000000004")


class _Server:
    """Answers an Issue and a Belief lookup and a publish; records each request."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answers = {
            "/api/inquiries/Issue/7": {"id": str(_ISSUE), "kind": "Issue"},
            "/api/inquiries/Belief/3": {"id": str(_BELIEF), "kind": "Belief"},
            f"/api/web/lookup/{_BELIEF}": {"id": str(_BELIEF), "kind": "Belief"},
            "/api/artifacts/content": {"artifact_id": str(_ARTIFACT), "revision": 2},
        }
        if (answer := answers.get(request.url.path)) is None:
            return httpx2.Response(404, json={"detail": "Not found"})
        return httpx2.Response(201, json=answer)

    def posted(self) -> list[dict[str, object]]:
        """Return each publish request's body."""
        return [
            json_loads(request.content, dict[str, object])
            for request in self.requests
            if request.url.path == "/api/artifacts/content"
        ]


@pytest.fixture
def server() -> _Server:
    return _Server()


@pytest.fixture
def client(server: _Server) -> Client:
    return Client(
        "https://trax.example",
        api_key="trax__key",
        transport=httpx2.MockTransport(server),
    )


def test_a_page_is_posted_under_its_issue_titled_by_its_own_title(
    client: Client,
    server: _Server,
    tmp_path: Path,
) -> None:
    page = tmp_path / "report.html"
    page.write_text("<!doctype html><title>Loss curves</title><p>Down.</p>")

    revision = publish_page(
        client,
        page,
        issue=SeqRef(kind="Issue", seq=7),
        summary="Loss falls.",
        files={},
    )

    assert revision == ArtifactRevision(artifact_id=_ARTIFACT, revision=2)
    assert server.posted() == [
        {
            "issue_id": str(_ISSUE),
            "title": "Loss curves",
            "summary": "Loss falls.",
            "format": "html",
            "html": "<!doctype html><title>Loss curves</title><p>Down.</p>",
        },
    ]


@pytest.mark.parametrize(
    "replaces",
    [
        str(_PREVIOUS),
        f"https://trax.example/api/artifacts/{_PREVIOUS}/html",
        f"https://trax.example/app/lookup/{str(_PREVIOUS).upper()}",
    ],
)
def test_replaces_names_the_revision_the_new_one_supersedes(
    client: Client,
    server: _Server,
    tmp_path: Path,
    replaces: str,
) -> None:
    page = tmp_path / "deploy-failures.md"
    page.write_text("No heading here.")

    _ = publish_page(
        client,
        page,
        issue=SeqRef(kind="Issue", seq=7),
        replaces=replaces,
        files={},
    )

    [body] = server.posted()
    assert body["previous_artifact_id"] == str(_PREVIOUS)
    assert (body["title"], body["summary"]) == ("deploy-failures", "deploy-failures")
    assert "marked.parse(source)" in str(body["html"])


def test_a_title_given_names_a_page_that_declares_none(
    client: Client,
    server: _Server,
    tmp_path: Path,
) -> None:
    page = tmp_path / "page.htm"
    page.write_text("<p>x</p>")

    _ = publish_page(
        client,
        page,
        issue=SeqRef(kind="Issue", seq=7),
        title="Fallback",
        files={},
    )

    assert server.posted()[0]["title"] == "Fallback"


@pytest.mark.parametrize(
    "issue",
    [SeqRef(kind="Belief", seq=3), UuidRef(uuid=_BELIEF)],
    ids=["seq", "uuid"],
)
def test_a_row_that_is_no_issue_is_refused_and_nothing_is_published(
    client: Client,
    server: _Server,
    tmp_path: Path,
    issue: SeqRef | UuidRef,
) -> None:
    page = tmp_path / "page.html"
    page.write_text("<p>x</p>")

    with pytest.raises(ValueError, match=r"is a Belief, not an Issue"):
        _ = publish_page(client, page, issue=issue, files={})

    assert server.posted() == []


def test_an_issue_the_server_does_not_have_is_its_refusal(
    client: Client,
    server: _Server,
    tmp_path: Path,
) -> None:
    page = tmp_path / "page.html"
    page.write_text("<p>x</p>")

    with pytest.raises(ClientError, match=r"Issue/404 -> 404"):
        _ = publish_page(client, page, issue=SeqRef(kind="Issue", seq=404), files={})

    assert server.posted() == []


@pytest.mark.parametrize(
    ("name", "text", "replaces", "error", "message"),
    [
        ("notes.txt", "x", "", PageError, r"must be \.html, \.htm, or \.md"),
        (
            "plot.html",
            '<img src="plot.png">',
            "",
            InlineError,
            r"'plot\.png'.*data: URI.*inline SVG",
        ),
        ("page.html", "<p>x</p>", "no-id-here", ValueError, "exactly one Artifact"),
    ],
)
def test_a_page_or_revision_that_cannot_be_published_sends_no_request(
    *,
    client: Client,
    server: _Server,
    tmp_path: Path,
    name: str,
    text: str,
    replaces: str,
    error: type[Exception],
    message: str,
) -> None:
    page = tmp_path / name
    page.write_text(text)

    with pytest.raises(error, match=message):
        _ = publish_page(
            client,
            page,
            issue=SeqRef(kind="Issue", seq=7),
            replaces=replaces,
            files={},
        )

    assert server.requests == []


def test_a_missing_page_is_the_filesystems_refusal(
    client: Client,
    server: _Server,
    tmp_path: Path,
) -> None:
    with pytest.raises(FileNotFoundError):
        _ = publish_page(
            client,
            tmp_path / "gone.html",
            issue=SeqRef(kind="Issue", seq=7),
            files={},
        )

    assert server.requests == []


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
