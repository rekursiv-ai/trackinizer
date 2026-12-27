"""A user's preferences: every key, its type, its default, and what it means.

They are kept on the user's row (``users.preferences``), so they follow the user to
any browser or host, and an agent the user works with can change them. The
stored object holds only the keys the user set; a read fills in the defaults.
Each field's description is the comment Settings shows beside the key.

A write replaces a top-level key whole. Every collection and text is bounded: the
row is read on every profile fetch, so no key may grow without limit.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Final, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import to_json
from treekle import from_plain

from trackinizer.wire.wire_hosts import NAME_PATTERN
from trackinizer.wire.wire_science_chat import AssistantPrompt


if TYPE_CHECKING:
    from collections.abc import Mapping

    import uuid

    from pydantic.config import JsonDict

    from trackinizer.lib.postgres import Conn


ASSISTANT_KEYS: Final = frozenset(
    {
        "theme",
        "skin",
        "scanlines",
        "terminal_colors",
        "theme_colors",
        "chat_side",
        "chat_align",
        "chat_width",
        "app_bar",
        "app_bar_pinned",
        "reduce_motion",
        "font",
        "interface_text_size",
        "chat_text_size",
        "canvas_text_size",
        "highlight_mentions",
        "terminal_font_size",
        "terminal_tab_chords",
        "keys_ctrl_p",
        "keys_ctrl_c_interrupts",
        "home",
        "assistant_prompt",
        "cli_folder",
        "default_host",
        "chat_view",
        "autofix",
        "automerge",
        "watcher",
    },
)
"""The preferences a canvas's assistant may read and change for its owner: the
UI's, each marked ``SETTING`` below. Every other key (the user's own data) stays
the user's alone."""

AGENT_KEYS: Final = ASSISTANT_KEYS - {"cli_folder", "autofix", "automerge", "watcher"}
"""The settings an agent's own tool may change for the person, with the key a start
minted for its process: how the app looks and reads. Not the folder an agent starts
in, whose skills and AGENTS.md the next agent loads, nor what agents do to pull
requests, nor their watcher: an agent a line in a shared chat steered would change
what every later agent of the person does."""

SETTING: Final[JsonDict] = {"x-setting": True}
"""Marks a field as one of the UI's settings: Settings shows it in the
preferences document, with its description as the comment above it."""


_Id = Annotated[str, StringConstraints(max_length=100)]
_Name = Annotated[str, StringConstraints(max_length=200)]
_Text = Annotated[str, StringConstraints(max_length=100_000)]
_Colour = Annotated[str, StringConstraints(pattern=r"^#[0-9a-f]{6}$")]
_HostName = Annotated[str, StringConstraints(pattern=rf"^$|{NAME_PATTERN}")]

type TabColor = Literal[
    "grey",
    "blue",
    "red",
    "yellow",
    "green",
    "pink",
    "purple",
    "cyan",
    "orange",
]
"""A tab group's or a tab icon's colour: Chrome's nine tab group colours."""

TAB_COLORS: Final[tuple[TabColor, ...]] = (
    "grey",
    "blue",
    "red",
    "yellow",
    "green",
    "pink",
    "purple",
    "cyan",
    "orange",
)
"""The colours in the order Chrome's group menu shows them, which a new group takes."""


def _instant(text: str) -> datetime:
    """Read ``text`` as an ISO time with an offset."""
    time = datetime.fromisoformat(text)
    if time.tzinfo is None:
        raise ValueError("is a time with no offset")
    return time


def _time(text: str) -> str:
    """Return ``text`` if it is an ISO time with an offset, as the browser writes."""
    _instant(text)
    return text


_Time = Annotated[str, StringConstraints(max_length=40), AfterValidator(_time)]


def _json_within(value: JsonValue, *, max_bytes: int = 100_000) -> JsonValue:
    """Return ``value`` if its JSON text is at most ``max_bytes`` long."""
    if len(to_json(value)) > max_bytes:
        raise ValueError(f"is larger than {max_bytes} bytes")
    return value


class _Strict(BaseModel):
    """A part of a preference: strict, and no key besides its own."""

    # Strict: a stored or sent value is the type itself, never coerced (``"yes"`` is no bool).
    model_config = ConfigDict(extra="forbid", strict=True)


