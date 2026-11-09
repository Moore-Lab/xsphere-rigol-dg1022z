"""Channel reservations: the envelope the instrument session itself holds.

All against the simulator, so these run anywhere. What they are checking is
not arithmetic but reachability: that there is no sequence of calls through
the driver that puts an out-of-envelope level on a reserved channel.
"""

import pytest

from rigol_dg1022z import waveforms as wf
from rigol_dg1022z.device import DG1022Z, DG1022ZError, ReservationError
from rigol_dg1022z import reservation as rsv


LASER = dict(owner="the laser's MOD IN", vmin=-10.0, vmax=5.0,
             load="high-z", dc_level=True, on_violation="restore_dc")


@pytest.fixture()
def gen():
    g = DG1022Z(simulate=True)
    g.open()
    g.set_load(1, "INF")
    g.set_dc(0.0, 1)
    yield g
    g.close()


# --- the arithmetic -------------------------------------------------------

def test_emf_envelope_follows_the_load_setting():
    assert rsv.emf_envelope("DC", None, -10.0, "high-z") == [-10.0, -10.0]
    assert rsv.emf_envelope("SIN", 4.0, 0.0, "high-z") == [-2.0, 2.0]
    # Into a 50 ohm SETTING the instrument doubles the open-circuit volts.
    assert rsv.emf_envelope("SIN", 4.0, 0.0, 50.0) == [-4.0, 4.0]


def test_noise_has_no_envelope_and_is_never_treated_as_fine():
    assert rsv.emf_envelope("NOIS", 4.0, 0.0, "high-z") is None
    found, _ = rsv.problems({"owner": "x", "vmin": -1.0, "vmax": 1.0,
                             "load": "high-z"},
                            {"function": "NOIS", "amplitude_vpp": 4.0,
                             "offset_v": 0.0, "load": "high-z"})
    assert [k for k, _ in found] == ["function"]


def test_a_level_that_did_not_read_back_counts_as_a_problem():
    found, _ = rsv.problems({"owner": "x", "vmin": -1.0, "vmax": 1.0,
                             "load": "high-z"},
                            {"function": "DC", "offset_v": float("nan"),
                             "load": "high-z"})
    assert [k for k, _ in found] == ["levels"]


# --- the gate -------------------------------------------------------------

def test_an_out_of_envelope_level_is_refused_whether_the_output_is_on_or_off(gen):
    gen.reserve(1, **LASER)
    gen.set_output(1, False)
    # The DG822 allowed this while off and caught it at switch-on; here the
    # refusal lands on the call that named the bad level.
    with pytest.raises(ReservationError):
        gen.set_dc(8.0, 1)
    gen.set_output(1, True)
    with pytest.raises(ReservationError):
        gen.set_dc(8.0, 1)


def test_the_waveform_page_cannot_put_a_buffer_on_the_laser_channel(gen):
    """The reason this exists: Apply is a second door into the same CH1."""
    gen.reserve(1, **LASER)
    comb = wf.dirac_comb(100, 1000, 100, points=1024, iterations=50, seed=1)
    with pytest.raises(ReservationError) as e:
        gen.upload(comb, amplitude_vpp=20.0, channel=1)
    assert "reserved" in str(e.value)
    # and nothing reached the instrument
    assert gen.channel_state(1)["function"].startswith("DC")


def test_a_buffer_inside_the_envelope_is_allowed_with_the_output_off(gen):
    gen.reserve(1, owner="scope input", vmin=-5.0, vmax=5.0, load="high-z")
    gen.set_output(1, False)
    comb = wf.dirac_comb(100, 1000, 100, points=1024, iterations=50, seed=1)
    info = gen.upload(comb, amplitude_vpp=4.0, offset_v=0.0, channel=1)
    assert info["points"] == 1024


def test_a_buffer_is_refused_while_a_reserved_channel_drives(gen):
    gen.reserve(1, owner="scope input", vmin=-5.0, vmax=5.0, load="high-z")
    gen.set_output(1, True)
    comb = wf.dirac_comb(100, 1000, 100, points=1024, iterations=50, seed=1)
    with pytest.raises(ReservationError) as e:
        gen.upload(comb, amplitude_vpp=4.0, channel=1)
    assert "output is ON" in str(e.value)


