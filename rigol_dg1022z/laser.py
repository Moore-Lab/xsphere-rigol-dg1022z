"""Laser power: the same output, expressed in amps instead of volts.

The DG1022Z replaced the DG822 that drove the Mephisto's pump current. The
cabling, when it is made, is the same as before:

    DG1022Z CH1  ->  Mephisto "Current Laser Diode" MOD IN   +/-10 V, 0.1 A/V

(The manual, section 5.2: the modulation input changes the injection current by
**0.1 A per volt**, bandwidth ~5 kHz. It *adds* to the front-panel 10-turn
Injection Current dial, which the software cannot read.) With the dial at
1.000 A:

    I = 1.000 A + 0.1 A/V * V        V = (I - 1.000 A) / 0.1 A/V

    -10 V -> 0.0 A (off)    0 V -> 1.0 A    +10 V -> 2.0 A (the cap)

Everything the DG822 version established still applies and is kept here:

* **Zero volts is not off — it is the dial.** An output that stops puts MOD IN
  at 0 V, which is the front-panel current. So "laser off" means *output
  enabled, holding -10 V*, :meth:`LaserPower.park` leaves the output DRIVING,
  and nothing here treats outputs-off as a safe landing.
* **Current is ramped, never stepped**, because the manual's own soft-start
  exists for the diode heatsink's sake. Default 20 V/s = 2 A/s, with no single
  step above 0.5 V (50 mA) so a slow write lengthens the ramp instead of
  turning it into a jump.
* **Controls are locked until enabled**, and raising needs that unlock;
  :meth:`off` never does.
* **Modulation never goes through the dial.** :meth:`modulate` puts the
  generator's own sine on the present level (up to MOD IN's ~5 kHz): DC turns
  into a 0.5 mA sine centred on the same level, without the output stopping,
  and the amplitude is walked up at the slew rate. :meth:`unmodulate`, and
  :meth:`off`/:meth:`park`, walk it back down first. The alternative — output
  off, load a sine, output on — passes through the dial current, which at
  1.9 A is two ~0.9 A steps.
* **The dial is an assumption, not a reading.** Every current here is
  "commanded volts plus a number someone typed". The manual's diagnostics pin 2
  reports the real injection current at 1 V/A, which is the only independent
  check.

* **The guard is not in this module.** Everything above is policy, and policy
  only binds the caller that goes through it. The laser view and the waveform
  page are two doors into the same CH1, so this module reserves the channel in
  the *instrument session* (:meth:`~rigol_dg1022z.device.DG1022Z.reserve`,
  ``dc_level=True``, ``on_violation="restore_dc"``). After that no path
  through the driver — Apply on the waveform page included — can put a level
  on CH1 that is outside the envelope.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Optional

#: The name every refusal and the page show when the reservation bites.
LASER_OWNER = "the laser's MOD IN"

MOD_IN_A_PER_V = 0.1
MOD_IN_VMIN = -10.0
MOD_IN_VMAX = 10.0

#: The reservation's FLOOR is always the hardware minimum, whatever ceiling
#: the operator sets. A tighter floor in the reservation would clamp the OFF
#: level away and the laser could no longer be turned off. The operator's
#: floor is enforced one level up, in `request_volts`, and `off` steps around
#: it deliberately.
RESERVATION_VMIN = MOD_IN_VMIN
DEFAULT_FRONT_PANEL_A = 1.0
MAX_CURRENT_A = 2.0
MIN_CURRENT_A = 0.0

DEFAULT_SLEW_V_PER_S = 20.0
MIN_SLEW_V_PER_S = 0.1
MAX_SLEW_V_PER_S = 100.0
MAX_STEP_V = 0.5
#: The Mephisto's MOD IN bandwidth is ~5 kHz (manual, section 5.2). Above it a
#: sine is attenuated and phase-shifted by amounts nobody has measured here,
#: so "±0.1 A" would no longer mean ±0.1 A.
MAX_MOD_HZ = 5000.0
#: A modulation starts and ends at this amplitude (0.5 mA peak), so the
#: function change between DC and sine moves the output by at most 5 mV. The
#: amplitude is then walked up and down at the slew rate, never more than
#: MAX_STEP_V of peak per write — the same bound as a level ramp.
MOD_START_VPP = 0.01
#: The ramp's step clock. A VISA write returns once buffered, so it does NOT
#: pace the loop on its own — without this wait the loop free-runs, takes
#: micro-steps and floods the instrument. At 20 ms the step is
#: slew x 0.02 s = 0.4 V at 20 V/s, just under MAX_STEP_V, which is the
#: fastest this can run while still bounding every single step.
RAMP_INTERVAL_S = 0.02


#: What every laser command says while CH1 is handed to the waveform page.
RELEASED_TEXT = ("CH1 is released to the waveform page, so the laser view "
                 "does not drive it. Reserve it for the laser again first "
                 "(the waveform page's banner, or POST /api/laser/reserve).")


def volts_for_current(amps: float, front_panel_a: float = DEFAULT_FRONT_PANEL_A) -> float:
    return (float(amps) - float(front_panel_a)) / MOD_IN_A_PER_V


def current_for_volts(volts: float, front_panel_a: float = DEFAULT_FRONT_PANEL_A) -> float:
    return float(front_panel_a) + MOD_IN_A_PER_V * float(volts)


class LaserPower:
    """Slew-limited DC on CH1, commanded in amps.

    Shares the generator with the waveform page through the session's lock, so
    a ramp and a waveform upload cannot interleave on the wire.
    """

    def __init__(self, session, channel: int = 1,
                 front_panel_a: float = DEFAULT_FRONT_PANEL_A,
                 slew_v_per_s: float = DEFAULT_SLEW_V_PER_S) -> None:
        self._s = session
        self.channel = int(channel)
        self.front_panel_a = float(front_panel_a)
        self._slew = float(slew_v_per_s)
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._target_v: Optional[float] = None
        self._enabled = False
        self._enabled_by = ""
        self._limit_min_v = MOD_IN_VMIN
        self._limit_max_v = MOD_IN_VMAX
        self._error: Optional[str] = None
        self._prepared = False
        self._step_period_s = 0.0
        self._reserved = False
        #: CH1 handed to the waveform page (release()): this view neither
        #: guards nor drives it until reclaim().
        self._released = False
        self._released_at: Optional[float] = None
        #: The worker is running. A flag under self._lock rather than
        #: thread.is_alive(), so a request that lands while the worker is
        #: deciding to finish is never lost (see _ramp).
        self._busy = False
        #: Modulation asked for: peak-to-peak volts (0 = none) and frequency.
        self._mod_target_vpp = 0.0
        self._mod_freq: Optional[float] = None
        #: Modulation as last written by the worker.
        self._mod_vpp = 0.0
        self._mod_freq_now: Optional[float] = None

    # -- gates -------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    def enable(self, by: str = "operator") -> dict:
        with self._lock:
            if self._released:
                raise PermissionError(RELEASED_TEXT)
            self._enabled, self._enabled_by = True, str(by or "operator")
        return self.state()

    # -- handing CH1 to the waveform page ------------------------------------

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> dict:
        """Give CH1 up: lift the reservation and stop driving it. Moves nothing.

        For bench work with MOD IN unplugged (e.g. the generator's noise into
        an SRS and a scope): the waveform page can then put anything on CH1,
        which is the point, and also why it is a deliberate act. Until
        :meth:`reclaim` this view refuses every command, and teardown no longer
        parks CH1 at -10 V -- that write would land on whatever is plugged in
        now. A panel restart takes CH1 back, as bring-up always does.
        """
        with self._lock:
            if self._busy:
                raise PermissionError(
                    "the laser channel is still ramping or winding a sine "
                    "down; release it once that has finished")
            with self._s.lock:
                self._s.gen.release(self.channel)
            self._reserved = False
            self._prepared = False
            self._released = True
            self._released_at = time.time()
            self._enabled, self._enabled_by = False, ""
            self._mod_target_vpp = 0.0
            self._mod_freq = None
            self._target_v = None
            self._error = None
        return self.state()

    def reclaim(self) -> dict:
        """Take CH1 back for the laser: the panel's own bring-up, again.

        A channel already on DC inside the envelope is adopted as it is;
        anything else (noise, a buffer, output off) is claimed at DC 0 V with
        the output ON -- 1.0 A on the dial if MOD IN is plugged in -- and then
        reserved. Controls come back locked.
        """
        with self._lock:
            self._released = False
            self._released_at = None
        return self.prepare(target_v=0.0)

    def disable(self) -> dict:
        """Lock the controls. Does NOT move the laser."""
        with self._lock:
            self._enabled, self._enabled_by = False, ""
        return self.state()

    def set_slew(self, v_per_s: float) -> dict:
        r = float(v_per_s)
        if not MIN_SLEW_V_PER_S <= r <= MAX_SLEW_V_PER_S:
            raise ValueError(f"slew must be {MIN_SLEW_V_PER_S:g}.."
                             f"{MAX_SLEW_V_PER_S:g} V/s")
        with self._lock:
            self._slew = r
        return self.state()

    def set_front_panel_current(self, amps: float) -> dict:
        a = float(amps)
        if not 0.0 <= a <= MAX_CURRENT_A:
            raise ValueError(f"the dial reads 0..{MAX_CURRENT_A:g} A")
        with self._lock:
            self.front_panel_a = a
        return self.state()

    def set_limits_amps(self, min_amps: Optional[float],
                        max_amps: Optional[float]) -> dict:
        lo = (self._limit_min_v if min_amps is None
              else volts_for_current(min_amps, self.front_panel_a))
        hi = (self._limit_max_v if max_amps is None
              else volts_for_current(max_amps, self.front_panel_a))
        if not (MOD_IN_VMIN <= lo < hi <= MOD_IN_VMAX):
            raise ValueError(
                f"limits must satisfy {MOD_IN_VMIN:g} <= min < max <= "
                f"{MOD_IN_VMAX:g} V; got {lo:g}..{hi:g}")
        with self._lock:
            amp = max(self._mod_vpp, self._mod_target_vpp) / 2.0
            if amp > 0 and self._target_v is not None and (
                    self._target_v + amp > hi + 1e-9
                    or self._target_v - amp < lo - 1e-9):
                # Tightening under a running sine would have the instrument's
                # watchdog cut it back to DC in one write: a step. Refuse.
                a = amp * MOD_IN_A_PER_V
                c = current_for_volts(self._target_v, self.front_panel_a)
                raise ValueError(
                    f"the laser is modulating {c - a:.3f}..{c + a:.3f} A, which "
                    f"those rails would cut: stop the modulation first")
            self._limit_min_v, self._limit_max_v = lo, hi
            if self._reserved:
                # Re-reserve under the same owner so a ceiling typed on the
                # page becomes an instrument-level bound, not just arithmetic
                # in this module: the channel cannot then be switched on above
                # it, and a level that drifts above it is caught by the
                # watchdog. Only the ceiling moves — see RESERVATION_VMIN.
                try:
                    with self._s.lock:
                        self._s.gen.reserve(
                            self.channel, owner=LASER_OWNER,
                            vmin=RESERVATION_VMIN, vmax=hi, load="high-z",
                            dc_level=True, on_violation="restore_dc",
                            live_step_v=MAX_STEP_V)
                except Exception as exc:
                    self._error = (f"guard rails set, but the reservation was "
                                   f"not updated: {type(exc).__name__}: {exc}")
            # A ceiling set below where the laser is holding has to take
            # effect now, not next time someone types a number.
            here = self.present_volts()
            if here is not None and here > hi + 1e-9 and self._prepared:
                self._target_v = hi
                self._ensure_thread()
        return self.state()

    def current_limits(self) -> tuple:
        return (max(MIN_CURRENT_A, current_for_volts(self._limit_min_v, self.front_panel_a)),
                min(MAX_CURRENT_A, current_for_volts(self._limit_max_v, self.front_panel_a)))

    # -- bring-up ----------------------------------------------------------

    def prepare(self, target_v: float = 0.0) -> dict:
        """Take CH1 over without moving the laser, reserve it, then ramp.

        Two cases, and the difference matters once the cable is on MOD IN:

        * **The channel is already driving DC inside the envelope** — the panel
          is being restarted under a running laser. Adopt it exactly where it
          is. Nothing is written, so the laser does not so much as flicker.
        * **Anything else** (output off, or on some other shape) — claim it at
          DC 0 V. With the output off MOD IN already reads 0 V, so switching on
          at 0 V is not a step.

        The claim happens BEFORE the reservation on purpose. Reserving reads
        the channel and reacts to what it finds; reserving first would have the
        watchdog meet, say, the instrument's power-on sine with no commanded
        level to restore, and its only move would be to stop the output — which
        on MOD IN is how the laser comes on. Putting the channel somewhere safe
        first means the reservation's own read finds nothing to react to.
        Nothing else is running at bring-up, so the unguarded moment is real
        but empty.
        """
        with self._lock:
            try:
                gen = self._s.gen
                with self._s.lock:
                    here, sine = self._adopt_or_claim(gen)
                    # Now the envelope binds every path through the driver,
                    # not just this module. The ceiling is the operator's
                    # guard rail; the floor stays at the hardware minimum so
                    # "off" is always reachable (RESERVATION_VMIN).
                    # live_step_v opens the live sine path (modulate), with
                    # the same per-write bound as a level ramp.
                    gen.reserve(self.channel, owner=LASER_OWNER,
                                vmin=RESERVATION_VMIN, vmax=self._limit_max_v,
                                load="high-z", dc_level=True,
                                on_violation="restore_dc",
                                live_step_v=MAX_STEP_V)
                    self._reserved = True
                    # Seed the level the watchdog would restore. Until the
                    # owner commands one it has nothing to put back and would
                    # fall through to stopping the output.
                    if sine:
                        gen.seed_restore_level(here, self.channel)
                    else:
                        gen.set_dc_level(here, self.channel, verify=True)
                if sine:
                    # A restart under a running modulation: take it over as
                    # it is. Whatever comes next winds it down without a step.
                    self._mod_vpp = self._mod_target_vpp = sine["vpp"]
                    self._mod_freq = self._mod_freq_now = sine["hz"]
                self._target_v = here
                self._prepared = True
                self._error = None
            except Exception as exc:
                self._prepared = False
                self._error = f"{type(exc).__name__}: {exc}"
                return self.state()
        if abs(float(target_v) - here) > 1e-9:
            self.request_volts(float(target_v), _internal=True)
        return self.state()

    def _adopt_or_claim(self, gen):
        """Leave a good channel alone, or put a bad one on DC 0 V.

        Returns ``(volts, sine)``: the level, and for an adopted modulation
        ``{"vpp", "hz"}`` (else None). Caller holds both locks. "Good" means
        driving DC, or a sine, inside the reservation we are about to make —
        the states a restart under a running laser finds, and the cases where
        writing anything at all would be a disturbance.
        """
        ch = self.channel
        try:
            st = gen.channel_state(ch)
        except Exception:
            st = {}
        fn = str(st.get("function", "")).upper()
        driving = (st.get("output_on") is True and str(st.get("load")) == "high-z")
        level = st.get("dc_volts")
        if (driving and fn.startswith("DC") and level is not None
                and RESERVATION_VMIN - 1e-9 <= level <= self._limit_max_v + 1e-9):
            return float(level), None
        centre, vpp, hz = (st.get("offset_v"), st.get("amplitude_vpp"),
                           st.get("frequency_hz"))
        if (driving and fn.startswith("SIN")
                and None not in (centre, vpp, hz)
                and RESERVATION_VMIN - 1e-9 <= centre - vpp / 2.0
                and centre + vpp / 2.0 <= self._limit_max_v + 1e-9):
            return float(centre), {"vpp": float(vpp), "hz": float(hz)}
        gen.set_output(ch, False)
        gen.set_load(ch, "INF")
        gen.set_dc(0.0, ch)
        gen.set_output(ch, True)
        return 0.0, None

    # -- reading -----------------------------------------------------------

    def _read_level(self) -> Optional[dict]:
        try:
            with self._s.lock:
                return self._s.gen.read_level(self.channel)
        except Exception:
            return None

    def present_volts(self) -> Optional[float]:
        """The steady level, or the centre a modulation swings about.

        None for any other shape, or if the instrument did not answer.
        """
        lv = self._read_level()
        if lv is None or lv["function"] not in ("DC", "SIN"):
            return None
        return lv["centre_v"]

    def present_current(self) -> Optional[float]:
        v = self.present_volts()
        return None if v is None else current_for_volts(v, self.front_panel_a)

    @property
    def modulating(self) -> bool:
        """A modulation is running or has been asked for."""
        return self._mod_vpp > 0 or self._mod_target_vpp > 0

    # -- commanding --------------------------------------------------------

    def request_volts(self, volts: float, *, _internal: bool = False) -> dict:
        want = max(MOD_IN_VMIN, min(MOD_IN_VMAX, float(volts)))
        with self._lock:
            if self._released:
                raise PermissionError(RELEASED_TEXT)
            if not self._prepared:
                raise RuntimeError("CH1 is not up yet: prepare() first")
            if not _internal:
                if not self._enabled:
                    raise PermissionError(
                        "laser control is locked — press Enable first. "
                        "Turning the laser OFF never needs it.")
                if self.modulating:
                    raise PermissionError(
                        "the laser is being modulated: stop the modulation "
                        "first (it winds down to the steady level without a "
                        "step), then set the current")
                if not (self._limit_min_v - 1e-9 <= want <= self._limit_max_v + 1e-9):
                    lo, hi = self.current_limits()
                    raise ValueError(
                        f"{current_for_volts(want, self.front_panel_a):.3f} A is "
                        f"outside the {lo:.3f}..{hi:.3f} A guard rails")
            else:
                # off, park, bring-up: whatever is modulating winds down first.
                self._mod_target_vpp = 0.0
            if current_for_volts(want, self.front_panel_a) > MAX_CURRENT_A:
                want = volts_for_current(MAX_CURRENT_A, self.front_panel_a)
            self._target_v = want
            self._error = None
            self._ensure_thread()
        return self.state()

    def request_current(self, amps: float) -> dict:
        a = float(amps)
        lo, hi = self.current_limits()
        if not (lo - 1e-9 <= a <= hi + 1e-9):
            raise ValueError(f"{a:g} A is outside {lo:.3f}..{hi:.3f} A")
        return self.request_volts(volts_for_current(a, self.front_panel_a))

    def off(self) -> dict:
        """Ramp to -10 V. Gated by nothing — not the lock, not the rails.

        A running modulation is wound down first, so even off has no step.
        """
        return self.request_volts(MOD_IN_VMIN, _internal=True)

    def modulate(self, amplitude_a: float, frequency_hz: float) -> dict:
        """A sine of +/- *amplitude_a* about the present level, with no step.

        The generator's own sine, so any frequency up to MAX_MOD_HZ. It never
        goes through a stopped output (the dial current): the channel turns
        from DC into a sine of MOD_START_VPP centred on the same level, and the
        amplitude is then walked up at the slew rate, at most MAX_STEP_V of
        peak per write. Calling it again while modulating retunes: the
        frequency changes in place and the amplitude walks to the new value.
        Needs the controls enabled, like any raise; stopping never does.
        """
        a, f = float(amplitude_a), float(frequency_hz)
        if not (math.isfinite(f) and 0.0 < f <= MAX_MOD_HZ):
            raise ValueError(
                f"frequency must be in (0, {MAX_MOD_HZ:g}] Hz: MOD IN's bandwidth "
                f"is about 5 kHz, so above it the laser would not follow")
        min_a = MOD_START_VPP / 2.0 * MOD_IN_A_PER_V
        if not (math.isfinite(a) and a >= min_a - 1e-12):
            raise ValueError(
                f"amplitude must be at least {min_a * 1000:g} mA; to stop the "
                f"modulation, stop it")
        vpp = 2.0 * a / MOD_IN_A_PER_V
        with self._lock:
            if self._released:
                raise PermissionError(RELEASED_TEXT)
            if not self._prepared:
                raise RuntimeError("CH1 is not up yet: prepare() first")
            if not self._enabled:
                raise PermissionError(
                    "laser control is locked — press Enable first. Stopping a "
                    "modulation, like turning the laser off, never needs it.")
            centre = self._target_v
            if centre is None:
                raise RuntimeError("no level to modulate about yet")
            amp = vpp / 2.0
            c = current_for_volts(centre, self.front_panel_a)
            lo_a, hi_a = self.current_limits()
            if (centre - amp < self._limit_min_v - 1e-9
                    or centre + amp > self._limit_max_v + 1e-9
                    or c + a > MAX_CURRENT_A + 1e-9
                    or abs(centre) + amp > MOD_IN_VMAX + 1e-9):
                raise ValueError(
                    f"+/-{a:.3f} A about {c:.3f} A swings {c - a:.3f}..{c + a:.3f} A, "
                    f"outside the {lo_a:.3f}..{hi_a:.3f} A guard rails. Lower the "
                    f"amplitude, or move the current first (to "
                    f"{hi_a - a:.3f} A or below for this amplitude).")
            self._mod_target_vpp = vpp
            self._mod_freq = f
            self._error = None
            self._ensure_thread()
        return self.state()

    def unmodulate(self) -> dict:
        """Wind a modulation down to the steady level. Gated by nothing."""
        with self._lock:
            self._mod_target_vpp = 0.0
            if self._prepared:
                self._ensure_thread()
        return self.state()

    # -- the ramp ----------------------------------------------------------

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._busy:
                return
            self._busy = True
            self._stop.clear()
            self._thread = threading.Thread(target=self._ramp, name="laser-ramp",
                                            daemon=True)
            self._thread.start()

    def _ramp(self) -> None:
        """Walk the output toward what was asked, one bounded step at a time.

        Two things can be asked for: a LEVEL (the steady current, which is also
        the centre of a modulation) and a MODULATION (amplitude, frequency).
        One worker owns both, so they are never written at the same time, and
        it always works in the same order: a level only moves while the
        channel is on DC, so to move it under a running sine the amplitude is
        walked down and the sine stopped first; a sine only starts once the
        level has arrived. Every write moves the output by at most MAX_STEP_V
        (slew x step period, capped): level steps, amplitude steps (by half
        their peak-to-peak), and the DC<->sine switches, which happen at
        MOD_START_VPP.

        The position is tracked here rather than read back each step. Reading
        costs a SCPI round trip, and three of them a step (where are we, is it
        still DC, write) measured 107 ms and held 4.4 V/s against a 20 V/s
        specification. We know what we last commanded, so a level step is only
        the write; the shape is read once before the loop. (The live sine
        writes each read the channel first, in the driver — there are a
        handful of them per modulation, not hundreds.)

        Deciding to finish happens under self._lock, together with clearing
        self._busy, so a request that arrives meanwhile either is seen here or
        starts a fresh worker. Never both, never neither.
        """
        gen, ch = self._s.gen, self.channel
        sine, vpp, freq_now = False, 0.0, None
        try:
            here = self._read_level()
            if (here is None or here["function"] not in ("DC", "SIN")
                    or here["centre_v"] is None):
                with self._lock:
                    self._error = (f"CH{ch} is not reporting DC or a sine "
                                   f"({(here or {}).get('function') or 'no reply'}); "
                                   f"the ramp did not start")
                return
            cur = float(here["centre_v"])
            if here["function"] == "SIN":
                sine = True
                vpp = float(here["amplitude_vpp"] or 0.0)
                freq_now = here["frequency_hz"]

            last = time.monotonic()
            while not self._stop.is_set():
                with self._lock:
                    target, slew = self._target_v, self._slew
                    want_vpp, want_f = self._mod_target_vpp, self._mod_freq
                    self._mod_vpp, self._mod_freq_now = vpp, freq_now
                    if target is None:
                        return
                    at_level = abs(target - cur) <= 1e-4
                    tuned = (want_f is None or freq_now is None
                             or abs(want_f - freq_now) <= 1e-9)
                    done = at_level and (
                        (not sine and want_vpp <= 0)
                        or (sine and want_vpp > 0 and tuned
                            and abs(vpp - want_vpp) <= 1e-9))
                    if done:
                        return
                now = time.monotonic()
                dt = max(0.0, now - last)
                last = now
                if dt > 0:
                    self._step_period_s = dt
                step = min(slew * dt, MAX_STEP_V) if dt > 0 else MAX_STEP_V
                if step <= 0:
                    self._stop.wait(RAMP_INTERVAL_S)
                    continue
                with self._s.lock:
                    if sine:
                        goal = want_vpp if at_level else 0.0
                        if goal > 0 and not tuned:
                            gen.set_sine_frequency_live(want_f, ch)
                            freq_now = want_f
                        elif goal <= 0 and vpp <= MOD_START_VPP + 1e-9:
                            # Small enough that the switch moves the output by
                            # at most MOD_START_VPP / 2.
                            cur = gen.stop_sine_live(ch)
                            sine, vpp, freq_now = False, 0.0, None
                        else:
                            floor = max(goal, MOD_START_VPP)
                            # Rounded as it goes over the wire, so the next
                            # step is sized from what the instrument holds.
                            nxt = round(min(goal, vpp + 2 * step) if goal > vpp
                                        else max(floor, vpp - 2 * step), 6)
                            gen.set_sine_amplitude_live(nxt, ch)
                            vpp = nxt
                    elif not at_level:
                        nxt = (min(target, cur + step) if target > cur
                               else max(target, cur - step))
                        # One short level write (~25 ms); the function change
                        # path would be ~350 ms. verify=False because the shape
                        # was checked above (or set by stop_sine_live) and
                        # nothing else may change it while we hold the lock.
                        gen.set_dc_level(nxt, ch, verify=False)
                        cur = nxt
                    else:
                        # At the level, on DC, and a modulation is wanted.
                        gen.start_sine_live(want_f, MOD_START_VPP, ch)
                        sine, vpp, freq_now = True, MOD_START_VPP, want_f
                # Pace the loop. A write returns as soon as it is buffered, so
                # without this the loop free-runs at ~0.1 ms, takes 0.002 V
                # steps and floods the instrument with thousands of writes it
                # cannot keep up with. The wait IS the step clock: at
                # RAMP_INTERVAL_S the step is slew x interval, capped at
                # MAX_STEP_V.
                self._stop.wait(RAMP_INTERVAL_S)
        except Exception as exc:
            with self._lock:
                self._error = f"ramp stopped: {type(exc).__name__}: {exc}"
        finally:
            with self._lock:
                self._mod_vpp, self._mod_freq_now = vpp, freq_now
                self._busy = False

    @property
    def ramping(self) -> bool:
        return self._busy

    def park(self, timeout_s: float = 10.0) -> dict:
        """Ramp dark and leave the output DRIVING. The teardown path.

        Deliberately not outputs-off: an output that stops is the front-panel
        current, so switching it off is how the laser comes on. A running
        modulation is wound down first, by the same worker.
        """
        if self._released:
            # CH1 was given to the waveform page: MOD IN is not on it, and a
            # -10 V write would land on whatever is.
            return self.state()
        try:
            with self._lock:
                self._target_v = MOD_IN_VMIN
                self._mod_target_vpp = 0.0
                if self._prepared:
                    self._ensure_thread()
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                lv = self._read_level()
                if (lv is not None and lv["function"] == "DC"
                        and lv["centre_v"] is not None
                        and abs(lv["centre_v"] - MOD_IN_VMIN) <= 1e-3):
                    return self.state()
                time.sleep(0.05)
            self._stop.set()
            with self._s.lock:
                # restore_dc, not set_dc: this is the last-resort write and
                # must land even if the channel has been taken off DC — and it
                # must leave the output DRIVING, which set_dc followed by the
                # driver's own park would not. It re-APPLies DC, so it
                # recovers the channel from any shape.
                self._s.gen.restore_dc(self.channel, MOD_IN_VMIN)
        except Exception as exc:
            with self._lock:
                self._error = f"park failed: {type(exc).__name__}: {exc}"
        return self.state()

    # -- state -------------------------------------------------------------

    def state(self) -> dict:
        lv = self._read_level()
        shape = lv["function"] if lv else None
        v = lv["centre_v"] if lv and shape in ("DC", "SIN") else None
        a = None if v is None else current_for_volts(v, self.front_panel_a)
        lo, hi = self.current_limits()
        notes = []
        # The modulation as the INSTRUMENT reports it, beside what was asked.
        mod_on = shape == "SIN"
        amp_a = (lv["amplitude_vpp"] / 2.0 * MOD_IN_A_PER_V
                 if mod_on and lv.get("amplitude_vpp") is not None else 0.0)
        hz = lv.get("frequency_hz") if mod_on else None
        modulation = {
            "on": mod_on,
            "amplitude_a": amp_a,
            "frequency_hz": hz,
            "trough_a": None if a is None else a - amp_a,
            "peak_a": None if a is None else a + amp_a,
            "target_amplitude_a": self._mod_target_vpp / 2.0 * MOD_IN_A_PER_V,
            "target_frequency_hz": (self._mod_freq if self._mod_target_vpp > 0
                                    else None),
            "max_hz": MAX_MOD_HZ,
            "min_amplitude_a": MOD_START_VPP / 2.0 * MOD_IN_A_PER_V,
        }
        if mod_on and a is not None:
            notes.append(f"modulating +/-{amp_a * 1000:.1f} mA at {hz:g} Hz about "
                         f"{a:.3f} A ({a - amp_a:.3f}..{a + amp_a:.3f} A).")
        elif shape not in (None, "DC", "SIN") and not self._released:
            notes.append(f"CH{self.channel} is generating {shape}, which this "
                         f"view did not put there.")
        try:
            with self._s.lock:
                out_on = self._s.gen.get_output(self.channel)
        except Exception:
            out_on = None
        if out_on is False:
            notes.append(
                f"CH{self.channel}'s output is OFF, which puts MOD IN at 0 V — "
                f"that is the front-panel current ({self.front_panel_a:g} A), "
                f"not laser off.")
        if self._released:
            since = time.strftime("%H:%M", time.localtime(self._released_at))
            notes.append(
                f"CH{self.channel} was RELEASED to the waveform page at {since}: "
                f"this view does not drive it and nothing guards MOD IN. "
                f"Reserve it for the laser again before plugging MOD IN back in.")
        elif not self._reserved:
            notes.append(
                f"CH{self.channel} is NOT reserved: its levels are guarded "
                f"only by this view, so the waveform page could still put a "
                f"waveform on it, and that is pump-diode current.")
        else:
            try:
                with self._s.lock:
                    trip = self._s.gen.tripped(self.channel)
            except Exception:
                trip = None
            if trip:
                notes.append(trip["message"])
        if self._enabled:
            notes.append(f"laser control is ENABLED ({self._enabled_by}): "
                         f"levels can be commanded up to {hi:.3f} A.")
        if self._error:
            notes.append(self._error)
        # The rate this can actually hold: one MAX_STEP_V write per observed
        # step period. Reported because a setting the instrument cannot keep up
        # with should show as the slower thing it really is — measured ~30 ms a
        # step, so about 16 V/s against a 20 V/s setting.
        achievable = (MAX_STEP_V / self._step_period_s
                      if self._step_period_s > 0 else None)
        if achievable is not None and self._slew > achievable * 1.1:
            notes.append(
                f"the {self._slew:g} V/s setting is faster than this generator "
                f"sustains: level writes land about "
                f"{self._step_period_s * 1000:.0f} ms apart and no single step "
                f"exceeds {MAX_STEP_V:g} V, so ramps run near "
                f"{achievable:.0f} V/s ({achievable * MOD_IN_A_PER_V:.1f} A/s). "
                f"The laser is never stepped harder than "
                f"{MAX_STEP_V * MOD_IN_A_PER_V * 1000:.0f} mA; the ramp just "
                f"takes longer.")
        return {
            "achievable_slew_v_per_s": (round(achievable, 1)
                                        if achievable is not None else None),
            "available": True,
            "channel": self.channel,
            "prepared": self._prepared,
            "reserved": self._reserved,
            "released": self._released,
            "released_at": self._released_at,
            "owner": LASER_OWNER,
            "output_on": out_on,
            "volts": v,
            "current_a": a,
            "target_volts": self._target_v,
            "target_current_a": (None if self._target_v is None
                                 else current_for_volts(self._target_v,
                                                        self.front_panel_a)),
            "ramping": self.ramping,
            "enabled": self._enabled,
            "enabled_by": self._enabled_by,
            "front_panel_a": self.front_panel_a,
            "slew_v_per_s": self._slew,
            "slew_a_per_s": self._slew * MOD_IN_A_PER_V,
            "limit_min_a": lo, "limit_max_a": hi,
            "limit_min_v": self._limit_min_v, "limit_max_v": self._limit_max_v,
            "a_per_v": MOD_IN_A_PER_V,
            "off_volts": MOD_IN_VMIN,
            "max_current_a": MAX_CURRENT_A,
            "step_period_ms": (round(self._step_period_s * 1000, 1)
                               if self._step_period_s else None),
            "max_step_ma": MAX_STEP_V * MOD_IN_A_PER_V * 1000,
            "modulation": modulation,
            "notes": notes,
            "error": self._error,
        }
