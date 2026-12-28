"""Tests for when PlantWidget writes the config (#27). Runs on Qt's offscreen platform."""
import json
import os

import pytest

from PyQt6.QtGui import QContextMenuEvent
from PyQt6.QtTest import QTest

import main

os.environ["QT_QPA_PLATFORM"] = "offscreen"   # after `import main`, which may force xcb on Wayland


class NoIdle:
    def idle_seconds(self):
        return 0.0


@pytest.fixture(scope="module")
def app():
    return main.QApplication.instance() or main.QApplication([])


@pytest.fixture
def widget(app, tmp_path):
    w = main.PlantWidget(main.PlantState(tmp_path / "config.json"), NoIdle())
    yield w
    w.deleteLater()


def saved(widget):
    return json.loads(widget.state.path.read_text())


def test_nothing_saves_periodically(widget):
    timers = widget.findChildren(main.QTimer)
    assert timers
    for t in timers:
        t.timeout.emit()   # fire each one by hand instead of waiting
    assert not widget.state.path.exists()


def test_changing_the_period_saves_it(widget):
    widget._change_period(5)
    assert saved(widget)["period_min"] == main.DEFAULT_PERIOD_MIN + 5


@pytest.mark.parametrize("method, key", [("_ask_period", "period_min"),
                                         ("_ask_idle_limit", "idle_limit_min")])
def test_dialog_saves_only_when_accepted(widget, monkeypatch, method, key):
    monkeypatch.setattr(main.QInputDialog, "getDouble", lambda *a: (42.0, False))
    getattr(widget, method)()
    assert not widget.state.path.exists()
    monkeypatch.setattr(main.QInputDialog, "getDouble", lambda *a: (42.0, True))
    getattr(widget, method)()
    assert saved(widget)[key] == 42.0


def test_finish_cue_fires_fireworks_and_closes_the_overlay(widget):
    widget.state.done_pending = True
    widget._tick_cue(10.0)   # long enough for all the confetti and fireworks to be due
    overlay = widget._confetti
    assert sum(q["kind"] == "spark" for q in overlay.particles) == 30 * len(main.CUE_FIREWORKS)
    for q in overlay.particles:
        q["age"] = q["life"]
    overlay._step()
    widget._tick_cue(0.05)
    assert widget._confetti is None


def finish_and_restart(widget, times=1):
    for _ in range(times):
        widget.state.progress = 1.0
        widget._restart()


def pot_distance(widget):
    """Pixels from the growing pot's centre to the nearest small pot's centre (negative = left)."""
    row = widget._finished
    nearest = row.width() - main.MINI_W // 2 if row.on_left else main.MINI_W // 2
    return row.x() + nearest - (widget.x() + main.VIEW_W // 2)


def test_new_session_keeps_the_finished_plant_beside_the_new_pot(widget):
    widget.move(500, 300)
    finish_and_restart(widget)
    row = widget._finished
    assert len(row.pots) == 1 and row.isVisible()
    assert widget.state.progress == 0.0 and widget._plant_t is not None
    assert pot_distance(widget) == -main.MINI_GAP_LEFT
    assert row.geometry().bottom() == widget.geometry().bottom()


def test_restarting_an_unfinished_plant_also_adds_a_pot(widget):
    widget.state.progress = 0.6
    widget._restart()
    assert len(widget._finished.pots) == 1
    assert widget.state.progress == 0.0
    widget._restart()   # still a seed being watered: nothing to keep yet
    assert len(widget._finished.pots) == 1


def test_only_the_latest_finished_plants_are_kept(widget):
    finish_and_restart(widget)
    first = widget._finished.pots[0]
    finish_and_restart(widget, main.MAX_FINISHED)
    assert len(widget._finished.pots) == main.MAX_FINISHED
    assert first not in widget._finished.pots


def test_finished_plants_follow_a_drag_and_switch_sides_at_the_screen_edge(widget):
    widget.show()
    widget.move(500, 300)
    finish_and_restart(widget)
    row = widget._finished
    widget.move(450, 250)
    assert pot_distance(widget) == -main.MINI_GAP_LEFT
    widget.move(-60, 250)   # the pot itself is still on the screen
    assert not row.on_left
    assert pot_distance(widget) == main.MINI_GAP_RIGHT


def test_the_finished_row_runs_no_timer(widget):
    finish_and_restart(widget)
    assert not widget._finished.findChildren(main.QTimer)


def menu_actions(widget, monkeypatch):
    """The right-click menu as {label: action}, without opening it."""
    shown = {}
    monkeypatch.setattr(main.QMenu, "exec", lambda menu, _: shown.update({a.text(): a for a in menu.actions()}))
    pos = main.QPoint(0, 0)
    widget.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, pos))
    return shown


