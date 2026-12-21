"""A simulated DG1022Z that answers the same SCPI.

Stands in for the instrument wherever one is absent: the panel's ``--wfg sim``,
the tests, and a laptop. It speaks the subset :mod:`rigol_dg1022z.device` uses
and keeps the limits the real unit has, so code proven here is proven there:

* the volatile buffer takes 8192 points and refuses more;
* DC and amplitude CLAMP silently rather than erroring, exactly as measured on
  firmware 03.01.12 — a simulator that refused them would hide the reason the
  driver range-checks before sending;
* ``:APPLy:...`` switches the function and the levels and LEAVES THE OUTPUT
  STATE ALONE. This simulator used to turn it on, and said that was measured;
  it is not. Checked on firmware 03.01.12 on 2026-11-03: :APPLy:DC,
  :APPLy:SIN, :VOLTage:OFFSet and :FUNCtion all leave a stopped channel
  stopped. It matters -- a guard that refuses writes "while the output is
  on" would be worthless if applying a waveform switched it on.

It deliberately does **not** reproduce the deaf window or the ASCII-upload
wedge. Those are real and the driver handles them, but a simulator that went
unresponsive would only make tests flaky without testing anything.
"""

from __future__ import annotations

from typing import Optional

import numpy as np

from .waveforms import MAX_POINTS

IDN = "Rigol Technologies,DG1022Z,SIMULATED-NO-HARDWARE,03.01.12"
SIM_RESOURCE = "SIM::DG1022Z"

MAX_DC_V = 10.0
MAX_AMPLITUDE_VPP = 20.0

#: Vpp per Vrms the simulator assumes for the built-in noise. NOT measured:
#: Rigol does not document it, and the real unit does its own conversion.
#: Only the simulator's Vrms/dBm readbacks depend on it.
SIM_NOISE_VPP_PER_VRMS = 6.6


def _vpp_per_vrms(function: str) -> float:
    return SIM_NOISE_VPP_PER_VRMS if function.upper().startswith("NOIS")         else 2.0 * 2.0 ** 0.5


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


