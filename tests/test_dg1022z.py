"""rigol-dg1022z: synthesis, the driver's guards, and laser power in amps.

Hardware-free — the simulator throughout. What was measured on the real unit
(8192-point buffer, levels that clamp silently, the ASCII-upload wedge, the
function-change settle) is pinned here as behaviour, so a change that forgets
one of them fails rather than reaching the instrument.

    python -m pytest tests/ -q
"""
from __future__ import annotations

import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rigol_dg1022z import DG1022Z, DG1022ZError, waveforms as wf  # noqa: E402
from rigol_dg1022z.laser import (LaserPower, current_for_volts,  # noqa: E402
                                 volts_for_current)
from rigol_dg1022z.webapp import WfgSession, build_waveform  # noqa: E402


# --------------------------------------------------------------- synthesis

def test_a_whole_number_of_cycles_is_seamless_and_a_fraction_is_not():
    """The property the whole module rests on, and its negative control."""
    good = wf.sine(points=4096, cycles=7)
    assert wf.is_seamless(good.samples)

    n = 4096
    bad = np.sin(2 * np.pi * 7.5 * np.arange(n) / n)
    assert not wf.is_seamless(bad)
    r = wf.seam_residuals(bad)
    # Its VALUE happens to land back near zero, so c0 looks innocent; the
    # slope reverses. Exactly the C0-but-not-C1 case.
    assert max(r["c1"], r["c2"]) > 20


def test_a_comb_lands_on_integer_harmonics_and_is_seamless():
    c = wf.dirac_comb(100, 1000, 100, points=8192, iterations=400, seed=1)
    assert c.detail["harmonics"] == list(range(1, 11))
    assert c.detail["fundamental_hz"] == 100.0
    assert c.detail["snap_drift_hz"] == 0.0
    assert wf.is_seamless(c.samples), wf.seam_residuals(c.samples)

    sp = wf.spectrum(c.samples, 100.0)
    amp, fr = np.array(sp["amplitude"]), np.array(sp["frequencies_hz"])
    strongest = sorted(int(round(fr[i])) for i in np.argsort(amp)[-10:])
    assert strongest == [100 * k for k in range(1, 11)]


def test_the_monte_carlo_lowers_the_crest_factor():
    """Full scale is fixed by the DAC, so lower crest IS more output power."""
    c = wf.dirac_comb(100, 1000, 100, points=8192, iterations=1500, seed=3)
    assert c.crest_factor < c.detail["crest_zero_phase"]
    assert c.detail["rms_gain_vs_zero_phase"] > 1.2
    # Ten equal tones all in phase add to sqrt(2K) ~ 4.5; good phases get near
    # a single sine's 1.414.
    assert c.crest_factor < 2.6


def test_band_limited_noise_is_band_limited_and_seamless():
    nz = wf.noise(cutoff_hz=2000, points=8192, fundamental_hz=100, seed=5)
    assert wf.is_seamless(nz.samples)
    sp = wf.spectrum(nz.samples, 100.0)
    amp, fr = np.array(sp["amplitude"]), np.array(sp["frequencies_hz"])
    assert amp[(fr > 0) & (fr <= 2000)].max() > 1e-3
    assert amp[fr > 2100].max() < 1e-9, "a brick wall must be a brick wall"


def test_noise_without_a_repeat_rate_is_many_lines_not_a_few_sines():
    """Lucas, 11-06: 200 Hz noise "looks like a few sines in a superposition".

    It was: at the page's old 100 Hz repeat the buffer can hold lines only at
    100 and 200 Hz. Left to choose, the builder plays the buffer at 10 x the
    cutoff, so the lines are finer than a 2^15-point ASD at 10 kHz resolves.
    """
    old = wf.noise(200, fundamental_hz=100, seed=1)
    assert old.detail["bins_kept"] == 2

    nz = wf.noise(200, seed=1)
    d = nz.detail
    assert d["repeat_auto"] is True
    assert nz.frequency_hz == pytest.approx(wf.noise_repeat_hz(200)) == d["line_spacing_hz"]
    assert d["sample_rate_hz"] == pytest.approx(2000.0)
    assert d["bins_kept"] == 819
    assert d["line_spacing_hz"] < 10_000 / 2 ** 15, "lines finer than the ASD's bins"
    assert d["period_s"] > 4.0
    assert -20 < d["image_db"] < -18
    assert wf.is_seamless(nz.samples)

    sp = wf.spectrum(nz.samples, nz.frequency_hz)
    amp, fr = np.array(sp["amplitude"]), np.array(sp["frequencies_hz"])
    band = amp[(fr > 0) & (fr <= 200)]
    assert band.size == 819 and band.min() > 0.5 * band.max(), "flat: every line equal"
    assert amp[fr > 200.3].max() < 1e-9, "still a brick wall"

    # Looks like noise in time too: near-Gaussian, so the peak sits ~3-4.5 RMS out.
    assert 3.0 < nz.crest_factor < 4.5

    # An explicit repeat rate is still obeyed.
    assert wf.noise(200, fundamental_hz=1.0).detail["bins_kept"] == 200


