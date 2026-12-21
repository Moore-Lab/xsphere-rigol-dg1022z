"""The live buffer: band-limited noise on the laser without passing through the dial.

The live sine's contract (test_live_sine.py) for an arbitrary buffer. A buffer
normalised to peak 1 swings at most amplitude/2 about its offset, so these
tests count it exactly like a sine of the same amplitude: within one shape a
write moves the output by the change in offset plus half the change in
peak-to-peak; across a shape change (DC, sine, buffer) both halves count,
because neither the sine's phase nor the buffer's sample at the switch is
known. The output must never stop: on MOD IN a stopped output is the dial.

The simulator models the states either side of each write. What the real
instrument does during the DAC16 upload and the function change is what the
scope check on input D is for (session log).
"""

from __future__ import annotations

import os
import sys
import time

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rigol_dg1022z import DG1022Z, DG1022ZError  # noqa: E402
from rigol_dg1022z.device import DAC_MAX, ReservationError  # noqa: E402
from rigol_dg1022z.laser import (MAX_MOD_HZ, MAX_STEP_V,  # noqa: E402
                                 MOD_START_VPP, LaserPower)
from rigol_dg1022z.webapp import WfgSession  # noqa: E402
from rigol_dg1022z import laser as lz  # noqa: E402

SWINGS = ("SIN", "USER")


def jumps(trace, ch=1):
    out, prev = [], None
    for cmd, st in trace:
        c = st[ch]
        if prev is not None:
            if prev["output"] != c["output"]:
                j = float("inf")
            elif not c["output"]:
                j = 0.0
            else:
                pa = prev["amplitude"] / 2 if prev["function"] in SWINGS else 0.0
                ca = c["amplitude"] / 2 if c["function"] in SWINGS else 0.0
                d = abs(c["offset"] - prev["offset"])
                same = prev["function"] == c["function"] and c["function"] in SWINGS
                j = d + (abs(ca - pa) if same else pa + ca)
            out.append((cmd, j))
        prev = c
    return out


def worst(trace, ch=1):
    return max((j for _, j in jumps(trace, ch)), default=0.0)


def arb_switches(trace, ch=1):
    """Each write that took the channel into or out of the buffer: the
    offsets either side (both must be 0 V, where the 43 ms blank is no step)."""
    out, prev = [], None
    for cmd, st in trace:
        c = st[ch]
        if prev is not None and (prev["function"] == "USER") != (c["function"] == "USER"):
            out.append((cmd, prev["offset"], c["offset"]))
        prev = c
    return out


def buffer(n=2048, seed=1):
    rng = np.random.default_rng(seed)
    spec = np.zeros(n // 2 + 1, complex)
    spec[20:200] = np.exp(2j * np.pi * rng.random(180))
    x = np.fft.irfft(spec, n)
    return x / np.max(np.abs(x))


# ------------------------------------------------------------------ driver


@pytest.fixture
def gen():
    g = DG1022Z(simulate=True)
    g.open()
    g.set_load(1, "INF")
    g.set_dc(0.0, 1)                                  # the switch level
    g.set_output(1, True)
    g.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=10.0,
              load="high-z", dc_level=True, on_violation="restore_dc",
              live_step_v=0.5)
    g.set_dc_level(0.0, 1)
    yield g
    g.close()


def test_a_live_buffer_starts_on_the_dc_level_through_a_small_sine(gen):
    sim = gen._dev
    x = buffer()
    mark = len(sim.trace)
    got = gen.start_arb_live(x, 2000.0, 0.01, 1, info={"build": "b1"})
    assert got["function"] == "USER"
    assert got["centre_v"] == pytest.approx(0.0)
    assert got["amplitude_vpp"] == pytest.approx(0.01)
    assert gen.get_output(1) is True
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr), "the output stopped"
    shapes = [st[1]["function"] for _, st in tr]
    assert "SIN" in shapes and shapes[-1] == "USER"
    assert shapes.index("SIN") < shapes.index("USER"), "DC -> sine -> buffer"
    # Every switch at the start amplitude: at most its whole peak-to-peak.
    assert worst(tr) <= 0.01 + 1e-9
    # The buffer that went over the wire, and played by sample rate.
    want = np.clip(np.round((x + 1.0) * 0.5 * DAC_MAX), 0, DAC_MAX)
    assert np.array_equal(sim.uploaded[1], want.astype("<u2"))
    assert sim._ch[1]["arb_mode"].startswith("SRAT")
    assert sim._ch[1]["srate"] == pytest.approx(2000.0)
    assert gen.loaded[1]["build"] == "b1" and gen.loaded[1]["live"] is True