def test_break_from_the_menu(widget, monkeypatch):
    widget.state.restart()
    widget.state.progress = 1.0
    menu_actions(widget, monkeypatch)["Start 5-minute break"].trigger()
    assert widget.state.break_left == main.BREAK_SECONDS
    assert widget._finished is None           # no new pot
    actions = menu_actions(widget, monkeypatch)
    assert "Start 5-minute break" not in actions and "Pause growth" not in actions
    actions["End break"].trigger()
    assert widget.state.break_left is None


def test_starting_growth_during_a_break_ends_it(widget, monkeypatch):
    menu_actions(widget, monkeypatch)["Start 5-minute break"].trigger()
    menu_actions(widget, monkeypatch)["Start growth"].trigger()
    assert widget.state.break_left is None and widget.state.started


def tick(widget, seconds):
    widget._last -= seconds   # pretend this much time has passed
    widget._tick()


def end_break(widget, progress):
    widget.state.restart()
    widget.state.progress = progress
    widget.state.start_break()
    widget.state.break_left = 0.5
    tick(widget, 1.0)
    assert widget._wake_t == 0.0 and widget._confetti is None


def test_plant_keeps_hopping_until_a_new_session(widget):
    end_break(widget, 1.0)
    starts = 0
    for _ in range(100):
        widget.state.acknowledge()            # what hovering does
        tick(widget, 1.0)
        starts += widget._wake_t == 0.0
    assert starts == 100 // 6                 # every 6 s
    assert widget._confetti is None
    widget._restart()
    for _ in range(5):
        tick(widget, 1.0)
    assert widget._wake_t is None and not widget.state.break_over


def test_a_click_stops_the_hopping_in_the_middle_of_a_session(widget):
    end_break(widget, 0.5)
    tick(widget, 0.5)
    QTest.mousePress(widget, main.Qt.MouseButton.LeftButton)
    QTest.mouseRelease(widget, main.Qt.MouseButton.LeftButton)
    assert not widget.state.break_over
    tick(widget, 0.5)
    assert widget._wake_t > 0.0               # the movement isn't cut short
    tick(widget, 1.0)
    assert widget._wake_t is None


def test_starting_growth_stops_the_hopping(widget):
    widget.state.break_over = True            # a break taken before the first session
    widget._toggle_pause()
    assert not widget.state.break_over


def test_hops_start_and_end_on_the_ground():
    for t in (None, 0.0, main.HOP_S, main.WAKE_S, main.WAKE_S + 1):
        assert main.hop_pose(t) == pytest.approx((0.0, 0.0), abs=1e-9)
    assert main.hop_pose(main.HOP_S / 2) == pytest.approx((1.0, -1.0))
    assert main.hop_pose(main.HOP_S * 1.5) == pytest.approx((1.0, 1.0))


def test_faster_frames_only_while_hopping(widget):
    end_break(widget, 1.0)
    assert widget._tick_timer.interval() == 1000 // main.HOP_FPS
    tick(widget, 1.0)
    tick(widget, 1.0)
    assert widget._wake_t > main.WAKE_S and widget._tick_timer.interval() == 1000 // main.FPS


@pytest.mark.parametrize("family", ["", "DejaVu Sans"])   # DejaVu is a wide font
def test_no_timer_text_is_clipped(widget, family):
    if family:
        widget._timer_font.setFamily(family)
    for text in ("24:00:00", "00:00", "Break\n05:00", "Break\nover"):
        widget._timer_key = None
        with pytest.MonkeyPatch.context() as m:
            m.setattr(type(widget.state), "timer_text", text)
            pic = widget._timer_picture()
        w, h = pic.width(), pic.height()
        edge = [(x, y) for x in range(w) for y in (0, h - 1)] + [(x, y) for y in range(h) for x in (0, w - 1)]
        assert all(pic.pixelColor(x, y).alpha() == 0 for x, y in edge), text


def test_timer_is_the_opposite_of_the_background(widget, monkeypatch):
    def dark_over(level):
        monkeypatch.setattr(widget, "_brightness_behind_timer", lambda: level)
        widget._poll_idle()
        return widget._timer_dark
    assert dark_over(255) and not dark_over(0)
    assert not dark_over(130) and dark_over(255) and dark_over(130)   # in between: stays as it was
    assert dark_over(None)                                            # unknown: stays as it was


def test_timer_picture_is_reused_until_it_changes(widget):
    pic = widget._timer_picture()
    assert widget._timer_picture() is pic
    widget._timer_dark = True
    assert widget._timer_picture() is not pic
