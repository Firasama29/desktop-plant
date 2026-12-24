"""Tests for PlantState (growth / wilt / pause / persistence). No window is created."""
import json

import pytest

import main
from main import PlantState


@pytest.fixture
def state(tmp_path):
    return PlantState(tmp_path / "config.json")


@pytest.fixture
def running(state):
    """A started, unpaused plant with a 10-minute period."""
    state.period_min = 10.0
    state.started, state.paused = True, False
    return state


# ------------------------------------------------------------------ launch --
def test_new_plant_waits_for_start(state):
    assert (state.progress, state.wilt) == (0.0, 0.0)
    assert not state.started and state.paused
    assert state.status.startswith("Not started")


def test_not_started_plant_does_not_grow_or_wilt(state):
    state.update(600, 0)
    state.update(600, 10**6)
    assert (state.progress, state.wilt) == (0.0, 0.0)


# ------------------------------------------------------------------ growth --
def test_growth_is_dt_over_period(running):
    running.update(60, 0)                     # 1 of 10 minutes
    assert running.progress == pytest.approx(0.1)
    assert running.status == "Growing"


def test_progress_is_clamped_and_done_pending_fires_once(running):
    running.update(599, 0)
    assert not running.done_pending
    running.update(5, 0)                      # crosses 1.0
    assert running.progress == 1.0 and running.done_pending
    assert running.status == "Fully bloomed"
    running.acknowledge()
    running.update(60, 0)                     # already grown: must not fire again
    assert running.progress == 1.0 and not running.done_pending


# --------------------------------------------------------------------- idle --
def test_idle_freezes_growth_and_wilts_gradually(running):
    running.update(60, 0)
    grown = running.progress
    limit = running.idle_limit_min * 60
    running.update(10, limit + 1)
    assert running.idle and running.progress == grown
    assert running.wilt == pytest.approx(10 / main.WILT_SECONDS)
    assert running.status == "Wilting"
    running.update(main.WILT_SECONDS * 2, limit + 1)
    assert running.wilt == 1.0                # stays clamped


def test_idle_just_below_limit_still_grows(running):
    running.update(60, running.idle_limit_min * 60 - 1)
    assert not running.idle and running.progress > 0


def test_recovery_after_idle(running):
    running.wilt = 1.0
    running.update(5, 0)
    assert running.wilt == pytest.approx(1.0 - 5 / main.RECOVER_SECONDS)
    assert running.status == "Recovering"
    running.update(main.RECOVER_SECONDS, 0)
    assert running.wilt == 0.0


# -------------------------------------------------------------------- pause --
def test_pause_freezes_everything_even_when_idle(running):
    running.update(60, 0)
    grown = running.progress
    running.paused = True
    running.update(600, 10**6)
    assert (running.progress, running.wilt) == (grown, 0.0)
    assert not running.idle and running.status == "Paused"
    running.paused = False
    running.update(60, 0)
    assert running.progress > grown


def test_restart_starts_and_resets(running):
    running.progress, running.wilt, running.done_pending = 0.8, 0.5, True
    running.paused = True
    running.restart()
    assert (running.progress, running.wilt) == (0.0, 0.0)
    assert running.started and not running.paused and not running.done_pending


def test_restart_before_first_start_starts_it(state):
    state.restart()
    assert state.started and not state.paused


# ------------------------------------------------------------------- period --
def test_set_period_has_a_floor(state):
    state.set_period(0.01)
    assert state.period_min == main.MIN_PERIOD_MIN
    state.set_period("30")
    assert state.period_min == 30.0


def test_set_period_has_a_ceiling_matching_the_dialog(state):
    state.set_period(10 ** 9)
    assert state.period_min == main.MAX_PERIOD_MIN


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_set_period_ignores_non_finite_values(state, bad):
    state.set_period(30)
    state.set_period(bad)
    assert state.period_min == 30.0


def test_changing_period_keeps_percentage_and_rescales_time_left(running):
    running.progress = 0.5
    assert running.time_left_clock == "05:00"
    running.set_period(20)
    assert running.progress == 0.5
    assert running.time_left_clock == "10:00"