def test_a_live_buffer_start_is_bounded_and_needs_dc_and_a_driving_output(gen):
    x = buffer()
    with pytest.raises(ReservationError, match="Start at"):
        gen.start_arb_live(x, 2000.0, 0.6, 1)        # > live_step_v, not 2x it
    with pytest.raises(DG1022ZError, match=r"\[-1, \+1\]"):
        gen.start_arb_live(x * 1.5, 2000.0, 0.01, 1)
    with pytest.raises(DG1022ZError, match="points"):
        gen.start_arb_live(np.zeros(4), 2000.0, 0.01, 1)
    gen.start_arb_live(x, 2000.0, 0.01, 1)
    with pytest.raises(DG1022ZError, match="not DC"):
        gen.start_arb_live(x, 2000.0, 0.01, 1)       # already a buffer
    gen.stop_arb_live(1)
    gen.set_output(1, False)
    with pytest.raises(ReservationError, match="output is off"):
        gen.start_arb_live(x, 2000.0, 0.01, 1)


def test_a_live_buffer_cannot_start_past_the_envelope(gen):
    gen.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=0.002,
                load="high-z", dc_level=True, on_violation="restore_dc",
                live_step_v=0.5)
    with pytest.raises(ReservationError, match="never left holding"):
        gen.start_arb_live(buffer(), 2000.0, 0.2, 1)  # 0.0 + 0.1 > 0.002 + tol


def test_the_arbitrary_switch_happens_only_at_0_v(gen):
    """In and out of the buffer only where the instrument's 43 ms blank to
    0 V is no step (scope check 12-04)."""
    gen.set_dc_level(3.0, 1)
    with pytest.raises(ReservationError, match="only done at 0 V"):
        gen.start_arb_live(buffer(), 2000.0, 0.01, 1)
    gen.set_dc_level(0.0, 1)
    gen.start_arb_live(buffer(), 2000.0, 0.01, 1)
    gen.set_arb_offset_live(0.5, 1)
    with pytest.raises(ReservationError, match="Walk the offset there first"):
        gen.stop_arb_live(1)
    gen.set_arb_offset_live(0.0, 1)
    assert gen.stop_arb_live(1) == pytest.approx(0.0)


def test_the_buffer_offset_walks_in_bounded_steps_inside_the_envelope(gen):
    sim = gen._dev
    gen.start_arb_live(buffer(), 2000.0, 0.01, 1)
    with pytest.raises(ReservationError, match="step the offset"):
        gen.set_arb_offset_live(-0.6, 1)
    mark = len(sim.trace)
    for v in (-0.5, -1.0, -1.5):
        gen.set_arb_offset_live(v, 1)
    lv = gen.read_level(1)
    assert lv["function"] == "USER" and lv["centre_v"] == pytest.approx(-1.5)
    assert gen.reservation(1)["dc_last"] == pytest.approx(-1.5)
    assert worst(sim.trace[mark - 1:]) <= 0.5 + 1e-9
    with pytest.raises(ReservationError, match="Walk the offset there first"):
        gen.stop_arb_live(1)                         # still away from 0 V
    gen.set_arb_amplitude_live(1.0, 1)
    # -1.5 +/- 0.5 V sits inside a -0.9 V ceiling; -1.0 +/- 0.5 would not.
    gen.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=-0.9,
                load="high-z", dc_level=True, on_violation="restore_dc",
                live_step_v=0.5)
    assert gen.read_level(1)["function"] == "USER"
    with pytest.raises(ReservationError, match="never left holding"):
        gen.set_arb_offset_live(-1.0, 1)             # reaches -0.5 V > -0.9 + tol


