"""Output rendering: row tables, detail views, audit feeds, and ``echo``."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from datetime import datetime
from typing import TYPE_CHECKING, cast

import json
import re
import shutil
import sys

from treekle import from_plain

from trackinizer.trax.context import err_stream, out_stream
from trackinizer.types.edges import EDGE_POLICIES, Edge


if TYPE_CHECKING:
    import argparse


SHOW_IDS: ContextVar[bool] = ContextVar("trax_show_ids", default=False)

TERMINAL_WIDTH: ContextVar[int | None] = ContextVar("trax_terminal_width", default=None)
"""Caller's terminal width, or ``None`` to detect it from ``sys.stdout``.

Set by the daemon, whose stdout is a socket: ``isatty()`` there is always
False, so autodetection would size every table as if piped and print
unbounded-width rows. ``0`` means "not a terminal" (no cap)."""


def show_ids() -> bool:
    """Whether UUIDs should appear in output (set by ``--show-ids``).

    Returns:
      result: The bool.

    """
    return SHOW_IDS.get()


# C0 but tab and newline, DEL and C1, bidi marks and controls, the language tag block.
_UNSAFE_OUTPUT = re.compile(
    "[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f\\u061c\\u200e\\u200f"
    "\\u202a-\\u202e\\u2066-\\u2069\\U000e0000-\\U000e007f]",
)


def terminal_safe(text: str) -> str:
    """Drop what a terminal would act on, or a reader could not see, from ``text``.

    Rows hold text from outside, such as a signup's address. ANSI and OSC sequences could
    hide or forge rows, set a title or reach a clipboard, in their 7-bit or C1 forms, and
    bidi and tag characters hide what a person reads. Tabs and newlines stay; JSON output
    escapes all of these anyway.

    Args:
      text: What is about to be written.

    Returns:
      text: The same, without those characters.

    """
    return _UNSAFE_OUTPUT.sub("", text)


def echo(message: object = "", *, err: bool = False, nl: bool = True) -> None:
    """Write one message to stdout (or stderr when ``err``).

    The stream comes from :mod:`~trax.context`, not ``sys`` directly: the
    daemon serves concurrent invocations in one process, where rebinding
    ``sys.stdout`` around a request would route one caller's output into
    another caller's response.

    Args:
      message: Object to write (stringified if needed).
      err: Write to stderr instead of stdout.
      nl: Append a newline after the message.

    """
    stream = err_stream() if err else out_stream()
    stream.write(terminal_safe(str(message)))
    if nl:
        stream.write("\n")


def print_rows(
    rows: Sequence[Mapping[str, object]],
    output: str,
    *,
    width: int | None = None,
) -> None:
    """Print rows as a table, JSON, or one id per line.

    Args:
      rows: Sequence of dict records to display.
      output: Format: 'table' (default), 'json', or 'ids'.
      width: Column width limit; None auto-detects from terminal.

    """
    if output == "json":
        echo(format_json(list(rows)), nl=False)
    elif output == "ids":
        echo(format_ids(list(rows)), nl=False)
    else:
        echo(format_table(list(rows), width=width), nl=False)


def format_field_value(value: object) -> str:
    """Format one projected field; a list prints one item per line.

    A dict (the Experiment ``config`` JSON object) prints as indented
    JSON so the output round-trips through ``config to @file.json``.

    Args:
      value: Field value to format (list, dict, or scalar).

    Returns:
      result: Single string with items newline-separated if a list.

    """
    # The server sends an unset field as ``null``; print it as nothing, as the
    # empty ``""`` and ``[]`` it used to send printed.
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join(str(item) for item in cast(list[object], value))
    if isinstance(value, dict):
        return format_json(cast(dict[str, object], value)).rstrip("\n")
    return str(value)


def add_write_flags(parser: argparse.ArgumentParser) -> None:
    """Add the ``--as`` (actor) and ``--reason`` flags shared by write commands.

    Args:
      parser: Parser.

    """
    parser.add_argument("--as", "--actor", dest="actor", default="")
    parser.add_argument("--reason", default="")


def resolve_labels(labels: Sequence[str] | None) -> list[str]:
    """Split comma-separated labels and trim whitespace, dropping empties.

    Args:
      labels: Labels.

    Returns:
      out: The list[str].

    """
    out: list[str] = []
    for raw in labels or ():
        out.extend(label.strip() for label in raw.split(",") if label.strip())
    return out


type _RowFn = Callable[[Mapping[str, object]], str]
"""Renders one row's cell for a given table column."""