# --------------------------------------------------------------- time labels --
def test_time_left_clock_formats(running):
    assert running.time_left_clock == "10:00"
    running.set_period(90)
    assert running.time_left_clock == "1:30:00"
    running.progress = 1.0
    assert running.time_left_clock == "00:00"


def test_time_left_clock_never_shows_zero_before_done(running):
    running.progress = 0.99999
    assert running.time_left_clock == "00:01"


def test_time_left_text(running):
    assert running.time_left_text == "10 min left"
    running.set_period(90)
    assert running.time_left_text == "1 h 30 min left"
    running.set_period(10)
    running.progress = 0.5 + 30 / 600            # 4 min 30 s left
    assert running.time_left_text == "4 min 30 s left"


def test_time_left_text_suffix_and_empty_cases(running, state):
    running.paused = True
    assert running.time_left_text.endswith("(paused)")
    running.paused, running.idle = False, True
    assert running.time_left_text.endswith("(paused)")
    running.progress = 1.0
    assert running.time_left_text == ""
    assert state.time_left_text == ""            # not started yet


# -------------------------------------------------------------- persistence --
def test_only_settings_are_saved(running):
    running.progress, running.wilt, running.paused = 0.7, 0.3, True
    running.pos = (12, 34)
    running.save()
    data = json.loads(running.path.read_text())
    assert set(data) == {"period_min", "idle_limit_min", "pos"}
    assert data["pos"] == [12, 34]


def test_round_trip_restores_settings_but_not_progress(running, tmp_path):
    running.set_period(42)
    running.idle_limit_min = 3.0
    running.pos = (5, 6)
    running.progress = 0.9
    running.save()
    again = PlantState(running.path)
    again.load()
    assert (again.period_min, again.idle_limit_min, again.pos) == (42.0, 3.0, (5, 6))
    assert again.progress == 0.0 and not again.started and again.paused


def test_missing_file_keeps_defaults(state):
    state.load()
    assert state.period_min == main.DEFAULT_PERIOD_MIN and state.pos is None


@pytest.mark.parametrize("text", ["", "{not json", "[]", '{"period_min": "abc"}', '{"pos": [1]}'])
def test_corrupt_config_is_ignored_with_a_message(state, capsys, text):
    state.path.write_text(text)
    state.load()
    assert state.period_min == main.DEFAULT_PERIOD_MIN
    assert state.pos is None
    assert "ignoring unreadable config" in capsys.readouterr().err


def test_partial_config_fills_in_defaults(state):
    state.path.write_text('{"idle_limit_min": 2}')
    state.load()
    assert state.idle_limit_min == 2.0 and state.period_min == main.DEFAULT_PERIOD_MIN


def test_loaded_values_are_clamped(state):
    state.path.write_text('{"period_min": 0.1, "idle_limit_min": 0}')
    state.load()
    assert state.period_min == main.MIN_PERIOD_MIN and state.idle_limit_min == 0.1


@pytest.mark.parametrize("text", [
    '{"period_min": 1e999}', '{"period_min": Infinity}', '{"period_min": -Infinity}',
    '{"period_min": NaN}', '{"period_min": 1e308}',
])
def test_non_finite_or_huge_period_never_crashes_the_clock(state, text):
    """#26: such a value made time_left_clock raise OverflowError on every paint."""
    state.path.write_text(text)
    state.load()
    assert main.MIN_PERIOD_MIN <= state.period_min <= main.MAX_PERIOD_MIN
    state.started, state.paused = True, False
    assert state.time_left_clock     # must not raise
    assert state.time_left_text


@pytest.mark.parametrize("text", ['{"idle_limit_min": 1e999}', '{"idle_limit_min": NaN}'])
def test_non_finite_idle_limit_falls_back_to_default(state, text):
    state.path.write_text(text)
    state.load()
    assert state.idle_limit_min == main.DEFAULT_IDLE_LIMIT_MIN


def test_huge_finite_values_are_capped_to_the_dialog_maximum(state):
    state.path.write_text('{"period_min": 99999, "idle_limit_min": 99999}')
    state.load()
    assert state.period_min == main.MAX_PERIOD_MIN
    assert state.idle_limit_min == main.MAX_IDLE_LIMIT_MIN