def test_buffer_amplitude_moves_in_bounded_steps_and_only_on_a_buffer(gen):
    gen.start_arb_live(buffer(), 2000.0, 0.01, 1)
    with pytest.raises(ReservationError, match="step the amplitude"):
        gen.set_arb_amplitude_live(1.2, 1)
    with pytest.raises(DG1022ZError, match="not a sine"):
        gen.set_sine_amplitude_live(0.5, 1)
    gen.set_arb_amplitude_live(1.0, 1)
    gen.set_arb_amplitude_live(2.0, 1)
    assert gen.read_level(1)["amplitude_vpp"] == pytest.approx(2.0)
    with pytest.raises(ReservationError, match="Bring the amplitude down"):
        gen.stop_arb_live(1)
    gen.set_arb_amplitude_live(1.0, 1)
    gen.set_arb_amplitude_live(0.01, 1)
    sim = gen._dev
    mark = len(sim.trace)
    assert gen.stop_arb_live(1) == pytest.approx(0.0)
    lv = gen.read_level(1)
    assert lv["function"] == "DC" and lv["centre_v"] == pytest.approx(0.0)
    assert gen.reservation(1)["dc_last"] == pytest.approx(0.0)
    assert 1 not in gen.loaded
    assert worst(sim.trace[mark - 1:]) <= 0.005 + 1e-9
    gen.set_dc_level(0.5, 1, verify=False)


def test_a_sine_amplitude_write_refuses_a_buffer_and_vice_versa(gen):
    gen.start_sine_live(100.0, 0.01, 1)
    with pytest.raises(DG1022ZError, match="not an arbitrary buffer"):
        gen.set_arb_amplitude_live(0.5, 1)


def test_the_watchdog_leaves_a_live_buffer_inside_the_envelope_alone(gen):
    gen.start_arb_live(buffer(), 2000.0, 0.01, 1)
    gen.set_arb_amplitude_live(1.0, 1)
    st = gen.channel_state(1)
    assert st["function"].startswith("USER")
    assert "tripped" not in st and gen.tripped(1) is None


# ------------------------------------------------------------------- laser


@pytest.fixture
def laser(monkeypatch):
    # The path is blocked on the rig (12-04 scope check); these tests hold the
    # walk itself to its bounds, so they lift the block.
    monkeypatch.setattr(lz, "LIVE_NOISE_BLOCKED", None)
    monkeypatch.setattr(lz, "RANGE_HOLD_AUTO", True)    # off on the rig since 12-04 12:18
    s = WfgSession(simulate=True)
    s.start()
    lp = LaserPower(s, channel=1)
    lp.prepare(target_v=0.0)
    yield lp
    s.stop()


def _settle(lp, timeout=20.0):
    end = time.time() + timeout
    while lp.ramping and time.time() < end:
        time.sleep(0.02)
    assert not lp.ramping, "the worker did not finish"


def _at(lp, amps):
    lp.enable()
    lp.request_current(amps)
    _settle(lp)


def test_noise_needs_enable_and_fits_the_rails(laser):
    x = buffer()
    with pytest.raises(PermissionError, match="Enable"):
        laser.modulate_noise(x, 2000.0, 0.1, 190.0)
    _at(laser, 1.9)
    with pytest.raises(ValueError, match="guard rails"):
        laser.modulate_noise(x, 2000.0, 0.15, 190.0)   # 2.05 A > 2.0
    with pytest.raises(ValueError, match="bandwidth"):
        laser.modulate_noise(x, 20000.0, 0.05, MAX_MOD_HZ * 1.01)
    with pytest.raises(ValueError, match=r"\[-1, \+1\]"):
        laser.modulate_noise(x * 2, 2000.0, 0.05, 190.0)
    laser.unmodulate()                                  # never gated
    _settle(laser)


