"""Channel reservations: an envelope the *instrument session* holds, not a page.

A reservation says "CH1 is wired to something a wrong level would damage, and
no path through this object may drive it outside vmin..vmax". It exists
because the laser-power view and the waveform page are two doors into one
channel, and guarding only the door marked "laser" guards nothing: the
waveform page's Apply button uploads an arbitrary buffer at up to 20 Vpp onto
the same CH1, and with the Mephisto cabled that is 0..2 A of pump current at
whatever frequency was typed.

So the guard lives below both of them, in :class:`~rigol_dg1022z.device.DG1022Z`
itself. This module is the arithmetic and the wording; the enforcement is in
``device.py``, which is where the lock and the wire are.

Two ideas carried over from the DG822, which learned them first:

**The switch-on is the gate.** A reserved channel's levels and shape are only
rewritten with its output OFF, and switching it ON re-reads the instrument and
refuses unless what it finds is inside the envelope. That ordering means no
sequence of writes can put an unchecked level on a driving output -- the
instrument's own ordering inside one ``:APPLy`` is undocumented, so a write
that looks like a step between two good states may pass through a third nobody
checked.

**Zero volts is not always safe.** For a load where a *stopped* output is the
dangerous condition -- the Mephisto's MOD IN reads an absent output as the
front-panel dial current, i.e. the laser comes on -- switching off is the wrong
reaction to a violation. ``on_violation="restore_dc"`` re-asserts the level the
owner last commanded and leaves the output driving.
"""

from __future__ import annotations

import math
from typing import List, Optional

#: The Rigol's source impedance. Into a load setting of R ohms the instrument
#: halves-ish what it generates, so the open-circuit EMF a given displayed
#: level produces is (R + 50) / R times it. Every bound here is in EMF,
#: because that is what the cable carries.
SOURCE_OHMS = 50.0

#: How far outside the envelope a reading may sit before it counts as a
#: violation. Covers the instrument's own level resolution and readback
#: rounding; it is not slack for a wrong setting.
ENVELOPE_TOLERANCE_V = 0.05

#: What a watchdog may do when it finds a reserved channel out of envelope.
ON_VIOLATION = ("switch_off", "restore_dc")

#: Shapes whose peak excursion follows from amplitude and offset. NOISe is
#: deliberately absent: Gaussian noise has no hard peak, so no amplitude
#: setting bounds what reaches the load.
BOUNDED_FUNCTIONS = ("DC", "SIN", "SQU", "RAMP", "PULS", "USER", "ARB")

HIGH_Z_WORDS = ("high-z", "highz", "high z", "inf", "infinity")


class ReservationError(Exception):
    """A write was refused because a reservation stands on that channel.

    ``device.ReservationError`` subclasses this *and* ``DG1022ZError``, so a
    caller that only knows about driver errors still catches it.
    """


# --- vocabulary ------------------------------------------------------------

def normalise_function(raw) -> Optional[str]:
    """``:APPLy?``'s leading word as one of :data:`BOUNDED_FUNCTIONS`, or None.

    The instrument answers in SCPI short form and is not fussy about length:
    "SIN", "SINE", "RAMP", "PULS", "USER". Longest prefix wins, so RAMP is not
    read as a truncated something else.
    """
    if raw is None:
        return None
    s = str(raw).strip().strip('"').upper()
    if not s:
        return None
    for fn in sorted(BOUNDED_FUNCTIONS, key=len, reverse=True):
        if s.startswith(fn):
            return fn
    return None


def load_setting(load):
    """A load as a reservation stores it: the string "high-z", or ohms."""
    if isinstance(load, str) and load.strip().lower() in HIGH_Z_WORDS:
        return "high-z"
    try:
        ohms = float(load)
    except (TypeError, ValueError):
        raise ValueError(
            'load must be "high-z" or a number of ohms, got ' + repr(load))
    if math.isinf(ohms) and ohms > 0:
        return "high-z"
    if not 1.0 <= ohms <= 10000.0:
        raise ValueError(
            'load must be 1..10000 ohms or "high-z", got ' + repr(load))
    return ohms


def load_or_none(load):
    try:
        return load_setting(load)
    except ValueError:
        return None


