"""The live sine: modulating the laser without passing through the dial.

A reserved channel normally changes shape only with its output OFF, and for
the laser's MOD IN an output that stops is the front-panel dial current — so
DC 1.9 A -> sine would go 1.9 -> 1.0 -> 1.9 A. The live path turns DC into a
sine centred on the same level with the output driving, and walks the
amplitude in bounded steps. These tests hold it to that against the
simulator's record of every write: the output never stops, and no single write
can move it by more than the step bound.

The simulator models the states either side of each write, not what the
instrument does in between; that was measured on the scope (session log).
"""

from __future__ import annotations

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rigol_dg1022z import DG1022Z, DG1022ZError  # noqa: E402
from rigol_dg1022z.device import ReservationError  # noqa: E402
from rigol_dg1022z.laser import (MAX_MOD_HZ, MAX_STEP_V,  # noqa: E402
                                 MOD_START_VPP, LaserPower)
from rigol_dg1022z.webapp import WfgSession  # noqa: E402


def jumps(trace, ch=1):
    """How far each write could have moved channel *ch*'s output at once.

    An output switching on or off counts as unbounded: for MOD IN that is the
    dial current. Between two sines on the same phase the move is the change
    in offset plus half the change in peak-to-peak; across a DC<->sine switch
    the sine's whole half-amplitude counts, because its phase at the switch is
    whatever it is.
    """
    out, prev = [], None
    for cmd, st in trace:
        c = st[ch]
        if prev is not None:
            if prev["output"] != c["output"]:
                j = float("inf")
            elif not c["output"]:
                j = 0.0
            else:
                pa = prev["amplitude"] / 2 if prev["function"] == "SIN" else 0.0
                ca = c["amplitude"] / 2 if c["function"] == "SIN" else 0.0
                d = abs(c["offset"] - prev["offset"])
                both = prev["function"] == c["function"] == "SIN"
                j = d + (abs(ca - pa) if both else pa + ca)
            out.append((cmd, j))
        prev = c
    return out


def worst(trace, ch=1):
    js = jumps(trace, ch)
    return max((j for _, j in js), default=0.0)


# ------------------------------------------------------------------ driver


@pytest.fixture
def gen():
    g = DG1022Z(simulate=True)
    g.open()
    g.set_load(1, "INF")
    g.set_dc(3.0, 1)
    g.set_output(1, True)
    g.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=10.0,
              load="high-z", dc_level=True, on_violation="restore_dc",
              live_step_v=0.5)
    g.set_dc_level(3.0, 1)
    yield g
    g.close()


def test_live_step_needs_dc_level_and_a_sane_size():
    g = DG1022Z(simulate=True)
    g.open()
    with pytest.raises(ValueError, match="dc_level"):
        g.reserve(1, owner="x", vmin=-1, vmax=1, live_step_v=0.5)
    for bad in (0.0, -0.1, 5.0, float("nan")):
        with pytest.raises(ValueError):
            g.reserve(1, owner="x", vmin=-1, vmax=1, dc_level=True,
                      live_step_v=bad)


def test_the_live_path_is_shut_without_live_step(gen):
    gen.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=10.0,
                load="high-z", dc_level=True, on_violation="restore_dc")
    with pytest.raises(ReservationError, match="live-sine"):
        gen.start_sine_live(100.0, 0.01, 1)


def test_the_ordinary_path_still_refuses_a_shape_change_while_driving(gen):
    with pytest.raises(ReservationError, match="output is ON"):
        gen.set_sine(100.0, 0.01, 3.0, channel=1)


def test_a_live_sine_starts_on_the_dc_level_with_the_output_driving(gen):
    sim = gen._dev
    mark = len(sim.trace)
    got = gen.start_sine_live(100.0, 0.01, 1)
    assert got["function"] == "SIN"
    assert got["centre_v"] == pytest.approx(3.0)
    assert got["amplitude_vpp"] == pytest.approx(0.01)
    assert gen.get_output(1) is True
    assert worst(sim.trace[mark - 1:]) <= 0.005 + 1e-9


def test_a_live_start_is_bounded_and_needs_dc_and_a_driving_output(gen):
    with pytest.raises(ReservationError, match="Start at"):
        gen.start_sine_live(100.0, 1.2, 1)           # 0.6 V jump > 0.5
    gen.start_sine_live(100.0, 0.01, 1)
    with pytest.raises(DG1022ZError, match="not DC"):
        gen.start_sine_live(100.0, 0.01, 1)          # already a sine
    gen.stop_sine_live(1)
    gen.set_output(1, False)
    with pytest.raises(ReservationError, match="output is off"):
        gen.start_sine_live(100.0, 0.01, 1)