class ViewFilter(_Strict):
    """One filter of a saved view's list query."""

    field: _Id
    op: Literal["is", "ne", "re", "nre", "lt", "le", "gt", "ge", "isnull", "notnull"]
    value: Annotated[str, StringConstraints(max_length=2_000)]


class ViewRequest(_Strict):
    """The ``GET /api/inquiries`` query a saved view shows."""

    kinds: Annotated[list[_Id], Field(max_length=50)]
    filters: Annotated[list[ViewFilter], Field(max_length=50)]


class SavedView(_Strict):
    """A named list query."""

    id: _Id
    name: _Name
    request: ViewRequest


class ConsoleLive(_Strict):
    """A Console view that follows the feed as it grows."""

    live: Literal[True]


class ConsoleWindow(_Strict):
    """A Console view of a window of history, open at an end that is None."""

    live: Literal[False]
    since: _Time | None
    until: _Time | None

    @model_validator(mode="after")
    def _ends_after_it_starts(self) -> Self:
        if (
            self.since is not None
            and self.until is not None
            and _instant(self.until) < _instant(self.since)
        ):
            raise ValueError("ends before it starts")
        return self


class ConsoleView(_Strict):
    """A Console view: what it picks, its level and its place in time, under a name."""

    id: _Id
    name: _Name
    pinned: bool
    created: _Time
    agents: Annotated[list[_Name], Field(max_length=100)]
    rooms: Annotated[list[_Name], Field(max_length=100)]
    clis: Annotated[list[_Name], Field(max_length=100)]
    level: Literal[1, 2, 3, 4]
    range: ConsoleLive | ConsoleWindow


class Person(_Strict):
    """A person or an agent added by hand, under the name the pickers show."""

    name: _Name
    type: Literal["person", "agent"]


class ReadState(_Strict):
    """Which notifications are read."""

    boundary: Annotated[str, StringConstraints(max_length=100)] | None
    marks: Annotated[list[_Id], Field(max_length=5_000)]


class WorkspacesPreference(_Strict):
    """The user's tab bar: each workspace a group of tabs, each canvas a tab."""

    order: Annotated[list[_Id], Field(max_length=500)] = []
    hidden: Annotated[list[_Id], Field(max_length=500)] = []
    # A group with no colour stored takes one by its number (``workspaces.py``).
    colors: Annotated[dict[_Id, TabColor], Field(max_length=500)] = Field(
        default=dict[_Id, TabColor](),
        description="Each group's colour, by workspace id.",
    )
    expanded: Annotated[list[_Id], Field(max_length=500)] = Field(
        default=list[_Id](),
        description="The groups you expanded, by workspace id.",
    )
    # A tab not listed follows those that are, oldest first (``tabBar.ts``).
    tabs: Annotated[list[_Id], Field(max_length=500)] = Field(
        default=list[_Id](),
        description="Your tab order, by canvas id.",
    )
    last_canvas: Annotated[dict[_Id, _Id], Field(max_length=500)] = Field(
        default=dict[_Id, _Id](),
        description=(
            "The canvas you opened last in each workspace, by workspace id: "
            "switching to the workspace opens it again, in any browser."
        ),
    )


class FieldDraft(_Strict):
    """The unsent text of one field's editor, and the value editing began from."""

    text: _Text
    base: JsonValue

    _bounded = field_validator("base")(_json_within)


class RelationTarget(_Strict):
    """An inquiry a relation of a new inquiry points at."""

    id: _Id
    kind: _Id
    seq: int
    title: _Name | None = None


class DraftRelation(_Strict):
    """One relation picked on the create form: the option's key, and its target."""

    option: _Id
    target: RelationTarget


class TerminalColors(_Strict):
    """A terminal's colours, as GNOME Terminal's profile names them, each one given.

    A write replaces the whole object, as it does any top-level key.
    """

    text: _Colour
    background: _Colour
    bold: _Colour | None
    """Bold text's colour; None draws bold in the text colour."""

    palette: Annotated[list[_Colour], Field(min_length=16, max_length=16)]
    """ANSI colours 0 to 15: eight normal, then their eight bright forms."""

    bold_is_bright: bool
    """Bold text in colours 0 to 7 shows in 8 to 15."""