def test_noise_walks_in_and_out_without_a_step(laser):
    _at(laser, 1.5)
    sim = laser._s.gen._dev
    x = buffer()
    mark = len(sim.trace)
    laser.modulate_noise(x, 2000.0, 0.2, 190.0,
                         info={"build": "b1", "band_hz": [20, 190], "rms_norm": 0.6})
    _settle(laser)
    s = laser.state()
    m = s["modulation"]
    assert m["on"] is True and m["kind"] == "noise"
    assert m["amplitude_a"] == pytest.approx(0.2)
    assert m["noise"]["rms_a"] == pytest.approx(0.12)
    assert m["noise"]["build"] == "b1"
    assert s["current_a"] == pytest.approx(1.5)
    assert any("playing noise" in n for n in s["notes"])
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr), "the output stopped"
    assert worst(tr) <= MAX_STEP_V + 1e-9
    # the shape changes all happened at the start amplitude
    for (cmd, j), (_, st) in zip(jumps(tr), tr[1:]):
        if ":APPL:SIN" in cmd.upper() or ":FUNC USER" in cmd.upper():
            assert j <= MOD_START_VPP + 1e-9, (cmd, j)
    # ... and into the buffer only at 0 V, then the offset walked to 5 V
    sw = arb_switches(tr)
    assert len(sw) == 1 and all(abs(v) <= 1e-6 for v in sw[0][1:]), sw
    assert any(st[1]["function"] == "DC" and abs(st[1]["offset"]) <= 1e-6 for _, st in tr),         "the level was not walked to 0 V before the switch"

    # the steady current cannot move under it, and a sine waits for it
    with pytest.raises(PermissionError, match="stop the modulation"):
        laser.request_current(1.6)
    with pytest.raises(PermissionError, match="playing noise"):
        laser.modulate(0.1, 100.0)

    mark = len(sim.trace)
    laser.unmodulate()
    _settle(laser)
    s = laser.state()
    assert s["modulation"]["on"] is False and s["modulation"]["noise"] is None
    assert s["current_a"] == pytest.approx(1.5)
    lv = laser._s.gen.read_level(1)
    assert lv["function"] == "DC"
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9
    stops = [j for cmd, j in jumps(tr) if ":APPL:DC" in cmd.upper()]
    assert stops and max(stops) <= MOD_START_VPP / 2 + 1e-9
    sw = arb_switches(tr)
    assert len(sw) == 1 and all(abs(v) <= 1e-6 for v in sw[0][1:]), sw


def test_noise_needs_0_v_inside_the_rails(laser):
    _at(laser, 1.5)
    laser.set_limits_amps(1.2, 2.0)                    # 0 V = the 1.0 A dial: outside
    with pytest.raises(ValueError, match="0 V on MOD IN"):
        laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)


def test_the_block_is_per_run_and_lifting_it_moves_nothing(laser):
    _at(laser, 1.5)
    sim = laser._s.gen._dev
    laser.set_noise_block("not measured")
    with pytest.raises(PermissionError, match="not measured"):
        laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
    mark = len(sim.trace)
    st = laser.set_noise_block(None)
    assert st["modulation"]["noise_blocked"] is None and len(sim.trace) == mark
    laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
    _settle(laser)
    assert laser.state()["modulation"]["kind"] == "noise"


def test_a_sine_blocks_noise_until_it_stops(laser):
    _at(laser, 1.5)
    laser.modulate(0.1, 100.0)
    _settle(laser)
    with pytest.raises(PermissionError, match="sine"):
        laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)


def test_off_and_park_wind_noise_down_and_land_dark_still_driving(laser):
    _at(laser, 1.9)
    sim = laser._s.gen._dev
    laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
    _settle(laser)
    mark = len(sim.trace)
    laser.off()                                         # gated by nothing
    _settle(laser)
    assert laser.present_volts() == pytest.approx(-10.0, abs=0.01)
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9
    sw = arb_switches(tr)
    assert len(sw) == 1 and all(abs(v) <= 1e-6 for v in sw[0][1:]), sw

    _at(laser, 1.9)
    laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
    _settle(laser)
    mark = len(sim.trace)
    laser.park(timeout_s=15.0)
    lv = laser._s.gen.read_level(1)
    assert lv["function"] == "DC" and lv["centre_v"] == pytest.approx(-10.0)
    assert laser._s.gen.get_output(1) is True
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9


