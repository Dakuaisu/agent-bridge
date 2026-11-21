from __future__ import annotations

from pathlib import Path

import pytest
import tui_scenes as scenes

from agent_bridge.tui.canvas import Canvas
from agent_bridge.tui.modals import Button, ChoiceField, Confirm, Form, LineField, Palette, TextField, ToggleField, Viewer
from agent_bridge.tui.text import width
from agent_bridge.tui.theme import Style
from test_tui import app_for


@pytest.mark.parametrize("surface", ["welcome", "dashboard", "projects", "confirm", "choice", "toggle", "button", "viewer"])
def test_paste_never_dispatches_actions_without_a_text_target(tmp_path: Path, surface: str) -> None:
    folder = scenes.running(tmp_path, hold_lock=False)[0] if surface == "dashboard" else scenes.blank(tmp_path)
    app = app_for(folder)
    pressed: list[str] = []
    field: ChoiceField | ToggleField | None = None
    button = Button("Do it", lambda _modal, _app: pressed.append("pressed"), hotkey="x")
    if surface == "projects":
        app.key("ctrl-a")
    elif surface == "confirm":
        app.push(Confirm("Confirm", "Confirm action", [button]))
    elif surface in ("choice", "toggle", "button"):
        field = ChoiceField("Choice", ["first", "second"]) if surface == "choice" else ToggleField("Toggle")
        app.push(Form("Form", [field], [button], focus=1 if surface == "button" else 0))
    elif surface == "viewer":
        app.act_help()
    before = list(app.modals)

    app.paste("rx \nq")

    assert app.modals == before
    assert not pressed and not app.quit and not app.runner.jobs
    if surface == "projects":
        assert app.screen == "projects"
    if isinstance(field, ChoiceField):
        assert field.index == 0
    elif surface == "toggle" and isinstance(field, ToggleField):
        assert not field.value


@pytest.mark.parametrize("multiline", [False, True])
def test_paste_inserts_text_without_submitting_or_changing_focus(tmp_path: Path, multiline: bool) -> None:
    app = app_for(scenes.blank(tmp_path))
    field = TextField("Text") if multiline else LineField("Text")
    pressed: list[str] = []
    form = Form("Form", [field], [Button("Submit", lambda _form, _app: pressed.append("pressed"))])
    app.push(form)

    app.paste("cafe\u0301\tfirst\nsecond")

    assert field.value == ("cafe\u0301    first\nsecond" if multiline else "cafe\u0301 first second")
    assert form.focus == 0 and not pressed and app.modals[-1] is form
    assert "cafe\u0301" in "\n".join(app.render(30, 100).text())


def test_paste_in_viewer_search_inserts_text_without_closing_or_submitting(tmp_path: Path) -> None:
    app = app_for(scenes.blank(tmp_path))
    app.act_help()
    viewer = app.modals[-1]
    assert isinstance(viewer, Viewer)
    app.key("/")

    app.paste("quit\nq\tstop")

    assert viewer.search is not None and viewer.search.text == "quit q stop"
    assert viewer.query == "" and app.modals[-1] is viewer and not app.quit


def test_paste_in_command_palette_remains_search_text(tmp_path: Path) -> None:
    app = app_for(scenes.blank(tmp_path))
    app.key(":")
    palette = app.modals[-1]
    assert isinstance(palette, Palette)

    app.paste("read\nplan")

    assert palette.edit.text == "read plan" and app.modals[-1] is palette and not app.runner.jobs


def test_init_completion_does_not_replace_a_newly_selected_project(tmp_path: Path) -> None:
    first = scenes.blank(tmp_path, with_contract=True)
    second = scenes.plan_review(tmp_path)
    app = app_for(first)
    app.key("i")
    app.key("ctrl-s")
    init = app.runner.jobs[-1]
    (first / "bridge.toml").write_text('version = 1\n[project]\nname = "first"\n')
    app.open(second)

    init.proc.code = 0
    app.tick()

    assert app.repo == second.resolve()
    check = app.runner.jobs[-1]
    assert check.argv == ["check", "--repo", str(first.resolve())]
    assert check.cwd == first.resolve()