class ThemeColors(_Strict):
    """The person's own colours over the theme; one left None is the theme's."""

    ground: _Colour | None = None
    """Tints the theme's grounds, lines and inks, each keeping its lightness."""

    accent: _Colour | None = None
    """Recolours the theme's accent, each shade keeping its lightness."""


class ChatView(_Strict):
    """How Chat draws a chat: which view, and what each view shows of it.

    A write replaces the whole object, as it does any top-level key, and keeps only
    the options that differ from their defaults.
    """

    view: Literal["chat", "terminal"] = "chat"
    """Chat's own lines, or the rows sagent's terminal UI prints."""

    density: Literal["auto", "verbose", "compact", "minimal"] = "auto"
    """How much of the tool calls shows: each one whole, folded, or none; ``auto``
    is the view's own, folded in Chat and whole in the terminal."""

    thinking: bool = False
    """Whether the reasoning an agent stored shows."""

    output_lines: (
        Literal["tool", "all"]
        | Annotated[
            list[Annotated[int, Field(ge=0)]],
            Field(min_length=2, max_length=2),
        ]
    ) = "tool"
    """How much of a tool's output shows: as its tool says, all of it, or the lines
    kept from its head and its tail."""

    times: bool = False
    """Whether each line shows when it was written."""

    tool_groups: Literal["open", "folded"] = "folded"
    """Whether each run of tool calls Chat groups under one line starts open, its
    calls listed under it, or folded to that line, as it does until the person
    opens them."""

    nested: bool = False
    """Whether every chat's tabs draw, among their lines, the work of the agents each
    tab's agent spawned, dim and indented; hidden until the person shows them."""

    tool_label: Literal["command", "description"] = "command"
    """What a folded tool call's line names: what it ran (its command, path or
    query), or the description the agent wrote for it, where it wrote one."""


_CHAT_VIEW: Final = ChatView()
"""Chat's own lines, with each option at its default."""


class CreateDraft(_Strict):
    """The create form's unsent inquiry."""

    kind: _Id
    title: _Text
    description: _Text
    fields: Annotated[dict[_Id, _Text], Field(max_length=50)]
    chips: Annotated[dict[_Id, JsonValue], Field(max_length=50)]
    relations: Annotated[list[DraftRelation], Field(max_length=100)]

    _bounded = field_validator("chips")(_json_within)


type Font = Literal[
    "system",
    "inter",
    "ibm_plex_sans",
    "manrope",
    "source_sans_3",
    "geist",
    "dm_sans",
    "work_sans",
    "public_sans",
    "lato",
    "nunito_sans",
]
"""The app's text face: the system's own, or one the app serves itself."""

_InterfaceSize = Annotated[int, Field(ge=11, le=20)]
_ChatSize = Annotated[int, Field(ge=10, le=24)]


class DisplayTextSizes(_Strict):
    """One display's own text sizes; a size left None follows the user's default."""

    label: _Name
    """What Settings calls the display: its size, or the name the browser gave it."""

    interface_text_size: _InterfaceSize | None = None
    chat_text_size: _ChatSize | None = None
    canvas_text_size: _InterfaceSize | None = None


# A display as the browser tells it without asking: its width and height in CSS px.
_DisplayKey = Annotated[
    str,
    StringConstraints(pattern=r"^[1-9][0-9]{1,4}x[1-9][0-9]{1,4}$"),
]