def test_amplitude_moves_in_bounded_steps_inside_the_envelope(gen):
    gen.start_sine_live(100.0, 0.01, 1)
    with pytest.raises(ReservationError, match="step the amplitude"):
        gen.set_sine_amplitude_live(1.2, 1)          # 0.595 V at once
    gen.set_sine_amplitude_live(1.0, 1)
    gen.set_sine_amplitude_live(2.0, 1)
    assert gen.read_level(1)["amplitude_vpp"] == pytest.approx(2.0)
    # Centre 3 V: 2 Vpp reaches 4 V, fine. A tighter ceiling then refuses
    # growth past it, and a front-panel-sized write never happens.
    gen.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=4.2,
                load="high-z", dc_level=True, on_violation="restore_dc",
                live_step_v=0.5)
    with pytest.raises(ReservationError, match="never left holding"):
        gen.set_sine_amplitude_live(2.8, 1)          # would reach 4.4 V


def test_stop_needs_the_amplitude_down_and_lands_on_the_centre(gen):
    sim = gen._dev
    gen.start_sine_live(100.0, 0.01, 1)
    gen.set_sine_amplitude_live(1.0, 1)
    gen.set_sine_amplitude_live(2.0, 1)
    with pytest.raises(ReservationError, match="Bring the amplitude down"):
        gen.stop_sine_live(1)                        # 1.0 V > 0.5
    gen.set_sine_amplitude_live(1.0, 1)
    gen.set_sine_amplitude_live(0.01, 1)
    mark = len(sim.trace)
    assert gen.stop_sine_live(1) == pytest.approx(3.0)
    lv = gen.read_level(1)
    assert lv["function"] == "DC" and lv["centre_v"] == pytest.approx(3.0)
    assert gen.reservation(1)["dc_last"] == pytest.approx(3.0)
    assert worst(sim.trace[mark - 1:]) <= 0.005 + 1e-9
    gen.set_dc_level(3.5, 1, verify=False)           # the ramp can carry on


def test_frequency_retunes_in_place(gen):
    gen.start_sine_live(100.0, 0.01, 1)
    gen.set_sine_frequency_live(2500.0, 1)
    lv = gen.read_level(1)
    assert lv["frequency_hz"] == pytest.approx(2500.0)
    assert lv["centre_v"] == pytest.approx(3.0)


def test_the_watchdog_leaves_a_live_sine_inside_the_envelope_alone(gen):
    gen.start_sine_live(100.0, 0.01, 1)
    gen.set_sine_amplitude_live(1.0, 1)
    st = gen.channel_state(1)
    assert st["function"].startswith("SIN")
    assert "tripped" not in st and gen.tripped(1) is None


def test_seed_restore_level_clamps_into_the_envelope(gen):
    assert gen.seed_restore_level(12.0, 1) == pytest.approx(10.0)
    assert gen.reservation(1)["dc_last"] == pytest.approx(10.0)


# ------------------------------------------------------------------- laser


@pytest.fixture
def laser():
    s = WfgSession(simulate=True)
    s.start()
    lp = LaserPower(s, channel=1)
    lp.prepare(target_v=0.0)
    yield lp
    s.stop()


def _settle(lp, timeout=15.0):
    end = time.time() + timeout
    while lp.ramping and time.time() < end:
        time.sleep(0.02)
    assert not lp.ramping, "the worker did not finish"


def _at(lp, amps):
    lp.enable()
    lp.request_current(amps)
    _settle(lp)


def test_modulate_needs_enable_but_stopping_never_does(laser):
    with pytest.raises(PermissionError):
        laser.modulate(0.1, 100.0)
    laser.unmodulate()                               # never gated
    _settle(laser)


def test_modulate_puts_a_sine_on_the_level_without_a_step(laser):
    _at(laser, 1.9)
    sim = laser._s.gen._dev
    mark = len(sim.trace)
    laser.modulate(0.1, 100.0)
    _settle(laser)
    s = laser.state()
    m = s["modulation"]
    assert m["on"] is True
    assert m["amplitude_a"] == pytest.approx(0.1)
    assert m["frequency_hz"] == pytest.approx(100.0)
    assert s["current_a"] == pytest.approx(1.9)
    assert (m["trough_a"], m["peak_a"]) == (pytest.approx(1.8), pytest.approx(2.0))
    assert s["output_on"] is True
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr), "the output stopped"
    assert worst(tr) <= MAX_STEP_V + 1e-9
    # The function change itself happened at the start amplitude.
    starts = [j for cmd, j in jumps(tr) if ":APPL:SIN" in cmd.upper()]
    assert starts and max(starts) <= MOD_START_VPP / 2 + 1e-9


def test_stop_and_off_wind_the_sine_down_first(laser):
    _at(laser, 1.9)
    laser.modulate(0.1, 100.0)
    _settle(laser)
    sim = laser._s.gen._dev
    mark = len(sim.trace)
    laser.unmodulate()
    _settle(laser)
    s = laser.state()
    assert s["modulation"]["on"] is False
    assert s["current_a"] == pytest.approx(1.9)
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    stops = [j for cmd, j in jumps(tr) if ":APPL:DC" in cmd.upper()]
    assert stops and max(stops) <= MOD_START_VPP / 2 + 1e-9

    laser.modulate(0.1, 100.0)
    _settle(laser)
    mark = len(sim.trace)
    laser.off()                                      # not gated, winds down
    _settle(laser)
    assert laser.present_volts() == pytest.approx(-10.0, abs=0.01)
    assert laser.state()["modulation"]["on"] is False
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9


