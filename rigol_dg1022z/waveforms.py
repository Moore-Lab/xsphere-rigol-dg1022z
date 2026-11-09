"""Waveform synthesis for the DG1022Z's arbitrary buffer.

Everything here is pure numpy: it builds a normalised array in [-1, +1] that
:mod:`rigol_dg1022z.device` scales into 14-bit DAC codes and uploads. Nothing
in this module talks to an instrument, so it is all testable on a laptop.

**The one idea the rest of the module rests on.** The generator plays the
buffer round and round, so whatever is in it is heard as a periodic signal of
period *T* = N/f_s. A sum of sinusoids is seamless across that wrap **if and
only if** every tone completes a whole number of cycles in the buffer — i.e.
every frequency is an integer multiple of the buffer fundamental f0 = 1/T.
When that holds, the join is continuous in value and in *every* derivative, not
just the first two: for x(t) = Σ A_k sin(2π h_k f0 t + φ_k) with integer h_k,

    x^(n)(T) - x^(n)(0) = 0   exactly, for all n

because each term advances by a whole number of turns. So C1 and C2 continuity
is not something to optimise towards — it is something to *guarantee by
construction*, by snapping every requested frequency onto the harmonic grid and
making the buffer exactly one period of the fundamental. :func:`seam_residuals`
then measures the join numerically so the claim is checked rather than
asserted; on a correct build it comes back at the level of float64 rounding.

The same argument is why the band-limited noise in :func:`noise` is synthesised
in the frequency domain on integer bins: it is periodic and smooth at the wrap
for free, where a time-domain noise sequence would have a step at the join and
a smeared spectrum.

The Monte Carlo in :func:`comb` is therefore **not** about continuity. It is
about crest factor: the buffer is normalised so its peak reaches full scale, so
the RMS you actually get out is set by how well the tones' phases avoid piling
up. Random phases are drawn, the best RMS is kept.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Sequence

import numpy as np

#: The DG1022Z's volatile arbitrary buffer, measured on the instrument: 8192
#: points accepted, 16384 refused (and an oversized ASCII upload wedges it).
MAX_POINTS = 8192
MIN_POINTS = 8


@dataclass
class Waveform:
    """A normalised buffer plus everything worth knowing about it.

    ``samples`` is in [-1, +1] and is what gets scaled to DAC codes.
    ``frequency_hz`` is the rate the whole buffer should repeat at — for a comb
    that is the fundamental, not any individual tone.
    """
    samples: np.ndarray
    frequency_hz: float
    kind: str
    detail: dict = field(default_factory=dict)

    @property
    def points(self) -> int:
        return int(self.samples.size)

    @property
    def sample_rate_hz(self) -> float:
        return self.frequency_hz * self.points

    @property
    def rms(self) -> float:
        return float(np.sqrt(np.mean(self.samples ** 2)))

    @property
    def peak(self) -> float:
        return float(np.max(np.abs(self.samples)))

    @property
    def crest_factor(self) -> float:
        """Peak / RMS. 1.414 for a sine; lower is more power at the same peak."""
        r = self.rms
        return float(self.peak / r) if r > 0 else float("inf")

    def to_dict(self, include_samples: bool = False, max_points: int = 1200) -> dict:
        out = {
            "kind": self.kind,
            "points": self.points,
            "frequency_hz": self.frequency_hz,
            "sample_rate_hz": self.sample_rate_hz,
            "rms": self.rms,
            "peak": self.peak,
            "crest_factor": self.crest_factor,
            "seam": seam_residuals(self.samples),
            "seamless": is_seamless(self.samples),
            **self.detail,
        }
        if include_samples:
            step = max(1, self.points // max_points)
            out["samples"] = self.samples[::step].tolist()
            out["sample_step"] = step
        return out


# --------------------------------------------------------------------------
# the seam
# --------------------------------------------------------------------------

#: A seam whose finite differences are no more than this many times the
#: interior's RMS is indistinguishable from the interior, i.e. seamless. The
#: ratio for a smooth signal is ~1, not ~0 — see seam_residuals.
SEAM_OK = 5.0


def seam_residuals(samples: np.ndarray) -> dict:
    """How the buffer's wrap compares with its interior, in 1st-3rd differences.

    The buffer is played in a loop, so the sample after the last is the first.
    The thing to notice is that a *seamless* signal does not have zero
    difference across that join — it has the same ordinary sample-to-sample
    step it has everywhere else. So the test is not "is the jump zero" but "is
    the join statistically like the rest of the waveform".

    Each value is the largest finite difference that spans the wrap, divided by
    the RMS of the same order of difference taken in the interior:

    * **~1** means the join is indistinguishable from anywhere else — seamless.
    * **>>1** means a step (``c0``), a kink in slope (``c1``) or a break in
      curvature (``c2``) that the interior never shows.

    A sine with a whole number of cycles comes back near 1; the same sine with
    7.5 cycles comes back in the hundreds. :data:`SEAM_OK` is the threshold
    used by :func:`is_seamless`.
    """
    x = np.asarray(samples, dtype=np.float64)
    n = x.size
    if n < 12:
        return {"c0": None, "c1": None, "c2": None}

    ring = np.concatenate([x, x[:4]])            # the wrap, made explicit
    out = {}
    for order, name in ((1, "c0"), (2, "c1"), (3, "c2")):
        d = np.diff(ring, n=order)
        # Differences indexed from n-order onwards are the ones that straddle
        # the join; everything before them lies wholly inside the buffer.
        wrap = d[n - order: n]
        interior = d[: n - order]
        scale = float(np.sqrt(np.mean(interior ** 2))) if interior.size else 0.0
        peak = float(np.max(np.abs(wrap))) if wrap.size else 0.0
        if scale <= 0:
            out[name] = 0.0 if peak <= 0 else float("inf")
        else:
            out[name] = float(peak / scale)
    return out


def is_seamless(samples: np.ndarray) -> bool:
    """True when every seam ratio is within :data:`SEAM_OK`."""
    r = seam_residuals(samples)
    vals = [v for v in r.values() if v is not None]
    return bool(vals) and all(v <= SEAM_OK for v in vals)


def _check_points(points: int) -> int:
    n = int(points)
    if not MIN_POINTS <= n <= MAX_POINTS:
        raise ValueError(
            f"the DG1022Z's arbitrary buffer takes {MIN_POINTS}..{MAX_POINTS} "
            f"points (measured on the instrument); {points!r} is outside that")
    return n


def _normalise(x: np.ndarray) -> np.ndarray:
    """Scale to fill [-1, +1] without clipping. A flat buffer stays flat."""
    peak = float(np.max(np.abs(x)))
    return x / peak if peak > 0 else x


# --------------------------------------------------------------------------
# the shapes
# --------------------------------------------------------------------------

def dc(level: float = 0.0, points: int = 64) -> Waveform:
    """A constant buffer. Mostly a test article — use the DC function instead.

    The instrument has a real DC mode (``:SOURce1:APPLy:DC``) which is steadier
    and does not consume the arbitrary buffer; :meth:`device.DG1022Z.set_dc`
    uses that. This exists so "DC" is expressible as a waveform too.
    """
    n = _check_points(points)
    lvl = float(np.clip(level, -1.0, 1.0))
    return Waveform(np.full(n, lvl, dtype=np.float64), 1000.0, "dc",
                    {"level": lvl})


def sine(points: int = 4096, cycles: int = 1, phase_deg: float = 0.0) -> Waveform:
    """One (or *cycles*) whole sine periods in the buffer.

    ``cycles`` is an integer for the reason the module docstring gives: a
    non-integer number of cycles would leave a step at the wrap.
    """
    n = _check_points(points)
    k = int(cycles)
    if k < 1:
        raise ValueError("cycles must be a positive whole number, so the "
                         "buffer ends where it began")
    if k > n // 2:
        raise ValueError(f"{k} cycles in {n} points is past Nyquist "
                         f"(at most {n // 2})")
    t = np.arange(n, dtype=np.float64) / n
    x = np.sin(2 * np.pi * k * t + math.radians(phase_deg))
    return Waveform(_normalise(x), 1000.0, "sine",
                    {"cycles": k, "phase_deg": float(phase_deg)})


def comb(frequencies: Sequence[float], *, points: int = 8192,
         amplitudes: Optional[Sequence[float]] = None,
         iterations: int = 2000, seed: Optional[int] = None,
         fundamental_hz: Optional[float] = None) -> Waveform:
    """A sum of sinusoids — a Dirac comb in frequency — with phases chosen by
    Monte Carlo to maximise RMS at full scale.

    *frequencies* are in hertz. The buffer is made exactly one period of their
    fundamental f0 (their greatest common divisor, or *fundamental_hz* if you
    name it), so each tone lands on an integer harmonic h_k = f_k/f0 and the
    wrap is seamless to machine precision — see the module docstring.

    The Monte Carlo draws *iterations* sets of uniform random phases, normalises
    each candidate so its peak just reaches full scale, and keeps the one with
    the largest RMS. That is the same thing as minimising crest factor: the peak
    is pinned by the DAC, so all the power you can win is won by stopping the
    tones from lining up. A flat-amplitude comb of K tones has crest factor
    sqrt(2K) if every phase is zero (they all add at t=0) and tends towards a
    sine's 1.41 as K grows with good phases.

    Returns the best candidate. ``detail`` carries the harmonic numbers, the
    fundamental, the crest factor and how much the search won over zero phases.
    """
    f = np.asarray([float(v) for v in frequencies], dtype=np.float64)
    if f.size == 0:
        raise ValueError("a comb needs at least one frequency")
    if np.any(f <= 0) or not np.all(np.isfinite(f)):
        raise ValueError("every comb frequency must be finite and positive")
    n = _check_points(points)

    amps = (np.ones(f.size) if amplitudes is None
            else np.asarray([float(a) for a in amplitudes], dtype=np.float64))
    if amps.size != f.size:
        raise ValueError(f"{amps.size} amplitudes for {f.size} frequencies")
    if np.any(amps < 0):
        raise ValueError("amplitudes are magnitudes: they cannot be negative")

    f0 = float(fundamental_hz) if fundamental_hz else _gcd_hz(f)
    if f0 <= 0:
        raise ValueError("could not find a fundamental for those frequencies")

    harmonics = np.round(f / f0).astype(np.int64)
    snapped = harmonics * f0
    drift = float(np.max(np.abs(snapped - f))) if f.size else 0.0
    if np.any(harmonics < 1):
        raise ValueError("every tone must be at least the fundamental")
    if np.any(harmonics > n // 2):
        top = int(harmonics.max())
        raise ValueError(
            f"the highest tone is harmonic {top} of {f0:g} Hz, which needs more "
            f"than {n} points to represent (Nyquist allows {n // 2}). Raise the "
            f"points, raise the fundamental, or lower the top frequency.")

    t = np.arange(n, dtype=np.float64) / n          # one period, in turns
    # (K, N) basis: each row is one tone's argument. Built once; the search
    # only re-rolls phases, which is a (K,1) add -- that is what makes a few
    # thousand iterations cheap.
    arg = 2 * np.pi * np.outer(harmonics.astype(np.float64), t)
    weights = amps[:, None]

    rng = np.random.default_rng(seed)
    best_rms, best = -1.0, None
    best_phases = None

    # The all-zero-phase case, for the "what did the search buy?" number.
    zero = _normalise((weights * np.sin(arg)).sum(axis=0))
    zero_rms = float(np.sqrt(np.mean(zero ** 2)))

    iters = max(1, int(iterations))
    for _ in range(iters):
        ph = rng.uniform(0.0, 2 * np.pi, size=(f.size, 1))
        x = (weights * np.sin(arg + ph)).sum(axis=0)
        peak = float(np.max(np.abs(x)))
        if peak <= 0:
            continue
        x = x / peak
        r = float(np.sqrt(np.mean(x ** 2)))
        if r > best_rms:
            best_rms, best, best_phases = r, x, ph[:, 0].copy()

    if best is None:                                 # every draw was degenerate
        best, best_rms, best_phases = zero, zero_rms, np.zeros(f.size)

    return Waveform(best, f0, "comb", {
        "frequencies_hz": snapped.tolist(),
        "requested_hz": f.tolist(),
        "harmonics": harmonics.tolist(),
        "amplitudes": amps.tolist(),
        "fundamental_hz": f0,
        "tones": int(f.size),
        "iterations": iters,
        "seed": seed,
        "phases_rad": best_phases.tolist(),
        "snap_drift_hz": drift,
        "rms_zero_phase": zero_rms,
        "rms_gain_vs_zero_phase": (best_rms / zero_rms) if zero_rms > 0 else None,
        "crest_zero_phase": (1.0 / zero_rms) if zero_rms > 0 else None,
    })


def dirac_comb(start_hz: float, stop_hz: float, spacing_hz: float, **kw) -> Waveform:
    """A comb of evenly spaced tones — the usual way to ask for one.

    ``dirac_comb(100, 1000, 100)`` is ten equal tones at 100, 200, ... 1000 Hz,
    whose fundamental is the 100 Hz spacing.
    """
    if spacing_hz <= 0:
        raise ValueError("spacing must be positive")
    if stop_hz < start_hz:
        raise ValueError("stop must not be below start")
    n_tones = int(math.floor((stop_hz - start_hz) / spacing_hz + 1e-9)) + 1
    freqs = [start_hz + i * spacing_hz for i in range(n_tones)]
    if len(freqs) > 512:
        raise ValueError(f"{len(freqs)} tones is more than this builds at once "
                         f"(512); widen the spacing or narrow the span")
    return comb(freqs, **kw)


#: With no repeat rate given, noise plays its buffer at this many times the
#: cutoff. The repeat rate is also the spacing of the noise's frequency lines,
#: so the slower the repeat, the whiter it looks: at 10x and 8192 points a
#: 200 Hz cutoff gets 819 lines 0.244 Hz apart (finer than the 0.305 Hz bins of
#: a 2^15-point ASD at 10 kHz) and repeats every 4.1 s. Going slower still puts
#: the sample rate close to the band, and the DAC's sample-and-hold copies of
#: the band (at the sample rate +/- the cutoff) grow: at 10x the strongest
#: copy is ~19 dB below the band's top line.
NOISE_OVERSAMPLE = 10.0


def noise_repeat_hz(cutoff_hz: float, points: int = MAX_POINTS) -> float:
    """The default repeat rate (= line spacing) for noise up to *cutoff_hz*."""
    return NOISE_OVERSAMPLE * float(cutoff_hz) / int(points)


def noise(cutoff_hz: float, *, points: int = 8192,
          fundamental_hz: Optional[float] = None,
          seed: Optional[int] = None, order: int = 0) -> Waveform:
    """White noise, low-pass limited, periodic in the buffer by construction.

    Synthesised in the frequency domain: every bin from 1 up to the cutoff gets
    unit magnitude and a uniform random phase, everything above gets zero, and
    the inverse FFT is real and exactly periodic. Doing it this way (rather than
    filtering a time-domain random sequence) is what keeps the wrap seamless —
    a filtered random sequence has no reason to end where it began, and the step
    at the join would put a broadband click into every repeat, right across the
    band the cutoff was supposed to clear.

    ``cutoff_hz`` is relative to the *played* signal: the buffer repeats at
    ``fundamental_hz``, so bin k is k x fundamental_hz and the cutoff falls at
    bin ``cutoff_hz / fundamental_hz``.

    **The repeat rate is the line spacing.** A looped buffer can only hold
    lines at whole multiples of its repeat rate, so "noise" up to 200 Hz at a
    100 Hz repeat is exactly two sines (100 and 200 Hz). Leave
    ``fundamental_hz`` unset and it is chosen for you
    (:func:`noise_repeat_hz`: the sample rate at :data:`NOISE_OVERSAMPLE` x the
    cutoff), which gives hundreds of lines and a multi-second period.

    ``order`` 0 is a brick wall (bins above the cutoff are simply zero). A
    positive order instead rolls off as a Butterworth magnitude of that order,
    which is gentler in time and rings less.
    """
    n = _check_points(points)
    if cutoff_hz <= 0:
        raise ValueError("the cutoff must be positive")
    auto = not fundamental_hz
    f0 = noise_repeat_hz(cutoff_hz, n) if auto else float(fundamental_hz)
    if f0 <= 0:
        raise ValueError("the repeat frequency must be positive")

    n_bins = n // 2 + 1
    k = np.arange(n_bins, dtype=np.float64)
    bin_hz = k * f0
    k_cut = cutoff_hz / f0
    if k_cut < 1:
        raise ValueError(
            f"a {cutoff_hz:g} Hz cutoff is below the {f0:g} Hz repeat rate, so "
            f"no bin survives it. Lower the repeat rate or raise the cutoff.")
    nyquist_hz = (n // 2) * f0

    mag = np.zeros(n_bins, dtype=np.float64)
    if order <= 0:
        mag[(k >= 1) & (k <= k_cut)] = 1.0
        shape = "brick wall"
    else:
        with np.errstate(over="ignore"):
            mag = 1.0 / np.sqrt(1.0 + (k / max(k_cut, 1e-12)) ** (2 * int(order)))
        mag[0] = 0.0                                  # no DC
        shape = f"Butterworth order {int(order)}"

    rng = np.random.default_rng(seed)
    phase = rng.uniform(0.0, 2 * np.pi, size=n_bins)
    spec = mag * np.exp(1j * phase)
    spec[0] = 0.0                                     # no DC offset
    if n % 2 == 0:
        spec[-1] = spec[-1].real                      # Nyquist bin must be real
    x = np.fft.irfft(spec, n=n)

    kept = int(np.count_nonzero(mag > 1e-6))
    rate = f0 * n
    # The DAC holds each point for 1/rate, so every line f also appears at
    # rate - f (and rate + f, ...), weaker by sinc((rate - f)/rate)/sinc(f/rate).
    # The top of the band is the worst case.
    f_top = min(float(cutoff_hz), nyquist_hz)
    x_top = f_top / rate
    image_db = (20 * math.log10(abs(np.sinc(1 - x_top) / np.sinc(x_top)))
                if 0 < x_top < 1 else None)
    return Waveform(_normalise(x), f0, "noise", {
        "cutoff_hz": float(cutoff_hz),
        "cutoff_bin": float(k_cut),
        "bins_kept": kept,
        "nyquist_hz": nyquist_hz,
        "shape": shape,
        "order": int(order),
        "seed": seed,
        "fundamental_hz": f0,
        "line_spacing_hz": f0,
        "period_s": 1.0 / f0,
        "repeat_auto": auto,
        "sample_rate_hz": rate,
        "image_db": image_db,
    })


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _gcd_hz(f: np.ndarray, resolution_hz: float = 1e-3) -> float:
    """Greatest common divisor of a set of frequencies, to a resolution.

    Frequencies are floats, so an exact integer gcd is not available; they are
    quantised to *resolution_hz* first. That quantisation is the only place the
    harmonic grid can drift from what was asked, and :func:`comb` reports the
    drift as ``snap_drift_hz`` rather than hiding it.
    """
    q = np.maximum(1, np.round(np.asarray(f) / resolution_hz).astype(np.int64))
    g = int(q[0])
    for v in q[1:]:
        g = math.gcd(g, int(v))
    return g * resolution_hz


def spectrum(samples: np.ndarray, fundamental_hz: float) -> dict:
    """One-sided amplitude spectrum of a buffer, for plotting and for checking.

    Bin k is k x *fundamental_hz*, because the buffer is one period of it.
    """
    x = np.asarray(samples, dtype=np.float64)
    n = x.size
    mag = np.abs(np.fft.rfft(x)) * 2.0 / n
    freqs = np.arange(mag.size, dtype=np.float64) * float(fundamental_hz)
    return {"frequencies_hz": freqs.tolist(), "amplitude": mag.tolist()}