def emf_scale(load) -> Optional[float]:
    """Open-circuit volts per displayed volt at this load setting; None if unknown."""
    if load is None:
        return None
    if isinstance(load, str):
        return 1.0 if load.strip().lower() in HIGH_Z_WORDS else None
    try:
        ohms = float(load)
    except (TypeError, ValueError):
        return None
    if math.isinf(ohms) and ohms > 0:
        return 1.0
    if not ohms > 0:                           # also catches NaN
        return None
    return (ohms + SOURCE_OHMS) / ohms


def same_load(actual, wanted) -> bool:
    a = load_or_none(actual)
    if wanted == "high-z":
        return a == "high-z"
    return isinstance(a, float) and abs(a - float(wanted)) <= 0.5


def emf_envelope(function, amplitude_vpp, offset_v, load) -> Optional[List[float]]:
    """``[lo, hi]`` open-circuit volts these settings put out, or None.

    None whenever the settings cannot be bounded: an unreadable load, a shape
    with no level model, or a level that did not read back. None is never
    treated as "fine" -- see :func:`problems`.

        >>> emf_envelope("DC", None, -10.0, "high-z")
        [-10.0, -10.0]
        >>> emf_envelope("SIN", 4.0, 0.0, "high-z")
        [-2.0, 2.0]
        >>> emf_envelope("SIN", 4.0, 0.0, 50.0)     # 50 ohm setting doubles it
        [-4.0, 4.0]
    """
    fn = normalise_function(function)
    if fn is None or offset_v is None:
        return None
    if fn == "DC":
        lo = hi = float(offset_v)
    elif amplitude_vpp is None:
        return None
    else:
        half = abs(float(amplitude_vpp)) / 2.0
        lo, hi = float(offset_v) - half, float(offset_v) + half
    scale = emf_scale(load)
    if scale is None:
        return None
    env = [lo * scale, hi * scale]
    # This travels in every /api/state, and JSON has no Infinity or NaN.
    return env if all(math.isfinite(v) for v in env) else None


def levels_needed(function) -> tuple:
    """The channel_state keys an envelope check of this shape has to have."""
    fn = normalise_function(function)
    return ("function", "offset_v", "load") + (
        () if fn == "DC" else ("amplitude_vpp",))


# --- judging ---------------------------------------------------------------

def problems(res: dict, vals: dict):
    """What breaks reservation *res*, judged ONLY on the keys present in *vals*.

    *vals* is one :meth:`DG1022Z.channel_state` reply. Judging only what came
    back means a dropped reply is never decided from a value an earlier read
    left behind. Returns ``(found, envelope)``; each problem is
    ``(kind, detail)`` with kind "load", "function", "levels" or "envelope".
    """
    found = []
    if "load" in vals and not same_load(vals["load"], res["load"]):
        found.append(("load", vals["load"]))

    raw = vals.get("function")
    fn = normalise_function(raw)
    if "function" in vals and fn is None:
        found.append(("function", raw))

    env = None
    if all(k in vals for k in levels_needed(raw)):
        env = emf_envelope(raw, vals.get("amplitude_vpp"), vals.get("offset_v"),
                           vals["load"])
        tol = ENVELOPE_TOLERANCE_V
        if env is not None and not (res["vmin"] - tol <= env[0]
                                    and env[1] <= res["vmax"] + tol):
            found.append(("envelope", env))
        elif env is None and fn is not None and emf_scale(vals["load"]) is not None:
            # Everything was read, the shape has a level model, and still no
            # envelope: a level came back NaN or infinite (float() takes both).
            # Letting that pass would blind the check on exactly the reply that
            # cannot be trusted.
            found.append(("levels", {k: vals.get(k) for k in
                                     ("amplitude_vpp", "offset_v") if k in vals}))
    return found, env


# --- wording ---------------------------------------------------------------
# Every refusal says what is reserved, what the instrument actually reads, and
# what to change. A guard that only says "no" gets worked around.

def span_text(lo: float, hi: float) -> str:
    # "0-5 V" reads naturally; with a minus sign in play the dash is ambiguous.
    return f"{lo:g}{'-' if lo >= 0 else '..'}{hi:g} V"


