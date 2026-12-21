"""The instrument: one open DG1022Z over USB-TMC.

A thin, synchronous object. Every method maps onto one or two SCPI exchanges
and raises :class:`DG1022ZError` on failure; policy (what a safe level is, who
may set it) lives above this, in the panel.

Everything here was measured against the real unit (firmware 03.01.12,
``USB0::0x1AB1::0x0642::DG1ZA262302976``), and four of those measurements
shaped the design:

**The arbitrary buffer holds 8192 points.** 8192 uploads cleanly; 16384 is
refused. :data:`~rigol_dg1022z.waveforms.MAX_POINTS` is that number.

**ASCII waveform upload is a trap.** ``:SOURce1:DATA VOLATILE,<csv>`` works for
a handful of points and *wedges the instrument* at 16384 — it stops answering
entirely, and every later command times out. So this driver never sends
waveform data as text; it uses the binary block form
``:SOURce1:TRACe:DATA:DAC16 VOLATILE,END,#<digits><bytes><payload>`` with
14-bit unsigned codes, which uploaded 8192 points in 0.4 s.

**A VISA device clear recovers a wedged unit.** That is the one escape hatch,
and :meth:`DG1022Z.recover` is it. Without it the only way back is re-plugging
the USB cable.

**Levels clamp rather than refuse.** ``:SOURce1:APPLy:DC 1,1,10.1`` is accepted
with no error and reads back as 10. So a value out of range does not announce
itself — this driver range-checks before sending, and :meth:`DG1022Z.set_dc`
reads back what actually took.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Optional

import numpy as np

from . import reservation as rsv
from .waveforms import MAX_POINTS, MIN_POINTS, Waveform

#: USB vendor/product of the DG1000Z family — note 0x0642, where the DG800
#: series is 0x0643. A resource string is built from the serial.
VID_PID = "0x1AB1::0x0642"

CHANNELS = (1, 2)

#: Into High-Z. The instrument clamps to these; we refuse first so the caller
#: knows what it got.
MAX_DC_V = 10.0
MAX_AMPLITUDE_VPP = 20.0
MIN_AMPLITUDE_VPP = 0.001

#: Amplitude units the front panel offers (mVpp and mVrms are the same two
#: scaled; the page converts them). dBm needs a set load: like the front panel,
#: it is refused at High-Z.
AMPLITUDE_UNITS = ("VPP", "VRMS", "DBM")

#: 14-bit DAC: codes 0..16383, mid-scale 8192.
DAC_BITS = 14
DAC_MAX = (1 << DAC_BITS) - 1

#: Arbitrary playback sample rate, set directly rather than via `:FREQuency`
#: (see `DG1022Z.upload` for why). Measured on the instrument: 1 uSa/s through
#: 60 MSa/s are taken verbatim; 100 MSa/s and 200 MSa/s both read back as
#: 60 MSa/s, i.e. it clamps silently like every other level here.
SRATE_MIN = 1e-6
SRATE_MAX = 6e7

#: The instrument needs a moment after a stored setting; measured comfortable.
SETTLE_S = 0.08

#: A command that changes the FUNCTION (``:APPLy:...``, ``:FUNCtion``) takes
#: much longer to come back than one that just moves a level, and queries sent
#: too soon simply time out. Measured on firmware 03.01.12: 0.08 s was not
#: enough after DC -> SIN and the next ``:SYSTem:ERRor?`` never answered; 0.35 s
#: is. Treated as a floor, not a guess — see `check`, which also retries.
APPLY_SETTLE_S = 0.35

#: The largest per-write movement a reservation may grant the live sine path
#: (``reserve(live_step_v=...)``). A ceiling on the setting, not the setting:
#: the laser asks for its own 0.5 V (50 mA) step cap.
MAX_LIVE_STEP_V = 1.0

#: How closely a readback has to agree with a level we just wrote, or with the
#: level a live sine has to be centred on. The instrument's offset resolution
#: is 1 mV and it reads back what it holds, so this is rounding, not slack.
LEVEL_MATCH_V = 0.002

#: Levels go over the wire with 6 decimals, so a step computed in floating
#: point can land a microvolt past a bound it was sized to meet exactly. The
#: live path's step checks allow that much, and no more.
LIVE_WRITE_RESOLUTION_V = 1e-6

#: Where a driving channel may enter or leave the arbitrary function.
#: 2026-12-04 02:04 (input D, firmware 03.01.12) showed the output BLANKED to
#: 0 V for 43 ms near the switches into and out of the buffer, so the buffer
#: was made to start and stop at 0 V. The 03:32 check of that showed the real
#: cause: the auto-ranging output relay. It blanks for 23-43 ms whenever the
#: level crosses about +/-2 V (in DC too, -1.9 V going out, -2.4 V coming in)
#: and when the amplitude changes between 0.01 and 0.6 Vpp, and once undershot
#: to <= -10 V for ~20 ms. The fix to measure is the range hold,
#: :SOURce<n>:VOLTage:RANGe:AUTO OFF (DG1000Z guide p. 2-186: "the possible
#: transient amplitude variation ... when the attenuator range is changed ...
#: can be eliminated"). Whether the function switch itself blanks is unknown.
ARB_SWITCH_V = 0.0
ARB_SWITCH_TOL_V = 0.005


class DG1022ZError(RuntimeError):
    """A SCPI exchange failed, or the instrument reported an error."""


def _clamp_or_none(volts, vmin: float, vmax: float, scale: float = 1.0):
    """*volts* (displayed) held inside an EMF envelope; None passes through."""
    if volts is None:
        return None
    return max(vmin, min(vmax, float(volts) * scale)) / scale


class ReservationError(DG1022ZError, rsv.ReservationError):
    """A write was refused because a reservation stands on that channel.

    Both bases on purpose: callers that only know about driver errors still
    catch it, and the web layer can single it out for 409 Conflict (nothing is
    wrong with the request — the channel is spoken for).
    """


def resource_for_serial(serial: str) -> str:
    """The VISA resource string for a DG1000Z-series serial number."""
    return f"USB0::{VID_PID}::{serial}::INSTR"


def discover(rm=None) -> list:
    """Every DG1000Z-series generator on the bus, as ``(resource, idn)``.

    Opens each candidate only long enough to ask ``*IDN?``. A resource that is
    locked by another process is reported with its error rather than skipped
    silently, because "the panel already has it" is the usual reason and is
    worth seeing.
    """
    import pyvisa
    rm = rm or pyvisa.ResourceManager()
    out = []
    for res in rm.list_resources():
        if VID_PID not in res:
            continue
        try:
            d = rm.open_resource(res)
            d.timeout = 3000
            idn = d.query("*IDN?").strip()
            d.close()
            out.append((res, idn))
        except Exception as exc:
            out.append((res, f"<unavailable: {type(exc).__name__}>"))
    return out


class DG1022Z:
    """One open DG1022Z.

    ``simulate=True`` swaps in :class:`rigol_dg1022z.sim.SimDG1022Z`, which
    answers the same SCPI, so everything above this can be exercised with no
    instrument present.
    """

    def __init__(self, resource: Optional[str] = None, *, simulate: bool = False,
                 timeout_ms: int = 8000) -> None:
        self.resource = resource
        self.simulate = bool(simulate)
        self.timeout_ms = int(timeout_ms)
        self._dev = None
        self._rm = None
        self._lock = threading.RLock()
        self.idn = ""
        self.serial = ""
        self.firmware = ""
        #: Last uploaded buffer per channel, so the page can show what is playing
        #: without reading 8192 points back over USB.
        self.loaded: dict = {}
        #: Channel reservations, by channel number. See :meth:`reserve`.
        self._reserved: dict = {}
        #: The watchdog's last finding per channel, kept until the channel is
        #: switched on again, because what it reports still happened.
        self._tripped: dict = {}
        #: The function this object last PUT on each channel. Not a cache of
        #: the instrument -- a record of our own writes, used only where a
        #: reservation makes it sound (see :meth:`set_dc_level`).
        self._function: dict = {}

    # -- lifecycle ---------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._dev is not None

    def open(self) -> None:
        """Connect and identify. Raises :class:`DG1022ZError` if it cannot."""
        with self._lock:
            if self._dev is not None:
                return
            if self.simulate:
                from .sim import SimDG1022Z
                self._dev = SimDG1022Z()
            else:
                import pyvisa
                self._rm = pyvisa.ResourceManager()
                target = self.resource
                if not target:
                    found = [r for r, _ in discover(self._rm)]
                    if not found:
                        raise DG1022ZError(
                            "no DG1000Z-series generator on the USB bus")
                    target = found[0]
                    self.resource = target
                try:
                    self._dev = self._rm.open_resource(target)
                    self._dev.timeout = self.timeout_ms
                except Exception as exc:
                    self._dev = None
                    raise DG1022ZError(f"could not open {target}: {exc}")
            try:
                self.idn = self.query("*IDN?")
                parts = self.idn.split(",")
                self.serial = parts[2].strip() if len(parts) > 2 else ""
                self.firmware = parts[3].strip() if len(parts) > 3 else ""
            except Exception as exc:
                self.close()
                raise DG1022ZError(f"opened but did not identify: {exc}")

    def close(self) -> None:
        with self._lock:
            if self._dev is not None:
                try:
                    self._dev.close()
                except Exception:
                    pass
            self._dev = None
            if self._rm is not None:
                try:
                    self._rm.close()
                except Exception:
                    pass
            self._rm = None

    def __enter__(self) -> "DG1022Z":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def recover(self) -> bool:
        """Device clear, then prove it answers. The way back from a wedged unit.

        An oversized ASCII upload stops the instrument answering at all; this
        is what gets it back without touching the cable. Safe to call at any
        time — on a healthy instrument it costs one clear and one ``*IDN?``.
        """
        with self._lock:
            if self._dev is None:
                return False
            try:
                self._dev.clear()
            except Exception:
                pass
            time.sleep(0.5)
            try:
                self._dev.write("*CLS")
                time.sleep(0.2)
                self.idn = self._dev.query("*IDN?").strip()
                return True
            except Exception:
                return False

    # -- SCPI --------------------------------------------------------------

    def _need(self):
        if self._dev is None:
            raise DG1022ZError("not connected")
        return self._dev

    def write(self, cmd: str, settle: float = SETTLE_S) -> None:
        with self._lock:
            dev = self._need()
            try:
                dev.write(cmd)
            except Exception as exc:
                raise DG1022ZError(f"{cmd!r} failed: {exc}")
            if settle:
                time.sleep(settle)

    def query(self, cmd: str) -> str:
        with self._lock:
            dev = self._need()
            try:
                return dev.query(cmd).strip()
            except Exception as exc:
                raise DG1022ZError(f"{cmd!r} failed: {exc}")

    def error(self, retries: int = 2) -> str:
        """The head of the instrument's error queue, with patience.

        A query sent while the instrument is still digesting a function change
        simply times out. Rather than treat that as a fault, wait and ask
        again; only if it still will not answer is a device clear tried, which
        is the documented way back from a genuinely wedged unit.
        """
        for attempt in range(max(1, retries)):
            try:
                return self.query(":SYST:ERR?")
            except DG1022ZError:
                if attempt == 0:
                    time.sleep(APPLY_SETTLE_S)
                    continue
                if self.recover():
                    try:
                        return self.query(":SYST:ERR?")
                    except DG1022ZError:
                        pass
        return "<unreachable>"

    def check(self, what: str) -> None:
        """Raise if the instrument queued an error for the command just sent."""
        e = self.error()
        if e == "<unreachable>":
            raise DG1022ZError(
                f"{what}: the instrument stopped answering and a device clear "
                f"did not bring it back — re-plug its USB cable")
        if not e.startswith(("0,", "+0,")):
            raise DG1022ZError(f"{what}: instrument reported {e}")

    @staticmethod
    def _channel(n) -> int:
        if int(n) not in CHANNELS:
            raise DG1022ZError(f"no channel {n!r} — the DG1022Z has 1 and 2")
        return int(n)

    # -- reservations ------------------------------------------------------
    # The guard sits HERE, under every caller, rather than in the laser view
    # or the web layer. The laser page and the waveform page are two doors
    # into one channel: guarding one of them guards nothing, because Apply on
    # the waveform page uploads an arbitrary buffer at up to 20 Vpp onto the
    # same CH1. See rigol_dg1022z.reservation for the reasoning.

    def reserve(self, channel: int = 1, *, owner: str, vmin: float, vmax: float,
                load="high-z", dc_level: bool = False,
                on_violation: str = "switch_off",
                live_step_v: Optional[float] = None) -> dict:
        """Hold *channel* inside ``[vmin, vmax]`` volts of open-circuit EMF.

        For a channel wired to an input a wrong level would damage. While the
        reservation stands, no path through this object drives it outside:

        - :meth:`set_output` ``(n, True)`` is refused unless a fresh read shows
          the reserved *load* setting, a shape with a bounded level, and an EMF
          envelope inside ``[vmin, vmax]`` give or take
          :data:`~rigol_dg1022z.reservation.ENVELOPE_TOLERANCE_V`;
        - while the output is ON, writes that move a level or change the shape
          are refused: :meth:`set_dc`, :meth:`set_sine`, :meth:`upload` and
          :meth:`set_load`. With the output OFF they go through, because the
          switch-on is the gate;
        - every :meth:`channel_state` read runs the watchdog, so a channel
          found driving out of envelope -- the front panel, anything behind
          this object's back -- is reacted to within one poll interval.

        ``dc_level=True`` additionally opens :meth:`set_dc_level`, the one path
        that may move a level while a reserved output drives. It is sound for
        DC and only for DC: a DC channel has exactly ONE level, so writing the
        offset alone walks monotonically from one checked value to the next and
        passes through no state nobody checked. That is exactly what is untrue
        of amplitude and offset together. It exists for an input that must be
        ramped rather than stepped -- a laser diode's current modulation.

        ``on_violation`` is what the watchdog does with a channel it finds
        outside its envelope:

        - ``"switch_off"`` (default) -- stop the output. Right whenever a
          stopped output is the safe condition for the load.
        - ``"restore_dc"`` -- put back the level the owner last commanded and
          leave the output DRIVING. For an input where zero volts is *not*
          safe -- the Mephisto's MOD IN reads an absent output as the
          front-panel dial current, so an output that stops is how the laser
          comes on -- switching off is the more dangerous reaction, and an
          uncontrolled waveform is worse than either.

        ``live_step_v`` (needs ``dc_level``) opens the LIVE SINE path: a
        driving channel may go from DC to a sine centred on the same level,
        change that sine's amplitude or frequency, and go back to DC, without
        the output ever stopping. It exists because for MOD IN the
        stop-rewrite-start the gate otherwise demands is itself a step: a
        stopped output is the dial current. Each live write is bounded so the
        output can move by at most ``live_step_v`` at the instant it lands:

        - :meth:`start_sine_live` only from DC, centred on that exact level,
          at an amplitude of at most ``2 * live_step_v``;
        - :meth:`set_sine_amplitude_live` by at most ``2 * live_step_v``
          peak-to-peak per write, the centre untouched;
        - :meth:`set_sine_frequency_live` touches no level;
        - :meth:`stop_sine_live` back to DC at the sine's centre, only once
          the amplitude is down to ``2 * live_step_v``.

        Every one is also checked against the envelope, so the live path can
        go nowhere the gate would not have let a switch-on go. What happens
        INSIDE the instrument during a function change is not specified by
        Rigol; the bound is on the states either side of each write, and the
        transitions themselves were measured on the scope (see the session
        log) rather than assumed.

        Re-reserving under the same owner replaces the terms (that is how a
        guard rail set on a page becomes an instrument-level bound); another
        owner is refused until the first releases. Reserving reads the channel
        at once, so an output already driving outside the new envelope is dealt
        with now rather than at the next poll.
        """
        n = self._channel(channel)
        who = str(owner or "").strip()
        if not who:
            raise ValueError("a reservation needs an owner: the name every "
                             "refusal and the page show")
        try:
            lo, hi = float(vmin), float(vmax)
        except (TypeError, ValueError):
            raise ValueError(f"vmin and vmax must be numbers, got "
                             f"{vmin!r} and {vmax!r}")
        if not (math.isfinite(lo) and math.isfinite(hi) and lo < hi):
            raise ValueError(f"the envelope must be finite with vmin < vmax, "
                             f"got {vmin!r}..{vmax!r}")
        want_load = rsv.load_setting(load)
        violation = str(on_violation or "").strip().lower()
        if violation not in rsv.ON_VIOLATION:
            raise ValueError(f"on_violation must be one of "
                             f"{' or '.join(rsv.ON_VIOLATION)}, got {on_violation!r}")
        if violation == "restore_dc" and not dc_level:
            raise ValueError("on_violation='restore_dc' needs dc_level=True: "
                             "there is no level to restore unless the owner "
                             "commands one")
        step = None
        if live_step_v is not None:
            try:
                step = float(live_step_v)
            except (TypeError, ValueError):
                raise ValueError(f"live_step_v must be a number, got {live_step_v!r}")
            if not (math.isfinite(step) and 0.0 < step <= MAX_LIVE_STEP_V):
                raise ValueError(f"live_step_v must be in (0, {MAX_LIVE_STEP_V:g}] V, "
                                 f"got {live_step_v!r}")
            if not dc_level:
                raise ValueError("live_step_v needs dc_level=True: the live sine "
                                 "starts from and returns to a DC level")
        with self._lock:
            held = self._reserved.get(n)
            if held is not None and held["owner"] != who:
                raise ReservationError(
                    f"CH{n} is already reserved by {held['owner']} "
                    f"({rsv.span_text(held['vmin'], held['vmax'])} EMF); it has "
                    f"to release it before {who} can reserve it")
            self._reserved[n] = {
                "owner": who, "vmin": lo, "vmax": hi, "load": want_load,
                "dc_level": bool(dc_level), "on_violation": violation,
                "live_step_v": step,
                "tolerance_v": rsv.ENVELOPE_TOLERANCE_V,
                # The level set_dc_level last wrote, for restore_dc to put
                # back. None until the owner commands one, so a violation
                # before any command falls through to switching off.
                #
                # CLAMPED into the new envelope when re-reserving, which is
                # what happens every time a guard rail is tightened: a
                # dc_last left above the new ceiling would have the watchdog
                # "restore" the channel to a level that is itself a
                # violation, and trip again on the next read, forever.
                "dc_last": _clamp_or_none(
                    held.get("dc_last") if held else None, lo, hi,
                    rsv.emf_scale(want_load) or 1.0),
                "since": time.time()}
            try:
                self.channel_state(n)      # the watchdog judges what drives now
            except DG1022ZError:
                pass                       # the next read will
            return dict(self._reserved[n])

    def release(self, channel: int = 1) -> None:
        """Lift a reservation. Idempotent; sends nothing to the instrument.

        A watchdog finding stays on the channel, because what it reports still
        happened.
        """
        n = self._channel(channel)
        with self._lock:
            self._reserved.pop(n, None)

    def reservation(self, channel: int = 1) -> Optional[dict]:
        n = self._channel(channel)
        with self._lock:
            res = self._reserved.get(n)
            return dict(res) if res else None

    def tripped(self, channel: int = 1) -> Optional[dict]:
        n = self._channel(channel)
        with self._lock:
            t = self._tripped.get(n)
            return dict(t) if t else None

    def _refuse_while_on(self, n: int, what: str) -> None:
        """Refuse *what* while reserved channel *n* drives. Costs one query.

        Only here, and only on a reserved channel, so an unreserved generator
        pays nothing. An output whose state cannot be read counts as driving:
        an unreadable state may be a live one.
        """
        res = self._reserved.get(n)
        if res is None:
            return
        if not self.get_output(n):
            return
        raise ReservationError(rsv.write_refusal(n, res, what))

    def _check_requested(self, n: int, function: str, amplitude_vpp,
                         offset_v, what: str) -> None:
        """Refuse a level a reserved channel may not hold — ON OR OFF.

        Stronger than the DG822's rule, which allowed an out-of-envelope level
        to be staged while the output was off and caught it at switch-on. Two
        reasons to tighten it, neither of them theoretical:

        - between the staging and the switch-on the instrument is *holding* a
          level nobody has approved, and the front panel can switch an output
          on without going through this object at all. The watchdog would
          catch that within a poll, which is a reaction, not a prevention;
        - the refusal lands where the mistake was made, on the call that named
          20 Vpp, instead of later on an innocent-looking switch-on.

        (Measured on firmware 03.01.12, 2026-11-03: ``:APPLy`` does *not*
        switch the output on by itself, so the switch-on gate is a real gate.
        This check is belt and braces, not a patch for a leak.)

        Pure arithmetic — no round trip — so it goes before the query in
        :meth:`_refuse_while_on` and fails fast.
        """
        res = self._reserved.get(n)
        if res is None:
            return
        env = rsv.emf_envelope(function, amplitude_vpp, offset_v, res["load"])
        tol = rsv.ENVELOPE_TOLERANCE_V
        if env is not None and (res["vmin"] - tol <= env[0]
                                and env[1] <= res["vmax"] + tol):
            return
        where = ("it has no bounded peak" if env is None
                 else f"that is EMF {env[0]:.2f}..{env[1]:.2f} V")
        raise ReservationError(
            f"CH{n} is reserved by {res['owner']} for "
            f"{rsv.span_text(res['vmin'], res['vmax'])} EMF at "
            f"{rsv.load_text(res['load'])}, so {what} was not sent: {where}. "
            f"A reserved channel is never left holding a level outside its "
            f"envelope, output on or off.")

    def _check_switch_on(self, n: int) -> None:
        """Refuse to switch reserved channel *n* on unless a fresh read is sound."""
        res = self._reserved.get(n)
        if res is None:
            return
        fresh = self._read_channel(n)
        found, _ = rsv.problems(res, fresh)
        if found:
            raise ReservationError(rsv.switch_on_refusal(n, res, fresh, found))
        missing = [k for k in rsv.levels_needed(fresh.get("function"))
                   if k not in fresh]
        if missing:
            raise DG1022ZError(
                f"CH{n} stays off: it is reserved by {res['owner']} and the "
                f"instrument did not report its {', '.join(missing)}, so its "
                f"levels cannot be checked. Try again; if it persists, check "
                f"the connection")
        # A clean switch-on supersedes the last finding.
        self._tripped.pop(n, None)

    def _watchdog(self, n: int, fresh: dict) -> None:
        """React to a read that found reserved channel *n* driving out of envelope.

        Runs at the end of every :meth:`channel_state`, so its reaction time is
        the poll interval of whatever is watching -- the page, the dashboard,
        the panel. Never raises: a read is not the place to fail.

        The levels are judged only on what THIS read returned, so one dropped
        reply never cuts a good output. The output state is the other way
        round: only an output this read saw OFF is left alone.
        """
        res = self._reserved.get(n)
        if res is None or fresh.get("output_on") is False:
            return
        found, _ = rsv.problems(res, fresh)
        if not found:
            return
        why = rsv.trip_reasons(res, found)
        stamp = time.strftime("%H:%M:%S")

        # An input where a stopped output is NOT the safe condition: put the
        # commanded level back and leave the channel driving. Only if that
        # fails do we fall through to switching off, because by then whatever
        # is on the channel is outside the envelope and an uncontrolled
        # waveform is worse than the resting level a stopped output leaves.
        if res["on_violation"] == "restore_dc" and res.get("dc_last") is not None:
            back = float(res["dc_last"])
            if self._force_dc(n, back):
                # The caller asked what this channel is doing; after a restore
                # that is no longer what the read at the top of this call saw.
                try:
                    fresh.update(self._read_channel(n))
                except Exception:
                    pass
                msg = (f"CH{n} was driving outside its reservation and has been "
                       f"put back to DC {back:g} V: {why} ({stamp}). The output "
                       f"was left ON deliberately — {res['owner']} treats a "
                       f"stopped output as the unsafe state.")
                self._tripped[n] = {"at": time.time(), "message": msg,
                                    "action": "restored"}
                fresh["reservation_warning"] = msg
                return

        try:
            self.write(f":OUTP{n} OFF")
            switched = not self.get_output(n)
        except Exception:
            switched = False
        if switched:
            fresh["output_on"] = False
            msg = (f"CH{n} switched OFF: {why} ({stamp}). It stays off until it "
                   f"is switched on again, which checks the levels first.")
            if res["on_violation"] == "restore_dc":
                # The fallback fired, so the owner's unsafe state is now the
                # live one. Say so where it cannot be missed.
                msg += (f" WARNING: {res['owner']} treats a stopped output as "
                        f"UNSAFE and the level could not be restored, so this "
                        f"switch-off is itself the hazard — check the hardware "
                        f"now.")
            action = "switched_off"
        else:
            msg = (f"CH{n} is driving outside its reservation and could NOT be "
                   f"switched off: {why} ({stamp}). Switch it off at the "
                   f"instrument.")
            action = "stuck"
        self._tripped[n] = {"at": time.time(), "message": msg, "action": action}
        fresh["reservation_warning"] = msg

    # -- output ------------------------------------------------------------

    def set_load(self, channel: int = 1, load: str = "INF") -> None:
        """High-Z (``"INF"``) or a number of ohms.

        It matters: every level below is the open-circuit value, and into a
        50 ohm setting the instrument halves what it puts out.
        """
        n = self._channel(channel)
        with self._lock:
            # The EMF a given displayed level produces depends on this, so on
            # a reserved channel it is a level write in disguise: the same
            # offset into a 50 ohm setting is twice the open-circuit volts.
            res = self._reserved.get(n)
            if res is not None and not rsv.same_load(load, res["load"]):
                raise ReservationError(
                    f"CH{n} is reserved by {res['owner']} at a "
                    f"{rsv.load_text(res['load'])} load setting, so "
                    f"{rsv.load_text(rsv.load_or_none(load))} was not set: "
                    f"every level in the envelope is open-circuit volts, and "
                    f"the load setting is what converts them.")
            self._refuse_while_on(n, f"the load setting {load}")
            self.write(f":OUTP{n}:LOAD {load}")

    def get_load(self, channel: int = 1):
        n = self._channel(channel)
        v = self.query(f":OUTP{n}:LOAD?")
        try:
            f = float(v)
            return "high-z" if f > 1e30 else f
        except ValueError:
            return v

    def set_output(self, channel: int = 1, on: bool = True) -> None:
        """Switch the output. On a reserved channel, switching ON is the gate.

        Switching OFF is never refused — but note that for a reservation whose
        ``on_violation`` is ``"restore_dc"`` the owner has declared a stopped
        output to be the UNSAFE state, so an off here is a real action, not a
        retreat.
        """
        n = self._channel(channel)
        with self._lock:
            if on:
                self._check_switch_on(n)
            self.write(f":OUTP{n} {'ON' if on else 'OFF'}")

    def get_output(self, channel: int = 1) -> bool:
        n = self._channel(channel)
        return self.query(f":OUTP{n}?").upper().startswith("ON")

    # -- the shapes --------------------------------------------------------

    def set_dc(self, volts: float, channel: int = 1) -> float:
        """Put a steady level out. Returns what the instrument actually took.

        Range-checked here because the instrument does not complain: it accepts
        10.1 V silently and holds 10.
        """
        n = self._channel(channel)
        v = float(volts)
        if not -MAX_DC_V <= v <= MAX_DC_V:
            raise DG1022ZError(
                f"{v:g} V is outside the DG1022Z's +/-{MAX_DC_V:g} V DC range "
                f"into High-Z (it would clamp silently)")
        with self._lock:
            self._check_requested(n, "DC", None, v, f"DC {v:g} V")
            self._refuse_while_on(n, f"DC {v:g} V")
            self.write(f":SOUR{n}:APPL:DC 1,1,{v:.6f}", settle=APPLY_SETTLE_S)
            self.check(f"DC {v:g} V")
            self._function[n] = "DC"
            self.loaded.pop(n, None)
            return self.read_dc(n)

    def set_dc_level(self, volts: float, channel: int = 1,
                     verify: bool = True) -> float:
        """Move an already-DC level without a function change — the ramp path.

        ``:APPLy:DC`` re-selects the function and costs the ~0.35 s settle in
        :data:`APPLY_SETTLE_S`; ``:VOLTage:OFFSet`` just moves the level and
        measured 25 ms a step, 13.9x faster. That difference is what decides
        whether a slew-limited ramp can hold its rate: with the 0.5 V step cap
        the offset path sustains about 19.8 V/s and the APPLy path about
        1.4 V/s, against the 20 V/s the laser ramp is specified at.

        Only valid once the channel is already on DC — :meth:`set_dc` puts it
        there. On any other function this refuses rather than sliding an offset
        underneath a running waveform.

        ``verify=False`` skips the ``:APPLy?`` that checks the function is
        still DC, leaving a single write on the wire. A ramp uses it after
        checking once before it starts: three round trips a step (read where we
        are, check the function, write) measured 107 ms and held only 4.4 V/s,
        where the write alone is ~25 ms and holds the full 20 V/s. The caller
        that turns this off is taking on the check itself.
        """
        n = self._channel(channel)
        v = float(volts)
        if not -MAX_DC_V <= v <= MAX_DC_V:
            raise DG1022ZError(
                f"{v:g} V is outside +/-{MAX_DC_V:g} V (it would clamp silently)")
        with self._lock:
            res = self._reserved.get(n)
            if res is not None:
                if not res.get("dc_level"):
                    raise ReservationError(
                        f"CH{n} is reserved by {res['owner']} without "
                        f"dc_level, so set_dc_level is not open on it: reserve "
                        f"it with dc_level=True, or write the level with the "
                        f"output off")
                # Clamp rather than refuse, so a ramp that overshoots its
                # target by rounding stops at the edge instead of aborting
                # half way down. The envelope is in EMF; the instrument takes
                # displayed volts, which at the reserved load differ by this.
                scale = rsv.emf_scale(res["load"]) or 1.0
                emf = max(res["vmin"], min(res["vmax"], v * scale))
                v = emf / scale
                if not verify and self._function.get(n) != "DC":
                    # verify=False is only sound while nothing else can have
                    # taken the channel off DC -- which is precisely what the
                    # reservation guarantees, since every function change goes
                    # through this object and is refused while the output
                    # drives. So we trust our own record, not a round trip.
                    raise ReservationError(
                        f"CH{n} was not put on DC by this session, so an "
                        f"unverified level write is not sound: call set_dc() "
                        f"first, or pass verify=True")
            if verify:
                reply = self.query(f":SOUR{n}:APPL?").strip('"')
                if not reply.upper().startswith("DC"):
                    raise DG1022ZError(
                        f"CH{n} is generating {reply.split(',')[0]}, not DC: use "
                        f"set_dc() to select DC first. Sliding an offset under "
                        f"another waveform is not what this is for.")
                self._function[n] = "DC"
            self.write(f":SOUR{n}:VOLT:OFFS {v:.6f}", settle=0.0)
            if res is not None:
                res["dc_last"] = v
            return v

    def _force_dc(self, n: int, volts: float) -> bool:
        """Re-APPLy DC at *volts* and leave the output DRIVING. Lock held.

        The bypass the guards themselves use: the watchdog putting a level
        back, :meth:`park` landing a reserved channel on its safe level, and an
        owner's last-resort write. It re-APPLies rather than moving the offset
        alone, which is the difference that matters -- that restores the
        FUNCTION too, so it also recovers a channel someone put a sine on,
        which is the case ``restore_dc`` most needs to survive. It costs the
        ~0.35 s function settle, which these paths can afford.
        """
        res = self._reserved.get(n)
        if res is not None:
            # Never put a level back that is itself outside the envelope --
            # the watchdog would find it again on the next read and trip for
            # ever. Belt and braces: reserve() clamps dc_last too.
            volts = _clamp_or_none(volts, res["vmin"], res["vmax"],
                                   rsv.emf_scale(res["load"]) or 1.0)
        try:
            self.write(f":SOUR{n}:APPL:DC 1,1,{float(volts):.6f}",
                       settle=APPLY_SETTLE_S)
            self.write(f":OUTP{n} ON")
            self._function[n] = "DC"
            self.loaded.pop(n, None)
            res = self._reserved.get(n)
            if res is not None:
                res["dc_last"] = float(volts)
            return str(self._read_channel(n).get("function", "")).upper().startswith("DC")
        except Exception:
            return False

    def restore_dc(self, channel: int = 1, volts: Optional[float] = None) -> float:
        """Force a reserved channel back to DC, output left DRIVING.

        The owner's last-resort write, for a load where a stopped output is the
        unsafe state. *volts* is clamped to the reservation's envelope and
        defaults to the last level the owner commanded, or to ``vmin`` if it
        never commanded one — which for the laser is "dark", the right thing to
        land on when nothing else is known.
        """
        n = self._channel(channel)
        with self._lock:
            res = self._reserved.get(n)
            if res is None or not res.get("dc_level"):
                raise ReservationError(
                    f"CH{n} has no dc_level reservation, so there is no "
                    f"envelope to restore it into")
            want = res.get("dc_last") if volts is None else float(volts)
            if want is None:
                want = res["vmin"]
            scale = rsv.emf_scale(res["load"]) or 1.0
            want = max(res["vmin"], min(res["vmax"], float(want) * scale)) / scale
            if not self._force_dc(n, want):
                raise DG1022ZError(
                    f"CH{n} did not come back to DC {want:g} V — check the "
                    f"instrument; its output may be driving something else")
            return want

    # -- the output range ----------------------------------------------------

    def set_range_hold(self, hold: bool, channel: int = 1) -> bool:
        """Hold the output's amplifier/attenuator range (True) or let it
        auto-range (False). Returns the state read back (True = held).

        ``[:SOURce<n>]:VOLTage:RANGe:AUTO {OFF|ON}``, DG1000Z programming guide
        p. 2-186: holding "the possible transient amplitude variation of the
        output signal when the attenuator range is changed ... can be
        eliminated", at some cost in accuracy, resolution and fidelity.
        Measured 2026-12-04 (input D): auto-ranging blanks the output to 0 V
        for 23-43 ms when the level crosses about +/-2 V or the amplitude
        changes range. The range held is the one in use when this is sent, so
        the caller holds it where the widest range is selected (see
        laser.RANGE_HOLD_V). Writes nothing else; moves no level.
        """
        n = self._channel(channel)
        with self._lock:
            self.write(f":SOUR{n}:VOLT:RANG:AUTO {'OFF' if hold else 'ON'}")
            self.check(f"range {'hold' if hold else 'auto'}")
            held = self.range_held(n)
            if held is not bool(hold):
                raise DG1022ZError(f"CH{n}: asked for range {'hold' if hold else 'auto'}, "
                                   f"the instrument reports {'hold' if held else 'auto'}")
            return held

    def range_held(self, channel: int = 1) -> Optional[bool]:
        """True if the output range is held, False if auto, None if unknown."""
        n = self._channel(channel)
        try:
            r = self.query(f":SOUR{n}:VOLT:RANG:AUTO?").strip().upper()
        except DG1022ZError:
            return None
        if r in ("OFF", "0"):
            return True
        if r in ("ON", "1"):
            return False
        return None

    def read_dc(self, channel: int = 1) -> Optional[float]:
        """The DC level from ``:APPLy?``, or None if it is not on DC."""
        n = self._channel(channel)
        reply = self.query(f":SOUR{n}:APPL?").strip('"')
        parts = reply.split(",")
        if not parts or not parts[0].upper().startswith("DC"):
            return None
        try:
            return float(parts[-1])
        except ValueError:
            return None

    def set_sine(self, frequency_hz: float, amplitude_vpp: float,
                 offset_v: float = 0.0, phase_deg: float = 0.0,
                 channel: int = 1) -> None:
        n = self._channel(channel)
        self._check_levels(amplitude_vpp, offset_v)
        if frequency_hz <= 0:
            raise DG1022ZError("frequency must be positive")
        with self._lock:
            what = f"a {amplitude_vpp:g} Vpp sine on {offset_v:g} V"
            self._check_requested(n, "SIN", amplitude_vpp, offset_v, what)
            self._refuse_while_on(n, what)
            self.write(f":SOUR{n}:APPL:SIN {frequency_hz:.6f},{amplitude_vpp:.6f},"
                       f"{offset_v:.6f},{phase_deg:.3f}", settle=APPLY_SETTLE_S)
            self.check("sine")
            self._function[n] = "SIN"
            self.loaded.pop(n, None)

    # -- the generator's own noise -----------------------------------------

    def set_noise(self, amplitude: float = 5.0, offset_v: float = 0.0, *,
                  unit: str = "VPP", channel: int = 1) -> dict:
        """The instrument's built-in Gaussian noise, set as on the front panel.

        Unlike :func:`~rigol_dg1022z.waveforms.noise` (a looped buffer, so a
        comb of lines) this never repeats: its spectrum is continuous, about
        25 MHz wide. Defaults are the front panel's: 5 Vpp on 0 V.

        *unit* is ``VPP``, ``VRMS`` or ``DBM``. The instrument converts Vrms
        and dBm itself; the channel's unit is put back to Vpp afterwards,
        because every other read in this driver (and the reservation watchdog)
        takes ``:APPLy?`` amplitudes as Vpp. Returns what took, both in the
        requested unit and in Vpp. Levels clamp silently on the instrument, so
        ``clamped`` says whether the requested amplitude was cut.

        A reserved channel refuses it, on or off: Gaussian noise has no hard
        peak, so no setting bounds what reaches the load (see reservation.py).
        """
        n = self._channel(channel)
        u = str(unit).strip().upper()
        if u not in AMPLITUDE_UNITS:
            raise DG1022ZError(f"unit {unit!r}: expected one of "
                               f"{', '.join(AMPLITUDE_UNITS)}")
        a, o = float(amplitude), float(offset_v)
        if u == "VPP":
            self._check_levels(a, o)
        else:
            if u == "VRMS" and not a > 0:
                raise DG1022ZError("the amplitude must be positive")
            if abs(o) > MAX_DC_V:
                raise DG1022ZError(f"offset {o:g} V is past the "
                                   f"+/-{MAX_DC_V:g} V the output can reach")
        with self._lock:
            label = {"VPP": "Vpp", "VRMS": "Vrms", "DBM": "dBm"}[u]
            what = f"generator noise at {a:g} {label} on {o:g} V"
            self._check_requested(n, "NOIS", a if u == "VPP" else None, o, what)
            self._refuse_while_on(n, what)
            if u == "DBM" and rsv.load_or_none(self.get_load(n)) in (None, "high-z"):
                raise DG1022ZError(
                    f"dBm needs a set load, and CH{n} is at High-Z (the front "
                    f"panel refuses dBm there too). Use Vpp or Vrms, or set "
                    f"the load first")
            try:
                if u != "VPP":
                    self.write(f":SOUR{n}:VOLT:UNIT {u}")
                self.write(f":SOUR{n}:APPL:NOIS {a:.6f},{o:.6f}",
                           settle=APPLY_SETTLE_S)
                self.check("noise")
                took = float(self.query(f":SOUR{n}:VOLT?"))
            finally:
                if u != "VPP":
                    self.write(f":SOUR{n}:VOLT:UNIT VPP")
            vpp = float(self.query(f":SOUR{n}:VOLT?"))
            off = float(self.query(f":SOUR{n}:VOLT:OFFS?"))
            self._function[n] = "NOIS"
            self.loaded.pop(n, None)
        tol = max(1e-6, 1e-4 * abs(a))
        return {"function": "NOISE", "unit": u, "amplitude": took,
                "amplitude_vpp": vpp, "offset_v": off,
                "requested": {"amplitude": a, "unit": u, "offset_v": o},
                "clamped": abs(took - a) > tol}

    def set_noise_levels(self, high_v: float, low_v: float,
                         channel: int = 1) -> dict:
        """Noise by its high and low level, the front panel's other way in."""
        h, lo = float(high_v), float(low_v)
        if not h - lo >= MIN_AMPLITUDE_VPP:
            raise DG1022ZError(
                f"the high level must be at least {MIN_AMPLITUDE_VPP * 1e3:g} mV "
                f"above the low level (got {h:g} V and {lo:g} V)")
        return self.set_noise(h - lo, (h + lo) / 2.0, unit="VPP",
                              channel=channel)

    # -- the live sine -------------------------------------------------------
    # Shape changes on a DRIVING reserved channel, for a load where stopping
    # the output is itself a step (MOD IN: stopped = the dial current). Each
    # is bounded by the reservation's live_step_v and checked against its
    # envelope; see reserve() for the contract. Every one reads the channel
    # first and judges on what it finds, not on what this object last wrote,
    # so a front-panel change in between is caught rather than built on.

    def read_level(self, channel: int = 1) -> dict:
        """Shape and levels from one ``:APPLy?``, with no watchdog.

        ``centre_v`` is the DC level, or the offset a periodic shape swings
        about — the number a level ramp and the laser's "current" both mean.
        """
        n = self._channel(channel)
        reply = self.query(f":SOUR{n}:APPL?").strip('"')
        parts = [p.strip() for p in reply.split(",")]
        shape = parts[0].upper() if parts else ""

        def num(i):
            try:
                v = float(parts[i])
                return v if math.isfinite(v) else None
            except (IndexError, ValueError):
                return None

        if shape.startswith("DC"):
            return {"function": "DC", "centre_v": num(3), "amplitude_vpp": 0.0,
                    "frequency_hz": None}
        return {"function": shape, "centre_v": num(3), "amplitude_vpp": num(2),
                "frequency_hz": num(1)}

    def _live(self, n: int, what: str) -> dict:
        """The reservation that opens the live path on *n*, or a refusal."""
        res = self._reserved.get(n)
        if res is None or not res.get("live_step_v"):
            raise ReservationError(
                f"CH{n} has no live-sine reservation, so {what} was not sent: "
                f"reserve it with dc_level=True and live_step_v, or change the "
                f"shape with the output off")
        if not self.get_output(n):
            raise ReservationError(
                f"CH{n}'s output is off, so the live path does not apply to "
                f"{what}: with the output off, set the shape the ordinary way and "
                f"switch on, which checks it")
        return res

    def start_sine_live(self, frequency_hz: float, amplitude_vpp: float,
                        channel: int = 1) -> dict:
        """DC -> a sine centred on that same level, with the output DRIVING.

        The sine's centre is not a parameter: it is the DC level the channel is
        holding, read fresh, so the only jump at the switch is the sine's own
        instantaneous value, at most ``amplitude_vpp / 2``. That has to be
        within the reservation's ``live_step_v``; start small and grow it with
        :meth:`set_sine_amplitude_live`.
        """
        n = self._channel(channel)
        f, a = float(frequency_hz), float(amplitude_vpp)
        if not (math.isfinite(f) and f > 0):
            raise DG1022ZError("frequency must be positive")
        with self._lock:
            what = f"a live {a:g} Vpp sine at {f:g} Hz"
            res = self._live(n, what)
            if a / 2.0 > res["live_step_v"] + LIVE_WRITE_RESOLUTION_V:
                raise ReservationError(
                    f"CH{n}: {what} would move the output by up to {a / 2.0:g} V "
                    f"the instant it starts, past the {res['live_step_v']:g} V a "
                    f"live write may move it. Start at {2 * res['live_step_v']:g} "
                    f"Vpp or less and grow the amplitude.")
            here = self.read_level(n)
            if here["function"] != "DC" or here["centre_v"] is None:
                raise DG1022ZError(
                    f"CH{n} is generating {here['function'] or 'nothing readable'}, "
                    f"not DC: a live sine starts only from a DC level, so that "
                    f"its centre is the level already on the wire")
            centre = float(here["centre_v"])
            self._check_levels(a, centre)
            self._check_requested(n, "SIN", a, centre, what)
            self.write(f":SOUR{n}:APPL:SIN {f:.6f},{a:.6f},{centre:.6f},0",
                       settle=APPLY_SETTLE_S)
            self._function[n] = "SIN"
            self.loaded.pop(n, None)
            try:
                self.check(what)
                got = self.read_level(n)
            except DG1022ZError:
                self._force_dc(n, centre)
                raise
            if (got["function"] != "SIN" or got["centre_v"] is None
                    or abs(got["centre_v"] - centre) > LEVEL_MATCH_V
                    or got["amplitude_vpp"] is None
                    or abs(got["amplitude_vpp"] - a) > max(LEVEL_MATCH_V, 0.01 * a)):
                # Not what was asked for: back to the level we started from.
                self._force_dc(n, centre)
                raise DG1022ZError(
                    f"CH{n}: {what} read back as {got}; it was put back to DC "
                    f"{centre:g} V")
            return got

    def set_sine_amplitude_live(self, amplitude_vpp: float,
                                channel: int = 1) -> float:
        """Change a driving live sine's amplitude by a bounded step.

        The centre stays where it is, so the output moves by at most half the
        change in peak-to-peak at the instant the write lands.
        """
        return self._set_amplitude_live(channel, amplitude_vpp, "SIN", "a sine")

    def set_arb_amplitude_live(self, amplitude_vpp: float,
                               channel: int = 1) -> float:
        """Change a driving live buffer's amplitude by a bounded step.

        A buffer normalised to peak 1 moves by at most half the change in
        peak-to-peak, the same bound as the sine's (see :meth:`start_arb_live`).
        """
        return self._set_amplitude_live(channel, amplitude_vpp, "USER",
                                        "an arbitrary buffer")

    def _set_amplitude_live(self, channel, amplitude_vpp, shape: str,
                            shape_text: str) -> float:
        n = self._channel(channel)
        a = float(amplitude_vpp)
        with self._lock:
            what = f"a live amplitude of {a:g} Vpp"
            res = self._live(n, what)
            here = self.read_level(n)
            if not str(here["function"]).startswith(shape) \
                    or here["centre_v"] is None or here["amplitude_vpp"] is None:
                raise DG1022ZError(
                    f"CH{n} is generating {here['function'] or 'nothing readable'}, "
                    f"not {shape_text}: {what} was not sent")
            jump = abs(a - here["amplitude_vpp"]) / 2.0
            if jump > res["live_step_v"] + LIVE_WRITE_RESOLUTION_V:
                raise ReservationError(
                    f"CH{n}: {here['amplitude_vpp']:g} -> {a:g} Vpp could move the "
                    f"output by {jump:g} V at once, past the "
                    f"{res['live_step_v']:g} V a live write may move it: step the "
                    f"amplitude")
            centre = float(here["centre_v"])
            self._check_levels(a, centre)
            self._check_requested(n, shape, a, centre, what)
            self.write(f":SOUR{n}:VOLT {a:.6f}", settle=0.0)
            return a

    def set_sine_frequency_live(self, frequency_hz: float,
                                channel: int = 1) -> float:
        """Retune a driving live sine. No level moves, so no step bound."""
        n = self._channel(channel)
        f = float(frequency_hz)
        if not (math.isfinite(f) and f > 0):
            raise DG1022ZError("frequency must be positive")
        with self._lock:
            what = f"a live frequency of {f:g} Hz"
            self._live(n, what)
            here = self.read_level(n)
            if here["function"] != "SIN":
                raise DG1022ZError(
                    f"CH{n} is generating {here['function'] or 'nothing readable'}, "
                    f"not a sine: {what} was not sent")
            self.write(f":SOUR{n}:FREQ {f:.6f}", settle=0.0)
            return f

    def stop_sine_live(self, channel: int = 1) -> float:
        """A driving live sine -> DC at its centre. Returns that level.

        Only once its amplitude is down to ``2 * live_step_v``, so the jump at
        the switch is at most ``live_step_v``. Lands where :meth:`set_dc_level`
        can carry on from, and makes that level the one the watchdog restores.
        """
        n = self._channel(channel)
        with self._lock:
            res = self._live(n, "a return to DC")
            here = self.read_level(n)
            if here["function"] == "DC":
                return here["centre_v"]
            if here["centre_v"] is None or here["amplitude_vpp"] is None:
                raise DG1022ZError(f"CH{n}'s levels did not read back: {here}")
            if here["amplitude_vpp"] / 2.0 > res["live_step_v"] + LIVE_WRITE_RESOLUTION_V:
                kind = "buffer" if str(here["function"]).startswith("USER") else "sine"
                raise ReservationError(
                    f"CH{n}'s {kind} is {here['amplitude_vpp']:g} Vpp: stopping it "
                    f"now could move the output by {here['amplitude_vpp'] / 2.0:g} "
                    f"V at once. Bring the amplitude down to "
                    f"{2 * res['live_step_v']:g} Vpp or less first.")
            centre = float(here["centre_v"])
            self._check_requested(n, "DC", None, centre, f"DC {centre:g} V")
            self.write(f":SOUR{n}:APPL:DC 1,1,{centre:.6f}", settle=APPLY_SETTLE_S)
            self._function[n] = "DC"
            self.loaded.pop(n, None)
            res["dc_last"] = centre
            self.check(f"DC {centre:g} V")
            got = self.read_level(n)
            if got["function"] != "DC" or got["centre_v"] is None \
                    or abs(got["centre_v"] - centre) > LEVEL_MATCH_V:
                if not self._force_dc(n, centre):
                    raise DG1022ZError(
                        f"CH{n} did not come back to DC {centre:g} V (read "
                        f"{got}); check the instrument")
            return centre

    def stop_arb_live(self, channel: int = 1, anywhere: bool = False) -> float:
        """A driving live buffer -> DC, ONLY at 0 V (ARB_SWITCH_V).

        Leaving the arbitrary function blanks the output to 0 V for ~43 ms
        (measured), so it is done only where that is no step: walk the offset
        there first (:meth:`set_arb_offset_live`). Otherwise as
        :meth:`stop_sine_live`: the amplitude has to be down to
        ``2 * live_step_v``.
        """
        n = self._channel(channel)
        with self._lock:
            self._live(n, "a return to DC")
            here = self.read_level(n)
            if here["function"] == "DC":
                return here["centre_v"]
            if not str(here["function"]).startswith("USER"):
                raise DG1022ZError(f"CH{n} is generating {here['function']}, not a "
                                   f"buffer: use stop_sine_live")
            c = here["centre_v"]
            if anywhere and self.range_held(n) is not True:
                raise ReservationError(
                    f"CH{n}: leaving a live buffer away from 0 V needs the output "
                    f"range held, and it is not")
            if c is None or (not anywhere and abs(c - ARB_SWITCH_V) > ARB_SWITCH_TOL_V):
                raise ReservationError(
                    f"CH{n}'s buffer is centred on {c} V: leaving the arbitrary "
                    f"waveform blanks the output to 0 V for ~43 ms, so it is only "
                    f"done at {ARB_SWITCH_V:g} V. Walk the offset there first.")
            return self.stop_sine_live(n)

    def set_arb_offset_live(self, volts: float, channel: int = 1) -> float:
        """Move a driving live buffer's centre by a bounded step, in USER.

        The walk between the 0 V switch level and the level asked for. The
        output moves by the change in offset at the instant the write lands,
        so that is bounded by ``live_step_v``; the buffer's swing about the new
        centre is checked against the envelope. Keeps the watchdog's restore
        level with it.
        """
        n = self._channel(channel)
        v = float(volts)
        with self._lock:
            what = f"a live buffer offset of {v:g} V"
            res = self._live(n, what)
            here = self.read_level(n)
            if not str(here["function"]).startswith("USER") \
                    or here["centre_v"] is None or here["amplitude_vpp"] is None:
                raise DG1022ZError(
                    f"CH{n} is generating {here['function'] or 'nothing readable'}, "
                    f"not an arbitrary buffer: {what} was not sent")
            jump = abs(v - here["centre_v"])
            if jump > res["live_step_v"] + LIVE_WRITE_RESOLUTION_V:
                raise ReservationError(
                    f"CH{n}: {here['centre_v']:g} -> {v:g} V would move the output "
                    f"by {jump:g} V at once, past the {res['live_step_v']:g} V a "
                    f"live write may move it: step the offset")
            a = float(here["amplitude_vpp"])
            self._check_levels(a, v)
            self._check_requested(n, "USER", a, v, what)
            self.write(f":SOUR{n}:VOLT:OFFS {v:.6f}", settle=0.0)
            res["dc_last"] = v
            return v

    # -- the live buffer -------------------------------------------------------
    # The live sine's contract, for an arbitrary buffer: band-limited noise on
    # MOD IN, which a sine cannot give. Same bounds, same envelope checks.

    def start_arb_live(self, samples, sample_rate_hz: float,
                       amplitude_vpp: float, channel: int = 1,
                       info: Optional[dict] = None, anywhere: bool = False) -> dict:
        """DC -> an uploaded buffer centred on that same level, output DRIVING.

        *samples* are normalised to peak 1 at most, so the buffer swings at most
        ``amplitude_vpp / 2`` about the centre, which is the DC level the channel
        holds (read fresh), as for :meth:`start_sine_live`. ``amplitude_vpp``
        must be within ``live_step_v`` (not twice it, as for the sine: see
        below); grow it with :meth:`set_arb_amplitude_live`.

        The route is DC -> a live sine at this same small amplitude -> the
        buffer, not DC -> buffer. Rigol does not say what the DAC16 upload or
        the function change does to a channel that is driving, or which
        amplitude a DC channel hands on to the next shape (``:APPLy:DC`` has no
        amplitude of its own). The DC -> sine switch is the measured one, and
        after it the instrument HOLDS ``amplitude_vpp`` about the centre, so
        whichever command it switches on, it plays the buffer at that small
        amplitude. The worst case is then the sine's half amplitude plus the
        buffer's: at most ``amplitude_vpp``. Rate, amplitude and offset are then
        written explicitly and read back; anything that is not the buffer at
        the asked levels goes back to DC at the centre.

        Measured 2026-12-04: the switch into the arbitrary function blanks the
        output to 0 V for ~43 ms. So this starts ONLY from DC at ARB_SWITCH_V
        (0 V), where a blank is no step; the caller walks the level there first
        and the offset to where it wants it afterwards (set_arb_offset_live).
        """
        n = self._channel(channel)
        x = np.asarray(samples, dtype=np.float64)
        a, rate = float(amplitude_vpp), float(sample_rate_hz)
        if not MIN_POINTS <= x.size <= MAX_POINTS:
            raise DG1022ZError(f"{x.size} points; the volatile buffer takes "
                               f"{MIN_POINTS}..{MAX_POINTS}")
        if not np.all(np.isfinite(x)) or float(np.max(np.abs(x))) > 1.0 + 1e-9:
            raise DG1022ZError("samples must be finite and in [-1, +1]")
        if not (math.isfinite(rate) and SRATE_MIN <= rate <= SRATE_MAX):
            raise DG1022ZError(f"{rate:g} Sa/s is outside {SRATE_MIN:g}..{SRATE_MAX:,.0f}")
        with self._lock:
            what = (f"a live {a:g} Vpp buffer of {x.size} points at {rate:g} Sa/s")
            res = self._live(n, what)
            # The whole amplitude, not half: the sine's phase at the switch and
            # the buffer's first sample can sit on opposite sides of the centre.
            if a > res["live_step_v"] + LIVE_WRITE_RESOLUTION_V:
                raise ReservationError(
                    f"CH{n}: {what} could move the output by up to {a:g} V "
                    f"as it starts (through the sine, then to the buffer), past "
                    f"the {res['live_step_v']:g} V a live write may move it. "
                    f"Start at {res['live_step_v']:g} Vpp or less and grow the "
                    f"amplitude.")
            here = self.read_level(n)
            if here["function"] != "DC" or here["centre_v"] is None:
                raise DG1022ZError(
                    f"CH{n} is generating {here['function'] or 'nothing readable'}, "
                    f"not DC: a live buffer starts only from a DC level, so that "
                    f"its centre is the level already on the wire")
            centre = float(here["centre_v"])
            if anywhere and self.range_held(n) is not True:
                raise ReservationError(
                    f"CH{n}: a live buffer away from 0 V needs the output range "
                    f"held (set_range_hold), and it is not")
            if not anywhere and abs(centre - ARB_SWITCH_V) > ARB_SWITCH_TOL_V:
                raise ReservationError(
                    f"CH{n} is on DC {centre:g} V: entering the arbitrary waveform "
                    f"blanks the output to 0 V for ~43 ms, so it is only done at "
                    f"{ARB_SWITCH_V:g} V, where that is no step. Walk the level "
                    f"there first, then walk the offset in the buffer.")
            self._check_levels(a, centre)
            self._check_requested(n, "USER", a, centre, what)
            # 1. DC -> the small sine (checked, read back, DC again on failure).
            self.start_sine_live(rate / x.size, a, n)
            try:
                # 2. The buffer, while the channel holds `a` about the centre.
                codes = np.clip(np.round((x + 1.0) * 0.5 * DAC_MAX), 0,
                                DAC_MAX).astype("<u2")
                payload = codes.tobytes()
                length = str(len(payload)).encode("ascii")
                block = (f":SOUR{n}:TRAC:DATA:DAC16 VOLATILE,END,".encode("ascii")
                         + b"#" + str(len(length)).encode("ascii") + length + payload)
                try:
                    self._need().write_raw(block)
                except Exception as exc:
                    self.recover()
                    raise DG1022ZError(f"uploading {x.size} points failed ({exc}); "
                                       f"the instrument was device-cleared")
                time.sleep(0.3)
                self.check(f"live upload of {x.size} points")
                # 3. Play it at the same levels, the rate set directly (SRATE
                # mode: see upload() for why FREQ mode is wrong here).
                self.write(f":SOUR{n}:FUNC USER", settle=APPLY_SETTLE_S)
                self.write(f":SOUR{n}:FUNC:ARB:MODE SRATE", settle=APPLY_SETTLE_S)
                self.write(f":SOUR{n}:FUNC:ARB:SRAT {rate:.6f}")
                self.write(f":SOUR{n}:VOLT {a:.6f}")
                self.write(f":SOUR{n}:VOLT:OFFS {centre:.6f}")
                self._function[n] = "USER"
                self.check(what)
                got = self.read_level(n)
            except Exception:
                self._force_dc(n, centre)
                raise
            if (not str(got["function"]).startswith("USER")
                    or got["centre_v"] is None
                    or abs(got["centre_v"] - centre) > LEVEL_MATCH_V
                    or got["amplitude_vpp"] is None
                    or abs(got["amplitude_vpp"] - a) > max(LEVEL_MATCH_V, 0.01 * a)):
                self._force_dc(n, centre)
                raise DG1022ZError(
                    f"CH{n}: {what} read back as {got}; it was put back to DC "
                    f"{centre:g} V")
            self.loaded[n] = {"points": int(x.size), "sample_rate_hz": rate,
                              "frequency_hz": rate / x.size, "live": True,
                              **(info or {})}
            return got

    def seed_restore_level(self, volts: float, channel: int = 1) -> float:
        """Set the level a ``restore_dc`` watchdog puts back, writing nothing.

        For an owner that takes over a channel already running a live sine:
        :meth:`set_dc_level` would refuse (it is not on DC), but the watchdog
        still needs to know where "back" is. Clamped into the envelope.
        """
        n = self._channel(channel)
        with self._lock:
            res = self._reserved.get(n)
            if res is None or not res.get("dc_level"):
                raise ReservationError(
                    f"CH{n} has no dc_level reservation, so there is no level "
                    f"to restore")
            v = _clamp_or_none(volts, res["vmin"], res["vmax"],
                               rsv.emf_scale(res["load"]) or 1.0)
            res["dc_last"] = v
            return v

    def _check_levels(self, amplitude_vpp: float, offset_v: float) -> None:
        a, o = float(amplitude_vpp), float(offset_v)
        if not MIN_AMPLITUDE_VPP <= a <= MAX_AMPLITUDE_VPP:
            raise DG1022ZError(
                f"amplitude {a:g} Vpp is outside {MIN_AMPLITUDE_VPP:g}.."
                f"{MAX_AMPLITUDE_VPP:g} Vpp into High-Z")
        # The envelope has to stay inside +/-10 V or the instrument clips it
        # without saying so.
        if abs(o) + a / 2.0 > MAX_DC_V + 1e-9:
            raise DG1022ZError(
                f"{a:g} Vpp on {o:g} V reaches "
                f"{abs(o) + a / 2.0:g} V, past the +/-{MAX_DC_V:g} V the "
                f"output can swing into High-Z — it would clip silently")

    # -- arbitrary ---------------------------------------------------------

    def upload(self, wave: Waveform, *, amplitude_vpp: float = 2.0,
               offset_v: float = 0.0, frequency_hz: Optional[float] = None,
               channel: int = 1) -> dict:
        """Send a normalised buffer and play it.

        *wave.samples* is in [-1, +1] and is mapped onto the full 14-bit DAC,
        so ``amplitude_vpp`` is the peak-to-peak of the **normalised** buffer:
        a waveform whose peak is 1.0 comes out at exactly that amplitude.

        ``frequency_hz`` is the rate the whole buffer repeats at; it defaults to
        the waveform's own (for a comb, its fundamental). Sample rate is then
        ``frequency_hz x points``.

        Binary block upload only — see the module docstring for what ASCII does.
        """
        n = self._channel(channel)
        self._check_levels(amplitude_vpp, offset_v)
        samples = np.asarray(wave.samples, dtype=np.float64)
        if not MIN_POINTS <= samples.size <= MAX_POINTS:
            raise DG1022ZError(
                f"{samples.size} points; the volatile buffer takes "
                f"{MIN_POINTS}..{MAX_POINTS} (measured on this instrument)")
        peak = float(np.max(np.abs(samples)))
        if peak > 1.0 + 1e-9:
            raise DG1022ZError(f"samples must be in [-1, +1]; peak is {peak:g}")

        freq = float(frequency_hz if frequency_hz else wave.frequency_hz)
        if freq <= 0:
            raise DG1022ZError("the repeat frequency must be positive")

        # Range-check the playback rate BEFORE sending 8192 points: a refusal
        # afterwards would leave a buffer in the instrument that nobody asked
        # for. See below for why the rate is set rather than the frequency.
        rate = freq * samples.size
        if not SRATE_MIN <= rate <= SRATE_MAX:
            raise DG1022ZError(
                f"{samples.size} points repeating at {freq:g} Hz needs "
                f"{rate:,.0f} Sa/s, outside the {SRATE_MIN:g}..{SRATE_MAX:,.0f} "
                f"Sa/s this instrument accepts. Use fewer points or a different "
                f"repeat rate (at {samples.size} points the repeat range is "
                f"{SRATE_MIN / samples.size:g}..{SRATE_MAX / samples.size:,.1f} Hz).")

        # [-1, +1] -> 0..16383, mid-scale at 8192.
        codes = np.clip(np.round((samples + 1.0) * 0.5 * DAC_MAX), 0,
                        DAC_MAX).astype("<u2")
        payload = codes.tobytes()
        header = f":SOUR{n}:TRAC:DATA:DAC16 VOLATILE,END,".encode("ascii")
        length = str(len(payload)).encode("ascii")
        block = b"#" + str(len(length)).encode("ascii") + length + payload

        with self._lock:
            # A buffer is the broadest level write there is, so it is the one
            # a reservation most needs to stop: see reservation.py.
            what = (f"an arbitrary buffer at {amplitude_vpp:g} Vpp on "
                    f"{offset_v:g} V")
            self._check_requested(n, "USER", amplitude_vpp, offset_v, what)
            self._refuse_while_on(n, what)
            dev = self._need()
            try:
                dev.write_raw(header + block)
            except Exception as exc:
                self.recover()
                raise DG1022ZError(
                    f"uploading {samples.size} points failed ({exc}); the "
                    f"instrument was device-cleared")
            time.sleep(0.3)
        self.check(f"upload of {samples.size} points")

        self._function[n] = "USER"
        self.write(f":SOUR{n}:FUNC USER", settle=APPLY_SETTLE_S)

        # SRATE mode, NOT frequency mode, and this is not a style choice.
        # Measured on firmware 03.01.12: in the default FREQ mode the
        # instrument derives the playback sample rate from a FIXED 10,000-point
        # buffer, whatever length was actually uploaded. One sine cycle
        # commanded at 100 Hz came out at 976.43 / 488.21 / 244.11 / 122.11 Hz
        # for 1024 / 2048 / 4096 / 8192 points -- an implied length of 9999,
        # 9999, 9999, 10004 every time. So `:FREQuency` in USER mode means
        # "rate / 10000", not "times round the buffer per second".
        #
        # Setting the sample rate directly removes the assumption: the buffer
        # then repeats at exactly rate/points. Verified at 100.00 Hz for all
        # three buffer lengths, and the comb's tones land on 100, 200 ... 1000
        # Hz with 100.0 Hz spacing.
        self.write(f":SOUR{n}:FUNC:ARB:MODE SRATE", settle=APPLY_SETTLE_S)
        self.write(f":SOUR{n}:FUNC:ARB:SRAT {rate:.6f}")
        self.write(f":SOUR{n}:VOLT {amplitude_vpp:.6f}")
        self.write(f":SOUR{n}:VOLT:OFFS {offset_v:.6f}")
        self.check("playing the uploaded buffer")

        info = {
            "points": int(samples.size),
            "frequency_hz": freq,
            "sample_rate_hz": freq * samples.size,
            "amplitude_vpp": float(amplitude_vpp),
            "offset_v": float(offset_v),
            "kind": wave.kind,
            "detail": wave.detail,
            "crest_factor": wave.crest_factor,
            "rms_normalised": wave.rms,
            # What the signal should actually measure, for the closed-loop check.
            "expected_rms_v": wave.rms * amplitude_vpp / 2.0,
            "expected_peak_v": wave.peak * amplitude_vpp / 2.0 + offset_v,
        }
        self.loaded[n] = info
        return info

    def points_loaded(self, channel: int = 1) -> Optional[int]:
        n = self._channel(channel)
        try:
            return int(float(self.query(f":SOUR{n}:DATA:POIN? VOLATILE")))
        except (DG1022ZError, ValueError):
            return None

    # -- state -------------------------------------------------------------

    def channel_state(self, channel: int = 1) -> dict:
        """One channel, read fresh — and the reservation check that rides on it.

        Reading is where the watchdog lives, so whatever polls this bounds how
        long a channel can sit outside its envelope: the page and the
        dashboard both poll, which is the exposure window.
        """
        n = self._channel(channel)
        with self._lock:
            out = self._read_channel(n)
            self._watchdog(n, out)
            res = self._reserved.get(n)
            if res is not None:
                out["reservation"] = dict(res)
            t = self._tripped.get(n)
            if t is not None:
                out["tripped"] = dict(t)
        return out

    def _read_channel(self, n: int) -> dict:
        """The raw read, with no watchdog — what the guards judge on."""
        reply = self.query(f":SOUR{n}:APPL?").strip('"')
        parts = [p.strip() for p in reply.split(",")]
        shape = parts[0].upper() if parts else ""

        def num(i):
            try:
                return float(parts[i])
            except (IndexError, ValueError):
                return None

        out = {
            "channel": n,
            "function": shape,
            "output_on": self.get_output(n),
            "load": self.get_load(n),
            "raw_apply": reply,
        }
        if shape.startswith("DC"):
            out.update({"dc_volts": num(3), "frequency_hz": None,
                        "amplitude_vpp": None, "offset_v": num(3)})
        else:
            out.update({"frequency_hz": num(1), "amplitude_vpp": num(2),
                        "offset_v": num(3), "phase_deg": num(4),
                        "dc_volts": None})
        if n in self.loaded:
            out["loaded"] = self.loaded[n]
        return out

    def state(self) -> dict:
        channels = [self.channel_state(n) for n in CHANNELS]
        return {
            "connected": self.connected,
            "simulated": self.simulate,
            "resource": self.resource,
            "idn": self.idn,
            "serial": self.serial,
            "firmware": self.firmware,
            "max_points": MAX_POINTS,
            "max_dc_v": MAX_DC_V,
            "max_amplitude_vpp": MAX_AMPLITUDE_VPP,
            "channels": channels,
            # Lifted out of the channels so a page can show "CH1 is spoken
            # for" without walking the list, and so a watchdog finding is
            # impossible to scroll past.
            "reservations": {str(c["channel"]): c["reservation"]
                             for c in channels if c.get("reservation")},
            "warnings": [c["tripped"]["message"] for c in channels
                         if c.get("tripped")],
        }

    # -- safety ------------------------------------------------------------

    def park(self, channel: Optional[int] = None) -> None:
        """Outputs off and DC 0 V — except a channel that must keep driving.

        A reservation whose ``on_violation`` is ``"restore_dc"`` has declared
        that a STOPPED output is the unsafe state for whatever is cabled to it.
        For the laser's MOD IN that is literal: an output that stops reads as
        the front-panel dial current, so parking that channel the usual way is
        how the laser comes on. Such a channel is landed on its envelope floor
        instead — "dark", for the laser — with the output left driving.

        That single exception is what makes shutting the panel down safe once
        CH1 is on MOD IN. Without it the orderly ramp the laser view does first
        would be undone one call later, by this.

        A hard step, not a ramp: this is the backstop after
        :meth:`rigol_dg1022z.laser.LaserPower.park` has already walked the
        level down, and it only does anything if that did not finish.

        Never raises — this is a teardown path.
        """
        targets = CHANNELS if channel is None else (self._channel(channel),)
        for n in targets:
            res = self._reserved.get(n)
            if res is not None and res.get("on_violation") == "restore_dc":
                scale = rsv.emf_scale(res["load"]) or 1.0
                try:
                    self._force_dc(n, res["vmin"] / scale)
                except Exception:
                    pass
                continue
            for cmd in (f":OUTP{n} OFF", f":SOUR{n}:APPL:DC 1,1,0"):
                try:
                    self.write(cmd)
                except Exception:
                    pass
