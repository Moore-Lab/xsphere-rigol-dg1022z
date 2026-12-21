"""Scope check of the laser drive with the output range HELD: ramps, sine, noise.

Why: on 2026-12-04 (03:32) the DG1022Z's auto-ranging output relay blanked
CH1 (the laser's MOD IN, teed to PicoScope input D) to 0 V -- the 1.0 A dial
current -- for 23-43 ms whenever the level crossed about +/-2 V and when an
amplitude changed range, in plain DC ramps as well as in the noise path. The
fix is the range hold (`:SOUR1:VOLT:RANG:AUTO OFF`, set by the laser view the
first time the level passes +/-2.5 V, or at bring-up from the -10 V park).
This measures whether the hold removes the blanks, phase by phase:

    ramp_up     DC ramp from the centre (default 0.5 A, -5 V) to --ramp-a
                (0.9 A, -1 V): crosses -2 V
    ramp_down   and back to the centre
    span_up     DC ramp to --span-a (2.0 A, +10 V): the held range must still
                reach the top (D settles within 0.1 V of it, no clipping)
    span_down   and back to the centre
    sine        the laser card's live sine, +/- --sine-a at --sine-hz, started
    sine_stop   and stopped (its amplitude walk crosses the amplitude ranges)
    noise_zero  live noise, the 0 V route (via the dial current), started
    zero_stop   and stopped
    noise_level live noise switched at the laser's own level, started
    level_stop  and stopped

Each phase: a block capture of every input at --rate for --seconds, the
command sent --lead in. PASS: no sample-to-sample jump on D beyond one live
step (0.5 V) + the waveform's own step + 50 mV, nothing outside the band the
phase should occupy, and no stretch of >= 5 ms sitting at 0 V while the planned
level is beyond +/-0.5 V (a blank).

Preconditions, checked before anything moves: the laser at --centre-a with its
card enabled and nothing modulating; the output range HELD; the scope idle with
input D on. The script lifts the laser-noise block only for its own run and
puts it back; on any failure it stops the modulation and returns the laser to
--centre-a. Run it with no sphere in the trap (the 0 V route visits 1.0 A).

    python tools/laser_range_hold_check.py --out <dir> [--centre-a 0.5]
        [--only ramp,sine,noise_zero,noise_level] [--panel http://127.0.0.1:8000]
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
LIVE_STEP_V = 0.5


def call(base, path, body=None, timeout=60):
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


def laser(base):
    return call(base, "/wfg/api/laser")[1]


def wait_settled(base, timeout=40.0):
    end = time.time() + timeout
    while time.time() < end:
        s = laser(base)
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


def blanks(t, d, far_v=0.5, min_ms=5.0):
    """Stretches of >= min_ms within 30 mV of 0 V, entered from beyond far_v."""
    dt = t[1] - t[0]
    z = np.abs(d) < 0.03
    out, k, n = [], 0, d.size
    while k < n:
        if z[k]:
            e = k
            while e + 1 < n and z[e + 1]:
                e += 1
            pre = np.median(d[max(0, k - int(0.005 / dt)):k]) if k > 0 else 0.0
            post = np.median(d[e + 1:e + 1 + int(0.005 / dt)]) if e + 1 < n else 0.0
            if (e - k + 1) * dt * 1e3 >= min_ms and (abs(pre) > far_v or abs(post) > far_v):
                out.append({"from_s": float(t[k]), "ms": float((e - k + 1) * dt * 1e3),
                            "before_v": float(pre), "after_v": float(post)})
            k = e + 1
        else:
            k += 1
    return out


def analyse(t, d, lo, hi, extra_step_v=0.0, settle_v=None):
    jumps = np.abs(np.diff(d))
    i = int(np.argmax(jumps))
    out = np.flatnonzero((d < lo) | (d > hi))
    bl = blanks(t, d)
    limit = LIVE_STEP_V + extra_step_v + 0.05
    res = {"max_jump_v": float(jumps[i]), "max_jump_ma": float(jumps[i] * A_PER_V * 1e3),
           "max_jump_at_s": float(t[i]), "jump_limit_v": limit,
           "band_v": [lo, hi], "d_min_v": float(d.min()), "d_max_v": float(d.max()),
           "samples_out_of_band": int(out.size), "blanks": bl,
           "pass": bool(jumps[i] <= limit and out.size == 0 and not bl)}
    if settle_v is not None:
        end = float(np.median(d[t >= t[-1] - 0.5]))
        res.update(settled_v=end, settle_target_v=settle_v)
        res["pass"] = res["pass"] and abs(end - settle_v) <= 0.1
    return res


def plot(png, t, d, res, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(2, 1, figsize=(10, 6))
    step = max(1, t.size // 200000)
    ax[0].plot(t[::step], d[::step], lw=0.6, color="#1f5fbf")
    ax[0].axhspan(*res["band_v"], color="#999", alpha=0.12, lw=0)
    for b in res["blanks"]:
        ax[0].axvspan(b["from_s"], b["from_s"] + b["ms"] / 1e3, color="#d0582a", alpha=0.3, lw=0)
    ax[0].set_ylabel("input D = MOD IN (V)")
    ax[0].set_title(title, loc="left", fontsize=10)
    c = res["max_jump_at_s"]
    m = (t > c - 0.003) & (t < c + 0.003)
    ax[1].plot((t[m] - c) * 1e3, d[m], ".-", ms=2, lw=0.6, color="#d0582a")
    ax[1].set_xlabel("ms around the largest sample-to-sample jump")
    ax[1].set_ylabel("D (V)")
    for a in ax:
        a.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(png, dpi=110)
    plt.close(fig)


def capture(base, out, name, action, seconds, rate, lead):
    path = os.path.join(out, f"hold_{name}.h5")
    box = {}

    def shoot():
        box["r"] = call(base, "/scope/api/capture",
                        {"samples": int(seconds * rate), "rate": rate,
                         "timeout": seconds + 10, "save": path, "max_points": 200},
                        timeout=seconds + 30)

    th = threading.Thread(target=shoot)
    th.start()
    time.sleep(lead)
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
    ap.add_argument("--ramp-a", type=float, default=0.9)
    ap.add_argument("--span-a", type=float, default=2.0)
    ap.add_argument("--sine-a", type=float, default=0.1)
    ap.add_argument("--sine-hz", type=float, default=100.0)
    ap.add_argument("--f-lo", type=float, default=5.0)
    ap.add_argument("--f-hi", type=float, default=200.0)
    ap.add_argument("--oversample", type=float, default=100.0)
    ap.add_argument("--rms-ma", type=float, default=20.0)
    ap.add_argument("--seconds", type=float, default=7.0)
    ap.add_argument("--rate", type=float, default=500e3)
    ap.add_argument("--lead", type=float, default=0.5)
    ap.add_argument("--only", default="ramp,span,sine,noise_zero,noise_level")
    a = ap.parse_args()
    base = a.panel.rstrip("/")
    os.makedirs(a.out, exist_ok=True)
    want = set(x.strip() for x in a.only.split(",") if x.strip())

    # -- preflight: nothing moves unless all of this holds ------------------
    s = laser(base)
    _, sc = call(base, "/scope/api/status")
    code_a, aw = call(base, "/awgnoise/api/state")
    problems = []
    if not s.get("available") or not s.get("prepared"):
        problems.append("the laser view is not up")
    if not s.get("enabled"):
        problems.append("laser control is locked (the operator enables it)")
    if (s.get("modulation") or {}).get("on") or s.get("ramping"):
        problems.append("the laser is ramping or modulating")
    if s.get("current_a") is None or abs(s["current_a"] - a.centre_a) > 0.005:
        problems.append(f"the laser is at {s.get('current_a')} A, not {a.centre_a} A: set it first")
    if "range_held" not in s:
        problems.append("this panel predates the range hold (restart it onto the new code)")
    elif s["range_held"] is not True:
        problems.append("the output range is not held (it is held once the laser passes +/-2.5 V)")
    row = next((t for t in (aw or {}).get("targets", []) if t.get("id") == "dg1022z:1"), {})
    if ("noise_zero" in want or "noise_level" in want) and (code_a != 200 or not row.get("laser_control")):
        problems.append("this panel has no laser noise path")
    if not sc.get("open"):
        problems.append("the scope is not open")
    if (sc.get("stream") or {}).get("running") or (sc.get("sweep") or {}).get("running"):
        problems.append("the scope is acquiring")
    if (sc.get("block_trigger") or {}).get("enabled"):
        problems.append("the scope's block trigger is on")
    chans = {c.get("channel"): c for c in ((sc.get("device") or {}).get("channels") or [])}
    if not (chans.get("D") or {}).get("enabled"):
        problems.append("scope input D (the MOD IN tee) is switched off")
    if problems:
        sys.exit("not run: " + "; ".join(problems))

    dial = float(s.get("front_panel_a") or 1.0)
    vc = (a.centre_a - dial) / A_PER_V
    vr = (a.ramp_a - dial) / A_PER_V
    results, built = [], None

    def run(name, action, lo, hi, extra=0.0, settle=None):
        p, resp = capture(base, a.out, name, action, a.seconds, a.rate, a.lead)
        t, d, clipped = read_d(p)
        r = analyse(t, d, lo, hi, extra, settle)
        r.update(phase=name, file=p, d_clipped=clipped)
        plot(p.replace(".h5", ".png"), t, d, r,
             f"{name}: {'PASS' if r['pass'] else 'FAIL'}; largest jump {r['max_jump_ma']:.1f} mA, "
             f"{len(r['blanks'])} blank(s), {r['samples_out_of_band']} samples out of band")
        results.append(r)
        return resp

    lifted = False
    try:
        if "ramp" in want:
            run("ramp_up", lambda: call(base, "/wfg/api/laser/current", {"amps": a.ramp_a}),
                min(vc, vr) - 0.05, max(vc, vr) + 0.05)
            run("ramp_down", lambda: call(base, "/wfg/api/laser/current", {"amps": a.centre_a}),
                min(vc, vr) - 0.05, max(vc, vr) + 0.05)
        if "span" in want:
            vs = (a.span_a - dial) / A_PER_V
            run("span_up", lambda: call(base, "/wfg/api/laser/current", {"amps": a.span_a}),
                min(vc, vs) - 0.05, max(vc, vs) + 0.05, settle=vs)
            run("span_down", lambda: call(base, "/wfg/api/laser/current", {"amps": a.centre_a}),
                min(vc, vs) - 0.05, max(vc, vs) + 0.05, settle=vc)
        if "sine" in want:
            amp_v = a.sine_a / A_PER_V
            run("sine", lambda: call(base, "/wfg/api/laser/modulate",
                                     {"amps": a.sine_a, "hz": a.sine_hz}),
                vc - amp_v - 0.05, vc + amp_v + 0.05)
            run("sine_stop", lambda: call(base, "/wfg/api/laser/unmodulate", {}),
                vc - amp_v - 0.05, vc + amp_v + 0.05)
        if "noise_zero" in want or "noise_level" in want:
            code, b = call(base, "/awgnoise/api/build",
                           {"target": "dg1022z:1", "f_lo": a.f_lo, "f_hi": a.f_hi,
                            "oversample": a.oversample, "seed": 1})
            if code != 200:
                raise RuntimeError(f"build failed: {code} {b}")
            built = b
            rms_v = a.rms_ma / 1000.0 / A_PER_V
            half = rms_v / b["rms"]
            step = b["slew_per_s"] * half / b["grid"]["sample_rate_hz"]
            code, r0 = call(base, "/awgnoise/api/laser", {"unblock": True, "why": "laser_range_hold_check"})
            if code != 200:
                raise RuntimeError(f"could not lift the noise block: {code} {r0}")
            lifted = True
            for route in ("zero", "level"):
                if f"noise_{route}" not in want:
                    continue
                code, r1 = call(base, "/awgnoise/api/laser", {"switch": route})
                if code != 200:
                    raise RuntimeError(f"switch {route}: {code} {r1}")
                lo = min(vc, 0.0) - half - 0.05 if route == "zero" else vc - half - 0.05
                hi = max(vc, 0.0) + half + 0.05 if route == "zero" else vc + half + 0.05
                tag = "noise_zero" if route == "zero" else "noise_level"
                run(tag, lambda: call(base, "/awgnoise/api/laser",
                                      {"on": True, "id": b["id"], "rms_v": rms_v}), lo, hi, step)
                run(f"{route}_stop", lambda: call(base, "/awgnoise/api/laser", {"on": False}),
                    lo, hi, step)
    finally:
        call(base, "/wfg/api/laser/unmodulate", {})
        try:
            wait_settled(base)
        except Exception:
            pass
        if lifted:
            call(base, "/awgnoise/api/laser", {"switch": "zero"})
            call(base, "/awgnoise/api/laser", {"block": True})
        fin = laser(base)
        if fin.get("current_a") is not None and abs(fin["current_a"] - a.centre_a) > 0.005:
            call(base, "/wfg/api/laser/current", {"amps": a.centre_a})
            try:
                fin = wait_settled(base)
            except Exception:
                pass
        summary = {"centre_a": a.centre_a, "ramp_a": a.ramp_a, "sine": [a.sine_a, a.sine_hz],
                   "build": (built or {}).get("id"), "phases": results,
                   "all_pass": bool(results) and all(r["pass"] for r in results),
                   "final": {k: fin.get(k) for k in ("current_a", "volts", "output_on",
                                                     "ramping", "range_held", "modulation")}}
        with open(os.path.join(a.out, "range_hold_check.json"), "w") as fh:
            json.dump(summary, fh, indent=1)
    for r in results:
        print(f"{'PASS' if r['pass'] else 'FAIL'} {r['phase']:11s} largest jump {r['max_jump_ma']:7.2f} mA "
              f"(limit {r['jump_limit_v'] * 100:.0f}); D {r['d_min_v']:+.3f}..{r['d_max_v']:+.3f} in "
              f"{r['band_v'][0]:+.2f}..{r['band_v'][1]:+.2f}: {r['samples_out_of_band']} out; "
              f"blanks {len(r['blanks'])}" + ("  (D CLIPPED)" if r["d_clipped"] else "")
              + (f"; settled {r['settled_v']:+.3f} V (want {r['settle_target_v']:+.2f})"
                 if "settled_v" in r else ""))
        for bl in r["blanks"]:
            print(f"      blank at {bl['from_s']:.4f} s, {bl['ms']:.1f} ms, {bl['before_v']:+.2f} -> {bl['after_v']:+.2f} V")
    print("ALL PASS" if summary["all_pass"] else "NOT ALL PASS",
          "| final:", summary["final"]["current_a"], "A, range held", summary["final"]["range_held"])


if __name__ == "__main__":
    main()