def test_a_new_buffer_winds_the_old_one_down_first(laser):
    _at(laser, 1.5)
    sim = laser._s.gen._dev
    a, b = buffer(seed=1), buffer(seed=2)
    laser.modulate_noise(a, 2000.0, 0.1, 190.0)
    _settle(laser)
    mark = len(sim.trace)
    laser.modulate_noise(b, 4000.0, 0.05, 190.0)
    _settle(laser)
    want = np.clip(np.round((b + 1.0) * 0.5 * DAC_MAX), 0, DAC_MAX).astype("<u2")
    assert np.array_equal(sim.uploaded[1], want)
    assert sim._ch[1]["srate"] == pytest.approx(4000.0)
    assert laser.state()["modulation"]["amplitude_a"] == pytest.approx(0.05)
    tr = sim.trace[mark - 1:]
    assert "DC" in [st[1]["function"] for _, st in tr], "it went back through DC"
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9


def test_bring_up_adopts_running_noise_and_any_command_winds_it_down(laser):
    _at(laser, 1.5)
    laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
    _settle(laser)
    s = laser._s
    sim = s.gen._dev
    s.gen.release(1)                                    # a crash: owner gone
    mark = len(sim.trace)
    fresh = LaserPower(s, channel=1)
    st = fresh.prepare(target_v=5.0)                    # 1.5 A: where it is
    assert st["prepared"] is True
    assert len(sim.trace) == mark, "adoption wrote something"
    assert st["modulation"]["kind"] == "noise"
    fresh.unmodulate()
    _settle(fresh)
    lv = s.gen.read_level(1)
    assert lv["function"] == "DC" and lv["centre_v"] == pytest.approx(5.0)
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9


def test_live_noise_is_blocked_on_the_rig_until_the_switch_is_clean():
    """The 12-04 scope check: the arbitrary switch blanks CH1 for 43 ms."""
    assert lz.LIVE_NOISE_BLOCKED and "43 ms" in lz.LIVE_NOISE_BLOCKED
    s = WfgSession(simulate=True)
    s.start()
    try:
        lp = LaserPower(s, channel=1)
        lp.prepare(target_v=0.0)
        lp.enable()
        with pytest.raises(PermissionError, match="43 ms"):
            lp.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
        assert lp.state()["modulation"]["noise_blocked"] == lz.LIVE_NOISE_BLOCKED
        lp.unmodulate()                                 # stopping stays open
    finally:
        s.stop()


# ------------------------------------------------------------- range hold
# 12-04 03:32: auto-ranging blanks CH1 to 0 V for ~40 ms at about +/-2 V and at
# amplitude range changes (ramps too). The fix: hold the range on the wide one.


def test_the_driver_holds_and_releases_the_range(gen):
    assert gen.range_held(1) is False                   # the instrument's default
    assert gen.set_range_hold(True, 1) is True
    assert gen._dev._ch[1]["range_auto"] is False and gen.range_held(1) is True
    assert any(":VOLT:RANG:AUTO OFF" in w.upper() for w in gen._dev.writes)
    assert gen.set_range_hold(False, 1) is False
    assert gen.range_held(1) is False


def _session_at(volts):
    s = WfgSession(simulate=True)
    s.start()
    g = s.gen
    g.set_load(1, "INF")
    g.set_dc(volts, 1)
    g.set_output(1, True)
    return s


def test_by_default_the_laser_never_holds_and_undoes_a_hold_at_bring_up():
    """12-04 12:18: the hold clamped CH1 to its range and drove MOD IN to -13 V."""
    assert lz.RANGE_HOLD_AUTO is False
    s = _session_at(-10.0)
    try:
        s.gen.set_range_hold(True, 1)                   # left held by an earlier run
        lp = LaserPower(s, channel=1)
        lp.prepare(target_v=-10.0)
        assert not lp.range_held and s.gen.range_held(1) is False
        lp.enable()
        lp.request_current(1.5)
        end = time.time() + 20
        while lp.ramping and time.time() < end:
            time.sleep(0.02)
        assert not lp.range_held and s.gen.range_held(1) is False
    finally:
        s.stop()