class SimDG1022Z:
    """Quacks like a ``pyvisa`` resource: ``write``, ``query``, ``write_raw``."""

    def __init__(self) -> None:
        self.timeout = 5000
        self._errors: list = []
        self._ch = {n: {"function": "DC", "frequency": 1000.0,
                        "amplitude": 0.0, "offset": 0.0, "phase": 0.0,
                        "output": False, "load": float("inf"),
                        "arb_mode": "FREQ", "srate": 2e7,
                        "points": 0, "unit": "VPP", "range_auto": True}
                    for n in (1, 2)}
        #: What was last uploaded, so a test can check the codes that went out.
        self.uploaded: dict = {}
        self.writes: list = []
        #: The state of every channel after each write, in order, so a test can
        #: bound how far the output could have moved at each step (see
        #: tests/test_live_sine.py). A model, not a measurement: the scope is
        #: the measurement.
        self.trace: list = []

    # -- amplitude units (:VOLTage:UNIT) -----------------------------------

    def _to_vpp(self, c: dict, value: float, function: str) -> float:
        u = c["unit"]
        if u == "VRMS":
            return float(value) * _vpp_per_vrms(function)
        if u == "DBM":
            r = c["load"]
            vrms = (10 ** (float(value) / 10.0) * 1e-3 * r) ** 0.5
            return vrms * _vpp_per_vrms(function)
        return float(value)

    def _from_vpp(self, c: dict, vpp: float) -> float:
        u = c["unit"]
        vrms = vpp / _vpp_per_vrms(c["function"])
        if u == "VRMS":
            return vrms
        if u == "DBM":
            import math
            return 10.0 * math.log10(max(vrms, 1e-12) ** 2 / c["load"] / 1e-3)
        return vpp

    # -- pyvisa surface ----------------------------------------------------

    def close(self) -> None:
        pass

    def clear(self) -> None:
        self._errors.clear()

    def write(self, cmd: str) -> None:
        self.writes.append(cmd)
        self._execute(cmd.strip())
        self.trace.append((cmd, {n: {k: c[k] for k in ("function", "amplitude",
                                                       "offset", "frequency",
                                                       "output")}
                                 for n, c in self._ch.items()}))

    def write_raw(self, payload: bytes) -> None:
        head, _, rest = payload.partition(b"#")
        text = head.decode("ascii", "replace")
        self.writes.append(text + "<binary>")
        if b"DAC16" not in head.upper():
            self._errors.append('-113,"Undefined header"')
            return
        n = int(rest[0:1])
        size = int(rest[1:1 + n])
        data = rest[1 + n: 1 + n + size]
        codes = np.frombuffer(data, dtype="<u2")
        if codes.size > MAX_POINTS:
            # The real one times out and wedges; a refusal is the honest
            # stand-in, and the driver treats both as "upload failed".
            self._errors.append('-222,"Data out of range"')
            return
        ch = 2 if ":SOUR2" in text.upper() else 1
        self._ch[ch]["points"] = int(codes.size)
        self.uploaded[ch] = codes.copy()

    def query(self, cmd: str) -> str:
        cmd = cmd.strip()
        up = cmd.upper()
        if up == "*IDN?":
            return IDN
        if up.startswith(":SYST:ERR"):
            return self._errors.pop(0) if self._errors else '0,"No error"'
        ch = 2 if ":SOUR2" in up or ":OUTP2" in up else 1
        c = self._ch[ch]
        if up.startswith(":OUTP") and up.endswith("LOAD?"):
            return "9.900000E+37" if c["load"] == float("inf") else f"{c['load']:E}"
        if up.startswith(":OUTP") and up.endswith("?"):
            return "ON" if c["output"] else "OFF"
        if "DATA:POIN" in up:
            return f"{c['points'] or 8192}"
        if up.endswith(":APPL?"):
            if c["function"] == "DC":
                return f'"DC,DEF,DEF,{c["offset"]:E}"'
            if c["function"].startswith("NOIS"):
                return f'"NOISE,DEF,{c["amplitude"]:E},{c["offset"]:E},DEF"'
            return (f'"{c["function"]},{c["frequency"]:E},{c["amplitude"]:E},'
                    f'{c["offset"]:E},{c["phase"]:E}"')
        if up.endswith(":FUNC?"):
            return c["function"]
        if ":FUNC:ARB:MODE?" in up:
            return c["arb_mode"]
        if ":FUNC:ARB:SRAT?" in up:
            return f"{c['srate']:E}"
        if up.endswith(":FREQ?"):
            return f"{c['frequency']:E}"
        if up.endswith(":VOLT:RANG:AUTO?"):
            return "ON" if c["range_auto"] else "OFF"
        if up.endswith(":VOLT:UNIT?"):
            return c["unit"]
        if up.endswith(":VOLT?"):
            return f"{self._from_vpp(c, c['amplitude']):E}"
        if up.endswith(":VOLT:OFFS?"):
            return f"{c['offset']:E}"
        self._errors.append('-113,"Undefined header"')
        return "0"

    # -- the instrument ----------------------------------------------------

    def _execute(self, cmd: str) -> None:
        up = cmd.upper()
        if up in ("*CLS", "*RST"):
            self._errors.clear()
            return
        ch = 2 if ":SOUR2" in up or ":OUTP2" in up else 1
        c = self._ch[ch]
        body = cmd.split(" ", 1)[1].strip() if " " in cmd else ""

        if up.startswith(":OUTP") and ":LOAD" in up:
            c["load"] = (float("inf") if body.upper().startswith("INF")
                         else float(body))
            return
        if up.startswith(":OUTP"):
            c["output"] = body.upper().startswith("ON")
            return
        if ":APPL:DC" in up:
            parts = body.split(",")
            # The real unit takes anything and holds the clamped value.
            c.update(function="DC", offset=_clamp(parts[-1], -MAX_DC_V, MAX_DC_V),
                     amplitude=0.0)
            return
        if ":APPL:NOIS" in up:
            p = [float(x) for x in body.split(",")] if body else []
            c["function"] = "NOISE"
            if len(p) > 0:
                c["amplitude"] = _clamp(self._to_vpp(c, p[0], "NOISE"),
                                        0.0, MAX_AMPLITUDE_VPP)
            if len(p) > 1:
                c["offset"] = _clamp(p[1], -MAX_DC_V, MAX_DC_V)
            return
        if ":VOLT:RANG:AUTO" in up:
            # Range hold (OFF) vs auto (ON). The real output relay's blanks are
            # not modelled; the scope check is what measures them.
            b = body.upper()
            if b not in ("ON", "OFF", "1", "0"):
                self._errors.append('-224,"Illegal parameter value"')
                return
            c["range_auto"] = b in ("ON", "1")
            return
        if ":VOLT:UNIT" in up:
            u = body.upper()
            if u not in ("VPP", "VRMS", "DBM"):
                self._errors.append('-224,"Illegal parameter value"')
                return
            if u == "DBM" and c["load"] == float("inf"):
                # The front panel calls dBm invalid at High-Z; the simulator
                # refuses it rather than inventing a load.
                self._errors.append('-221,"Settings conflict"')
                return
            c["unit"] = u
            return
        if ":APPL:SIN" in up or ":APPL:USER" in up:
            p = [float(x) for x in body.split(",")] if body else []
            c["function"] = "USER" if ":APPL:USER" in up else "SIN"
            if len(p) > 0:
                c["frequency"] = p[0]
            if len(p) > 1:
                c["amplitude"] = _clamp(p[1], 0.0, MAX_AMPLITUDE_VPP)
            if len(p) > 2:
                c["offset"] = _clamp(p[2], -MAX_DC_V, MAX_DC_V)
            if len(p) > 3:
                c["phase"] = p[3]
            return
        if ":FUNC" in up and "ARB" not in up:
            c["function"] = body.upper() or c["function"]
            return
        if ":FREQ" in up:
            c["frequency"] = float(body)
            return
        if ":VOLT:OFFS" in up:
            c["offset"] = _clamp(body, -MAX_DC_V, MAX_DC_V)
            return
        if ":VOLT" in up:
            c["amplitude"] = _clamp(self._to_vpp(c, float(body), c["function"]),
                                    0.0, MAX_AMPLITUDE_VPP)
            return
        if ":FUNC:ARB:MODE" in up:
            # SRATE vs FREQ. On the real instrument this is load-bearing: in
            # FREQ mode it derives the playback rate from a fixed 10,000-point
            # buffer whatever was uploaded, so an 8192-point waveform plays
            # 1.22x fast. The driver therefore always selects SRATE.
            c["arb_mode"] = body.upper() or "FREQ"
            return
        if ":FUNC:ARB:SRAT" in up:
            c["srate"] = float(body)
            return
        self._errors.append('-113,"Undefined header"')