def format_json(payload: object) -> str:
    """Pretty-print ``payload`` as indented JSON, stringifying anything unserializable.

    Args:
      payload: Object to serialize (converts non-JSON-able values to str).

    Returns:
      result: JSON string with 2-space indentation and trailing newline.

    """
    return json.dumps(payload, indent=2, default=str) + "\n"


def format_ids(rows: Iterable[Mapping[str, object]]) -> str:
    """One row id per line.

    Args:
      rows: Rows.

    Returns:
      result: The str.

    """
    return "".join(f"{row['id']}\n" for row in rows)


def format_table(
    rows: Sequence[Mapping[str, object]],
    *,
    width: int | None = None,
) -> str:
    """Render rows as an aligned table, dropping empty optional columns to fit width.

    Args:
      rows: Sequence of dict records to tabulate.
      width: Column width limit in chars; None auto-detects from terminal.

    Returns:
      result: Right-aligned table with header row and newline-terminated lines.

    """
    if not rows:
        return "(no rows)\n"
    columns: tuple[tuple[str, _RowFn], ...] = (
        ("ref", lambda r: f"{r.get('kind', '?')}#{r.get('seq', '?')}"),
        ("status", lambda r: from_plain(r.get("status"), str, default="")),
        ("title", lambda r: from_plain(r.get("title"), str, default="")),
        ("priority", lambda r: _row_value(r.get("priority"))),
        ("owner", lambda r: _row_value(r.get("owner"))),
        ("kind", lambda r: _row_value(r.get("issue_kind"))),
        ("labels", lambda r: _row_value(r.get("labels"))),
        ("description", lambda r: _row_value(r.get("description"))),
        ("validation", lambda r: _row_value(r.get("validation"))),
        ("subscribers", lambda r: _row_value(r.get("subscribers"))),
        ("judgement", lambda r: _row_value(r.get("judgement"))),
        ("confidence", lambda r: _row_value(r.get("confidence"))),
        ("outcome", lambda r: _row_value(r.get("outcome"))),
        ("abstract", lambda r: _row_value(r.get("abstract"))),
        ("authors", lambda r: _row_value(r.get("authors"))),
        ("publication_type", lambda r: _row_value(r.get("publication_type"))),
        ("venue", lambda r: _row_value(r.get("venue"))),
        ("subvenue", lambda r: _row_value(r.get("subvenue"))),
        ("publish_date", lambda r: _row_value(r.get("publish_date"))),
        ("source", lambda r: _row_value(r.get("source"))),
        ("sha", lambda r: _row_value(r.get("sha"))),
        ("url", lambda r: _row_value(r.get("url"))),
        ("query", lambda r: _row_value(r.get("query"))),
        ("provider", lambda r: _row_value(r.get("provider"))),
        ("cli", lambda r: _row_value(r.get("cli"))),
        ("codechanges", lambda r: _row_value(r.get("codechanges"))),
        ("edge-priority", lambda r: _row_value(r.get("edge_priority"))),
        ("valence", lambda r: _row_value(r.get("edge_valence"))),
        ("edge-labels", lambda r: _row_value(r.get("edge_labels"))),
        ("note", lambda r: _row_value(r.get("edge_note"))),
        ("agent-cost", lambda r: _row_cost(r, "agent_usd")),
        ("resource-cost", lambda r: _row_cost(r, "resource_usd")),
    )
    columns = tuple(
        column
        for index, column in enumerate(columns)
        if index < 3 or any(column[1](row) for row in rows)
    )
    columns = _columns_for_width(columns, width=_resolved_table_width(width))
    cells = [[_table_cell(fn(row)) for _, fn in columns] for row in rows]
    widths = _table_widths(columns, cells, width=_resolved_table_width(width))
    lines: list[str] = [
        "  ".join(
            _truncate_cell(_column_heading(name), w).ljust(w)
            for (name, _), w in zip(columns, widths, strict=True)
        ),
        "  ".join("─" * w for w in widths),
    ]
    lines.extend(
        "  ".join(
            _truncate_cell(cell, w).ljust(w)
            for cell, w in zip(row, widths, strict=True)
        )
        for row in cells
    )
    return "\n".join(lines) + "\n"


