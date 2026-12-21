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

from .device import ARB_SWITCH_V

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

#: Why live noise is refused (None = allowed). Measured on the scope 2026-12-04
#: 02:04 (input D, the MOD IN tee, at a dark 0.5 A): the DG1022Z (firmware
#: 03.01.12) BLANKS CH1 to 0 V for 43 ms each time it enters the arbitrary
#: function (the sine -> buffer switch in start_arb_live) and each time it
#: leaves it (:APPLy:DC from the buffer). 0 V on MOD IN is the dial current,
#: so the laser stepped 0.5 -> 1.0 A for 43 ms, twice. The DC <-> sine switch of
#: the live sine is clean; the arbitrary one is not. Files:
#: D:\xsphere-data\awg\scopecheck_20261204_0205.
LIVE_NOISE_BLOCKED: Optional[str] = (
    "noise on the laser is switched off: on the scope (12-04 02:04) the DG1022Z "
    "blanked CH1 to 0 V, which is the dial current, for 43 ms each time it "
    "entered or left the arbitrary waveform, so the laser stepped by "
    "~0.5 A twice. The 0 V-switch version failed too (12-04 03:32): the "
    "blanks come from the output range relay, at about +/-2 V on MOD IN and "
    "when the amplitude crosses a range, in DC ramps as well. Holding the "
    "range (12-04 12:18) clamped the output to its range and drove MOD IN to "
    "-13 V at the function switches, so it is no fix either.")
#: Beyond this |level| on MOD IN the auto-ranging output has surely selected its
#: widest range (the relay switched at about 1.9-2.4 V on 12-04), so that is
#: where the range is held: at bring-up if the laser sits out there (the
#: shutdown parks it at -10 V), else the first time a ramp passes it.
RANGE_HOLD_V = 2.5
#: Whether the laser view holds the range at all. OFF since the 12-04 12:18
#: scope check (D:\xsphere-data\awg\holdcheck_20261204_1218): held on the
#: range picked at -2.5 V, CH1 could not go above about -1.94 V (ramps to 0.9 A
#: and 2.0 A stopped there while the laser view believed them done), and the
#: live sine / buffer switches under the hold were clamped to a -2 V centre and
#: drove MOD IN to -12.5..-13.3 V with blanks. So the hold is not a fix; with
#: this off, bring-up puts a held range back to auto. The tests turn it on to
#: exercise the noise walk.
RANGE_HOLD_AUTO = False

#: The 0 V-switch version (built 12-04 after that check): the level is walked
#: to 0 V on MOD IN, the buffer goes in there, its offset is walked to the
#: level asked for in USER, and the reverse on the way out. Not yet measured,
#: so the block above stays the default; LaserPower.set_noise_block(None) lifts
#: it for one panel run (the scope check tool does, and puts it back).


#: What every laser command says while CH1 is handed to the waveform page.
RELEASED_TEXT = ("CH1 is released to the waveform page, so the laser view "
                 "does not drive it. Reserve it for the laser again first "
                 "(the waveform page's banner, or POST /api/laser/reserve).")


def volts_for_current(amps: float, front_panel_a: float = DEFAULT_FRONT_PANEL_A) -> float:
    return (float(amps) - float(front_panel_a)) / MOD_IN_A_PER_V


def current_for_volts(volts: float, front_panel_a: float = DEFAULT_FRONT_PANEL_A) -> float:
    return float(front_panel_a) + MOD_IN_A_PER_V * float(volts)