@pytest.mark.parametrize("text", ['{"period_min": 1' + "0" * 400 + "}", '{"pos": [1e999, 0]}'],
                         ids=["huge-int-period", "infinite-pos"])
def test_overflowing_values_are_ignored_not_fatal(state, text):
    state.path.write_text(text)
    state.load()
    assert state.period_min == main.DEFAULT_PERIOD_MIN and state.pos is None


def test_huge_finite_position_is_limited_so_qt_accepts_it(state):
    state.path.write_text('{"pos": [1e10, -1e10]}')
    state.load()
    assert state.pos == (main.MAX_POS, -main.MAX_POS)


def test_old_config_keys_are_ignored(state):
    state.path.write_text(json.dumps({"progress": 0.7, "wilt": 0.5, "paused": False,
                                      "show_timer": False, "period_min": 20}))
    state.load()
    assert state.period_min == 20.0
    assert (state.progress, state.wilt) == (0.0, 0.0) and state.paused


def test_save_is_atomic_and_creates_the_folder(tmp_path):
    s = PlantState(tmp_path / "new" / "dir" / "config.json")
    s.save()
    assert s.path.exists() and not s.path.with_suffix(".tmp").exists()


# -------------------------------------------------------------------- break --
def test_finishing_a_period_does_not_start_a_break(running):
    running.update(601, 0)
    assert running.progress == 1.0 and running.break_left is None


def test_break_lasts_five_minutes_and_holds_the_plant(running):
    running.update(60, 0)
    grown = running.progress
    running.start_break()
    assert running.timer_text == "Break\n05:00"
    running.update(299, 10**6)                # away from the computer: no wilting either
    assert running.timer_text == "Break\n00:01"
    assert running.time_left_text == "Break: 1 s left"
    assert (running.progress, running.wilt, running.done_pending) == (grown, 0.0, False)
    running.update(1, 10**6)
    assert running.break_left is None and running.break_over
    assert not running.done_pending           # the confetti is only for a finished session
    assert running.timer_text == "Break\nover"
    running.acknowledge_break()
    assert running.timer_text == running.time_left_clock == "09:00"


def test_break_over_stays_until_a_session_is_started(running):
    running.progress = 1.0
    running.start_break()
    running.update(300, 0)
    running.acknowledge()                     # hovering
    running.acknowledge_break()               # clicking
    running.update(3600, 0)
    assert running.break_over and "Start new session" in running.status
    running.restart()
    assert not running.break_over


def test_idle_time_during_a_break_does_not_wilt_the_plant_afterwards(running):
    running.start_break()
    running.update(300, 300)
    running.update(10, 310)                   # over the 5-minute limit only if the break counted
    assert not running.idle and running.wilt == 0.0
    running.update(300, 610)
    assert running.idle


def test_after_a_break_the_plant_does_what_it_did_before(state, running):
    running.paused = True
    running.start_break()
    running.update(300, 0)
    running.update(60, 0)
    assert running.paused and running.progress == 0.0
    running.paused = False
    running.start_break()
    running.end_break()                       # ended early: no cue
    assert not running.done_pending and not running.break_over
    running.update(60, 0)
    assert running.progress == pytest.approx(0.1)


def test_a_new_session_ends_the_break(running):
    running.start_break()
    running.restart()
    assert running.break_left is None and running.timer_text == "10:00"


# -- settings saved under the old app name -------------------------------------
def test_old_settings_are_copied_once_and_kept(tmp_path):
    old, new = tmp_path / "desktop-plant" / "config.json", tmp_path / "plantoro" / "config.json"
    old.parent.mkdir()
    old.write_text('{"period_min": 40, "idle_limit_min": 3, "pos": [12, 34]}')
    main.migrate_config(old, new)
    s = PlantState(new)
    s.load()
    assert (s.period_min, s.idle_limit_min, s.pos) == (40, 3, (12, 34))
    assert old.exists()

    new.write_text('{"period_min": 50}')
    main.migrate_config(old, new)   # never overwrites the new settings
    assert "50" in new.read_text()


def test_migration_without_old_settings_does_nothing(tmp_path):
    main.migrate_config(tmp_path / "old.json", tmp_path / "plantoro" / "config.json")
    assert not (tmp_path / "plantoro").exists()