def test_setup_check_for_another_project_does_not_offer_its_adoption(tmp_path: Path) -> None:
    first = scenes.blank(tmp_path, with_contract=True)
    second = scenes.plan_review(tmp_path)
    app = app_for(first)
    app.key("i")
    app.key("ctrl-s")
    (first / "bridge.toml").write_text('version = 1\n[project]\nname = "first"\n')
    app.runner.jobs[-1].proc.code = 0
    app.tick()
    check = app.runner.jobs[-1]
    app.open(second)

    check.proc.code = 0
    app.tick()

    viewer = app.modals[-1]
    assert isinstance(viewer, Viewer)
    assert not any(key == "a" for key, _, _ in viewer.actions)
    app.key("a")
    assert app.repo == second.resolve() and app.modals[-1] is viewer and not app.runner.jobs


def test_setup_check_still_offers_adoption_for_its_project(tmp_path: Path) -> None:
    first = scenes.blank(tmp_path, with_contract=True)
    app = app_for(first)
    app.key("i")
    app.key("ctrl-s")
    (first / "bridge.toml").write_text('version = 1\n[project]\nname = "first"\n')
    app.runner.jobs[-1].proc.code = 0
    app.tick()
    app.runner.jobs[-1].proc.code = 0

    app.tick()

    viewer = app.modals[-1]
    assert isinstance(viewer, Viewer) and any(key == "a" for key, _, _ in viewer.actions)
    app.key("a")
    assert isinstance(app.modals[-1], Confirm)


def test_setup_check_adoption_does_not_follow_a_later_project_switch(tmp_path: Path) -> None:
    first = scenes.blank(tmp_path, with_contract=True)
    second = scenes.plan_review(tmp_path)
    app = app_for(first)
    app.key("i")
    app.key("ctrl-s")
    (first / "bridge.toml").write_text('version = 1\n[project]\nname = "first"\n')
    app.runner.jobs[-1].proc.code = 0
    app.tick()
    app.runner.jobs[-1].proc.code = 0
    app.tick()
    viewer = app.modals[-1]
    app.open(second)

    app.key("a")

    assert app.repo == second.resolve() and app.modals[-1] is viewer and not app.runner.jobs


def test_canvas_preserves_combining_marks_and_cell_positions() -> None:
    cv = Canvas(1, 8)

    end = cv.put(0, 1, "e\u0301\u0327漢\u0301x", Style(51))

    assert end == 5
    assert cv.chars[0][1:5] == ["e\u0301\u0327", "漢\u0301", "", "x"]
    assert "e\u0301\u0327漢\u0301x" in cv.runs(0)[1][1]
    assert cv.find("x") == (0, 4)
    assert width(cv.text()[0]) == 5
    assert "e\u0301\u0327漢\u0301x" in cv.to_html()


@pytest.mark.parametrize("column", [0, 1])
def test_overwriting_either_half_of_combined_wide_cell_clears_it(column: int) -> None:
    cv = Canvas(1, 4)
    cv.put(0, 0, "漢\u0301")

    cv.put(0, column, "x")

    assert cv.chars[0][:2] == (["x", " "] if column == 0 else [" ", "x"])


def test_combining_marks_at_clipping_boundaries_do_not_attach_to_other_cells() -> None:
    cv = Canvas(1, 3)
    cv.put(0, 0, "abc")

    end = cv.put(0, 1, "\u0301e\u0301x", max_x=2)

    assert end == 2
    assert cv.chars[0] == ["a", "e\u0301", "c"]


def test_bracketed_paste_decoder_preserves_split_markers_and_control_text() -> None:
    from agent_bridge.tui.input import InputDecoder

    decoder = InputDecoder()
    assert decoder.feed(list("\x1b[20")) == []
    assert decoder.feed(list("0~q\x03\n")) == []
    assert decoder.feed(list("\x1b[201")) == []

    assert decoder.feed(["~"]) == [("paste", "q\x03\n")]


def test_input_decoder_keeps_ordinary_escape_and_unbracketed_bursts() -> None:
    from agent_bridge.tui.input import InputDecoder

    decoder = InputDecoder()
    assert decoder.feed(["\x1b"]) == []
    assert decoder.flush() == []
    assert decoder.flush() == []
    assert decoder.flush() == ["\x1b"]

    assert decoder.feed(list("abc")) == [("paste", "abc")]


def test_split_paste_marker_survives_a_terminal_input_timeout() -> None:
    from agent_bridge.tui.input import InputDecoder

    decoder = InputDecoder()
    assert decoder.feed(["\x1b"]) == []
    assert decoder.flush() == []

    assert decoder.feed(list("[200~q\x1b[201~")) == [("paste", "q")]

