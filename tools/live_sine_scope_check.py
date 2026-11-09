"""Measure the live-sine switches on the scope: are they really step-free?

The driver bounds the states either side of every live write; what the
instrument does *during* a write (a DC -> sine function change, an amplitude
change, a retune) is not documented. This measures it. PicoScope input D is a
tee off DG1022Z CH1, i.e. the MOD IN drive itself, so D sees whatever the laser
sees.

For each phase it starts a 2 s block capture of every input at 1 MS/s, sends
the switch 0.4 s in, and reads D back from the saved file:

    start   modulate(+/-amps at hz) from DC
    retune  modulate(+/-amps/2 at 10 x hz) while modulating
    stop    unmodulate, back to DC

It reports, per phase, the largest sample-to-sample jump on D (a 100 Hz,
+/-1 V sine moves 0.6 mV per microsecond; a glitch moves volts) and whether D
ever left the band the modulation should occupy. A plot per phase is saved.

Preconditions, checked before anything moves: the laser is at --centre-a (set
it on the card first), its controls are enabled, nothing is modulating, the
scope is open and idle with its block trigger off. The script commands only
modulate and unmodulate, and on any failure it unmodulates (never gated).

    python tools/live_sine_scope_check.py --out <dir> [--centre-a 0.5]
        [--amps 0.1] [--hz 100] [--panel http://127.0.0.1:8000]

Run it at a DARK centre first (0.5 A, -5 V on MOD IN): a glitch through a
stopped output would then show as a jump toward 0 V (the 1.0 A dial), large on
D and at worst a sub-threshold flicker of the laser.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

import numpy as np

A_PER_V = 0.1


def call(base, path, body=None, timeout=30):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.load(exc)
        except Exception:
            return exc.code, {"detail": str(exc)}


def wait_settled(base, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        _, s = call(base, "/wfg/api/laser")
        if not s.get("ramping"):
            return s
        time.sleep(0.1)
    raise RuntimeError("the laser worker did not settle")


def read_d(path):
    import h5py
    with h5py.File(path, "r") as f:
        dt = float(f.attrs["interval_ns"]) * 1e-9
        ds = f["D"]
        v = (ds[()].astype(float) * float(ds.attrs["range_volts"]) / float(f.attrs["max_adc"])
             - float(ds.attrs["analogue_offset_volts"]))
        clipped = bool(ds.attrs["overflow"])
    return np.arange(v.size) * dt, v, clipped


def analyse(t, d, centre_v, amp_before_v, amp_after_v):
    jumps = np.abs(np.diff(d))
    i = int(np.argmax(jumps))
    amp = max(amp_before_v, amp_after_v)
    lo, hi = centre_v - amp - 0.05, centre_v + amp + 0.05
    out_of_band = np.flatnonzero((d < lo) | (d > hi))
    return {
        "max_jump_v": float(jumps[i]), "max_jump_ma": float(jumps[i] * A_PER_V * 1000),
        "max_jump_at_s": float(t[i]),
        "band_v": [lo, hi], "d_min_v": float(d.min()), "d_max_v": float(d.max()),
        "samples_out_of_band": int(out_of_band.size),
        "first_out_of_band_s": float(t[out_of_band[0]]) if out_of_band.size else None,
    }


def plot(path_png, t, d, res, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(2, 1, figsize=(10, 6))
    step = max(1, t.size // 200000)
    ax[0].plot(t[::step], d[::step], lw=0.6, color="#1f5fbf")
    ax[0].axhspan(*res["band_v"], color="#999", alpha=0.12, lw=0)
    ax[0].set_ylabel("input D = MOD IN (V)")
    ax[0].set_title(title, loc="left", fontsize=10)
    c = res["max_jump_at_s"]
    m = (t > c - 0.002) & (t < c + 0.002)
    ax[1].plot((t[m] - c) * 1e3, d[m], ".-", ms=2, lw=0.6, color="#d0582a")
    ax[1].set_xlabel("ms around the largest sample-to-sample jump")
    ax[1].set_ylabel("D (V)")
    for a in ax:
        a.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(path_png, dpi=110)
    plt.close(fig)


def phase(base, out, name, action, centre_v, amp_before_v, amp_after_v,
          seconds=2.0, rate=1e6, lead_s=0.4):
    path = os.path.join(out, f"live_sine_{name}.h5")
    box = {}

    def shoot():
        box["r"] = call(base, "/scope/api/capture",
                        {"samples": int(seconds * rate), "rate": rate,
                         "timeout": seconds + 10, "save": path, "max_points": 200},
                        timeout=seconds + 30)

    th = threading.Thread(target=shoot)
    th.start()
    time.sleep(lead_s)
    code, resp = action()
    th.join()
    scode, sresp = box.get("r", (None, None))
    if scode != 200:
        raise RuntimeError(f"{name}: capture failed: {scode} {sresp}")
    if code != 200:
        raise RuntimeError(f"{name}: {code} {resp}")
    wait_settled(base)
    t, d, clipped = read_d(path)
    res = analyse(t, d, centre_v, amp_before_v, amp_after_v)
    res.update(phase=name, file=path, d_clipped=clipped)
    plot(path.replace(".h5", ".png"), t, d, res,
         f"{name}: largest jump {res['max_jump_ma']:.1f} mA, "
         f"{res['samples_out_of_band']} samples outside the band")
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--panel", default="http://127.0.0.1:8000")
    ap.add_argument("--out", required=True)
    ap.add_argument("--centre-a", type=float, default=0.5)
    ap.add_argument("--amps", type=float, default=0.1)
    ap.add_argument("--hz", type=float, default=100.0)
    a = ap.parse_args()
    base = a.panel.rstrip("/")
    os.makedirs(a.out, exist_ok=True)

    # -- preflight: nothing moves unless all of this holds ------------------
    _, s = call(base, "/wfg/api/laser")
    _, sc = call(base, "/scope/api/status")
    problems = []
    if not s.get("available") or not s.get("prepared"):
        problems.append("the laser view is not up")
    if not s.get("enabled"):
        problems.append("laser control is locked (the operator enables it)")
    if (s.get("modulation") or {}).get("on") or s.get("ramping"):
        problems.append("the laser is ramping or already modulating")
    if s.get("current_a") is None or abs(s["current_a"] - a.centre_a) > 0.005:
        problems.append(f"the laser is at {s.get('current_a')} A, not {a.centre_a} A: "
                        f"set it on the card first")
    if "modulation" not in s:
        problems.append("this panel predates the live sine (restart it)")
    if not sc.get("open"):
        problems.append("the scope is not open")
    if (sc.get("daq") or {}).get("running") or (sc.get("sweep") or {}).get("running") \
            or (sc.get("stream") or {}).get("running"):
        problems.append("the scope is acquiring")
    if (sc.get("block_trigger") or {}).get("enabled"):
        problems.append("the scope's block trigger is on (the capture would wait for it)")
    chans = {c.get("channel"): c
             for c in ((sc.get("device") or {}).get("channels") or [])}
    if not (chans.get("D") or {}).get("enabled"):
        problems.append("scope input D (the MOD IN tee) is switched off")
    if problems:
        sys.exit("not run: " + "; ".join(problems))

    centre_v = (a.centre_a - s["front_panel_a"]) / A_PER_V
    amp_v = a.amps / A_PER_V
    results = []
    try:
        results.append(phase(base, a.out, "start",
                             lambda: call(base, "/wfg/api/laser/modulate",
                                          {"amps": a.amps, "hz": a.hz}),
                             centre_v, 0.0, amp_v))
        results.append(phase(base, a.out, "retune",
                             lambda: call(base, "/wfg/api/laser/modulate",
                                          {"amps": a.amps / 2, "hz": a.hz * 10}),
                             centre_v, amp_v, amp_v / 2))
        results.append(phase(base, a.out, "stop",
                             lambda: call(base, "/wfg/api/laser/unmodulate", {}),
                             centre_v, amp_v / 2, 0.0))
    finally:
        call(base, "/wfg/api/laser/unmodulate", {})
        try:
            wait_settled(base)
        except Exception:
            pass
        _, fin = call(base, "/wfg/api/laser")
        summary = {"centre_a": a.centre_a, "amps": a.amps, "hz": a.hz,
                   "phases": results, "final": {k: fin.get(k) for k in
                                                 ("current_a", "volts", "output_on",
                                                  "ramping", "modulation")}}
        with open(os.path.join(a.out, "live_sine_check.json"), "w") as fh:
            json.dump(summary, fh, indent=1)
    for r in results:
        print(f"{r['phase']:7s} largest jump {r['max_jump_ma']:7.2f} mA at "
              f"{r['max_jump_at_s']:.4f} s; D {r['d_min_v']:+.3f}..{r['d_max_v']:+.3f} V "
              f"in band {r['band_v'][0]:+.2f}..{r['band_v'][1]:+.2f}: "
              f"{r['samples_out_of_band']} samples outside"
              + ("  (D CLIPPED)" if r["d_clipped"] else ""))
    print("final:", summary["final"]["current_a"], "A, modulation",
          (summary["final"]["modulation"] or {}).get("on"))


if __name__ == "__main__":
    main()
