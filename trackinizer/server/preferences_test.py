"""Tests for ``server/preferences.py``: reading a user's stored preferences."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, cast
from unittest.mock import AsyncMock

import uuid

from pydantic import JsonValue
from pydantic_core import to_json
from treekle import from_plain

import pydantic
import pytest

from trackinizer.mock_test_support import AsyncMockProtocol, MockConnection
from trackinizer.server.preferences import (
    AGENT_KEYS,
    ASSISTANT_KEYS,
    SETTING,
    ChatView,
    Preferences,
    assistant_settings_schema,
    assistant_view,
    inline_refs,
    read_preferences,
    stored_preferences,
    write_preferences,
)


if TYPE_CHECKING:
    from trackinizer.lib.postgres import Conn


_DEFAULTS: dict[str, JsonValue] = {
    "theme": "dark",
    "skin": "default",
    "scanlines": True,
    "terminal_colors": None,
    "theme_colors": None,
    "chat_side": "left",
    "chat_align": "center",
    "chat_width": 52,
    "app_bar": "top",
    "app_bar_width": 220,
    "app_bar_folded": False,
    "app_bar_pinned": True,
    "reduce_motion": False,
    "font": "system",
    "interface_text_size": 14,
    "chat_text_size": 13,
    "canvas_text_size": 14,
    "display_text_sizes": {},
    "highlight_mentions": True,
    "terminal_font_size": "13px",
    "terminal_tab_chords": False,
    "keys_ctrl_p": True,
    "keys_ctrl_c_interrupts": False,
    "home": "graph",
    "assistant_prompt": "sagent",
    "cli_folder": "",
    "default_host": "",
    "chat_view": {
        "view": "chat",
        "density": "auto",
        "thinking": False,
        "output_lines": "tool",
        "times": False,
        "tool_groups": "folded",
        "nested": False,
        "tool_label": "command",
    },
    "autofix": True,
    "automerge": False,
    "watcher": True,
    "hide_closed_pulls": True,
    "description_editor": "rich",
    "stars": [],
    "views": [],
    "console_views": [],
    "aliases": [],
    "people": {},
    "read": {"boundary": None, "marks": []},
    "collapsed": [],
    "dismissed": [],
    "unread_tabs": [],
    "viewed_tabs": [],
    "lens": None,
    "drafts": {},
    "create_draft": None,
    "workspaces": {
        "order": [],
        "hidden": [],
        "colors": {},
        "expanded": [],
        "tabs": [],
        "last_canvas": {},
    },
    "settings_artifact_id": None,
}

_VIEW_REQUEST: dict[str, JsonValue] = {
    "kinds": ["Issue"],
    "filters": [{"field": "owner", "op": "re", "value": "^(ada)$"}],
}

_VIEW: dict[str, JsonValue] = {"id": "v1", "name": "Mine", "request": _VIEW_REQUEST}

_CONSOLE_VIEW: dict[str, JsonValue] = {
    "id": "c1",
    "name": "Atlas live",
    "pinned": False,
    "created": "2026-10-01T09:00:00.000Z",
    "agents": ["atlas-*"],
    "rooms": [],
    "clis": ["claude"],
    "level": 2,
    "range": {"live": True},
}

_WINDOW: dict[str, JsonValue] = {
    "live": False,
    "since": "2026-10-01T09:00:00.000Z",
    "until": None,
}

_RELATION: dict[str, JsonValue] = {
    "option": "narrows:out",
    "target": {"id": "i1", "kind": "Issue", "seq": 7},
}

_CREATE_DRAFT: dict[str, JsonValue] = {
    "kind": "Issue",
    "title": "T",
    "description": "",
    "fields": {"confidence": "0.5"},
    "chips": {"priority": 20, "labels": ["a"], "owner": None},
    "relations": [_RELATION],
}


def test_nothing_stored_reads_as_the_defaults() -> None:
    assert stored_preferences(None).model_dump() == _DEFAULTS


def test_the_keys_set_override_their_defaults_and_unknown_ones_are_dropped() -> None:
    read = stored_preferences(
        {"theme": "system", "highlight_mentions": False, "retired": "x"},
    )
    assert read.model_dump() == {
        **_DEFAULTS,
        "theme": "system",
        "highlight_mentions": False,
    }


def test_a_value_its_key_does_not_take_is_refused() -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"chat_side": "middle"})


@pytest.mark.parametrize(
    "change",
    [{"app_bar": "bottom"}, {"app_bar_width": 159}, {"app_bar_width": 401}],
)
def test_the_app_bar_stands_top_or_left_at_a_width_it_can_hold(
    change: dict[str, JsonValue],
) -> None:
    left = Preferences.model_validate(
        {"app_bar": "left", "app_bar_width": 400, "app_bar_folded": True},
    )
    assert (left.app_bar, left.app_bar_width, left.app_bar_folded) == (
        "left",
        400,
        True,
    )
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate(change)


def test_a_skin_is_one_of_the_named_looks() -> None:
    assert Preferences.model_validate({"skin": "dos"}).skin == "dos"
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"skin": "cyber"})


_GREEN_ON_BLACK: Final[dict[str, JsonValue]] = {
    "text": "#00ff00",
    "background": "#000000",
    "bold": None,
    "palette": [
        "#171421",
        "#c01c28",
        "#26a269",
        "#a2734c",
        "#12488b",
        "#a347ba",
        "#2aa1b3",
        "#d0cfcc",
        "#5e5c64",
        "#f66151",
        "#33d17a",
        "#e9ad0c",
        "#2a7bde",
        "#c061cb",
        "#33c7de",
        "#ffffff",
    ],
    "bold_is_bright": True,
}
"""GNOME Terminal's Green on black over its GNOME palette: the old default, now a set
a user may have saved."""


def test_terminal_colors_follow_the_theme_until_a_set_is_saved_which_is_kept_as_saved() -> (
    None
):
    # Nothing stored, as for everyone who never picked one: no set, so the UI draws the theme's.
    assert stored_preferences(None).terminal_colors is None
    assert stored_preferences({"theme": "light"}).terminal_colors is None
    # A stored set reads back whole, the old default included: it may have been chosen.
    kept = stored_preferences({"terminal_colors": _GREEN_ON_BLACK}).terminal_colors
    assert kept is not None
    assert kept.model_dump() == _GREEN_ON_BLACK
    assert "terminal_colors" in ASSISTANT_KEYS


def test_a_saved_terminal_set_holds_a_terminals_shape() -> None:
    whole = _GREEN_ON_BLACK
    tango = ["#2e3436", *["#cc0000"] * 15]
    chosen = Preferences.model_validate(
        {"terminal_colors": {**whole, "palette": tango, "bold": "#ffffff"}},
    ).terminal_colors
    assert chosen is not None
    assert (chosen.palette, chosen.bold, chosen.text) == (tango, "#ffffff", "#00ff00")
    for wrong in (
        {**whole, "palette": tango[:15]},
        {**whole, "palette": [*tango, "#000000"]},
        {**whole, "text": "green"},
        {**whole, "background": "#FFFFFF"},
        {**whole, "bold": "#fff"},
        {**whole, "cursor": "#ffffff"},
        {"palette": tango},
    ):
        with pytest.raises(pydantic.ValidationError):
            Preferences.model_validate({"terminal_colors": wrong})


@pytest.mark.asyncio
async def test_a_null_terminal_set_takes_the_stored_one_away_so_the_theme_draws_again() -> (
    None
):
    conn = cast(
        MockConnection,
        AsyncMock(fetchrow=AsyncMock(return_value={"preferences": {}})),
    )
    written = await write_preferences(
        cast("Conn", conn),
        user_id=_USER,
        change={"terminal_colors": None},
    )
    assert written is not None
    assert written.terminal_colors is None
    conn.fetchrow.assert_awaited_once_with(
        "UPDATE users SET preferences = "
        "(coalesce(preferences, '{}'::jsonb) || $1::jsonb) - $2::text[] "
        "WHERE id = $3 RETURNING preferences",
        {},
        [
            "terminal_colors",
            "chat_style",
            "chat_tool_calls",
            "chat_provider",
            "terminal_placement",
        ],
        _USER,
    )


def test_the_theme_draws_its_own_colours_until_the_user_or_their_agent_picks_theirs() -> (
    None
):
    assert stored_preferences(None).theme_colors is None
    picked = {"ground": "#e8e6dc", "accent": "#d97757"}
    kept = stored_preferences({"theme_colors": picked}).theme_colors
    assert kept is not None
    assert kept.model_dump() == picked
    only_accent = Preferences.model_validate({"theme_colors": {"accent": "#d97757"}})
    assert only_accent.theme_colors is not None
    assert only_accent.theme_colors.model_dump() == {
        "ground": None,
        "accent": "#d97757",
    }
    assert "theme_colors" in ASSISTANT_KEYS
    assert "theme_colors" in AGENT_KEYS


@pytest.mark.parametrize(
    "wrong",
    [
        {"ground": "warm"},
        {"ground": "#E8E6DC"},
        {"accent": "#d97"},
        {"accent": "#d9775780"},
        {"ground": "#e8e6dc", "text": "#141413"},
    ],
)
def test_theme_colours_are_lowercase_hex_and_only_the_ground_and_accent(
    wrong: dict[str, JsonValue],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"theme_colors": wrong})


def test_reduce_motion_is_off_until_the_user_turns_it_on_and_an_agent_may_set_it() -> (
    None
):
    # Dan (2026-12-19): "a toggle for reduced motion"; off, the device's own setting still reduces it.
    assert stored_preferences(None).reduce_motion is False
    assert stored_preferences({"reduce_motion": True}).reduce_motion is True
    assert "reduce_motion" in AGENT_KEYS
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"reduce_motion": "on"})


def test_scanlines_are_on_until_the_user_turns_them_off() -> None:
    assert stored_preferences(None).scanlines is True
    assert stored_preferences({"scanlines": False}).scanlines is False
    assert "scanlines" in ASSISTANT_KEYS
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"scanlines": "off"})


def test_native_sagent_is_the_default_and_legacy_lead_round_trips() -> None:
    assert stored_preferences(None).assistant_prompt == "sagent"
    assert (
        stored_preferences({"assistant_prompt": "sagent"}).assistant_prompt == "sagent"
    )
    assert "assistant_prompt" in ASSISTANT_KEYS
    assert stored_preferences({"assistant_prompt": "lead"}).model_dump(
        mode="json",
        include={"assistant_prompt"},
    ) == {"assistant_prompt": "lead"}
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"assistant_prompt": "claude"})


def test_workspace_preferences_keep_the_tab_bars_groups_tabs_and_last_canvas() -> None:
    group, tab = (
        "22222222-2222-2222-2222-222222222222",
        "44444444-4444-4444-4444-444444444444",
    )
    saved = {
        "order": [group],
        "hidden": ["33333333-3333-3333-3333-333333333333"],
        "colors": {group: "purple"},
        "expanded": [group],
        "tabs": [tab],
        "last_canvas": {group: tab},
    }
    assert (
        Preferences.model_validate({"workspaces": saved}).workspaces.model_dump()
        == saved
    )


@pytest.mark.parametrize(
    "workspaces",
    [{"colors": {"g": "teal"}}, {"pinned": []}, {"tabs": ["t"] * 501}],
)
def test_a_group_colour_is_one_of_chromes_and_workspace_pins_are_gone(
    workspaces: dict[str, JsonValue],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"workspaces": workspaces})


def test_the_assistants_keys_are_exactly_the_settings_the_document_shows() -> None:
    marked = {
        name
        for name, field in Preferences.model_fields.items()
        if field.json_schema_extra == SETTING
    }
    assert marked == ASSISTANT_KEYS


@pytest.mark.parametrize("folder", ["", "~", "~/work/web", "/srv/repo"])
def test_a_run_folder_is_home_or_a_path_a_run_takes(folder: str) -> None:
    assert stored_preferences({"cli_folder": folder}).cli_folder == folder


@pytest.mark.parametrize("folder", ["work/web", "~/a\nb", "/" + "a" * 1_024])
def test_a_run_folder_a_run_would_refuse_is_refused(folder: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"cli_folder": folder})


@pytest.mark.parametrize("host", ["", "dans-macbook-pro", "gpu1", "a" * 63])
def test_a_default_host_is_unset_or_a_hosts_name(host: str) -> None:
    assert stored_preferences({"default_host": host}).default_host == host


def test_the_person_or_their_agent_when_asked_picks_the_default_host() -> None:
    assert "default_host" in AGENT_KEYS


@pytest.mark.parametrize("host", [None, "Dans Mac", "-gpu", "gpu_1", "a" * 64, 3])
def test_a_default_host_no_host_could_be_named_is_refused(host: object) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"default_host": host})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "stored", "sent"),
    [("chat_provider", "codex", "claude"), ("terminal_placement", "side", "bottom")],
)
async def test_a_retired_key_reads_as_nothing_and_is_refused_on_write(
    key: str,
    stored: str,
    sent: str,
) -> None:
    assert key not in stored_preferences({key: stored}).model_dump()
    conn = cast(MockConnection, AsyncMock())
    with pytest.raises(ValueError, match=f"No such preference: {key}"):
        await write_preferences(cast("Conn", conn), user_id=_USER, change={key: sent})
    conn.fetchrow.assert_not_awaited()


_TERMINAL: Final = {
    "view": "terminal",
    "density": "verbose",
    "thinking": True,
    "output_lines": [3, 1],
    "times": True,
    "tool_groups": "open",
    "nested": True,
    "tool_label": "description",
}
"""A ``chat_view`` that sets every option away from its default."""


def test_chat_draws_its_own_lines_until_the_user_picks_another_view() -> None:
    assert stored_preferences(None).chat_view == ChatView()
    assert (
        stored_preferences({"chat_view": _TERMINAL}).chat_view.model_dump() == _TERMINAL
    )
    assert "chat_view" in ASSISTANT_KEYS
    # The switch it replaced is no preference now: a stored one is ignored.
    assert (
        "chat_tool_calls"
        not in stored_preferences({"chat_tool_calls": False}).model_dump()
    )


def test_a_stored_chat_view_option_no_longer_known_is_ignored() -> None:
    # Chat's view dropped its messages option (Dan: messages are collapsed by
    # default); a row that stored one still reads, keeping the options it knows.
    read = stored_preferences({"chat_view": {"messages": "open", "thinking": True}})
    chat_view = from_plain(_DEFAULTS["chat_view"], dict[str, JsonValue])
    assert read.chat_view.model_dump() == {**chat_view, "thinking": True}


@pytest.mark.parametrize(
    "view",
    [
        {"view": "tui"},
        {"density": "dense"},
        {"thinking": "yes"},
        {"output_lines": "some"},
        {"output_lines": [1]},
        {"output_lines": [1, 2, 3]},
        {"output_lines": [1, -1]},
        {"times": 1},
        {"tool_groups": "closed"},
        {"tool_groups": False},
        {"tool_label": "summary"},
        {"messages": "open"},
        {"theme": "dark"},
    ],
)
def test_a_chat_view_takes_only_its_options_each_of_its_type(
    view: dict[str, object],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"chat_view": view})


def test_autofix_is_on_until_the_user_or_their_agent_turns_it_off() -> None:
    assert stored_preferences(None).autofix is True
    assert stored_preferences({"autofix": False}).autofix is False
    # A canvas's agent sets it when the person asks it to.
    assert "autofix" in ASSISTANT_KEYS
    assert Preferences.model_json_schema()["properties"]["autofix"]["x-setting"]


def test_automerge_is_off_until_the_user_or_their_agent_turns_it_on() -> None:
    assert stored_preferences(None).automerge is False
    assert stored_preferences({"automerge": True}).automerge is True
    # A canvas's agent sets it when the person asks it to, as it sets ``autofix``.
    assert "automerge" in ASSISTANT_KEYS
    assert Preferences.model_json_schema()["properties"]["automerge"]["x-setting"]


@pytest.mark.parametrize("editor", ["rich", "markdown"])
def test_a_description_opens_in_rich_text_until_the_user_picks_markdown(
    editor: str,
) -> None:
    assert stored_preferences(None).description_editor == "rich"
    assert (
        stored_preferences({"description_editor": editor}).description_editor == editor
    )
    # The editor's own switch sets it: it is no setting of the document's.
    assert "description_editor" not in ASSISTANT_KEYS


@pytest.mark.parametrize("editor", ["Rich", "wysiwyg", "", None, True])
def test_any_other_description_editor_is_refused(editor: object) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"description_editor": editor})


@pytest.mark.asyncio
async def test_a_write_picks_a_chat_view_and_puts_it_back_dropping_the_retired_keys() -> (
    None
):
    conn = cast(
        MockConnection,
        AsyncMock(
            fetchrow=AsyncMock(return_value={"preferences": {"chat_view": _TERMINAL}}),
        ),
    )
    written = await write_preferences(
        cast("Conn", conn),
        user_id=_USER,
        change={"chat_view": _TERMINAL},
    )
    assert written is not None
    assert written.chat_view.view == "terminal"
    conn.fetchrow.assert_awaited_once_with(
        "UPDATE users SET preferences = "
        "(coalesce(preferences, '{}'::jsonb) || $1::jsonb) - $2::text[] "
        "WHERE id = $3 RETURNING preferences",
        {"chat_view": _TERMINAL},
        ["chat_style", "chat_tool_calls", "chat_provider", "terminal_placement"],
        _USER,
    )
    conn.fetchrow = cast(
        AsyncMockProtocol[object],
        AsyncMock(return_value={"preferences": {"theme": "light"}}),
    )
    reset = await write_preferences(
        cast("Conn", conn),
        user_id=_USER,
        change={"theme": "light", "chat_view": None},
    )
    assert reset is not None
    assert reset.chat_view == ChatView()
    conn.fetchrow.assert_awaited_once_with(
        "UPDATE users SET preferences = "
        "(coalesce(preferences, '{}'::jsonb) || $1::jsonb) - $2::text[] "
        "WHERE id = $3 RETURNING preferences",
        {"theme": "light"},
        [
            "chat_view",
            "chat_style",
            "chat_tool_calls",
            "chat_provider",
            "terminal_placement",
        ],
        _USER,
    )


@pytest.mark.parametrize("size", ["13px", "16pt", "9.5px", "99pt"])
def test_a_terminal_font_size_is_px_or_pt(size: str) -> None:
    assert (
        Preferences.model_validate({"terminal_font_size": size}).terminal_font_size
        == size
    )


@pytest.mark.parametrize("size", ["0px", "100px", "16em", "16", "1.25px", "16 pt"])
def test_any_other_terminal_font_size_is_refused(size: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"terminal_font_size": size})


def test_the_app_keeps_ctrl_p_until_the_user_or_their_agent_leaves_it_to_print() -> (
    None
):
    assert stored_preferences(None).keys_ctrl_p is True
    assert stored_preferences({"keys_ctrl_p": False}).keys_ctrl_p is False
    assert "keys_ctrl_p" in ASSISTANT_KEYS
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"keys_ctrl_p": "no"})


def test_ctrl_c_copies_until_the_user_or_their_agent_makes_it_interrupt() -> None:
    assert stored_preferences(None).keys_ctrl_c_interrupts is False
    stored = stored_preferences({"keys_ctrl_c_interrupts": True})
    assert stored.keys_ctrl_c_interrupts is True
    assert "keys_ctrl_c_interrupts" in ASSISTANT_KEYS
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"keys_ctrl_c_interrupts": "yes"})


def test_the_app_bar_is_pinned_until_the_user_or_their_agent_unpins_it() -> None:
    assert stored_preferences(None).app_bar_pinned is True
    assert stored_preferences({"app_bar_pinned": False}).app_bar_pinned is False
    assert "app_bar_pinned" in ASSISTANT_KEYS
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"app_bar_pinned": "no"})


@pytest.mark.parametrize("font", ["system", "inter", "source_sans_3", "nunito_sans"])
def test_a_font_is_the_systems_or_one_the_app_serves(font: str) -> None:
    assert Preferences.model_validate({"font": font}).font == font
    assert "font" in ASSISTANT_KEYS


@pytest.mark.parametrize("font", ["Inter", "comic_sans", "", "ibm-plex-sans"])
def test_any_other_font_is_refused(font: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"font": font})


@pytest.mark.parametrize(
    "change",
    [
        {"interface_text_size": 11},
        {"interface_text_size": 20},
        {"chat_text_size": 10},
        {"chat_text_size": 24},
        {"canvas_text_size": 11},
        {"canvas_text_size": 20},
    ],
)
def test_text_sizes_take_their_whole_px_bounds(change: dict[str, JsonValue]) -> None:
    key = next(iter(change))
    assert Preferences.model_validate(change).model_dump()[key] == change[key]
    assert key in ASSISTANT_KEYS


@pytest.mark.parametrize(
    "change",
    [
        {"interface_text_size": 10},
        {"interface_text_size": 21},
        {"chat_text_size": 9},
        {"chat_text_size": 25},
        {"chat_text_size": 13.5},
        {"chat_text_size": "13"},
        {"chat_text_size": None},
        {"canvas_text_size": 10},
        {"canvas_text_size": 21},
    ],
)
def test_a_text_size_past_its_bounds_or_not_whole_px_is_refused(
    change: dict[str, JsonValue],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate(change)


def test_chat_stands_centred_52_characters_wide_until_the_user_or_their_agent_moves_it() -> (
    None
):
    read = stored_preferences(None)
    assert (read.chat_align, read.chat_width) == ("center", 52)
    assert {"chat_align", "chat_width"} <= AGENT_KEYS


@pytest.mark.parametrize(
    "change",
    [
        {"chat_align": "left"},
        {"chat_align": "center"},
        {"chat_width": 40},
        {"chat_width": 96},
    ],
)
def test_chat_aligns_centre_or_left_at_a_width_in_whole_characters(
    change: dict[str, JsonValue],
) -> None:
    key = next(iter(change))
    assert Preferences.model_validate(change).model_dump()[key] == change[key]


@pytest.mark.parametrize(
    "change",
    [
        {"chat_align": "right"},
        {"chat_align": None},
        {"chat_width": 39},
        {"chat_width": 97},
        {"chat_width": 52.5},
        {"chat_width": "52"},
    ],
)
def test_any_other_chat_alignment_or_width_is_refused(
    change: dict[str, JsonValue],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate(change)


def test_a_display_keeps_its_own_sizes_and_follows_the_default_for_the_rest() -> None:
    sizes = {
        "2560x1440": {
            "label": "2560 × 1440",
            "interface_text_size": 16,
            "chat_text_size": None,
        },
        "1512x982": {
            "label": "Built-in Retina Display",
            "chat_text_size": 15,
            "canvas_text_size": 12,
        },
    }
    read = stored_preferences({"display_text_sizes": sizes})
    assert read.display_text_sizes["2560x1440"].interface_text_size == 16
    assert read.display_text_sizes["2560x1440"].chat_text_size is None
    assert read.display_text_sizes["1512x982"].interface_text_size is None
    assert read.display_text_sizes["1512x982"].canvas_text_size == 12
    assert read.display_text_sizes["2560x1440"].canvas_text_size is None
    assert read.chat_text_size == 13
    # The user's own record, which Settings' displays manage: not the assistant's.
    assert "display_text_sizes" not in ASSISTANT_KEYS


@pytest.mark.parametrize(
    "sizes",
    [
        {"wide": {"label": "x"}},
        {"0x900": {"label": "x"}},
        {"1440x900": {"label": "x", "chat_text_size": 30}},
        {"1440x900": {"label": "x", "interface_text_size": 10}},
        {"1440x900": {"label": "x", "canvas_text_size": 21}},
        {"1440x900": {"chat_text_size": 14}},
        {"1440x900": {"label": "x", "zoom": 2}},
        {f"{1000 + n}x900": {"label": "x"} for n in range(51)},
    ],
)
def test_a_display_that_is_not_a_size_or_holds_a_size_past_bounds_is_refused(
    sizes: dict[str, JsonValue],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"display_text_sizes": sizes})


_USER = uuid.UUID("11111111-1111-1111-1111-111111111111")


@pytest.mark.asyncio
async def test_a_write_sets_and_resets_keys_in_one_statement() -> None:
    conn = cast(
        MockConnection,
        AsyncMock(fetchrow=AsyncMock(return_value={"preferences": {"theme": "light"}})),
    )

    written = await write_preferences(
        cast("Conn", conn),
        user_id=_USER,
        change={"theme": "light", "chat_side": None},
    )

    assert written == Preferences(theme="light")
    conn.fetchrow.assert_awaited_once_with(
        "UPDATE users SET preferences = "
        "(coalesce(preferences, '{}'::jsonb) || $1::jsonb) - $2::text[] "
        "WHERE id = $3 RETURNING preferences",
        {"theme": "light"},
        [
            "chat_side",
            "chat_style",
            "chat_tool_calls",
            "chat_provider",
            "terminal_placement",
        ],
        _USER,
    )


@pytest.mark.asyncio
async def test_a_chat_view_is_stored_as_the_options_that_differ_from_their_defaults() -> (
    None
):
    # As VS Code's settings.json and Firefox's prefs.js: an option at its default is
    # not kept, so a default changed later reaches everyone who did not choose it.
    # Any other key keeps what was saved, a default too.
    conn = cast(
        MockConnection,
        AsyncMock(fetchrow=AsyncMock(return_value={"preferences": {}})),
    )
    chat_view = from_plain(_DEFAULTS["chat_view"], dict[str, JsonValue])

    await write_preferences(
        cast("Conn", conn),
        user_id=_USER,
        change={
            "chat_view": {**chat_view, "thinking": True},
            "theme": "dark",
            "read": _DEFAULTS["read"],
            "workspaces": {"order": ["w1"], "hidden": []},
        },
    )

    conn.fetchrow.assert_awaited_once_with(
        "UPDATE users SET preferences = "
        "(coalesce(preferences, '{}'::jsonb) || $1::jsonb) - $2::text[] "
        "WHERE id = $3 RETURNING preferences",
        {
            "chat_view": {"thinking": True},
            "theme": "dark",
            "read": _DEFAULTS["read"],
            "workspaces": {
                **from_plain(_DEFAULTS["workspaces"], dict[str, JsonValue]),
                "order": ["w1"],
            },
        },
        ["chat_style", "chat_tool_calls", "chat_provider", "terminal_placement"],
        _USER,
    )


@pytest.mark.asyncio
async def test_a_write_for_a_user_who_is_gone_is_none() -> None:
    conn = cast(MockConnection, AsyncMock(fetchrow=AsyncMock(return_value=None)))
    assert (
        await write_preferences(
            cast("Conn", conn),
            user_id=_USER,
            change={"theme": "light"},
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"colour": "red", "theme": None}, "No such preference: colour"),
        ({"theme": "blue"}, "theme: "),
        ({"description_editor": "html"}, "description_editor: "),
        ({"chat_side": "right", "highlight_mentions": "yes"}, "highlight_mentions: "),
    ],
)
async def test_a_key_or_value_the_preferences_do_not_take_writes_nothing(
    change: dict[str, object],
    message: str,
) -> None:
    conn = cast(MockConnection, AsyncMock())
    with pytest.raises(ValueError, match=message):
        await write_preferences(cast("Conn", conn), user_id=_USER, change=change)
    assert not conn.fetchrow.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"colour": "red", "size": 3}, "No such preference: colour, size"),
        (
            {
                "theme": "blue",
                "display_text_sizes": {
                    "1440x900": {"label": "x", "chat_text_size": 30},
                },
            },
            "theme: [^;]+; display_text_sizes.1440x900.chat_text_size: ",
        ),
    ],
    ids=["unknown keys", "bad values"],
)
async def test_a_refused_write_names_every_key_and_where_in_it_the_value_is_wrong(
    change: dict[str, object],
    message: str,
) -> None:
    conn = cast(MockConnection, AsyncMock())
    with pytest.raises(ValueError, match=f"^{message}"):
        await write_preferences(cast("Conn", conn), user_id=_USER, change=change)


def test_the_user_data_keys_round_trip_whole() -> None:
    kept: dict[str, JsonValue] = {
        "stars": ["a", "b"],
        "views": [_VIEW],
        "console_views": [
            _CONSOLE_VIEW,
            {**_CONSOLE_VIEW, "id": "c2", "range": _WINDOW},
        ],
        "aliases": ["ada"],
        "people": {"dan": {"name": "Dan", "type": "person"}},
        "read": {"boundary": "2026-10-01T00:00:00Z", "marks": ["c1"]},
        "collapsed": ["open"],
        "viewed_tabs": ["c1"],
        "lens": "graph",
        "drafts": {"i1:description": {"text": "hi", "base": {"a": [1, None]}}},
        "create_draft": {
            **_CREATE_DRAFT,
            "relations": [
                {
                    "option": "narrows:out",
                    "target": {"id": "i1", "kind": "Issue", "seq": 7, "title": None},
                },
            ],
        },
    }
    assert stored_preferences(kept).model_dump(mode="json", include=set(kept)) == kept


def test_a_draft_names_its_base_even_when_unset() -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate({"drafts": {"i1:title": {"text": "x"}}})
    read = Preferences.model_validate(
        {"drafts": {"i1:title": {"text": "x", "base": None}}},
    )
    assert read.drafts["i1:title"].base is None


def test_a_draft_base_up_to_100_000_json_bytes_is_kept_and_no_more() -> None:
    fits = "x" * 99_998
    kept = Preferences.model_validate(
        {"drafts": {"i1:title": {"text": "", "base": fits}}},
    )
    assert kept.drafts["i1:title"].base == fits
    with pytest.raises(pydantic.ValidationError) as refused:
        Preferences.model_validate(
            {"drafts": {"i1:title": {"text": "", "base": "x" * 99_999}}},
        )
    assert [error["msg"] for error in refused.value.errors()] == [
        "Value error, is larger than 100000 bytes",
    ]


@pytest.mark.parametrize(
    "window",
    [
        {"live": False, "since": None, "until": None},
        {"live": False, "since": None, "until": "2026-10-01T09:00:00Z"},
        {
            "live": False,
            "since": "2026-10-01T09:00:00Z",
            "until": "2026-10-01T09:00:00Z",
        },
        {
            "live": False,
            "since": "2026-10-01T10:00:00+02:00",
            "until": "2026-10-01T09:00:00Z",
        },
    ],
)
def test_a_console_window_may_be_open_or_end_where_it_starts(
    window: dict[str, JsonValue],
) -> None:
    kept = Preferences.model_validate(
        {"console_views": [{**_CONSOLE_VIEW, "range": window}]},
    )
    assert kept.console_views[0].range.model_dump() == window


def test_a_time_with_no_offset_is_refused_and_says_why() -> None:
    with pytest.raises(pydantic.ValidationError) as refused:
        Preferences.model_validate(
            {"console_views": [{**_CONSOLE_VIEW, "created": "2026-10-01T09:00:00"}]},
        )
    assert [error["msg"] for error in refused.value.errors()] == [
        "Value error, is a time with no offset",
    ]


def _change_key(change: dict[str, JsonValue]) -> str:
    return next(iter(change))


@pytest.mark.parametrize(
    "change",
    [
        {"stars": ["x"] * 2_001},
        {"stars": ["x" * 101]},
        {"views": [_VIEW] * 201},
        {"views": [{**_VIEW, "name": "n" * 201}]},
        {
            "views": [
                {
                    **_VIEW,
                    "request": {
                        **_VIEW_REQUEST,
                        "filters": [{"field": "f", "op": "like", "value": ""}],
                    },
                },
            ],
        },
        {"views": [{**_VIEW, "extra": 1}]},
        {"console_views": [_CONSOLE_VIEW] * 201},
        {"console_views": [{**_CONSOLE_VIEW, "name": "n" * 201}]},
        {"console_views": [{**_CONSOLE_VIEW, "agents": ["a"] * 101}]},
        {"console_views": [{**_CONSOLE_VIEW, "rooms": ["r" * 201]}]},
        {"console_views": [{**_CONSOLE_VIEW, "level": 5}]},
        {"console_views": [{**_CONSOLE_VIEW, "created": "yesterday"}]},
        {"console_views": [{**_CONSOLE_VIEW, "created": "2026-10-01T09:00:00"}]},
        {"console_views": [{**_CONSOLE_VIEW, "extra": 1}]},
        {"console_views": [{**_CONSOLE_VIEW, "range": {"live": True, "since": None}}]},
        {"console_views": [{**_CONSOLE_VIEW, "range": {**_WINDOW, "since": "soon"}}]},
        {
            "console_views": [
                {
                    **_CONSOLE_VIEW,
                    "range": {
                        "live": False,
                        "since": "2026-10-01T10:00:00Z",
                        "until": "2026-10-01T09:00:00Z",
                    },
                },
            ],
        },
        {"aliases": ["a"] * 51},
        {"aliases": ["a" * 201]},
        {"people": {f"p{n}": {"name": "P", "type": "person"} for n in range(1_001)}},
        {"people": {"p": {"name": "P", "type": "robot"}}},
        {"read": {"boundary": None, "marks": ["m"] * 5_001}},
        {"read": {"boundary": None}},
        {"collapsed": ["c"] * 501},
        {"viewed_tabs": ["c"] * 501},
        {"drafts": {f"d{n}": {"text": "", "base": None} for n in range(201)}},
        {"drafts": {"d": {"text": "x" * 100_001, "base": None}}},
        {"drafts": {"d": {"text": "", "base": "x" * 100_001}}},
        {"create_draft": {**_CREATE_DRAFT, "title": "x" * 100_001}},
        {"create_draft": {**_CREATE_DRAFT, "chips": {"labels": ["x" * 100_001]}}},
        {"create_draft": {**_CREATE_DRAFT, "relations": [_RELATION] * 101}},
        {"create_draft": {**_CREATE_DRAFT, "kind": None}},
        {"lens": 3},
    ],
    ids=_change_key,
)
def test_a_value_past_its_bound_or_type_is_refused(
    change: dict[str, JsonValue],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        Preferences.model_validate(change)


def test_the_settings_an_agent_sees_are_every_assistant_key_whole_and_resettable() -> (
    None
):
    schema = assistant_settings_schema()
    keys = from_plain(schema["properties"], dict[str, dict[str, JsonValue]])
    assert set(keys) == AGENT_KEYS
    # What the next agent loads, what agents do to pull requests, and their watcher,
    # stay the person's.
    assert {
        "cli_folder",
        "autofix",
        "automerge",
        "watcher",
    } == ASSISTANT_KEYS - AGENT_KEYS
    assert "$ref" not in to_json(schema).decode()
    assert (schema["type"], schema["additionalProperties"]) == ("object", False)
    for key, offered in keys.items():
        members = from_plain(offered["anyOf"], list[dict[str, JsonValue]])
        assert members[1] == {"type": "null"}, key
        # Said once, beside the choices: a model's own docstring may stay inside.
        assert members[0].get("description") != offered["description"], key
        assert offered["description"] == (Preferences.model_fields[key].description), (
            key
        )
    canvas = from_plain(keys["canvas_text_size"]["anyOf"], list[dict[str, JsonValue]])
    assert (canvas[0]["minimum"], canvas[0]["maximum"]) == (11, 20)


def test_inlining_replaces_every_ref_in_lists_objects_and_definitions() -> None:
    defs: dict[str, JsonValue] = {
        "Size": {"type": "integer", "minimum": 10, "title": "Size"},
        "Pair": {"type": "array", "prefixItems": [{"$ref": "#/$defs/Size"}]},
    }
    schema: JsonValue = {
        "title": "Change",
        "anyOf": [{"$ref": "#/$defs/Pair"}, {"type": "null"}],
        "properties": {"size": {"$ref": "#/$defs/Size", "x-setting": True}},
        "enum": ["a", "b"],
    }

    assert inline_refs(schema, defs) == {
        "anyOf": [
            {"type": "array", "prefixItems": [{"type": "integer", "minimum": 10}]},
            {"type": "null"},
        ],
        "properties": {"size": {"type": "integer", "minimum": 10}},
        "enum": ["a", "b"],
    }


def test_a_canvas_agent_sees_the_ui_settings_alone_the_defaults_filling_the_rest() -> (
    None
):
    view = assistant_view({"font": "geist", "stars": ["a"], "retired_key": 1})
    assert set(view) == ASSISTANT_KEYS
    assert (view["font"], view["chat_text_size"]) == ("geist", 13)
    assert assistant_view(None)["canvas_text_size"] == 14


@pytest.mark.asyncio
async def test_a_users_preferences_are_read_as_stored() -> None:
    conn = cast(
        MockConnection,
        AsyncMock(fetchval=AsyncMock(return_value={"home": "empty"})),
    )

    stored = await read_preferences(cast("Conn", conn), user_id=_USER)

    assert stored == {"home": "empty"}
    conn.fetchval.assert_awaited_once_with(
        "SELECT preferences FROM users WHERE id = $1",
        _USER,
    )


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
