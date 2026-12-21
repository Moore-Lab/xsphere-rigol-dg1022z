"""Measure the live-noise switches on the scope: are they really step-free?

The noise twin of live_sine_scope_check.py. PicoScope input D is a tee off
DG1022Z CH1, i.e. the MOD IN drive itself, so D sees whatever the laser sees.

The first version (DC -> 0.01 Vpp sine -> buffer about the laser's level)
FAILED here on 12-04 02:04: the DG1022Z blanks CH1 to 0 V for 43 ms whenever
it enters or leaves the arbitrary waveform. The 0 V version this checks
switches only at 0 V on MOD IN, where a blank is no step:

    start   DC ramp to 0 V (the dial current) -> 0.01 Vpp sine -> buffer
            -> offset walked to the level in USER -> amplitude walked up
    stop    amplitude down -> offset walked to 0 V -> DC there -> DC ramp back

So the laser passes through the dial current on both. Laser noise is BLOCKED
by default; this script lifts the block for its own run (POST /awgnoise/api/
laser {unblock}) and always puts it back. PASS means no sample-to-sample jump
on D beyond one live step (0.5 V) plus the buffer's own held-sample step plus
50 mV, and D never outside min(level, 0) .. max(level, 0) +/- half +/- 50 mV:
a blank away from 0 V is a jump of the level's size.

Two captures of every input, the command sent --lead seconds in:

    start   POST /awgnoise/api/laser {on: true}  (build, rms)
    stop    POST /awgnoise/api/laser {on: false}

Per phase it reports the largest sample-to-sample jump on D against the
largest step the buffer itself makes between held samples (the staircase is
part of the signal; a glitch through a stopped output moves volts toward 0 V,
the dial), whether D left the band the noise should occupy, and, at the end of
"start", the RMS on D against the RMS asked for. A plot per phase is saved.

Preconditions, checked before anything moves: the laser is at --centre-a (set
it on the card first), its controls are enabled, nothing is modulating, the
panel has the noise path (/awgnoise/api/laser), the scope is open and idle
with input D on. The script commands only the noise on and off, and on any
failure it stops the noise (never gated).

    python tools/live_noise_scope_check.py --out <dir> [--centre-a 0.5]
        [--f-lo 5] [--f-hi 200] [--oversample 100] [--rms-ma 20]
        [--panel http://127.0.0.1:8000]

Run it at a DARK centre first (0.5 A, -5 V on MOD IN), as the sine's was.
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


def wait_settled(base, timeout=30.0):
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


LIVE_STEP_V = 0.5


def analyse(t, d, centre_v, half_v, step_v, tail_s=None):
    jumps = np.abs(np.diff(d))
    i = int(np.argmax(jumps))
    # the planned path runs between the level and the 0 V switch level
    lo, hi = min(centre_v, 0.0) - half_v - 0.05, max(centre_v, 0.0) + half_v + 0.05
    out = np.flatnonzero((d < lo) | (d > hi))
    res = {
        "max_jump_v": float(jumps[i]), "max_jump_ma": float(jumps[i] * A_PER_V * 1000),
        "max_jump_at_s": float(t[i]),
        "buffer_step_v": step_v, "buffer_step_ma": step_v * A_PER_V * 1000,
        "band_v": [lo, hi], "d_min_v": float(d.min()), "d_max_v": float(d.max()),
        "samples_out_of_band": int(out.size),
        "first_out_of_band_s": float(t[out[0]]) if out.size else None,
        "jump_limit_v": LIVE_STEP_V + step_v + 0.05,
    }
    res["pass"] = bool(res["max_jump_v"] <= res["jump_limit_v"] and out.size == 0)
    if tail_s:
        m = t >= t[-1] - tail_s
        res["tail_rms_v"] = float(np.std(d[m]))
        res["tail_mean_v"] = float(np.mean(d[m]))
    return res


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


def phase(base, out, name, action, seconds, rate, lead_s):
    path = os.path.join(out, f"live_noise_{name}.h5")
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
    return path, resp


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--panel", default="http://127.0.0.1:8000")
    ap.add_argument("--out", required=True)
    ap.add_argument("--centre-a", type=float, default=0.5)
    ap.add_argument("--f-lo", type=float, default=5.0)
    ap.add_argument("--f-hi", type=float, default=200.0)
    ap.add_argument("--oversample", type=float, default=100.0)
    ap.add_argument("--rms-ma", type=float, default=20.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--seconds", type=float, default=7.0)
    ap.add_argument("--rate", type=float, default=500e3)
    ap.add_argument("--lead", type=float, default=0.5)
    a = ap.parse_args()
    base = a.panel.rstrip("/")
    os.makedirs(a.out, exist_ok=True)

    # -- preflight: nothing moves unless all of this holds ------------------
    _, s = call(base, "/wfg/api/laser")
    _, sc = call(base, "/scope/api/status")
    code_a, aw = call(base, "/awgnoise/api/state")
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
    laser_row = next((t for t in (aw or {}).get("targets", []) if t.get("id") == "dg1022z:1"), {})
    if code_a != 200 or not laser_row.get("laser_control"):
        problems.append("this panel has no noise path on the laser (restart it onto the new code)")
    elif "switch_inside_rails" not in (laser_row.get("window") or {}):
        problems.append("this panel predates the 0 V-switch version (restart it onto the new code)")
    elif laser_row["window"]["switch_inside_rails"] is False:
        problems.append("0 V on MOD IN (the dial) is outside the laser card's rails")
    if not sc.get("open"):
        problems.append("the scope is not open")
    if (sc.get("daq") or {}).get("running") or (sc.get("sweep") or {}).get("running") \
            or (sc.get("stream") or {}).get("running"):
        problems.append("the scope is acquiring")
    if (sc.get("block_trigger") or {}).get("enabled"):
        problems.append("the scope's block trigger is on (the capture would wait for it)")
    chans = {c.get("channel"): c for c in ((sc.get("device") or {}).get("channels") or [])}
    if not (chans.get("D") or {}).get("enabled"):
        problems.append("scope input D (the MOD IN tee) is switched off")
    if problems:
        sys.exit("not run: " + "; ".join(problems))

    code, b = call(base, "/awgnoise/api/build",
                   {"target": "dg1022z:1", "f_lo": a.f_lo, "f_hi": a.f_hi,
                    "oversample": a.oversample, "seed": a.seed})
    if code != 200:
        sys.exit(f"not run: the build failed: {code} {b}")
    rms_v = a.rms_ma / 1000.0 / A_PER_V
    centre_v = (a.centre_a - s["front_panel_a"]) / A_PER_V
    half_v = rms_v / b["rms"]
    step_v = b["slew_per_s"] * half_v / b["grid"]["sample_rate_hz"]
    results, files = [], {}
    code, r0 = call(base, "/awgnoise/api/laser", {"unblock": True, "why": "live_noise_scope_check"})
    if code != 200:
        sys.exit(f"not run: could not lift the noise block for the check: {code} {r0}")
    try:
        p, resp = phase(base, a.out, "start",
                        lambda: call(base, "/awgnoise/api/laser",
                                     {"on": True, "id": b["id"], "rms_v": rms_v}, timeout=60),
                        a.seconds, a.rate, a.lead)
        files = (resp or {}).get("files") or {}
        t, d, clipped = read_d(p)
        r = analyse(t, d, centre_v, half_v, step_v, tail_s=min(1.0, b["grid"]["period_s"] * 2))
        r.update(phase="start", file=p, d_clipped=clipped)
        plot(p.replace(".h5", ".png"), t, d, r,
             f"start: largest jump {r['max_jump_ma']:.1f} mA (buffer's own step "
             f"{r['buffer_step_ma']:.1f} mA), {r['samples_out_of_band']} samples outside the band")
        results.append(r)

        p, _ = phase(base, a.out, "stop",
                     lambda: call(base, "/awgnoise/api/laser", {"on": False}),
                     a.seconds, a.rate, a.lead)
        t, d, clipped = read_d(p)
        r = analyse(t, d, centre_v, half_v, step_v)
        r.update(phase="stop", file=p, d_clipped=clipped)
        plot(p.replace(".h5", ".png"), t, d, r,
             f"stop: largest jump {r['max_jump_ma']:.1f} mA, "
             f"{r['samples_out_of_band']} samples outside the band")
        results.append(r)
    finally:
        call(base, "/awgnoise/api/laser", {"on": False})
        try:
            wait_settled(base)
        except Exception:
            pass
        call(base, "/awgnoise/api/laser", {"block": True})
        _, fin = call(base, "/wfg/api/laser")
        summary = {"centre_a": a.centre_a, "band_hz": b["grid"]["band_hz"],
                   "sample_rate_hz": b["grid"]["sample_rate_hz"], "build": b["id"],
                   "rms_asked_v": rms_v, "half_v": half_v, "buffer_step_v": step_v,
                   "files": files, "phases": results,
                   "final": {k: fin.get(k) for k in ("current_a", "volts", "output_on",
                                                     "ramping", "modulation")}}
        with open(os.path.join(a.out, "live_noise_check.json"), "w") as fh:
            json.dump(summary, fh, indent=1)
    for r in results:
        print(("PASS " if r["pass"] else "FAIL ") + f"{r['phase']:6s} largest jump {r['max_jump_ma']:7.2f} mA at {r['max_jump_at_s']:.4f} s "
              f"(limit {r['jump_limit_v'] * 100:.0f} mA); D {r['d_min_v']:+.3f}..{r['d_max_v']:+.3f} V "
              f"in band {r['band_v'][0]:+.2f}..{r['band_v'][1]:+.2f}: {r['samples_out_of_band']} outside"
              + ("  (D CLIPPED)" if r["d_clipped"] else ""))
        if "tail_rms_v" in r:
            print(f"       steady rms on D {r['tail_rms_v'] * 1e3:.2f} mV against "
                  f"{rms_v * 1e3:.2f} asked ({r['tail_rms_v'] / rms_v:.3f}); mean {r['tail_mean_v']:+.3f} V")
    print("final:", summary["final"]["current_a"], "A, modulation",
          (summary["final"]["modulation"] or {}).get("kind"))


if __name__ == "__main__":
    main()