def test_synthesis_refuses_what_the_hardware_cannot_hold():
    with pytest.raises(ValueError, match="8192"):
        wf.sine(points=99999)
    with pytest.raises(ValueError, match="Nyquist"):
        wf.comb([100, 5_000_000], points=512)
    with pytest.raises(ValueError, match="repeat rate"):
        wf.noise(cutoff_hz=10, fundamental_hz=100)


# ------------------------------------------------------------------ driver

@pytest.fixture
def gen():
    g = DG1022Z(simulate=True)
    g.open()
    g.set_load(1, "INF")
    yield g
    g.close()


def test_levels_are_checked_here_because_the_instrument_clamps_silently(gen):
    """10.1 V is ACCEPTED by the real unit and reads back as 10."""
    with pytest.raises(DG1022ZError, match="DC range"):
        gen.set_dc(10.5, 1)
    with pytest.raises(DG1022ZError, match="amplitude"):
        gen.set_sine(1000, 25.0, 0.0, 0.0, 1)
    # An envelope that reaches past +/-10 V clips without saying so.
    with pytest.raises(DG1022ZError, match="clip"):
        gen.set_sine(1000, 16.0, 5.0, 0.0, 1)


def test_dc_round_trips(gen):
    for v in (-10.0, -2.5, 0.0, 7.25, 10.0):
        assert gen.set_dc(v, 1) == pytest.approx(v, abs=1e-6)
        assert gen.read_dc(1) == pytest.approx(v, abs=1e-6)


def test_upload_sends_a_binary_block_of_14_bit_codes(gen):
    """Never ASCII: that is what wedged the real instrument at 16384 points."""
    c = wf.dirac_comb(100, 500, 100, points=1024, iterations=200, seed=2)
    info = gen.upload(c, amplitude_vpp=4.0, channel=1)
    assert info["points"] == 1024
    assert info["frequency_hz"] == 100.0
    assert info["sample_rate_hz"] == pytest.approx(102400.0)

    codes = gen._dev.uploaded[1]
    assert codes.dtype == np.dtype("<u2")
    assert codes.size == 1024
    assert 0 <= codes.min() and codes.max() <= 16383
    # Full scale on the side that peaks. A comb is not symmetric — this one
    # runs -1.0 to +0.91 — so normalising puts the LARGER excursion on the
    # rail and the other side falls short. Exactly one rail must be touched.
    assert codes.min() == 0 or codes.max() == 16383, \
        f"neither rail reached: {codes.min()}..{codes.max()}"
    assert codes.max() - codes.min() > 14000, "the DAC range is barely used"
    assert not any("DATA VOLATILE," in w and "<binary>" not in w
                   for w in gen._dev.writes), "waveform data must never go as ASCII"


def test_playback_sets_the_sample_rate_and_never_the_frequency(gen):
    """The regression that matters: FREQ mode plays the buffer 1.22x fast.

    Measured on firmware 03.01.12 — in the default FREQ mode the instrument
    derives the arb sample rate from a FIXED 10,000-point buffer whatever was
    uploaded, so one sine cycle commanded at 100 Hz came out at 976/488/244/
    122 Hz for 1024/2048/4096/8192 points. Setting the sample rate directly
    removes the assumption and measures exactly 100.00 Hz at every length.
    """
    w = wf.sine(points=2048, cycles=1)
    gen._dev.writes.clear()
    gen.upload(w, amplitude_vpp=2.0, frequency_hz=250.0, channel=1)
    sent = " ".join(gen._dev.writes)

    assert "FUNC:ARB:MODE SRATE" in sent, "playback must be in SRATE mode"
    assert "FUNC:ARB:SRAT 512000" in sent.replace(".000000", ""), \
        f"sample rate must be points x repeat = 2048 x 250; got: {sent}"
    # :FREQuency in USER mode is the thing that lies. It must never be sent.
    assert not any(w_.startswith(":SOUR1:FREQ") for w_ in gen._dev.writes), \
        "`:FREQuency` must not be used for arbitrary playback"