def load_text(load) -> str:
    if load == "high-z" or (isinstance(load, float) and math.isinf(load)):
        return "High-Z"
    try:
        return f"{float(load):g} ohm"
    except (TypeError, ValueError):
        return repr(load)


def setting_text(vals: dict) -> str:
    load = load_text(vals.get("load"))
    fn = normalise_function(vals.get("function")) or vals.get("function")
    if fn == "DC":
        return f"DC {float(vals['offset_v']):g} V at {load}"
    return (f"{fn} {float(vals['amplitude_vpp']):g} Vpp on "
            f"{float(vals['offset_v']):g} V at {load}")


def _shape_text(raw) -> str:
    s = str(raw or "").strip().upper()
    if s.startswith("NOIS"):
        return "noise, which has no hard peak, so no amplitude setting bounds it"
    return f"{raw}, which has no level model here"


def _levels_text(detail) -> str:
    return ", ".join(f"{k} {v!r}" for k, v in detail.items())


def trip_reasons(res: dict, found) -> str:
    """The watchdog's finding, worded for whoever reads it afterwards."""
    owner = res["owner"]
    parts = []
    for kind, detail in found:
        if kind == "envelope":
            parts.append(f"its output left the {span_text(res['vmin'], res['vmax'])} "
                         f"envelope of {owner}: EMF {detail[0]:.2f}..{detail[1]:.2f} V")
        elif kind == "load":
            parts.append(f"its load setting is {load_text(detail)}, and {owner} "
                         f"requires {load_text(res['load'])}")
        elif kind == "levels":
            parts.append(f"its levels read back as {_levels_text(detail)}, which "
                         f"cannot be checked against {owner}'s envelope")
        else:
            parts.append(f"it is generating {_shape_text(detail)}, so {owner}'s "
                         f"envelope cannot be held")
    return "; ".join(parts)


def switch_on_refusal(n: int, res: dict, vals: dict, found) -> str:
    """Why a reserved channel stays off, and what to change so it may go on."""
    owner, load = res["owner"], load_text(res["load"])
    saw, fixes = [], []
    for kind, detail in found:
        if kind == "load":
            saw.append(f"the load setting is {load_text(detail)}")
            fixes.append(f"set the load to {load}")
        elif kind == "function":
            saw.append(_shape_text(detail))
            fixes.append("choose DC, sine, square, ramp, pulse or an arbitrary "
                         "waveform")
        elif kind == "levels":
            saw.append(f"levels that read back as {_levels_text(detail)}, which "
                       f"are not finite")
            fixes.append("apply the levels again")
        else:
            saw.append(f"{setting_text(vals)}, which is EMF "
                       f"{detail[0]:.2f}..{detail[1]:.2f} V")
            # The limits as someone would type them: displayed volts at the
            # load setting the reservation requires.
            k = emf_scale(res["load"]) or 1.0
            lo, hi = res["vmin"] / k, res["vmax"] / k
            fixes.append(f"keep offset - amplitude/2 >= {lo:g} V and offset + "
                         f"amplitude/2 <= {hi:g} V as displayed at {load} "
                         f"(for example {hi - lo:g} Vpp on {(hi + lo) / 2:g} V)")
    return (f"CH{n} stays off: it is reserved by {owner} for "
            f"{span_text(res['vmin'], res['vmax'])} EMF at a {load} load "
            f"setting, and a fresh read shows " + "; ".join(saw)
            + ". With the output off, " + "; ".join(fixes)
            + ", then switch it on again.")


def write_refusal(n: int, res: dict, what: str) -> str:
    """Why a level or shape write was refused on a driving reserved channel."""
    extra = ""
    if res.get("dc_level"):
        extra = (" The one level that may move while it drives is DC, through "
                 "set_dc_level(), which is clamped to the envelope.")
    return (f"CH{n} is reserved by {res['owner']} "
            f"({span_text(res['vmin'], res['vmax'])} EMF at "
            f"{load_text(res['load'])}) and its output is ON, so {what} was "
            f"not sent: a reserved channel's levels and shape are only "
            f"rewritten with the output off, because switching it on is what "
            f"checks them.{extra}")