def format_edge(view: Mapping[str, object], *, changes: bool = False) -> str:
    """Render one edge: its two endpoints and its metadata.

    ``changes`` adds the recent-changes block; off by default to keep
    mutation echoes compact (the CLI opts in with ``--changes``).

    Args:
      view: Edge view dict with 'endpoints' and 'edge' and optional 'changes'.
      changes: Include recent audit changes below the edge metadata.

    Returns:
      result: Formatted edge display with newline-terminated lines.

    """
    edge = from_plain(view["edge"], dict[str, object])
    lines = [f"edge: {view['title']!s}"]
    endpoints = from_plain(view["endpoints"], list[dict[str, object]])
    for endpoint in endpoints:
        lines.append("")
        lines.append(f"{endpoint['label']}:")
        lines.append(
            f"  {endpoint.get('kind')}#{endpoint.get('seq')}  "
            f"{endpoint.get('title') or ''}",
        )
    lines.append("")
    lines.append("edge:")
    lines.extend(_format_selected_edge(edge))
    change_rows = from_plain(
        view.get("changes"),
        list[dict[str, object]],
        default=list[dict[str, object]](),
    )
    if changes and change_rows:
        lines.append("")
        lines.append("Recent changes:")
        lines.extend(_format_change_lines(change_rows[:10]))
    return "\n".join(lines) + "\n"


def format_show(
    view: Mapping[str, object],
    *,
    changes: bool = False,
    include_id: bool = False,
) -> str:
    """Render one inquiry: its own fields, then its relations.

    The seq-ref header is always shown; ``include_id`` adds the UUID line.

    Args:
      view: Inquiry view dict with 'self', 'edges', 'backlinks', 'changes'.
      changes: Include recent audit changes in the output.
      include_id: Show the UUID in addition to the kind#seq ref.

    Returns:
      result: Formatted inquiry display with newline-terminated lines.

    """
    self_view = from_plain(view["self"], dict[str, object])
    lines: list[str] = []
    ref = f"{self_view.get('kind')}#{self_view.get('seq')}"
    lines.append(f"{ref}  [{self_view.get('status')}]")
    if include_id:
        lines.append(f"  id:          {self_view.get('id')}")
    lines.append(f"  owner:       {self_view.get('owner') or '(unassigned)'}")
    lines.append(f"  account:     {self_view.get('account') or ''}")
    lines.append(f"  title:       {self_view.get('title') or ''}")
    if self_view.get("description"):
        lines.append(f"  description: {self_view['description']}")
    if labels := from_plain(self_view.get("labels"), list[str], default=list[str]()):
        lines.append(f"  labels:      {','.join(labels)}")
    if subs := from_plain(self_view.get("subscribers"), list[str], default=list[str]()):
        lines.append(f"  subscribers: {','.join(subs)}")
    lines.extend(
        f"  {extra + ':':12} {value}"
        for extra in (
            "judgement",
            "confidence",
            "kind",
            "validation",
            "priority",
            "outcome",
            "abstract",
            "authors",
            "publication_type",
            "venue",
            "subvenue",
            "publish_date",
            "source",
            "sha",
            "url",
            "query",
            "provider",
            "cli",
            "cli_session_id",
            "started",
            "ended",
        )
        if (
            value := _row_value(
                self_view.get("issue_kind" if extra == "kind" else extra),
            )
        )
    )
    if self_view.get("codechanges") is not None:
        ids = from_plain(self_view["codechanges"], list[str])
        lines.append(f"  codechanges: {len(ids)} entries")
        lines.extend(f"    - {cid}" for cid in ids)
    cost = from_plain(
        self_view.get("marginal_cost"),
        dict[str, object],
        default=dict[str, object](),
    )
    agent_cost = from_plain(cost.get("agent_usd"), float, default=0.0)
    resource_cost = from_plain(cost.get("resource_usd"), float, default=0.0)
    if agent_cost:
        lines.append(f"  agent-cost:  ${agent_cost:.4f}")
    if resource_cost:
        lines.append(f"  resource-cost: ${resource_cost:.4f}")
    if created := _format_local_time(self_view.get("created")):
        lines.append(f"  created:     {created}")
    if modified := _format_local_time(self_view.get("modified")):
        lines.append(f"  modified:    {modified}")
    if selected_edge := from_plain(
        view.get("selected_edge"),
        dict[str, object],
        default=dict[str, object](),
    ):
        lines.append("")
        lines.append("Selected edge:")
        lines.extend(_format_selected_edge(selected_edge))
    edges = _relation_groups(view.get("edges"))
    backlinks = _relation_groups(view.get("backlinks"))
    if edges or backlinks:
        lines.append("")
        lines.extend(_format_relations(edges, inbound=False))
        lines.extend(_format_relations(backlinks, inbound=True))
    rows = from_plain(
        view.get("changes"),
        list[dict[str, object]],
        default=list[dict[str, object]](),
    )
    if changes and rows:
        lines.append("")
        lines.append("Recent changes:")
        lines.extend(_format_change_lines(rows[:10]))
    return "\n".join(lines) + "\n"