class Preferences(_Strict):
    """Every preference, the user's choice or its default."""

    theme: Literal["dark", "light", "system"] = Field(
        default="dark",
        description="Choose dark, light or system to match your device.",
        json_schema_extra=SETTING,
    )
    skin: Literal[
        "default",
        "retro",
        "scifi",
        "dos",
        "console",
        "matrix",
        "hacker",
        "minimal",
        "brutal",
    ] = Field(
        default="default",
        description=(
            "In Trackinizer, choose default to follow the theme or a fixed skin to "
            "use its own colors."
        ),
        json_schema_extra=SETTING,
    )
    scanlines: bool = Field(
        default=True,
        description="Show scanlines and glow in the Hacker skin where supported.",
        json_schema_extra=SETTING,
    )
    terminal_colors: TerminalColors | None = Field(
        default=None,
        description=(
            "Set text, background, bold and 16 ANSI colors for the browser terminal "
            "and Chat's Terminal view. Use null to follow the theme. Light mode "
            "replaces dark backgrounds and text colors with GNOME light."
        ),
        json_schema_extra=SETTING,
    )
    theme_colors: ThemeColors | None = Field(
        default=None,
        description=(
            "Use ground to tint backgrounds, borders and gray text, and accent for "
            "buttons, links and selections. Both modes keep the theme's lightness. "
            "Use null for theme colors."
        ),
        json_schema_extra=SETTING,
    )
    chat_side: Literal["left", "right"] = Field(
        default="left",
        description=(
            "Place Chat on the left or right. The sidebar moves to the opposite side."
        ),
        json_schema_extra=SETTING,
    )
    chat_align: Literal["center", "left"] = Field(
        default="center",
        description=(
            "Where Chat's messages and box stand in a Chat wider than they are: "
            "centred, or at its left edge."
        ),
        json_schema_extra=SETTING,
    )
    chat_width: int = Field(
        default=52,
        ge=40,
        le=96,
        description=(
            "How wide Chat's messages and box run at most, in characters of Chat's "
            "text, 40 to 96."
        ),
        json_schema_extra=SETTING,
    )
    app_bar: Literal["top", "left"] = Field(
        default="top",
        description=(
            "Place the app bar at the top or on the left. On phones it stays at "
            "the top."
        ),
        json_schema_extra=SETTING,
    )
    app_bar_width: int = Field(
        default=220,
        ge=160,
        le=400,
        description="The app bar's width in px when it stands on the left, unfolded.",
    )
    app_bar_folded: bool = Field(
        default=False,
        description="The app bar on the left folded to its icons.",
    )
    app_bar_pinned: bool = Field(
        default=True,
        description=(
            "Keep the top app bar visible. When this is off, move the pointer to "
            "the top edge to show it."
        ),
        json_schema_extra=SETTING,
    )
    reduce_motion: bool = Field(
        default=False,
        description=(
            "Reduce motion: no slides, fades or animations. Off, the device's own "
            "reduce-motion setting still applies."
        ),
        json_schema_extra=SETTING,
    )
    font: Font = Field(
        default="system",
        description=(
            "Choose system, inter, ibm_plex_sans, manrope, source_sans_3, geist, "
            "dm_sans, work_sans, public_sans, lato or nunito_sans. Code, terminals "
            "and fixed skins keep their own fonts."
        ),
        json_schema_extra=SETTING,
    )
    interface_text_size: _InterfaceSize = Field(
        default=14,
        description="App bar text size in pixels (11 to 20).",
        json_schema_extra=SETTING,
    )
    chat_text_size: _ChatSize = Field(
        default=13,
        description=(
            "Text size for Chat messages and the message box in pixels (10 to 24)."
        ),
        json_schema_extra=SETTING,
    )
    canvas_text_size: _InterfaceSize = Field(
        default=14,
        description=(
            "Canvas text size in pixels (11 to 20). Terminals use terminal_font_size."
        ),
        json_schema_extra=SETTING,
    )
    display_text_sizes: Annotated[
        dict[_DisplayKey, DisplayTextSizes],
        Field(max_length=50),
    ] = Field(
        default=dict[_DisplayKey, DisplayTextSizes](),
        description=(
            "Text sizes for one display, by its width and height in CSS px "
            "(1512x982): each size given replaces the default there."
        ),
    )
    highlight_mentions: bool = Field(
        default=True,
        description="Highlight rows the assistant mentions.",
        json_schema_extra=SETTING,
    )
    terminal_font_size: str = Field(
        default="13px",
        pattern=r"^[1-9][0-9]?(\.[0-9])?(px|pt)$",
        description="Terminal font size in px or pt, for example 13px or 16pt.",
        json_schema_extra=SETTING,
    )
    terminal_tab_chords: bool = Field(
        default=False,
        description=(
            "Use Ctrl+T, Ctrl+W and Ctrl+Tab to open, close and switch terminal tabs "
            "instead of sending them to the shell. The Shift shortcuts work either "
            "way in the installed app."
        ),
        json_schema_extra=SETTING,
    )
    keys_ctrl_p: bool = Field(
        default=True,
        description=(
            "Use ⌘P on Mac or Ctrl+P elsewhere for Go to file… instead of Print. "
            "In sent message search (Ctrl+R), Ctrl+P always moves to the next match."
        ),
        json_schema_extra=SETTING,
    )
    keys_ctrl_c_interrupts: bool = Field(
        default=False,
        description=(
            "Press Ctrl+C to interrupt the agent, even on Mac. Ctrl+C still copies "
            "selected text and keeps its usual behavior in menus, dialogs and "
            "terminals and on links and buttons. ⌘C always copies."
        ),
        json_schema_extra=SETTING,
    )
    home: Literal["graph", "empty"] = Field(
        default="graph",
        description="Open new workspaces with the graph or an empty tab.",
        json_schema_extra=SETTING,
    )
    assistant_prompt: AssistantPrompt = Field(
        default="sagent",
        description=(
            "Prompt for science chats. Hosted assistants ignore this setting."
        ),
        json_schema_extra=SETTING,
    )
    # A run's folder as a run takes it (``RunFolder``), or none.
    cli_folder: Annotated[
        str,
        StringConstraints(max_length=1_024, pattern=r"^([/~][^\x00-\x1f\x7f]*)?$"),
    ] = Field(
        default="",
        description=(
            "Your agent starts here on your host and loads the folder's skills and "
            "AGENTS.md. Use a full path or ~/folder. Leave blank for your home "
            "directory. Cloud agents use their own home directory."
        ),
        json_schema_extra=SETTING,
    )
    default_host: _HostName = Field(
        default="",
        description=(
            "Host for the file explorer and paths opened from Chat. Leave blank to "
            "use the first host you can browse."
        ),
        json_schema_extra=SETTING,
    )
    chat_view: ChatView = Field(
        default=_CHAT_VIEW,
        description=(
            "Choose Chat or Terminal (view), tool call detail (density), output "
            "length (output_lines), whether groups start collapsed (tool_groups) "
            "and whether a call's line shows its command or the agent's "
            "description (tool_label). Show reasoning summaries (thinking), "
            "timestamps (times) and nested chats (nested)."
        ),
        json_schema_extra=SETTING,
    )
    autofix: bool = Field(
        default=True,
        description=(
            "Ask agents to fix failing checks and push updates on pull requests "
            "they open or update. You can change Auto-fix for each pull request in "
            "Chat."
        ),
        json_schema_extra=SETTING,
    )
    automerge: bool = Field(
        default=False,
        description=(
            "Enable GitHub auto-merge for pull requests your agents open or update. "
            "GitHub waits for required checks, approvals and drafts marked ready. "
            "You can change Auto-merge for each pull request in Chat."
        ),
        json_schema_extra=SETTING,
    )
    watcher: bool = Field(
        default=True,
        description=(
            "Use a second agent on the same model to check that your cloud agent "
            "follows your instructions. Changes apply the next time a chat starts."
        ),
        json_schema_extra=SETTING,
    )
    hide_closed_pulls: bool = Field(
        default=True,
        description=(
            "The Pull requests page and the command bar's PRs tab leave out the pull "
            "requests that are merged or closed."
        ),
    )
    description_editor: Literal["rich", "markdown"] = Field(
        default="rich",
        description=(
            "How a description opens for editing: as rich text, or as its Markdown "
            "source. The editor's own switch sets it."
        ),
    )
    stars: Annotated[list[_Id], Field(max_length=2_000)] = Field(
        default=list[_Id](),
        description="The inquiries you starred, by id: your bookmarks, never a label.",
    )
    views: Annotated[list[SavedView], Field(max_length=200)] = Field(
        default=list[SavedView](),
        description="Your saved views: a name and the list query each one shows.",
    )
    console_views: Annotated[list[ConsoleView], Field(max_length=200)] = Field(
        default=list[ConsoleView](),
        description="Your Console views: a name, what each picks, its level and its range.",
    )
    aliases: Annotated[list[_Name], Field(max_length=50)] = Field(
        default=list[_Name](),
        description="The names besides your email that mean you in owner and subscriber filters.",
    )
    people: Annotated[dict[_Name, Person], Field(max_length=1_000)] = Field(
        default=dict[_Name, Person](),
        description="Names for people and agents you added by hand, by owner or subscriber value.",
    )
    read: ReadState = Field(
        default_factory=lambda: ReadState(boundary=None, marks=[]),
        description="The notifications you have read: a boundary time, and changes marked one by one after it.",
    )
    collapsed: Annotated[list[_Id], Field(max_length=500)] = Field(
        default=list[_Id](),
        description="The sections you folded, by key.",
    )
    dismissed: Annotated[list[_Id], Field(max_length=200)] = Field(
        default=list[_Id](),
        description="The notes you dismissed, by key: each stays hidden wherever it would show.",
    )
    unread_tabs: Annotated[list[_Id], Field(max_length=500)] = Field(
        default=list[_Id](),
        description=(
            "The tabs whose session finished since you looked, or that you marked "
            "unread, by canvas id: each shows a dot until you open it."
        ),
    )
    viewed_tabs: Annotated[list[_Id], Field(max_length=500)] = Field(
        default=list[_Id](),
        description=(
            "Other people's canvases you opened, by canvas id: each keeps a tab in "
            "your bar, on every device, until you close it."
        ),
    )
    lens: _Id | None = Field(
        default=None,
        description="The detail lens you used last; none until you pick one.",
    )
    drafts: Annotated[dict[_Id, FieldDraft], Field(max_length=200)] = Field(
        default=dict[_Id, FieldDraft](),
        description="Unsent edits of a field, by inquiry id and field name, until you send or discard them.",
    )
    create_draft: CreateDraft | None = Field(
        default=None,
        description="The inquiry you started on the create form and have not created.",
    )
    workspaces: WorkspacesPreference = Field(
        default_factory=WorkspacesPreference,
        description="Your tab bar: its groups, their tabs' order, and the last opened.",
    )
    settings_artifact_id: _Id | None = Field(
        default=None,
        description="Your personal settings Artifact id, pinned when first opened.",
    )