def test_upload_refuses_a_rate_the_instrument_cannot_reach(gen):
    """60 MSa/s is the ceiling, and it clamps silently, so refuse first."""
    w = wf.sine(points=8192, cycles=1)
    with pytest.raises(DG1022ZError, match="Sa/s"):
        gen.upload(w, amplitude_vpp=2.0, frequency_hz=50_000.0, channel=1)


def test_upload_refuses_more_points_than_the_buffer_holds(gen):
    big = wf.Waveform(np.zeros(9000), 100.0, "flat")
    with pytest.raises(DG1022ZError, match="8192"):
        gen.upload(big, channel=1)


def test_set_dc_level_is_the_fast_path_and_refuses_a_non_dc_channel(gen):
    gen.set_dc(0.0, 1)
    gen._dev.writes.clear()
    gen.set_dc_level(3.0, 1)
    sent = [w for w in gen._dev.writes if w.startswith(":SOUR")]
    assert any("VOLT:OFFS" in w for w in sent)
    assert not any("APPL:DC" in w for w in sent), \
        "the ramp path must not re-select the function"

    gen.set_sine(1000, 2.0, 0.0, 0.0, 1)
    with pytest.raises(DG1022ZError, match="not DC"):
        gen.set_dc_level(1.0, 1)


# ------------------------------------------------------------ laser power

@pytest.fixture
def laser():
    s = WfgSession(simulate=True)
    s.start()
    lp = LaserPower(s, channel=1)
    lp.prepare(target_v=0.0)
    yield lp
    s.stop()


def _settle(lp, timeout=12.0):
    import time
    end = time.time() + timeout
    while lp.ramping and time.time() < end:
        time.sleep(0.02)
    return lp.present_volts()


def test_the_conversion_matches_the_front_panel_arithmetic():
    """I = 1.000 A + 0.1 A/V x V — the operator's own numbers."""
    assert volts_for_current(1.0) == 0.0
    assert volts_for_current(1.5) == 5.0
    assert volts_for_current(0.0) == -10.0
    assert volts_for_current(2.0) == 10.0
    assert current_for_volts(0.0) == 1.0


def test_bring_up_takes_the_channel_over_without_moving_the_laser(laser):
    """0 V is what MOD IN already reads with the output off."""
    s = laser.state()
    assert s["prepared"] is True
    assert s["output_on"] is True
    assert s["volts"] == pytest.approx(0.0)
    assert s["current_a"] == pytest.approx(1.0)
    assert s["enabled"] is False, "it must come up locked"


def test_control_is_locked_until_enabled_but_off_never_is(laser):
    with pytest.raises(PermissionError):
        laser.request_current(1.5)
    laser.off()
    assert _settle(laser) == pytest.approx(-10.0, abs=0.05)

    laser.enable()
    laser.request_current(1.5)
    assert _settle(laser) == pytest.approx(5.0, abs=0.05)


def test_guard_rails_bound_what_can_be_commanded_but_not_off(laser):
    laser.enable()
    laser.set_limits_amps(0.5, 1.5)
    assert laser.current_limits() == (pytest.approx(0.5), pytest.approx(1.5))
    with pytest.raises(ValueError):
        laser.request_current(1.8)
    with pytest.raises(ValueError):
        laser.request_current(0.2)
    laser.off()                              # ignores the floor, always
    assert _settle(laser) == pytest.approx(-10.0, abs=0.05)


def test_the_ramp_is_slew_limited_and_never_steps_hard(laser):
    import time
    laser.enable()
    laser.set_slew(20.0)
    seen = []
    t0 = time.time()
    laser.request_current(2.0)               # 0 V -> +10 V
    while laser.ramping and time.time() - t0 < 12:
        v = laser.present_volts()
        if v is not None:
            seen.append(v)
        time.sleep(0.005)
    assert _settle(laser) == pytest.approx(10.0, abs=0.05)
    assert time.time() - t0 > 0.2, "a 10 V swing must not be instant"
    jumps = [abs(b - a) for a, b in zip(seen, seen[1:])]
    assert jumps and max(jumps) <= 0.5 + 1e-6, f"largest step {max(jumps)}"