def _shape(function) -> Optional[str]:
    """``:APPLy?``'s shape as the three this view drives, or None.

    DC (a level), SIN (the live sine) and USER (the live noise buffer).
    """
    s = str(function or "").upper()
    for k in ("DC", "SIN", "USER"):
        if s.startswith(k):
            return k
    return None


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
        #: Noise asked for: peak-to-peak volts of a buffer normalised to peak 1
        #: (0 = none), and the buffer itself ({"seq", "samples", "rate",
        #: "top_hz", "info"}). Each request gets a new seq; the worker winds a
        #: buffer with an old seq down to DC before it starts the new one.
        self._noise_target_vpp = 0.0
        self._noise: Optional[dict] = None
        self._noise_seq = 0
        #: Noise as last written by the worker.
        self._noise_vpp = 0.0
        self._noise_seq_now: Optional[int] = None
        #: Why noise is refused on this instance (None = allowed).
        self._noise_block: Optional[str] = LIVE_NOISE_BLOCKED
        #: The output range is held (device.set_range_hold) on the wide range.
        self._range_held = False
        #: Noise goes in and out at 0 V on MOD IN (True), or at the laser's own
        #: level (False: only with the range held; see set_noise_switch).
        self._noise_at_zero = True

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
            # The range is left as it is (release writes nothing); reclaim's
            # bring-up adopts a hold it finds.
            self._range_held = False
            self._reserved = False
            self._prepared = False
            self._released = True
            self._released_at = time.time()
            self._enabled, self._enabled_by = False, ""
            self._mod_target_vpp = 0.0
            self._mod_freq = None
            self._noise_target_vpp = 0.0
            self._noise = None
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
            amp = max(self._mod_vpp, self._mod_target_vpp,
                      self._noise_vpp, self._noise_target_vpp) / 2.0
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
                    self._hold_range_if_wide(gen, here, at_bring_up=True)
                if sine and sine.get("kind") == "noise":
                    # A restart under running noise (the panel's own shutdown
                    # winds it down first, so this is a crash). Take it over
                    # as it is, buffer unknown: nothing is written now, and
                    # the next command winds it down to DC without a step.
                    self._noise_seq += 1
                    self._noise = {"seq": self._noise_seq, "samples": None,
                                   "rate": None, "top_hz": None,
                                   "info": {"adopted": True}}
                    self._noise_vpp = self._noise_target_vpp = sine["vpp"]
                    self._noise_seq_now = self._noise_seq
                elif sine:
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
        buf = fn.startswith("USER")
        # A buffer's "frequency" depends on the arb mode and is not needed to
        # wind it down, so only a sine has to report one.
        if (driving and (fn.startswith("SIN") or buf)
                and None not in (centre, vpp) and (buf or hz is not None)
                and RESERVATION_VMIN - 1e-9 <= centre - vpp / 2.0
                and centre + vpp / 2.0 <= self._limit_max_v + 1e-9):
            return float(centre), {"vpp": float(vpp),
                                   "hz": None if hz is None else float(hz),
                                   "kind": "noise" if buf else "sine"}
        gen.set_output(ch, False)
        gen.set_load(ch, "INF")
        gen.set_dc(0.0, ch)
        gen.set_output(ch, True)
        return 0.0, None

    # -- the output range ------------------------------------------------

    def _hold_range_if_wide(self, gen, level, at_bring_up=False):
        """Hold the output range once it is surely the wide one. The caller
        holds the session lock. Never raises: a failure is noted, and the laser
        works as before (auto-ranging, with its ~40 ms blanks at +/-2 V)."""
        if self._range_held:
            return
        try:
            if not RANGE_HOLD_AUTO:
                # Never hold (see RANGE_HOLD_AUTO); undo a hold found at bring-up.
                if at_bring_up and gen.range_held(self.channel) is True:
                    gen.set_range_hold(False, self.channel)
                return
            if at_bring_up and gen.range_held(self.channel) is True:
                # Held by an earlier run of this code, which holds only on the
                # wide range (the instrument keeps it across a panel restart).
                self._range_held = True
                return
            if abs(float(level)) >= RANGE_HOLD_V - 1e-9:
                self._range_held = bool(gen.set_range_hold(True, self.channel))
        except Exception as exc:
            self._error = f"could not hold the output range: {type(exc).__name__}: {exc}"

    @property
    def range_held(self) -> bool:
        return self._range_held

    def set_noise_switch(self, at_zero: bool) -> dict:
        """Where the noise enters and leaves the buffer: at 0 V on MOD IN (True,
        the default: the laser visits the dial current) or at its own level
        (False: allowed only with the range held, and only while no noise is
        playing). For the scope check to compare the two."""
        with self._lock:
            if self.noise_playing:
                raise PermissionError("the laser is playing noise: stop it first")
            if not at_zero and not self._range_held:
                raise PermissionError("switching at the laser's level needs the output "
                                      "range held, and it is not yet")
            self._noise_at_zero = bool(at_zero)
        return self.state()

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
        if lv is None or _shape(lv["function"]) is None:
            return None
        return lv["centre_v"]

    def present_current(self) -> Optional[float]:
        v = self.present_volts()
        return None if v is None else current_for_volts(v, self.front_panel_a)

    @property
    def modulating(self) -> bool:
        """A modulation (sine or noise) is running or has been asked for."""
        return (self._mod_vpp > 0 or self._mod_target_vpp > 0
                or self._noise_vpp > 0 or self._noise_target_vpp > 0)

    @property
    def noise_playing(self) -> bool:
        return self._noise_vpp > 0 or self._noise_target_vpp > 0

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
                self._noise_target_vpp = 0.0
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
        # Rounded as the worker's writes are (6 places), or it would never see
        # the amplitude arrive and would rewrite it every step for ever.
        vpp = round(2.0 * a / MOD_IN_A_PER_V, 6)
        with self._lock:
            if self._released:
                raise PermissionError(RELEASED_TEXT)
            if not self._prepared:
                raise RuntimeError("CH1 is not up yet: prepare() first")
            if not self._enabled:
                raise PermissionError(
                    "laser control is locked — press Enable first. Stopping a "
                    "modulation, like turning the laser off, never needs it.")
            if self.noise_playing:
                raise PermissionError(
                    "the laser is playing noise: stop it first (it winds down "
                    "to the steady level without a step), then start the sine")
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

    def modulate_noise(self, samples, sample_rate_hz: float, amplitude_a: float,
                       top_hz: float, info: Optional[dict] = None) -> dict:
        """Play a noise buffer about the present level, with no step.

        *samples* is one period of a band-limited buffer normalised to peak 1
        (the AWG-noise page builds it), played at *sample_rate_hz*; it then
        swings at most +/- *amplitude_a* about the level. *top_hz* is the band's
        top, which has to be inside MOD IN's bandwidth like a sine's frequency.

        The generator blanks its output to 0 V for ~43 ms whenever it enters or
        leaves the arbitrary waveform (scope, 12-04), so that happens only at
        0 V on MOD IN, the dial current, where a blank is no step:

        1. the level is ramped on DC to 0 V (ARB_SWITCH_V);
        2. DC -> a MOD_START_VPP sine -> the buffer at MOD_START_VPP
           (device.start_arb_live);
        3. the buffer's offset is walked to the level asked for, at most
           MAX_STEP_V a write (device.set_arb_offset_live);
        4. the amplitude is walked up, at most MAX_STEP_V of peak a write.

        Stopping (unmodulate), off, park and a level change do it backwards
        (amplitude down, offset to 0 V, back to DC there, ramp to the level).
        So the laser passes through the dial current on the way in and out.
        A new buffer winds the old one out first. Needs the controls enabled
        and 0 V inside the rails; stopping never needs anything.
        """
        if self._noise_block:
            raise PermissionError(self._noise_block)
        import numpy as np
        x = np.asarray(samples, dtype=float)
        a, rate, top = float(amplitude_a), float(sample_rate_hz), float(top_hz)
        if x.ndim != 1 or x.size < 8 or not np.all(np.isfinite(x)) \
                or float(np.max(np.abs(x))) > 1.0 + 1e-9:
            raise ValueError("the buffer must be finite samples in [-1, +1], "
                             "at least 8 of them")
        if not (math.isfinite(top) and 0.0 < top <= MAX_MOD_HZ):
            raise ValueError(
                f"the band reaches {top:g} Hz: MOD IN's bandwidth is about "
                f"{MAX_MOD_HZ:g} Hz, so above it the laser would not follow")
        if not (math.isfinite(rate) and rate > 0):
            raise ValueError("the sample rate must be positive")
        min_a = MOD_START_VPP / 2.0 * MOD_IN_A_PER_V
        if not (math.isfinite(a) and a >= min_a - 1e-12):
            raise ValueError(f"amplitude must be at least {min_a * 1000:g} mA "
                             f"peak; to stop the noise, stop it")
        # Rounded as the worker's writes are (6 places), or it would never see
        # the amplitude arrive and would rewrite it every step for ever.
        vpp = round(2.0 * a / MOD_IN_A_PER_V, 6)
        with self._lock:
            if self._released:
                raise PermissionError(RELEASED_TEXT)
            if not self._prepared:
                raise RuntimeError("CH1 is not up yet: prepare() first")
            if not self._enabled:
                raise PermissionError(
                    "laser control is locked — press Enable first. Stopping "
                    "the noise, like turning the laser off, never needs it.")
            if self._mod_vpp > 0 or self._mod_target_vpp > 0:
                raise PermissionError(
                    "the laser is modulating with a sine: stop it first (it "
                    "winds down without a step), then start the noise")
            centre = self._target_v
            if centre is None:
                raise RuntimeError("no level to play the noise about yet")
            if not self._range_held:
                raise PermissionError(
                    f"the output range is not held yet, and auto-ranging blanks the "
                    f"laser for ~40 ms at about +/-2 V on MOD IN. It is held the "
                    f"first time the laser passes +/-{RANGE_HOLD_V:g} V "
                    f"({current_for_volts(-RANGE_HOLD_V, self.front_panel_a):.2f} or "
                    f"{current_for_volts(RANGE_HOLD_V, self.front_panel_a):.2f} A): "
                    f"ramp it past one of those once")
            if self._noise_at_zero and not (
                    self._limit_min_v - 1e-9 <= ARB_SWITCH_V <= self._limit_max_v + 1e-9):
                raise ValueError(
                    f"the noise goes in and out at {ARB_SWITCH_V:g} V on MOD IN "
                    f"(the dial, {self.front_panel_a:.3f} A), where the generator's "
                    f"43 ms blank is no step, and that is outside the guard rails "
                    f"{current_for_volts(self._limit_min_v, self.front_panel_a):.3f}.."
                    f"{current_for_volts(self._limit_max_v, self.front_panel_a):.3f} A")
            amp = vpp / 2.0
            c = current_for_volts(centre, self.front_panel_a)
            lo_a, hi_a = self.current_limits()
            if (centre - amp < self._limit_min_v - 1e-9
                    or centre + amp > self._limit_max_v + 1e-9
                    or c + a > MAX_CURRENT_A + 1e-9
                    or c - a < MIN_CURRENT_A - 1e-9
                    or abs(centre) + amp > MOD_IN_VMAX + 1e-9):
                raise ValueError(
                    f"+/-{a:.3f} A about {c:.3f} A swings {c - a:.3f}..{c + a:.3f} A, "
                    f"outside the {lo_a:.3f}..{hi_a:.3f} A guard rails. Lower the "
                    f"amplitude, or move the current first.")
            self._noise_seq += 1
            self._noise = {"seq": self._noise_seq, "samples": x.copy(),
                           "rate": rate, "top_hz": top, "info": dict(info or {})}
            self._noise_target_vpp = vpp
            self._error = None
            self._ensure_thread()
        return self.state()

    @property
    def noise_block(self) -> Optional[str]:
        """Why noise is refused on this instance, or None."""
        return self._noise_block

    def set_noise_block(self, reason: Optional[str]) -> dict:
        """Refuse noise with *reason*, or allow it (None) for this run.

        Lifting it does not move anything; a playing noise is not stopped by
        blocking either (unmodulate does that)."""
        with self._lock:
            self._noise_block = (str(reason) if reason else None)
        return self.state()

    def unmodulate(self) -> dict:
        """Wind a modulation (sine or noise) down to the steady level.

        Gated by nothing."""
        with self._lock:
            self._mod_target_vpp = 0.0
            self._noise_target_vpp = 0.0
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
        # shape is what the channel generates: "DC", "SIN" (the live sine) or
        # "USER" (the live noise buffer); vpp is the sine's or the buffer's.
        shape, vpp, freq_now, seq_now = "DC", 0.0, None, None
        try:
            here = self._read_level()
            shape = _shape((here or {}).get("function"))
            if here is None or shape is None or here["centre_v"] is None:
                with self._lock:
                    self._error = (f"CH{ch} is not reporting DC, a sine or a "
                                   f"buffer ({(here or {}).get('function') or 'no reply'}); "
                                   f"the ramp did not start")
                shape = "DC"
                return
            cur = float(here["centre_v"])
            if shape == "SIN":
                vpp = float(here["amplitude_vpp"] or 0.0)
                freq_now = here["frequency_hz"]
            elif shape == "USER":
                vpp = float(here["amplitude_vpp"] or 0.0)
                with self._lock:
                    # The buffer playing is the one this view last started (or
                    # adopted). If none is on record it is foreign: wind it down.
                    seq_now = self._noise_seq_now if self._noise is not None else None

            last = time.monotonic()
            while not self._stop.is_set():
                with self._lock:
                    target, slew = self._target_v, self._slew
                    want_vpp, want_f = self._mod_target_vpp, self._mod_freq
                    want_n, noise = self._noise_target_vpp, self._noise
                    self._publish(shape, vpp, freq_now, seq_now)
                    if target is None:
                        return
                    at_level = abs(target - cur) <= 1e-4
                    tuned = (want_f is None or freq_now is None
                             or abs(want_f - freq_now) <= 1e-9)
                    same_buffer = (noise is not None and seq_now is not None
                                   and noise["seq"] == seq_now)
                    if (shape == "DC" and want_vpp <= 0 and want_n > 0
                            and (noise is None or noise.get("samples") is None)):
                        # Noise wanted but there is no buffer to start (an
                        # adopted one was wound down): nothing to play.
                        self._noise_target_vpp = want_n = 0.0
                    # Noise to start from DC: it goes in only at the switch
                    # level (0 V, where the instrument's blank is no step).
                    noise_go = shape == "DC" and want_vpp <= 0 and want_n > 0
                    at_zero = self._noise_at_zero
                    switch_v = ARB_SWITCH_V if at_zero else target
                    at_switch = abs(cur - switch_v) <= 1e-4
                    done = at_level and (
                        (shape == "DC" and want_vpp <= 0 and want_n <= 0)
                        or (shape == "SIN" and want_vpp > 0 and tuned
                            and abs(vpp - want_vpp) <= 1e-9)
                        or (shape == "USER" and want_n > 0 and same_buffer
                            and abs(vpp - want_n) <= 1e-9))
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
                    if shape == "SIN":
                        goal = want_vpp if at_level else 0.0
                        if goal > 0 and not tuned:
                            gen.set_sine_frequency_live(want_f, ch)
                            freq_now = want_f
                        elif goal <= 0 and vpp <= MOD_START_VPP + 1e-9:
                            # Small enough that the switch moves the output by
                            # at most MOD_START_VPP / 2.
                            cur = gen.stop_sine_live(ch)
                            shape, vpp, freq_now = "DC", 0.0, None
                        else:
                            floor = max(goal, MOD_START_VPP)
                            # Rounded as it goes over the wire, so the next
                            # step is sized from what the instrument holds.
                            nxt = round(min(goal, vpp + 2 * step) if goal > vpp
                                        else max(floor, vpp - 2 * step), 6)
                            gen.set_sine_amplitude_live(nxt, ch)
                            vpp = nxt
                    elif shape == "USER":
                        # The offset moves only at the start amplitude; the
                        # buffer enters and leaves only at 0 V (the blank).
                        keep = want_n > 0 and same_buffer
                        small = vpp <= MOD_START_VPP + 1e-9
                        if keep and at_level:
                            nxt = round(min(want_n, vpp + 2 * step) if want_n > vpp
                                        else max(want_n, vpp - 2 * step), 6)
                            gen.set_arb_amplitude_live(nxt, ch)
                            vpp = nxt
                        elif not small:
                            nxt = round(max(MOD_START_VPP, vpp - 2 * step), 6)
                            gen.set_arb_amplitude_live(nxt, ch)
                            vpp = nxt
                        else:
                            to = target if keep else (ARB_SWITCH_V if at_zero else cur)
                            if abs(cur - to) > 1e-4:
                                nxt = round(min(to, cur + step) if to > cur
                                            else max(to, cur - step), 6)
                                if abs(to - nxt) <= 1e-4:
                                    nxt = to          # land on it, not 16 uV short
                                gen.set_arb_offset_live(nxt, ch)
                                cur = nxt
                                self._hold_range_if_wide(gen, cur)
                            else:
                                # not kept, small, at the switch level: out to DC.
                                cur = gen.stop_arb_live(ch, anywhere=not at_zero)
                                shape, vpp, seq_now = "DC", 0.0, None
                    elif noise_go and at_switch:
                        # On DC at 0 V and noise is wanted: in through a
                        # MOD_START_VPP sine (device.start_arb_live); the
                        # offset is then walked to the level asked for.
                        gen.start_arb_live(noise["samples"], noise["rate"],
                                           MOD_START_VPP, ch, info=noise["info"],
                                           anywhere=not at_zero)
                        shape, vpp, seq_now = "USER", MOD_START_VPP, noise["seq"]
                    elif noise_go or not at_level:
                        to = switch_v if noise_go else target
                        nxt = (min(to, cur + step) if to > cur
                               else max(to, cur - step))
                        if abs(to - nxt) <= 1e-4:
                            nxt = to                  # land on it, not just short
                        # One short level write (~25 ms); the function change
                        # path would be ~350 ms. verify=False because the shape
                        # was checked above (or set by stop_sine_live) and
                        # nothing else may change it while we hold the lock.
                        gen.set_dc_level(nxt, ch, verify=False)
                        cur = nxt
                        self._hold_range_if_wide(gen, cur)
                    else:
                        # At the level, on DC, and a sine is wanted.
                        gen.start_sine_live(want_f, MOD_START_VPP, ch)
                        shape, vpp, freq_now = "SIN", MOD_START_VPP, want_f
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
                # A failed start of the noise went back to DC (start_arb_live
                # does that); asking again would only fail again.
                if shape == "DC":
                    self._noise_target_vpp = 0.0
        finally:
            with self._lock:
                self._publish(shape, vpp, freq_now, seq_now)
                self._busy = False

    def _publish(self, shape, vpp, freq_now, seq_now) -> None:
        """What the worker last wrote, for state() and the gates. Lock held."""
        sine, buf = shape == "SIN", shape == "USER"
        self._mod_vpp = vpp if sine else 0.0
        self._mod_freq_now = freq_now if sine else None
        self._noise_vpp = vpp if buf else 0.0
        self._noise_seq_now = seq_now if buf else None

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
                self._noise_target_vpp = 0.0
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
        shape = _shape(lv["function"]) if lv else None
        v = lv["centre_v"] if lv and shape is not None else None
        a = None if v is None else current_for_volts(v, self.front_panel_a)
        lo, hi = self.current_limits()
        notes = []
        # The modulation as the INSTRUMENT reports it, beside what was asked.
        sine_on = shape == "SIN"
        noise_on = shape == "USER"
        mod_on = sine_on or noise_on
        amp_a = (lv["amplitude_vpp"] / 2.0 * MOD_IN_A_PER_V
                 if mod_on and lv.get("amplitude_vpp") is not None else 0.0)
        hz = lv.get("frequency_hz") if sine_on else None
        with self._lock:
            noise = self._noise
            info = dict((noise or {}).get("info") or {})
        rms_norm = info.get("rms_norm")
        noise_state = None
        if noise_on or self._noise_target_vpp > 0:
            noise_state = {
                "playing": noise_on,
                "ours": noise is not None,
                "peak_a": amp_a if noise_on else 0.0,
                "rms_a": (amp_a * rms_norm if noise_on and rms_norm else None),
                "target_peak_a": self._noise_target_vpp / 2.0 * MOD_IN_A_PER_V,
                "band_hz": info.get("band_hz"),
                "top_hz": (noise or {}).get("top_hz"),
                "sample_rate_hz": (noise or {}).get("rate"),
                "build": info.get("build"),
                "rms_norm": rms_norm,
            }
        modulation = {
            "on": mod_on,
            "kind": "noise" if noise_on else ("sine" if sine_on else None),
            "amplitude_a": amp_a,
            "frequency_hz": hz,
            "trough_a": None if a is None else a - amp_a,
            "peak_a": None if a is None else a + amp_a,
            "target_amplitude_a": max(self._mod_target_vpp,
                                      self._noise_target_vpp) / 2.0 * MOD_IN_A_PER_V,
            "target_frequency_hz": (self._mod_freq if self._mod_target_vpp > 0
                                    else None),
            "max_hz": MAX_MOD_HZ,
            "min_amplitude_a": MOD_START_VPP / 2.0 * MOD_IN_A_PER_V,
            "noise": noise_state,
            "noise_blocked": self._noise_block,
            "switch_v": ARB_SWITCH_V if self._noise_at_zero else None,
            "switch_at_zero": self._noise_at_zero,
        }
        if sine_on and a is not None:
            notes.append(f"modulating +/-{amp_a * 1000:.1f} mA at {hz:g} Hz about "
                         f"{a:.3f} A ({a - amp_a:.3f}..{a + amp_a:.3f} A).")
        elif noise_on and a is not None:
            band = info.get("band_hz")
            notes.append(
                f"playing noise, at most +/-{amp_a * 1000:.1f} mA"
                + (f" ({amp_a * rms_norm * 1000:.1f} mA rms)" if rms_norm else "")
                + (f" over {band[0]:g}-{band[1]:g} Hz" if band else "")
                + f" about {a:.3f} A ({a - amp_a:.3f}..{a + amp_a:.3f} A)."
                + ("" if noise is not None else
                   " This view did not start it: any command winds it down."))
        elif lv and shape is None and not self._released:
            notes.append(f"CH{self.channel} is generating {lv['function']}, which "
                         f"this view did not put there.")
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
        if not self._range_held and not self._released:
            notes.append("the output auto-ranges: ramps through about +/-2 V on MOD IN "
                         "(about 0.8 and 1.2 A on a 1.0 A dial) blank the laser to the "
                         "dial current for ~40 ms (scope, 12-04).")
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
            "range_held": self._range_held,
            "notes": notes,
            "error": self._error,
        }