def test_the_current_cannot_move_under_a_running_modulation(laser):
    _at(laser, 1.5)
    laser.modulate(0.1, 100.0)
    _settle(laser)
    with pytest.raises(PermissionError, match="stop the modulation"):
        laser.request_current(1.6)
    with pytest.raises(ValueError, match="stop the modulation"):
        laser.set_limits_amps(0.0, 1.55)             # would cut 1.4..1.6 A


def test_modulation_must_fit_inside_the_guard_rails(laser):
    _at(laser, 2.0)
    with pytest.raises(ValueError, match="1.900 A or below"):
        laser.modulate(0.1, 100.0)                   # 1.9..2.1 A
    _at(laser, 1.0)
    laser.set_limits_amps(0.95, 2.0)
    with pytest.raises(ValueError, match="guard rails"):
        laser.modulate(0.1, 100.0)                   # trough 0.9 < 0.95


def test_frequency_and_amplitude_are_bounded(laser):
    _at(laser, 1.5)
    with pytest.raises(ValueError, match="bandwidth"):
        laser.modulate(0.1, MAX_MOD_HZ * 1.01)
    with pytest.raises(ValueError, match="at least"):
        laser.modulate(0.0001, 100.0)


def test_modulating_again_retunes_in_place(laser):
    _at(laser, 1.5)
    laser.modulate(0.1, 100.0)
    _settle(laser)
    sim = laser._s.gen._dev
    mark = len(sim.trace)
    laser.modulate(0.05, 1000.0)
    _settle(laser)
    m = laser.state()["modulation"]
    assert m["frequency_hz"] == pytest.approx(1000.0)
    assert m["amplitude_a"] == pytest.approx(0.05)
    tr = sim.trace[mark - 1:]
    assert not any(":APPL:" in cmd.upper() for cmd, _ in tr), \
        "a retune must not go back through DC"
    assert worst(tr) <= MAX_STEP_V + 1e-9


def test_park_winds_a_modulation_down_and_lands_dark_still_driving(laser):
    _at(laser, 1.9)
    laser.modulate(0.1, 100.0)
    _settle(laser)
    sim = laser._s.gen._dev
    mark = len(sim.trace)
    laser.park(timeout_s=10.0)
    lv = laser._s.gen.read_level(1)
    assert lv["function"] == "DC" and lv["centre_v"] == pytest.approx(-10.0)
    assert laser._s.gen.get_output(1) is True
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9


def test_bring_up_takes_over_a_running_modulation_without_a_step(laser):
    """A panel restart under a modulating laser: adopt it, then wind it down."""
    _at(laser, 1.5)
    laser.modulate(0.1, 100.0)
    _settle(laser)
    s = laser._s
    sim = s.gen._dev
    s.gen.release(1)                                 # the old owner is gone
    mark = len(sim.trace)
    fresh = LaserPower(s, channel=1)
    st = fresh.prepare(target_v=0.0)
    assert st["prepared"] is True
    _settle(fresh)
    lv = s.gen.read_level(1)
    assert lv["function"] == "DC" and lv["centre_v"] == pytest.approx(0.0)
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr), "bring-up stopped the output"
    assert worst(tr) <= MAX_STEP_V + 1e-9


def test_the_http_routes_gate_modulate_but_never_stopping():
    from fastapi.testclient import TestClient
    from rigol_dg1022z.webapp import create_app

    s = WfgSession(simulate=True)
    app = create_app(s, manage_lifecycle=True, laser=True)
    with TestClient(app) as client:
        assert client.post("/api/laser/modulate",
                           json={"amps": 0.1, "hz": 100}).status_code == 409
        assert client.post("/api/laser/modulate", json={}).status_code == 400
        assert client.post("/api/laser/unmodulate", json={}).status_code == 200
        assert client.post("/api/laser/enable", json={}).status_code == 200
        assert client.post("/api/laser/current", json={"amps": 1.5}).status_code == 200
        lp = app.state.laser
        _settle(lp)
        r = client.post("/api/laser/modulate", json={"amps": 0.1, "hz": 100})
        assert r.status_code == 200, r.text
        _settle(lp)
        j = client.get("/api/laser").json()
        assert j["modulation"]["on"] is True
        assert client.post("/api/laser/current",
                           json={"amps": 1.6}).status_code == 409
        assert client.post("/api/laser/modulate",
                           json={"amps": 0.1, "hz": 9000}).status_code == 400
        assert client.post("/api/laser/unmodulate", json={}).status_code == 200
        _settle(lp)
        assert client.get("/api/laser").json()["modulation"]["on"] is False