def test_the_load_setting_is_part_of_the_reservation(gen):
    gen.reserve(1, **LASER)
    with pytest.raises(ReservationError) as e:
        gen.set_load(1, 50)
    assert "load setting" in str(e.value)


def test_switching_on_is_refused_when_a_fresh_read_is_out_of_envelope(gen):
    # Put a big sine on while unreserved, output off, then reserve and try.
    gen.set_output(1, False)
    gen.set_sine(1000.0, 18.0, 0.0, 0.0, 1)
    gen.set_output(1, False)
    gen.reserve(1, owner="scope input", vmin=-5.0, vmax=5.0, load="high-z")
    with pytest.raises(ReservationError) as e:
        gen.set_output(1, True)
    msg = str(e.value)
    assert "stays off" in msg and "EMF" in msg


def test_switching_off_is_never_refused(gen):
    gen.reserve(1, **LASER)
    gen.set_output(1, False)          # no raise
    assert gen.channel_state(1)["output_on"] is False


def test_another_owner_cannot_take_a_reserved_channel(gen):
    gen.reserve(1, **LASER)
    with pytest.raises(ReservationError):
        gen.reserve(1, owner="somebody else", vmin=-1.0, vmax=1.0)
    # the same owner may replace the terms -- that is how a page's guard rail
    # becomes an instrument-level bound
    gen.reserve(1, **dict(LASER, vmax=2.0))
    assert gen.reservation(1)["vmax"] == 2.0


def test_restore_dc_needs_dc_level(gen):
    with pytest.raises(ValueError):
        gen.reserve(1, owner="x", vmin=-1.0, vmax=1.0, on_violation="restore_dc")


# --- the live level -------------------------------------------------------

def test_set_dc_level_moves_a_driving_reserved_channel_and_clamps(gen):
    gen.reserve(1, **LASER)
    gen.set_output(1, True)
    assert gen.set_dc_level(3.0, 1, verify=True) == pytest.approx(3.0)
    # clamped to the ceiling rather than refused: a ramp that overshoots by
    # rounding should stop at the edge, not abort half way
    assert gen.set_dc_level(9.0, 1, verify=False) == pytest.approx(5.0)
    assert gen.reservation(1)["dc_last"] == pytest.approx(5.0)


def test_set_dc_level_is_shut_without_a_dc_level_reservation(gen):
    gen.reserve(1, owner="scope input", vmin=-5.0, vmax=5.0, load="high-z")
    with pytest.raises(ReservationError):
        gen.set_dc_level(1.0, 1, verify=False)


def test_unverified_writes_need_this_session_to_have_selected_dc(gen):
    gen.reserve(1, **LASER)
    gen._function.pop(1, None)
    with pytest.raises(ReservationError):
        gen.set_dc_level(1.0, 1, verify=False)


# --- the watchdog ---------------------------------------------------------

def test_the_watchdog_switches_off_by_default(gen):
    gen.reserve(1, owner="logic input", vmin=0.0, vmax=5.0, load="high-z")
    gen.set_output(1, False)
    gen.set_dc(2.0, 1)
    gen.set_output(1, True)
    # behind the session's back, as the front panel would
    gen._dev._ch[1]["offset"] = 9.0
    st = gen.channel_state(1)
    assert st["output_on"] is False
    assert "switched OFF" in gen.tripped(1)["message"]


def test_restore_dc_puts_the_level_back_and_keeps_driving(gen):
    gen.reserve(1, **LASER)
    gen.set_output(1, True)
    gen.set_dc_level(-10.0, 1, verify=True)        # laser dark
    gen._dev._ch[1].update(function="SIN", amplitude=18.0, offset=0.0)
    st = gen.channel_state(1)
    # The output is still driving, and back on the commanded level.
    assert st["output_on"] is True
    assert st["function"].startswith("DC")
    assert st["dc_volts"] == pytest.approx(-10.0)
    assert gen.tripped(1)["action"] == "restored"


def test_restore_dc_falls_back_to_switching_off_with_nothing_to_restore(gen):
    gen.reserve(1, **LASER)
    gen.set_output(1, True)
    gen._reserved[1]["dc_last"] = None
    gen._dev._ch[1].update(function="SIN", amplitude=18.0, offset=0.0)
    gen.channel_state(1)
    msg = gen.tripped(1)["message"]
    assert "WARNING" in msg and "UNSAFE" in msg