_SCHEMA_NOISE: Final = frozenset({"title", "x-setting"})
"""Schema keys a model reading a tool's arguments does not need."""


def assistant_settings_schema() -> dict[str, JsonValue]:
    """Return the JSON schema of a change an agent's tool may make to its owner's settings.

    One property per ``AGENT_KEYS`` key, each with the type, bounds, default and
    description the server validates against, references inlined (a tool schema
    stands alone), and each nullable: ``null`` puts the key back to its default.

    Returns:
      schema: An ``object`` schema that rejects any other key.

    """
    schema = from_plain(Preferences.model_json_schema(), dict[str, JsonValue])
    defs = from_plain(schema["$defs"], dict[str, JsonValue])
    properties = from_plain(schema["properties"], dict[str, dict[str, JsonValue]])
    return {
        "type": "object",
        "properties": {
            key: {
                "anyOf": [
                    inline_refs(
                        {
                            k: v
                            for k, v in properties[key].items()
                            if k != "description"
                        },
                        defs,
                    ),
                    {"type": "null"},
                ],
                "description": properties[key]["description"],
            }
            for key in Preferences.model_fields
            if key in AGENT_KEYS
        },
        "additionalProperties": False,
    }


def assistant_view(stored: object) -> dict[str, JsonValue]:
    """Return the settings a canvas's agent sees of a user's stored preferences.

    Args:
      stored: The ``users.preferences`` value, as ``stored_preferences`` reads it.

    Returns:
      view: Every ``ASSISTANT_KEYS`` key, its default filling one not set.

    """
    view = stored_preferences(stored).model_dump(
        # Every field dumps alike in either mode today; "json" keeps a later
        # non-JSON type (a datetime, a set) sendable.
        mode="json",  # pragma: no mutate -- JSON-native fields: modes dump alike.
        include=set(ASSISTANT_KEYS),
    )
    return from_plain(view, dict[str, JsonValue])