def test_locking_again_does_not_move_the_laser(laser):
    laser.enable()
    laser.request_current(1.4)
    _settle(laser)
    before = laser.present_volts()
    laser.disable()
    assert laser.present_volts() == before


# ----------------------------------------------------------------- webapp

def test_build_waveform_covers_every_kind():
    for payload, kind in (
        ({"kind": "dc", "level": 0.5}, "dc"),
        ({"kind": "sine", "points": 1024, "cycles": 2}, "sine"),
        ({"kind": "comb", "start_hz": 100, "stop_hz": 400, "spacing_hz": 100,
          "points": 2048, "iterations": 100}, "comb"),
        ({"kind": "bandnoise", "cutoff_hz": 1000, "points": 2048,
          "fundamental_hz": 100}, "noise"),
    ):
        w = build_waveform(payload)
        assert w.kind == kind
        assert np.max(np.abs(w.samples)) <= 1.0 + 1e-9
    with pytest.raises(ValueError, match="unknown waveform"):
        build_waveform({"kind": "sawtooth"})


def test_the_page_routes_build_noise_on_its_own_line_spacing():
    from fastapi.testclient import TestClient
    from rigol_dg1022z.webapp import create_app

    s = WfgSession(simulate=True)
    app = create_app(s, manage_lifecycle=True)
    with TestClient(app) as client:
        j = client.post("/api/preview", json={"kind": "bandnoise", "cutoff_hz": 200,
                                              "points": 8192}).json()
        assert j["bins_kept"] == 819 and j["repeat_auto"] is True
        assert j["frequency_hz"] == pytest.approx(2000 / 8192)

        # Apply plays noise at its own repeat, whatever frequency_hz says:
        # any other rate would move the cutoff.
        r = client.post("/api/apply", json={
            "kind": "bandnoise", "cutoff_hz": 200, "points": 8192, "channel": 2,
            "amplitude_vpp": 1.0, "frequency_hz": 100})
        assert r.status_code == 200, r.text
        a = r.json()["applied"]
        assert a["sample_rate_hz"] == pytest.approx(2000.0)
        assert a["frequency_hz"] == pytest.approx(2000 / 8192)


# ------------------------------------------- handing CH1 to the waveform page

def test_releasing_ch1_lifts_the_reservation_and_moves_nothing(laser):
    gen = laser._s.gen
    assert gen.reservation(1) is not None
    n = len(gen._dev.writes)
    st = laser.release()
    assert gen._dev.writes[n:] == [], "release must not write to the instrument"
    assert gen.reservation(1) is None
    assert st["released"] is True and st["reserved"] is False
    assert st["enabled"] is False
    assert any("RELEASED" in note for note in st["notes"])

    # The waveform page can now put the generator's noise on CH1.
    took = gen.set_noise(0.2, 0.4, channel=1)
    assert took["amplitude_vpp"] == pytest.approx(0.2)


def test_a_released_laser_view_refuses_commands_and_does_not_park(laser):
    laser.release()
    gen = laser._s.gen
    gen.set_noise(0.2, 0.4, channel=1)
    for call in (lambda: laser.enable(), lambda: laser.request_current(1.2),
                 lambda: laser.modulate(0.05, 10.0), lambda: laser.off()):
        with pytest.raises(PermissionError, match="released"):
            call()
    # Teardown parks the laser at -10 V -- but not on a channel it gave away:
    # the SRS (or whatever) is on CH1 now.
    n = len(gen._dev.writes)
    laser.park(timeout_s=0.3)
    assert gen._dev.writes[n:] == []
    assert gen.channel_state(1)["function"].startswith("NOIS")
    # Rails can still be typed, but must not quietly re-reserve CH1.
    laser.set_limits_amps(None, 1.8)
    assert gen.reservation(1) is None


def test_reclaiming_ch1_claims_it_at_0_v_and_reserves_it_again(laser):
    gen = laser._s.gen
    laser.release()
    gen.set_noise(0.2, 0.4, channel=1)
    st = laser.reclaim()
    assert st["released"] is False and st["reserved"] is True and st["prepared"]
    assert st["enabled"] is False, "controls come back locked"
    ch = gen.channel_state(1)
    assert ch["function"].startswith("DC") and ch["dc_volts"] == pytest.approx(0.0)
    assert ch["output_on"] is True
    assert gen.reservation(1) is not None
    from rigol_dg1022z.device import ReservationError
    with pytest.raises(ReservationError):
        gen.set_noise(0.2, 0.4, channel=1)