def format_changes(rows: Sequence[Mapping[str, object]]) -> str:
    """Render the audit feed, one entry plus its field deltas.

    Args:
      rows: Audit change records with timestamps, actors, and old/new diffs.

    Returns:
      result: Formatted change log with newline-terminated lines.

    """
    if not rows:
        return "(no changes)\n"
    lines: list[str] = []
    for change in rows:
        subject_seq = change.get("subject_seq")
        subject_ref = (
            str(subject_seq)
            if subject_seq is not None
            else str(change.get("subject_id", ""))[:8]
        )
        lines.append(
            f"{_format_local_time(change.get('created'))}  "
            f"{change.get('kind'):25}  "
            f"{change.get('subject_kind')}#{subject_ref}  "
            f"{_format_actor(change)}",
        )
        lines.extend(f"  {line}" for line in _format_change_delta(change))
    return "\n".join(lines) + "\n"


def format_session_hits(body: Mapping[str, object]) -> str:
    """Render session-search hits, one per line, with a degrade banner.

    Args:
      body: The ``{"hits": [...], "semantic": bool, "degraded": bool}`` route
        response.

    Returns:
      result: Newline-terminated text; a banner when the semantic arm was
        requested but unavailable.

    """
    return _format_hits(body, place=_session_place)


def format_inquiry_hits(body: Mapping[str, object]) -> str:
    """Render inquiry-search hits as :func:`format_session_hits` renders sessions'.

    Args:
      body: The ``/api/web/search_inquiries`` response.

    Returns:
      result: Newline-terminated text; each hit is placed by its ``Kind#seq``, and a
        note by its edge too.

    """
    return _format_hits(body, place=_inquiry_place)


def table_width(width: int | None = None) -> int:
    """Table width for this invocation: explicit, terminal, or unbounded.

    Args:
      width: Width.

    Returns:
      result: The int.

    """
    return _resolved_table_width(width)


def table_cell(value: str, width: int) -> str:
    """Collapse whitespace in ``value`` and truncate it to ``width``.

    Args:
      value: Value.
      width: Width.

    Returns:
      result: The str.

    """
    return _truncate_cell(_table_cell(value), width)


def natural_unbounded_width() -> int:
    """Sentinel column width standing in for "no cap".

    Returns:
      result: The int.

    """
    return 1_000_000


def _table_widths(
    columns: Sequence[tuple[str, _RowFn]],
    cells: Sequence[Sequence[str]],
    *,
    width: int,
) -> list[int]:
    natural = [
        (
            min(
                max(
                    len(_column_heading(name)),
                    max((len(row[index]) for row in cells), default=0),
                ),
                {"description": 40, "validation": 40, "note": 80}.get(
                    name,
                    natural_unbounded_width(),
                ),
            )
        )
        for index, (name, _) in enumerate(columns)
    ]
    if width <= 0 or sum(natural) + 2 * (len(natural) - 1) <= width:
        return natural
    widths = [_minimum_column_width(name) for name, _ in columns]
    for index, (name, _) in enumerate(columns):
        if name == "ref":
            widths[index] = natural[index]
    separators = 2 * (len(widths) - 1)
    budget = max(width - separators, sum(widths))
    while sum(widths) < budget:
        candidates = [
            index
            for index, natural_width in enumerate(natural)
            if widths[index] < natural_width
        ]
        index = max(
            candidates,
            key=lambda candidate: natural[candidate] - widths[candidate],
        )
        widths[index] += 1
    return widths


def _truncate_cell(value: str, width: int) -> str:
    if width <= 0 or len(value) <= width:
        return value
    if width == 1:
        return "…"
    return value[: width - 1] + "…"