def test_a_clean_switch_on_clears_the_last_finding(gen):
    gen.reserve(1, owner="logic input", vmin=0.0, vmax=5.0, load="high-z")
    gen.set_output(1, False)
    gen.set_dc(2.0, 1)
    gen.set_output(1, True)
    gen._dev._ch[1]["offset"] = 9.0
    gen.channel_state(1)
    assert gen.tripped(1) is not None
    gen.set_output(1, False)
    gen.set_dc(2.0, 1)
    gen.set_output(1, True)
    assert gen.tripped(1) is None


# --- teardown -------------------------------------------------------------

def test_park_leaves_a_restore_dc_channel_driving_at_its_floor(gen):
    """The bug this closes: park() would stop CH1, and a stopped MOD IN is
    the front-panel dial current -- i.e. shutting the panel down would turn
    the laser on."""
    gen.reserve(1, **LASER)
    gen.set_output(1, True)
    gen.set_dc_level(0.0, 1, verify=True)
    gen.park()
    st = gen.channel_state(1)
    assert st["output_on"] is True
    assert st["dc_volts"] == pytest.approx(-10.0)
    # CH2, which is reserved by nobody, parks the ordinary way
    assert gen.channel_state(2)["output_on"] is False


def test_park_still_stops_an_ordinary_reserved_channel(gen):
    gen.reserve(1, owner="logic input", vmin=0.0, vmax=5.0, load="high-z")
    gen.set_output(1, True)
    gen.park()
    assert gen.channel_state(1)["output_on"] is False


def test_restore_dc_recovers_the_function_not_just_the_level(gen):
    gen.reserve(1, **LASER)
    gen.set_output(1, True)
    gen._dev._ch[1].update(function="USER", amplitude=18.0, offset=0.0)
    assert gen.restore_dc(1, -10.0) == pytest.approx(-10.0)
    st = gen.channel_state(1)
    assert st["function"].startswith("DC") and st["output_on"] is True


def test_release_lifts_the_envelope(gen):
    gen.reserve(1, **LASER)
    with pytest.raises(ReservationError):
        gen.set_dc(8.0, 1)
    gen.release(1)
    gen.set_output(1, False)
    assert gen.set_dc(8.0, 1) == pytest.approx(8.0)


def test_state_lifts_reservations_and_warnings_to_the_top(gen):
    gen.reserve(1, **LASER)
    gen.set_output(1, True)
    s = gen.state()
    assert "1" in s["reservations"]
    assert s["reservations"]["1"]["owner"] == LASER["owner"]
    assert s["warnings"] == []


def test_an_unreserved_generator_is_completely_unaffected(gen):
    gen.set_output(1, True)
    assert gen.set_dc(9.0, 1) == pytest.approx(9.0)
    gen.set_sine(1000.0, 18.0, 0.0, 0.0, 1)
    assert gen.channel_state(1)["function"].startswith("SIN")
    with pytest.raises(DG1022ZError):
        gen.set_dc(11.0, 1)            # the instrument's own range still bites


def test_tightening_the_ceiling_tightens_the_level_the_watchdog_restores(gen):
    """A guard rail typed on the page re-reserves the channel. If dc_last were
    left above the new ceiling the watchdog would 'restore' the channel to a
    level that is itself a violation, and trip again on every read."""
    gen.reserve(1, **LASER)                       # vmax +5
    gen.set_output(1, True)
    gen.set_dc_level(5.0, 1, verify=True)
    gen.reserve(1, **dict(LASER, vmax=2.0))       # ceiling pulled in
    assert gen.reservation(1)["dc_last"] == pytest.approx(2.0)
    # and the watchdog now lands inside the new envelope, once
    gen._dev._ch[1].update(function="SIN", amplitude=18.0, offset=0.0)
    st = gen.channel_state(1)
    assert st["dc_volts"] == pytest.approx(2.0)
    assert st["output_on"] is True
    gen._tripped.clear()
    assert gen.channel_state(1).get("tripped") is None   # settled, not looping