def test_bring_up_holds_the_range_when_the_laser_sits_dark(monkeypatch):
    monkeypatch.setattr(lz, "RANGE_HOLD_AUTO", True)
    s = _session_at(-10.0)                              # where shutdown parks it
    try:
        lp = LaserPower(s, channel=1)
        lp.prepare(target_v=-10.0)
        assert lp.range_held and s.gen.range_held(1) is True
        assert lp.state()["range_held"] is True
    finally:
        s.stop()


def test_bring_up_trusts_a_hold_already_on(monkeypatch):
    monkeypatch.setattr(lz, "RANGE_HOLD_AUTO", True)
    s = _session_at(-1.5)
    try:
        s.gen.set_range_hold(True, 1)                   # an earlier run held it
        lp = LaserPower(s, channel=1)
        lp.prepare(target_v=-1.5)
        assert lp.range_held
    finally:
        s.stop()


def test_from_0_v_the_range_is_held_the_first_time_a_ramp_passes_2_5_v(laser):
    s = laser._s
    assert not laser.range_held and s.gen.range_held(1) is False
    sim = s.gen._dev
    mark = len(sim.trace)
    _at(laser, 1.5)                                     # 0 -> 5 V
    assert laser.range_held and s.gen.range_held(1) is True
    # it was set once the level was out at >= 2.5 V, not before
    tr = sim.trace[mark:]
    i = next(k for k, (cmd, _) in enumerate(tr) if ":VOLT:RANG:AUTO OFF" in cmd.upper())
    assert abs(tr[i][1][1]["offset"]) >= lz.RANGE_HOLD_V - 1e-9
    assert all(abs(st[1]["offset"]) < lz.RANGE_HOLD_V - 1e-9 or k >= i - 1
               for k, (_, st) in enumerate(tr[:i]))


def test_noise_needs_the_range_held(laser):
    laser.enable()
    laser.request_current(1.2)                          # 0 -> 2 V: not past 2.5
    _settle(laser)
    assert not laser.range_held
    with pytest.raises(PermissionError, match="range is not held"):
        laser.modulate_noise(buffer(), 2000.0, 0.05, 190.0)
    _at(laser, 1.5)
    laser.modulate_noise(buffer(), 2000.0, 0.05, 190.0)
    _settle(laser)
    assert laser.state()["modulation"]["kind"] == "noise"


def test_release_leaves_the_range_and_reclaim_adopts_the_hold(laser):
    _at(laser, 1.5)
    assert laser.range_held
    laser.release()                                     # writes nothing
    assert not laser.range_held and laser._s.gen.range_held(1) is True
    laser.reclaim()
    assert laser.range_held


def test_switching_at_the_level_needs_the_hold_and_never_visits_0_v(laser):
    with pytest.raises(PermissionError, match="range held"):
        laser.set_noise_switch(False)
    _at(laser, 1.5)
    laser.set_noise_switch(False)
    sim = laser._s.gen._dev
    mark = len(sim.trace)
    laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
    _settle(laser)
    assert laser.state()["modulation"]["kind"] == "noise"
    laser.unmodulate()
    _settle(laser)
    tr = sim.trace[mark - 1:]
    assert all(st[1]["output"] for _, st in tr)
    assert worst(tr) <= MAX_STEP_V + 1e-9
    assert min(abs(st[1]["offset"]) for _, st in tr) >= 5.0 - 1e-6, "it visited 0 V"
    sw = arb_switches(tr)
    assert len(sw) == 2 and all(abs(v - 5.0) <= 1e-6 for x in sw for v in x[1:]), sw
    assert laser.state()["current_a"] == pytest.approx(1.5)
    laser.modulate_noise(buffer(), 2000.0, 0.1, 190.0)
    _settle(laser)
    with pytest.raises(PermissionError, match="playing noise"):
        laser.set_noise_switch(True)                    # not while it plays
    laser.unmodulate()
    _settle(laser)