def _table_cell(value: str) -> str:
    return " ".join(value.split())


def _row_value(value: object, depth: int = 0) -> str:
    if depth > 8:
        return "..."
    if value is None or value == "":
        return ""
    if isinstance(value, (list, tuple)):
        items = cast(Sequence[object], value)
        return ",".join(_row_value(item, depth + 1) for item in items)
    return str(value)


def _row_cost(row: Mapping[str, object], key: str) -> str:
    value = from_plain(
        from_plain(
            row.get("marginal_cost"),
            dict[str, object],
            default=dict[str, object](),
        ).get(key),
        float,
        default=0.0,
    )
    return f"${value:.2f}" if value else ""


def _relation_groups(value: object) -> dict[str, Sequence[Mapping[str, object]]]:
    """Narrow an ``edges`` / ``backlinks`` view: edge kind -> peer rows."""
    if value is None:
        return {}
    return {
        kind: from_plain(peers, list[dict[str, object]])
        for kind, peers in from_plain(value, dict[str, object]).items()
    }


def _format_selected_edge(edge: Mapping[str, object]) -> list[str]:
    lines: list[str] = []
    for label, key in (
        ("priority", "edge_priority"),
        ("valence", "edge_valence"),
        ("labels", "edge_labels"),
        ("note", "edge_note"),
    ):
        if value := _row_value(edge.get(key)):
            lines.append(f"  {label:10}: {value}")
    return lines or ["  (no metadata)"]


def _format_change_lines(changes: Sequence[Mapping[str, object]]) -> list[str]:
    lines: list[str] = []
    for change in changes:
        lines.append(
            f"  {_format_local_time(change.get('created'))}  "
            f"{change.get('kind'):25}  {_format_actor(change)}",
        )
        lines.extend(f"    {line}" for line in _format_change_delta(change))
    return lines


def _format_actor(change: Mapping[str, object]) -> str:
    actor = change.get("actor") or "system"
    principal = change.get("principal")
    if principal and principal != actor:
        return f"actor={actor} principal={principal}"
    return f"actor={actor}"


_CHANGE_DELTA_HIDDEN_KEYS: frozenset[str] = frozenset(
    {"marginal_cost", "updated_at", "modified", "revision"},
)


def _format_change_delta(change: Mapping[str, object]) -> list[str]:
    old = from_plain(change.get("old"), dict[str, object], default=dict[str, object]())
    new = from_plain(change.get("new"), dict[str, object], default=dict[str, object]())
    return [
        f"{key}: {old_text or '∅'} -> {new_text or '∅'}"
        for key in tuple(dict.fromkeys((*old.keys(), *new.keys())))
        if key not in _CHANGE_DELTA_HIDDEN_KEYS
        for old_text, new_text in (
            (_row_value(old.get(key)), _row_value(new.get(key))),
        )
        if old_text != new_text
    ]


