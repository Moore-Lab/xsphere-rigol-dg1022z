# xsphere-rigol-dg1022z

Driver, waveform synthesis and web surface for a **Rigol DG1022Z** arbitrary
waveform generator. On the xsphere rig it is the generator cabled to the
InnoLight Mephisto's pump-current modulation input, replacing the DG822 that
did that job until 2026-11-03.

It is a submodule of [`xsphere-daq`](https://github.com/Moore-Lab/xsphere-daq),
mounted at `/wfg`, and its laser-power view feeds the dashboard's **Laser
power** card.

> **This unit:** `Rigol Technologies,DG1022Z,DG1ZA262302976,03.01.12`,
> `USB0::0x1AB1::**0x0642**::DG1ZA262302976::INSTR`. Note the PID: the DG800
> series is `0x0643`, this family is `0x0642`.

---

## What it does

| | |
|---|---|
| **DC** | &minus;10 to +10 V into High-Z, using the instrument's own DC mode |
| **Sine** | arbitrary amplitude and frequency, up to 20 Vpp into High-Z |
| **Dirac comb** | a sum of sinusoids on a harmonic grid, with Monte-Carlo phases chosen to maximise RMS at full scale |
| **Noise (generator)** | the instrument's own Gaussian noise, set as on the front panel: Ampl or HiLevel (Vpp, mVpp, Vrms, mVrms, dBm with a set load), Offset or LowLevel. Continuous spectrum, ~25 MHz wide, never repeats. A reserved channel refuses it (no hard peak) |
| **Noise (looped buffer)** | band-limited with a brick-wall or Butterworth low-pass, synthesised in the frequency domain. It is a comb: lines at the repeat rate, which by default is 10x cutoff / points (0.244 Hz at 200 Hz) |
| **Laser power** | the same CH1 output commanded in **amps**, slew-limited, behind an enable lock |
| **Reservations** | an envelope the *instrument session* holds on a channel, so no caller — not even the waveform page — can drive it outside |

Every arbitrary waveform is **periodic in the buffer by construction**, so the
wrap is seamless in value and in every derivative — see below.

```bash
pip install -r requirements.txt
python -m rigol_dg1022z.webapp --sim --port 8090      # no hardware
python -m rigol_dg1022z.webapp --port 8090            # discover on USB
```

```python
from rigol_dg1022z import DG1022Z, waveforms as wf

with DG1022Z(simulate=True) as gen:
    gen.set_load(1, "INF")
    comb = wf.dirac_comb(100, 1000, 100, iterations=2000)   # 10 tones
    gen.upload(comb, amplitude_vpp=4.0)
    gen.set_output(1, True)
```

---

## The idea the synthesis rests on

The generator plays the buffer round and round, so whatever is in it is heard
as a periodic signal of period *T = N/f_s*. A sum of sinusoids is seamless
across that wrap **if and only if** every tone completes a whole number of
cycles in the buffer — i.e. every frequency is an integer multiple of the
buffer fundamental *f₀ = 1/T*. When that holds, for

&nbsp;&nbsp;&nbsp;&nbsp;*x(t) = Σ Aₖ sin(2π hₖ f₀ t + φₖ)*&nbsp;&nbsp;with integer *hₖ*

every derivative matches at the join exactly:

&nbsp;&nbsp;&nbsp;&nbsp;*x⁽ⁿ⁾(T) − x⁽ⁿ⁾(0) = 0*&nbsp;&nbsp;for all *n*

because each term advances by a whole number of turns. So **C1 and C2
continuity is not something to optimise towards — it is guaranteed by
construction**, by snapping every requested frequency onto the harmonic grid
and making the buffer exactly one period of the fundamental. The same argument
is why the band-limited noise is built in the frequency domain on integer
bins: it is periodic and smooth at the wrap for free, where a time-domain
filtered random sequence would have a step at the join and a smeared spectrum.

`seam_residuals()` measures the join numerically so the claim is **checked, not
asserted**. It compares the finite differences spanning the wrap with the same
differences in the interior:

* **~1** — the join is indistinguishable from anywhere else; seamless.
* **≫1** — a step (`c0`), a kink in slope (`c1`) or a break in curvature (`c2`).

A sine with a whole number of cycles comes back near 1. The same sine with 7.5
cycles comes back `c0 1.41, c1 246, c2 21378` — note its *value* is continuous
(half a cycle lands back near zero) and only the derivatives give it away.
That is exactly the C0-but-not-C1 case this is all about.

### What the Monte Carlo is for

**Not** continuity — that is already exact. The buffer is normalised so its
peak reaches full scale, so the RMS you actually get out is set entirely by how
well the tones' phases avoid piling up. Minimising crest factor *is* maximising
output power. `comb()` draws random phase sets, normalises each, and keeps the
best RMS.

Measured, 10 equal tones at 100…1000 Hz:

| | crest factor | RMS (normalised) |
|---|---|---|
| all phases zero | 3.397 | 0.294 |
| Monte Carlo, 4000 draws | **1.641** | **0.555** |

**RMS ×1.887** — nearly double the power at the same peak. Zero-phase crest
follows √(2K) as theory predicts (K tones all adding at t=0); good phases hold
it near a single sine's 1.414 even at 50 tones.

---

## Closed-loop verification

CH1 driven, PicoScope 4824A input D measuring, through the DAQ panel's scope
API. `docs/closed-loop-verification.png` is the figure.

| | result |
|---|---|
| **DC, &minus;10…+10 V** | max error **6–8 mV** across runs, fit slope 1.0004 |
| **Sine**, 1–8 Vpp, 100 Hz–20 kHz | RMS within **0.13%**; frequency within **5 ppm** |
| **Dirac comb**, 10 tones ×100 Hz | tones on 100…1000 Hz to **0.004 Hz**; RMS **100.1%** of predicted; crest 1.66 measured vs 1.64 built |
| **Noise**, 2 kHz brick wall | band edge at **2002 Hz**; RMS **100.1%** of predicted; **59 dB** stop-band rejection |

Applied from the web page rather than a script, the comb measured **100.1%** of
what the page predicted.

> **The frequency numbers above are the corrected ones.** The first pass
> reported RMS agreement but checked tone *frequencies* with a ±3 bin (±75 Hz)
> window — wide enough to catch a peak that had moved and call it a match — and
> missed that arbitrary playback was running **1.22× fast**. See *playback rate*
> below. RMS is frequency-blind, so those figures survived the bug unchanged;
> they simply never proved the frequencies were right. The sine's frequency is
> now fitted in the time domain over a long record (≈5 ppm, the generator's
> timebase) rather than read off an FFT peak bin, which with 25–50 Hz bins was
> only ever good to about ±12 Hz.

---

## What the instrument actually does

Measured on firmware 03.01.12. Four of these shaped the driver:

**The arbitrary buffer holds 8192 points.** 8192 uploads cleanly in 0.4 s;
16384 is refused.

**ASCII waveform upload is a trap.** `:SOURce1:DATA VOLATILE,<csv>` works for a
handful of points and **wedges the instrument** at 16384 — it stops answering
entirely and every later command times out. This driver never sends waveform
data as text; it uses the binary block
`:SOURce1:TRACe:DATA:DAC16 VOLATILE,END,#<digits><bytes><payload>` with 14-bit
unsigned codes.

**A VISA device clear recovers a wedged unit** (`DG1022Z.recover()`, and the
page's *Recover* button). Without it the only way back is re-plugging the USB
cable.

**Levels clamp silently.** `:SOURce1:APPLy:DC 1,1,10.1` is accepted with no
error and reads back as 10; a 25 Vpp amplitude becomes 20. So a value out of
range does not announce itself — this driver range-checks *before* sending.

**A function change costs ~0.35 s.** A query sent too soon after `:APPLy:…`
simply times out; `APPLY_SETTLE_S` is that floor and `error()` retries before
concluding anything is wrong.

**For ramps, move the offset, not the function.** `:VOLTage:OFFSet` moves an
already-DC level in **25 ms**; `:APPLy:DC` re-selects the function and costs
**351 ms** — 13.9× slower. With the 0.5 V step cap that is the difference
between holding ~20 V/s and crawling at 1.4 V/s. `set_dc_level()` is the fast
path.

**For playback rate, set the sample rate — `:FREQuency` lies in USER mode.**
In the default `FREQ` arb mode the instrument derives the playback sample rate
from a **fixed 10,000-point buffer**, whatever length was actually uploaded.
One sine cycle commanded at 100 Hz came out at:

| buffer | measured | ratio | implied length |
|---|---|---|---|
| 1024 pts | 976.43 Hz | 9.764 | 9999 |
| 2048 pts | 488.21 Hz | 4.882 | 9999 |
| 4096 pts | 244.11 Hz | 2.441 | 9999 |
| 8192 pts | 122.11 Hz | 1.221 | 10004 |

A constant implied length is the signature. `upload()` therefore selects
`:FUNCtion:ARBitrary:MODE SRATE` and sets
`:FUNCtion:ARBitrary:SRATe = points × repeat_hz`, which removes the assumption:
measured **100.00 Hz at every buffer length**, and the comb's tones land on
100…1000 Hz to within 0.004 Hz. `SRATe` takes 1 µSa/s to **60 MSa/s** and
clamps silently above that, so `upload()` range-checks the implied rate first.

---

## Laser power

The cabling, when it is made, is `DG1022Z CH1 → Mephisto "Current Laser Diode"
MOD IN`, ±10 V at **0.1 A/V**, *added* to the front-panel 10-turn Injection
Current dial. With the dial at 1.000 A:

&nbsp;&nbsp;&nbsp;&nbsp;*I = 1.000 A + 0.1 A/V × V*&nbsp;&nbsp;→&nbsp;&nbsp;
−10 V = 0 A (off), 0 V = 1.0 A, +10 V = 2.0 A (the cap)

Everything the DG822 version established carries over:

* **Zero volts is not off — it is the dial.** An output that *stops* puts MOD
  IN at 0 V, which is the front-panel current. "Laser off" means *output
  enabled, holding −10 V*; `park()` leaves the output **driving**.
* **Current is ramped, never stepped** — the manual's own soft-start exists for
  the diode heatsink's sake. 20 V/s = 2 A/s, no single step above 0.5 V
  (50 mA). The state reports the *achievable* rate (~16 V/s here) when the
  setting exceeds it, rather than claiming the setting.
* **Controls are locked until enabled**; raising needs the unlock, `off()`
  never does.
* **The dial is an assumption, not a reading.** Every current is "commanded
  volts plus a number someone typed". The manual's diagnostics pin 2 reports
  the real injection current at 1 V/A — the only independent check.

> **As of 2026-11-03 the laser is NOT connected**: CH1 goes to PicoScope input
> D. That is what made the closed-loop verification possible, and it is why
> every refusal below could be exercised for real.

---

## Reservations — why the laser page is not the guard

The laser view above is **policy**, and policy only binds the caller that goes
through it. The laser page and the waveform page are two doors into the same
CH1: Apply on the waveform page uploads an arbitrary buffer at up to 20 Vpp,
and with the Mephisto cabled that is 0–2 A of pump current at whatever
frequency was typed, past the enable lock, the slew limit and the guard rails.

So the guard sits **below both of them**, in the instrument session
(`device.py`, with the arithmetic and the wording in `reservation.py`):

```python
gen.reserve(1, owner="the laser's MOD IN", vmin=-10.0, vmax=5.0,
            load="high-z", dc_level=True, on_violation="restore_dc")
```

While that stands, on CH1:

| | |
|---|---|
| `upload()`, `set_sine()`, `set_dc()` outside &minus;10…+5 V | refused, **on or off** |
| `set_load()` to anything but High-Z | refused — the load setting is what turns a level into open-circuit volts |
| any level or shape write while the output drives | refused; the switch-on is the gate |
| `set_output(1, True)` | re-reads the instrument and refuses unless what it finds is inside the envelope |
| `set_dc_level()` | **allowed**, clamped to the envelope — one level, moving monotonically between checked values. This is the ramp |
| a violation found by any `channel_state()` read | `restore_dc` puts the commanded level back and **leaves the output driving** |

Two details that are specific to a laser, not general good practice:

**The floor is always &minus;10 V, whatever ceiling you set.** A guard rail of
1.5 A moves `vmax` to +5 V and the instrument then refuses anything above it —
but `vmin` stays at the hardware minimum, because the reservation clamps, and a
tighter floor would clamp away the *off* level. The operator's floor is
enforced one level up, in `laser.py`; `off()` steps around it deliberately.

**`park()` has an exception for this channel.** Parking normally means output
off, DC 0 V. On MOD IN an output that has *stopped* reads 0 V, which is the
front-panel dial current — so the ordinary park is how the laser comes on. A
channel reserved with `on_violation="restore_dc"` is instead landed on its
envelope floor with the output still driving. Without that exception the
orderly ramp-to-dark on shutdown was undone one call later by the teardown.

### Measured, on the instrument, 2026-11-03

CH1 reserved for &minus;10…+5 V (0–1.5 A at a 1.000 A dial); the witness is
the instrument's own `:APPLy?` readback after each attempt.

```
2. upload(comb, 20 Vpp)   REFUSED   instrument still DC +0.000 V, output ON
3. set_sine(1 kHz, 18 Vpp) REFUSED  instrument still DC +0.000 V, output ON
4. set_dc(+8 V) = 1.8 A    REFUSED  instrument still DC +0.000 V, output ON
5. set_load(50)            REFUSED  instrument still DC +0.000 V, output ON
6. set_dc_level +1/+3/+5 V ALLOWED  landed exactly; +9 V clamped to +5 V
7. a raw :APPL:SIN 18 Vpp forced past the guard, as the front panel would:
   one channel_state() later -> restored to DC -10.000 V, output still ON
8. park() from +3 V        -> DC -10.000 V, output still ON
9. CH2, reserved by nobody -> output OFF
```

Through the web API the same refusals come back **409 Conflict** with the text
above, and setting a 1.5 A guard rail on the laser view moved the instrument
reservation from +10 V to +5 V without anything else being touched.

Ramp rate with the reservation in place: **14.4–15.8 V/s** (1.44–1.58 A/s),
31 ms steps — unchanged from the 13.8–15.1 V/s measured before it, because the
check is arithmetic and adds no round trip.

> **If the process is killed rather than shut down** (task manager, a pulled
> plug), no teardown runs and CH1 keeps holding whatever it held. For a laser
> that is the right failure — it neither jumps to the dial current nor goes
> dark mid-experiment — but closing the window is not how you turn the laser
> off. Use the laser view's **Off**, which ramps to &minus;10 V.

---

## Layout

```
rigol_dg1022z/
├── waveforms.py   synthesis: dc, sine, comb (+Monte Carlo), noise, seam metric
├── device.py      the instrument: VISA, binary upload, the measured quirks,
│                  and the enforcement of channel reservations
├── reservation.py the envelope arithmetic and every refusal's wording
├── laser.py       the same output in amps: conversion, slew, enable lock,
│                  and the reservation it takes out on CH1
├── sim.py         a simulated DG1022Z answering the same SCPI
├── webapp.py      FastAPI: the page, /api/*, and the DAQ mount point
└── static/        the page
tests/             45 tests, hardware-free
docs/              session log and the closed-loop figure
```

Development is tracked in [`docs/session-log.md`](docs/session-log.md).