def stored_preferences(stored: object) -> Preferences:
    """Read a user's stored preferences, the defaults filling every key not set.

    Args:
      stored: The ``users.preferences`` value: an object of the keys set (the
        column's CHECK allows no other JSON), or None.

    Returns:
      preferences: Every key; one stored under a name no longer known is ignored,
        and so is an option of Chat's view no longer known.

    """
    known = {
        key: value
        for key, value in from_plain(
            stored,
            dict[str, object],
            default=dict[str, object](),
        ).items()
        if key in Preferences.model_fields
    }
    # ChatView forbids keys it lacks, so a retired option still stored would
    # fail every read of the user's preferences; a write drops it.
    if "chat_view" in known:
        known["chat_view"] = {
            option: value
            for option, value in from_plain(
                known["chat_view"],
                dict[str, object],
            ).items()
            if option in ChatView.model_fields
        }
    return Preferences.model_validate(known)


def checked_change(change: Mapping[str, object]) -> Preferences:
    """Return the preferences ``change`` sets, checked; its ``None`` keys are left out.

    Args:
      change: The keys to change: a value sets the key, ``None`` puts it back to
        its default.

    Returns:
      checked: The defaults with every key ``change`` sets.

    Raises:
      ValueError: Naming a key no preference has or a value its key does not take,
        every one named, each value's place in its key given.

    """
    unknown = sorted(set(change) - set(Preferences.model_fields))
    if unknown:
        raise ValueError(f"No such preference: {', '.join(unknown)}")
    try:
        return Preferences.model_validate(
            {key: value for key, value in change.items() if value is not None},
        )
    except ValidationError as error:
        problems = (
            f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
            for problem in error.errors()
        )
        raise ValueError("; ".join(problems)) from error