def test_release_waits_for_a_ramp_to_finish(laser):
    laser.enable()
    laser.request_current(1.9)
    if laser.ramping:
        with pytest.raises(PermissionError, match="ramping"):
            laser.release()
    _settle(laser)
    assert laser.release()["released"] is True


def test_the_release_and_reserve_routes():
    from fastapi.testclient import TestClient
    from rigol_dg1022z.webapp import create_app

    s = WfgSession(simulate=True)
    app = create_app(s, manage_lifecycle=True, laser=True)
    with TestClient(app) as client:
        st = client.get("/api/state").json()
        assert st["laser_view"]["released"] is False and "1" in st["reservations"]
        assert client.post("/api/apply", json={
            "kind": "noise", "channel": 1, "amplitude": 0.2,
            "offset_v": 0.4}).status_code == 409

        r = client.post("/api/laser/release", json={})
        assert r.status_code == 200 and r.json()["released"] is True
        st = client.get("/api/state").json()
        assert st["laser_view"]["released"] is True and "1" not in st["reservations"]
        assert client.post("/api/apply", json={
            "kind": "noise", "channel": 1, "amplitude": 0.2,
            "offset_v": 0.4}).status_code == 200
        assert client.post("/api/laser/current", json={"amps": 1.2}).status_code == 409

        r = client.post("/api/laser/reserve", json={})
        assert r.status_code == 200 and r.json()["reserved"] is True
        assert "1" in client.get("/api/state").json()["reservations"]


# ------------------------------------------------- the generator's own noise

def test_generator_noise_defaults_to_the_front_panels_5_vpp(gen):
    took = gen.set_noise(channel=2)
    assert took["function"] == "NOISE" and took["unit"] == "VPP"
    assert took["amplitude_vpp"] == pytest.approx(5.0)
    assert took["offset_v"] == pytest.approx(0.0) and not took["clamped"]
    st = gen.channel_state(2)
    assert st["function"].startswith("NOIS") and st["amplitude_vpp"] == pytest.approx(5.0)
    assert ":SOUR2:APPL:NOIS 5.000000,0.000000" in gen._dev.writes
    assert st["output_on"] is False, "setting noise must not switch the output on"


def test_generator_noise_in_vrms_puts_the_unit_back_to_vpp(gen):
    took = gen.set_noise(0.5, 1.0, unit="VRMS", channel=2)
    assert took["unit"] == "VRMS" and took["amplitude"] == pytest.approx(0.5)
    assert took["amplitude_vpp"] > 0.5
    # Every other read (and the reservation watchdog) takes amplitudes as Vpp.
    assert gen.query(":SOUR2:VOLT:UNIT?") == "VPP"
    w = gen._dev.writes
    assert w.index(":SOUR2:VOLT:UNIT VRMS") < w.index(":SOUR2:APPL:NOIS 0.500000,1.000000") \
        < len(w) - 1 - w[::-1].index(":SOUR2:VOLT:UNIT VPP")


def test_generator_noise_in_dbm_needs_a_set_load_like_the_front_panel(gen):
    gen.set_load(2, "INF")
    with pytest.raises(DG1022ZError, match="dBm needs a set load"):
        gen.set_noise(10, unit="DBM", channel=2)
    gen.set_load(2, 50)
    took = gen.set_noise(10, unit="DBM", channel=2)
    assert took["unit"] == "DBM" and took["amplitude"] == pytest.approx(10.0)
    assert gen.query(":SOUR2:VOLT:UNIT?") == "VPP"


def test_generator_noise_by_high_and_low_level(gen):
    took = gen.set_noise_levels(2.0, -1.0, channel=2)
    assert took["amplitude_vpp"] == pytest.approx(3.0)
    assert took["offset_v"] == pytest.approx(0.5)
    with pytest.raises(DG1022ZError, match="above the low level"):
        gen.set_noise_levels(1.0, 1.0, channel=2)


def test_generator_noise_is_range_checked_before_sending(gen):
    n = len(gen._dev.writes)
    with pytest.raises(DG1022ZError, match="20 Vpp"):
        gen.set_noise(30.0, channel=2)
    with pytest.raises(DG1022ZError, match="clip silently"):
        gen.set_noise(10.0, 6.0, channel=2)
    with pytest.raises(DG1022ZError, match="unit"):
        gen.set_noise(1.0, unit="WATTS", channel=2)
    assert len(gen._dev.writes) == n, "nothing reaches the instrument"