# Returning empty rather than raising lets the surrounding render decide whether to drop
# the line or show a placeholder.
def _format_local_time(value: object) -> str:
    """Format a server timestamp in local time, or ``""`` if absent or unparseable."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        raw = value.isoformat()
    else:
        raw = str(value).replace("Z", "+00:00")
    if len(raw) < 6 or raw[-6:-5] not in ("+", "-"):
        raw = f"{raw}+00:00"
    try:
        return datetime.fromisoformat(raw).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _format_relations(
    edges: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    inbound: bool,
) -> list[str]:
    lines: list[str] = []
    for edge_kind, refs in edges.items():
        lines.append(f"{_relation_title(edge_kind, inbound=inbound)}:")
        lines.extend(
            f"  {peer.get('kind')}#{peer.get('seq')}  {peer.get('title')}"
            f"{_edge_annotation(peer)}"
            for peer in refs
        )
    return lines


def _relation_title(edge_kind: str, *, inbound: bool) -> str:
    # ``inbound=False`` is the outbound (forward) view from the subject vertex;
    # ``inbound=True`` reads the edge from the opposite vertex. Every edge is
    # stored child -> parent. Labels come from the single EDGE_POLICIES source
    # (forward/inverse_label), never a parallel table here.
    if edge_kind not in EDGE_POLICIES:
        return edge_kind.replace("_", " ").title()
    policy = EDGE_POLICIES[cast("Edge.Kind", edge_kind)]  # pyrefly: ignore[redundant-cast] -- ty or basedpyright needs this cast; pyrefly already infers it.
    return policy.inverse_label if inbound else policy.forward_label


def _edge_annotation(peer: Mapping[str, object]) -> str:
    """Compact ``[rel=...; labels=...; note]`` suffix for a related row, if any."""
    parts: list[str] = []
    if "priority" in peer:
        parts.append(f"prio={peer['priority']}")
    if "valence" in peer:
        parts.append(f"val={peer['valence']}")
    if labels := from_plain(peer.get("labels"), list[str], default=list[str]()):
        parts.append("labels=" + ",".join(labels))
    if note := peer.get("note"):
        parts.append(str(note))
    return f"  [{'; '.join(parts)}]" if parts else ""


def _resolved_table_width(width: int | None) -> int:
    if width is not None:
        return width
    if (injected := TERMINAL_WIDTH.get()) is not None:
        return injected
    if not sys.stdout.isatty():
        return 0
    return shutil.get_terminal_size(fallback=(120, 24)).columns


def _columns_for_width(
    columns: tuple[tuple[str, _RowFn], ...],
    *,
    width: int,
) -> tuple[tuple[str, _RowFn], ...]:
    if width <= 0:
        return columns
    out: list[tuple[str, _RowFn]] = list(columns)
    for name in (
        "validation",
        "description",
        "subscribers",
        "codechanges",
        "resource-cost",
        "agent-cost",
        "edge-labels",
        "query",
        "url",
        "source",
        "sha",
        "labels",
        "kind",
        "owner",
        "note",
    ):
        if _minimum_table_width(out) <= width:
            break
        out = [column for column in out if column[0] != name]
    return tuple(out)


def _minimum_table_width(columns: Sequence[tuple[str, _RowFn]]) -> int:
    return sum(_minimum_column_width(name) for name, _ in columns) + 2 * (
        len(columns) - 1
    )


def _column_heading(name: str) -> str:
    return {
        "priority": "PRI",
        "description": "DESC",
        "validation": "VALID",
        "subscribers": "SUBS",
        "publish_date": "PUBLISHED",
        "edge-priority": "EDGE-PRI",
        "edge-labels": "EDGE-LABEL",
        "agent-cost": "$AGENT",
        "resource-cost": "$RESOURCE",
    }.get(name, name.upper())


def _minimum_column_width(name: str) -> int:
    return {
        "ref": 8,
        "status": 8,
        "title": 20,
        "priority": 3,
        "owner": 8,
        "description": 16,
        "validation": 16,
    }.get(name, len(name))


def _format_hits(
    body: Mapping[str, object],
    *,
    place: Callable[[Mapping[str, object]], str],
) -> str:
    """Render search hits, one per line placed by ``place``, with a degrade banner."""
    raw_hits = body.get("hits")
    hits = from_plain([] if raw_hits is None else raw_hits, list[dict[str, object]])
    lines: list[str] = []
    if body.get("degraded"):
        lines.append("(semantic search unavailable; showing full-text results only)")
    if not hits:
        return ("\n".join([*lines, "(no matches)"])) + "\n"
    for raw in hits:
        hit = from_plain(raw, dict[str, object])
        score = from_plain(hit.get("score"), float, default=0.0)
        lines.append(
            f"{score:.4f}  {from_plain(hit.get('source'), str, default=''):8}  "
            f"{place(hit)}  {from_plain(hit.get('title'), str, default='')}",
        )
        snippet = from_plain(hit.get("snippet"), str, default="").strip()
        if snippet:
            lines.append(f"  {snippet}")
    return "\n".join(lines) + "\n"


def _session_place(hit: Mapping[str, object]) -> str:
    """Return a session hit's ``session#part/idx``."""
    part = from_plain(hit.get("part"), int, default=0)
    idx = from_plain(hit.get("idx"), int, default=0)
    return f"{str(hit.get('session_id', ''))[:8]}#{part}/{idx}"


def _inquiry_place(hit: Mapping[str, object]) -> str:
    """Return an inquiry hit's ``Kind#seq``, and a note's field after it."""
    field = from_plain(hit.get("field"), str, default="text")
    return f"{hit.get('kind')}#{hit.get('seq')}" + (
        "" if field == "text" else f" {field}"
    )