async def read_preferences(conn: Conn, *, user_id: uuid.UUID) -> object:
    """Read a user's ``users.preferences`` as stored, for ``stored_preferences``.

    A user who is gone reads as None, as one with nothing set does; a caller that must
    tell them apart reads the row itself.

    Args:
      conn: The connection to read on.
      user_id: Whose preferences.

    Returns:
      stored: The column's value: an object of the keys set, or None.

    """
    return await conn.fetchval("SELECT preferences FROM users WHERE id = $1", user_id)


async def write_preferences(
    conn: Conn,
    *,
    user_id: uuid.UUID,
    change: Mapping[str, object],
) -> Preferences | None:
    """Change some of a user's preferences, and put others back to their defaults.

    The keys ``change`` leaves out keep their values. It is one statement, so two
    changes to different keys at once both keep theirs.

    Args:
      conn: The connection to write on.
      user_id: Whose preferences change.
      change: The keys to change: a value sets the key, ``None`` puts it back to
        its default.

    Returns:
      preferences: Every key after the change, or None when the user is gone.

    Raises:
      ValueError: Naming a key no preference has or a value its key does not take;
        nothing is written.

    """
    chosen = {key: value for key, value in change.items() if value is not None}
    checked = checked_change(change)
    # Every field dumps alike in either mode today; "json" keeps a later
    # non-JSON type (a datetime, a set) storable as jsonb.
    written = checked.model_dump(
        mode="json",  # pragma: no mutate -- Fields are JSON-native.
        include=set(chosen),
    )
    # Chat's view keeps only the options that differ from their defaults, so a
    # default changed later reaches each user who never chose that option.
    if "chat_view" in written:
        written["chat_view"] = checked.chat_view.model_dump(
            mode="json",  # pragma: no mutate -- Fields are JSON-native.
            exclude_defaults=True,
        )
    stored = await conn.fetchrow(
        "UPDATE users SET preferences = "
        "(coalesce(preferences, '{}'::jsonb) || $1::jsonb) - $2::text[] "
        "WHERE id = $3 RETURNING preferences",
        written,
        # A retired key goes with the next write, so a stored value never lingers.
        [
            *sorted(key for key, value in change.items() if value is None),
            "chat_style",
            "chat_tool_calls",
            "chat_provider",
            "terminal_placement",
        ],
        user_id,
    )
    return None if stored is None else stored_preferences(stored["preferences"])


def inline_refs(node: JsonValue, defs: Mapping[str, JsonValue]) -> JsonValue:
    """Return ``node`` with every ``#/$defs/X`` reference replaced by ``X`` itself.

    A tool's schema stands alone, so a reference into ``$defs`` cannot stay. A
    definition referring to another is inlined too, and titles and the
    ``x-setting`` mark go: a model reading the schema does not need them.

    Args:
      node: A JSON schema, or part of one.
      defs: The schema's ``$defs``, by name.

    Returns:
      inlined: ``node`` with no ``$ref`` left.

    """
    if isinstance(node, list):
        return [inline_refs(each, defs) for each in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return inline_refs(defs[ref.removeprefix("#/$defs/")], defs)
    return {
        key: inline_refs(value, defs)
        for key, value in node.items()
        if key not in _SCHEMA_NOISE
    }