def test_a_reserved_channel_refuses_generator_noise_on_or_off(gen):
    from rigol_dg1022z.device import ReservationError
    gen.set_dc(0.0, 1)
    gen.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=10.0,
                load="high-z", dc_level=True, on_violation="restore_dc")
    for on in (False, True):
        gen.set_output(1, on)
        n = len(gen._dev.writes)
        with pytest.raises(ReservationError, match="no bounded peak"):
            gen.set_noise(0.1, 0.0, channel=1)
        assert len(gen._dev.writes) == n
    assert gen.channel_state(1)["function"] == "DC"


def test_noise_request_maps_the_front_panel_pairs():
    from rigol_dg1022z.webapp import noise_request
    assert noise_request({}) == {"amplitude": 5.0, "offset_v": 0.0, "unit": "VPP"}
    assert noise_request({"amplitude": 0.2, "unit": "vrms", "offset_v": 1}) == \
        {"amplitude": 0.2, "offset_v": 1.0, "unit": "VRMS"}
    assert noise_request({"amp_mode": "high", "offset_mode": "low",
                          "high_v": 2, "low_v": -1}) == \
        {"amplitude": 3.0, "offset_v": 0.5, "unit": "VPP"}
    assert noise_request({"amp_mode": "high", "high_v": 2, "offset_v": 1}) == \
        {"amplitude": 2.0, "offset_v": 1.0, "unit": "VPP"}
    assert noise_request({"offset_mode": "low", "amplitude": 4, "low_v": -1}) == \
        {"amplitude": 4.0, "offset_v": 1.0, "unit": "VPP"}
    with pytest.raises(ValueError, match="low level with an amplitude in Vpp"):
        noise_request({"offset_mode": "low", "amplitude": 1, "unit": "VRMS",
                       "low_v": 0})
    with pytest.raises(ValueError, match="above the offset"):
        noise_request({"amp_mode": "high", "high_v": 0, "offset_v": 1})


def test_the_page_routes_drive_generator_noise():
    from fastapi.testclient import TestClient
    from rigol_dg1022z.webapp import create_app

    s = WfgSession(simulate=True)
    app = create_app(s, manage_lifecycle=True)
    with TestClient(app) as client:
        j = client.post("/api/preview", json={"kind": "noise"}).json()
        assert j["source"] == "generator" and j["repeats"] is False
        assert j["spectrum"] is None and len(j["samples"]) > 100
        assert max(abs(v) for v in j["samples"]) == pytest.approx(1.0)

        r = client.post("/api/apply", json={
            "kind": "noise", "channel": 2, "amplitude": 2.0, "offset_v": 0.5})
        assert r.status_code == 200, r.text
        a = r.json()["applied"]
        assert a["source"] == "generator" and a["amplitude_vpp"] == pytest.approx(2.0)
        assert a["offset_v"] == pytest.approx(0.5)
        assert s.gen.channel_state(2)["function"].startswith("NOIS")

        # Front-panel validation comes back as 422, before anything is sent.
        bad = client.post("/api/apply", json={
            "kind": "noise", "channel": 2, "amp_mode": "high", "high_v": 0,
            "offset_v": 1})
        assert bad.status_code == 422


def test_the_mounted_app_serves_state_preview_and_laser():
    from fastapi.testclient import TestClient
    from rigol_dg1022z.webapp import create_app

    s = WfgSession(simulate=True)
    app = create_app(s, manage_lifecycle=True, laser=True)
    with TestClient(app) as client:
        assert client.get("/api/state").json()["ok"] is True

        r = client.post("/api/preview", json={
            "kind": "comb", "start_hz": 100, "stop_hz": 500, "spacing_hz": 100,
            "points": 2048, "iterations": 100})
        assert r.status_code == 200
        j = r.json()
        assert j["seamless"] is True and j["tones"] == 5
        assert "spectrum" in j and len(j["samples"]) > 100

        # locked by default; off is never gated
        assert client.post("/api/laser/current", json={"amps": 1.5}).status_code == 409
        assert client.post("/api/laser/enable", json={}).status_code == 200
        assert client.post("/api/laser/current", json={"amps": 1.5}).status_code == 200
        assert client.post("/api/laser/off", json={}).status_code == 200
