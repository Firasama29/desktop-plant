"""Tests for when PlantWidget writes the config (#27). Runs on Qt's offscreen platform."""
import json
import os

import pytest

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
