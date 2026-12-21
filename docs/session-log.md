# xsphere-rigol-dg1022z — Development Session Log

Running, chronological record of development for **this repo only**
(`xsphere-rigol-dg1022z`, the Rigol DG1022Z). It is a git submodule of
`xsphere-daq`; changes to the parent's panel, shell, dashboard or launcher are
logged in *that* repo's `docs/session-log.md` — write to the log of the repo
you're modifying.

Scope of this log: the `rigol_dg1022z` package (waveform synthesis, driver,
laser-power view, simulator, web page), the tests, and this repo's docs.

Newest entries first. Keep entries short and factual; convert relative dates to
absolute. See the [README](../README.md) for the operating manual.

---

## 2026-12-04 12:18 — The range hold FAILED on the scope: it clamps CH1 and drives MOD IN to −13 V; undone, off by default

**Run.**
- Panel restarted by AI control 12:16 onto the hold code. Lucas re-enabled the card; AI control gave the go at 12:17; no sphere in the trap.
- I set 0.5 A (the ramp from 0 V held the range at −2.5 V) and D at ±20 V, then ran `laser_range_hold_check.py`.
- Files: `D:\xsphere-data\awg\holdcheck_20261204_1218\`.

**Per phase.**
| phase | result |
|---|---|
| ramp_up / ramp_down to 0.9 A | "PASS" with no blanks, but D stopped at **−1.94 V**, not −1.0 V: clamped. The check did not test the settle on this phase. |
| span_up to 2.0 A | **FAIL**: settled at −1.99 V against +10 V. The laser view believed it had reached 2.0 A. |
| span_down | settled at −4.99 V. |
| sine start | **FAIL**: the live sine read back centred at −2.0 V (clamped) and was put back to DC −5 V. Meanwhile D sat at **−12.5…−13.3 V for 257 ms**, then 0 V for 50 ms. |
| sine stop | PASS. |
| noise, 0 V route | "PASS" with no blanks, but its walk to 0 V stopped at −1.94 V too: clamped. |
| noise, level route | **FAIL**: D at **−12.5…−13.3 V for 268 ms**, then **0 V (the 1.0 A dial) for ~400 ms**, then −5 V. |

**Reading.** A held range only spans its own levels; for the one picked at −2.5 V that is about −10…−1.94 V. Writes outside it are clamped silently, and the readback shows the clamped value only for some shapes. Function changes under a hold produce excursions beyond ±10 V. So the range hold is no fix for MOD IN.

**Undone.**
- 12:20:28: `:SOUR1:VOLT:RANG:AUTO ON`, sent from a separate pyvisa session as one write (no query, so no reply could cross the panel's I/O).
- Then 0.5 → 0.85 A recorded on D: it settled at −1.502 V, so auto range is back. It also showed one 23 ms blank at about −2 V: auto range's old behaviour.
- D off. The noise block is on and the route is back to 0 V. The running panel's `range_held` flag still reads True (stale); it gates only noise, which stays blocked.

**Code.** `laser.RANGE_HOLD_AUTO = False`: the laser view never holds, and bring-up puts a held range back to auto. The tests turn it on to exercise the walk. 106 pass, including a new test that by default it never holds and undoes a hold found at bring-up.

**What is left for z noise** (to put to Lucas):
- **a)** Characterise the ranges with MOD IN unplugged (`release`, a dummy load or just the scope): which hold, picked how (for example at a large amplitude), spans ±10 V without clamping, and whether its switches are clean. Then decide.
- **b)** Another generator for MOD IN. The DG822's ranges are unmeasured, and it needs a cabling change.
- **c)** Keep the plain z sweeps (the live sine), which worked. Their amplitude walk probably blanks once at the start of each sweep; worth one scope look.

## 2026-12-04 12:09 — The range hold: built and sim-tested, not live

**Why.** Lucas, to AI control: "Yes, set up z". The question was whether to implement the range hold and restart for z noise.

**Driver.**
- `set_range_hold(hold, channel)`: writes `:SOUR<n>:VOLT:RANG:AUTO OFF|ON`, checks errors, and reads back.
- `range_held(channel)`: True if held, False if auto, None if unknown.
- The simulator models the command and its query; it does not model the blanks.
- `start_arb_live(..., anywhere=)` / `stop_arb_live(..., anywhere=)` may switch away from 0 V only with the range held.

**Laser.**
- `RANGE_HOLD_V = 2.5`. The range is held when the level is surely on the wide range:
  - at bring-up if the laser sits at |V| ≥ 2.5 (the shutdown parks it at −10 V);
  - else the first time the worker's DC ramp or offset walk passes it;
  - a hold already on at bring-up is trusted (only this code sets it, and only out there).
- `release()` still writes nothing (the existing test), so the range stays as it is; reclaim adopts the hold.
- `modulate_noise` refuses until the range is held.
- `set_noise_switch(at_zero)`: the route. True (the default) is in and out at 0 V on MOD IN; False is at the laser's level, which needs the hold.
- The DC ramp and offset walk now land exactly on the target, instead of stopping up to 100 µV short at the "arrived" tolerance.
- `state()` adds `range_held`, `modulation.switch_at_zero`, and a note while it is not held.

**Tests.** 105 passed, including 7 new range-hold tests:
- set and read back;
- bring-up at −10 V holds;
- bring-up trusts an existing hold;
- from 0 V the hold comes only once past 2.5 V;
- noise needs the hold;
- release / reclaim;
- the level route needs the hold and never visits 0 V.

**Check tool.** `tools/laser_range_hold_check.py` runs these phases at a dark 0.5 A centre (D on), each with a capture and a PASS test:
- ramp across −2 V (to 0.9 A and back);
- span to 2.0 A and back, which must settle within 0.1 V;
- the laser card's sine start/stop;
- noise by the 0 V route and by the level route, start/stop.

PASS means: no jump beyond 0.5 V + the waveform's own step + 50 mV, nothing out of band, and no ≥ 5 ms stretch at 0 V entered from beyond 0.5 V.
- The detector finds all six blanks of the 03:32 recording.
- On the simulated panel it ran end to end and left the block on, the route at zero and the laser at 0.5 A.

**Not live.** It needs AI control's restart, on Lucas's word, once his droplet is done. Then the check.

## 2026-12-04 03:32 — The 0 V version FAILED too: the blanks are the output range relay, in DC ramps as well

- **Run.** On the rig panel after the 03:27 restart, per Lucas via AI control (~03:31): "Coordinate with the DAQ panel to test the laser mod with noise … Try to keep things within a safe limit".
  - Settings: centre 0.5 A, 7–198 Hz at 20 kSa/s, 20 mA rms.
  - Files: `D:\xsphere-data\awg\scopecheck_20261204_0333_0V\`.
  - Restored at 03:33:02: laser 0.85 A, D off, block back on.
- **The blanks** (D at 0.000 V, 23–43 ms each; `blanks.py` in the scratchpad finds them):
  - DC ramp −5 → 0: from −2.35 V.
  - USER offset walk 0 → −5: from −1.90 V, came back at −3.74 V.
  - Amplitude walk-up at −5 V.
  - Amplitude walk-down at −5 V.
  - USER offset walk −5 → 0: from −2.53 V.
  - DC ramp 0 → −5: from −1.93 V, then an **undershoot to ≤ −10 V (D clipped) for ~20 ms** before the ramp went on.
- **The 02:04 blanks re-read with this.** Both sat at −5 V at the amplitude change: the walk-down to 0.01 Vpp at stop (19 ms after the command) and the walk-up at start. So they were most likely the amplitude range relay, not the function switch.
- **Cause.** The auto-ranging output relay:
  - it switches as |offset| crosses about 2 V (with hysteresis), and as the amplitude crosses some value in 0.01–0.6 Vpp;
  - during the switch the output reads 0 V.
- **It is not specific to noise.** The laser card's DC ramps do it too. Every ramp across ±2 V on MOD IN (≈0.8 A and ≈1.2 A on a 1.0 A dial) blanks the laser to the dial current for ~40 ms, sometimes with an undershoot. That includes AI control's 0.85 ↔ 2.0 A drive ramps and the panel's park.
  - The November "landing exactly" ramp numbers could not show it.
  - `live_sine_scope_check.py` was dry-run only; I had wrongly called the DC↔sine switch "measured in November".
- **The fix to measure:** `[:SOURce<n>]:VOLTage:RANGe:AUTO {OFF|ON}` (DG1000Z programming guide p. 2-186). OFF holds the range, so "the possible transient amplitude variation of the output signal when the attenuator range is changed … can be eliminated", at some cost in accuracy, resolution and fidelity.
  - The range is held wherever it is when set, so it must be held on the range that covers ±10 V; selecting that without moving the output is the open question.
  - No route in the panel sends it, so it needs code and a restart, and Lucas said no restarts tonight. For the morning: add range hold to the driver and the laser bring-up, then measure ramps, sine and noise at a dark centre.
- **Laser noise stays blocked.** `LIVE_NOISE_BLOCKED` and the `ARB_SWITCH_V` comment now say this; it takes effect at the next restart. Tests: 17 pass.

## 2026-12-04 03:16 — Live noise, 0 V-switch version: in and out only where a blank is no step

**Why.** After the 02:04 check, Lucas: "yes, build the 0 V switch version".

**Driver.**
- `ARB_SWITCH_V = 0.0` and `ARB_SWITCH_TOL_V = 5 mV` (with the measurement in the comment).
- `start_arb_live` refuses a channel whose DC is not at 0 V. Its route is unchanged: through a sine at the start amplitude, then into the buffer.
- `stop_arb_live` is its own method now. It refuses a buffer not centred on 0 V ("walk the offset there first"), then does `stop_sine_live`'s return.
- New `set_arb_offset_live(volts)`: moves a driving buffer's centre by ≤ `live_step_v` a write, with the swing about the new centre checked against the envelope. It keeps `dc_last` with it, so a watchdog restore lands at the present level.

**Laser worker.**
- Start: DC ramp to 0 V → `start_arb_live` there → offset walked to the level in USER (only at the start amplitude) → amplitude walked up.
- Stop, off, park, a new buffer: amplitude down → offset walked to 0 V → `stop_arb_live` → DC ramp to the target.
- `modulate_noise` refuses if 0 V (the dial) is outside the rails.
- The block is now per instance:
  - `LaserPower.noise_block` / `set_noise_block(reason | None)`, defaulting to `LIVE_NOISE_BLOCKED`, whose text now says the 0 V version is built but unmeasured;
  - `state().modulation` gains `switch_v`.
- The laser passes through the dial current (1.0 A today) on every start and stop.

**Tests.**
- `test_live_noise.py` (17):
  - the switch only at 0 V;
  - the offset walk bounded and inside the envelope;
  - every laser walk switches with the offset at 0 V on both sides, including off;
  - rails without 0 V refuse;
  - lifting the block writes nothing.
- Suite 98 passed before the last text change.

**Scope check tool.**
- It lifts the block for its own run (`/awgnoise/api/laser {unblock}`) and always puts it back.
- Its band runs from min(level, 0) to max(level, 0).
- PASS needs no jump beyond 0.5 V plus the buffer's step plus 50 mV, which a blank away from 0 V would break, and nothing out of band.
- Ran end to end on the simulated panel: unblocked, played, stopped, blocked again, laser back at 0.5 A DC. Its FAIL there is the simulated scope's synthetic D.

**Still to do on hardware.** Panel restart, then the check at a 0.5 A centre; the laser goes to 1.0 A during each switch.

## 2026-12-04 02:04 — The live-noise scope check FAILED: the arbitrary switch blanks CH1 for 43 ms

- **Run.** Lucas's word ("go ahead with the dark check"); AI control had paused its driver.
  - `tools/live_noise_scope_check.py` on the rig panel, laser at 0.5 A (−5 V on MOD IN).
  - 7–198 Hz at 20 kSa/s, 20 mA rms. D at ±10 V, 500 kS/s.
  - Files: `D:\xsphere-data\awg\scopecheck_20261204_0205\` (h5, png, json).
- **Start.** At the switch from the 0.01 Vpp live sine into the buffer (FUNC USER / ARB MODE SRATE), D sat at **0.000 V for 43.3 ms**, then came back with the noise.
- **Stop.** At the switch from the buffer back to DC (`:APPL:DC`, about 19 ms after the command), D again sat at **0.000 V for 43.3 ms**, then −5.000 V DC.
- 0 V on MOD IN is the dial current: the laser stepped 0.5 → 1.0 A for 43 ms each time.
  - A blanked output, not a level slip: flat at 0 V, the same length both ways.
  - The November DC ↔ sine switch is clean; entering and leaving the arbitrary function is not, on firmware 03.01.12.
- **The noise itself was right.**
  - Steady rms on D 200.5 mV against 200 asked (×1.002); mean −4.991 V.
  - The amplitude writes in USER mode showed no excursion.
- **Blocked.** `laser.LIVE_NOISE_BLOCKED` (the reason, with the numbers) makes `modulate_noise` refuse, and `state().modulation.noise_blocked` carries it. Stopping stays open. The tests lift it with monkeypatch to keep testing the walk.
- **A way that may work.** Do every arbitrary switch at 0 V on MOD IN, where a blank changes nothing:
  - walk the level to 0 V (the dial current) on DC;
  - switch in there;
  - walk `:VOLT:OFFS` in USER mode to the level asked;
  - walk the amplitude up; and back out the same way.
  - Costs and unknowns: the laser passes through the dial current (1.0 A today), slowly. Whether an offset walk in USER mode is clean has to be measured, at a level where the laser is lit, with no sphere.
  - Lucas's call.

## 2026-12-04 (night) — Live noise: a buffer on the laser without passing through the dial

**Why.** Lucas wants band-limited noise on the laser's MOD IN (the trap's z drive). The parent's /awgnoise page could upload only to a channel whose output is off, and CH1 never is (a stopped MOD IN is the dial current). His words: "start developing the laser driver version".

**Driver (`device.py`).**
- `start_arb_live(samples, sample_rate_hz, amplitude_vpp, channel, info)`: a DRIVING DC channel → the buffer centred on that same level.
  - It goes DC → a live sine at the start amplitude (the switch measured in November) → DAC16 upload → `FUNC USER` → SRATE mode and rate → `VOLT`/`OFFS` written explicitly → read back.
  - Anything other than the buffer at the asked levels goes back to DC at the centre.
  - Why through the sine: Rigol doesn't say what the upload or the function change does to a driving channel, or which amplitude a DC channel hands on. Holding the small sine's amplitude first means whichever command switches it, it plays at that amplitude.
  - The start amplitude must be ≤ `live_step_v`, not 2× as for the sine: the sine's phase and the buffer's sample at the switch can sit on opposite sides.
- `set_arb_amplitude_live`: shares `_set_amplitude_live` with the sine. Each refuses the other's shape.
- `stop_arb_live = stop_sine_live`: `:APPLy?` gives the centre and the amplitude for both shapes. It now also clears `loaded`.

**Laser (`laser.py`).**
- `modulate_noise(samples, rate, amplitude_a, top_hz, info)`: noise as a third shape (USER) in the ONE ramp worker.
  - Walk-in at `MOD_START_VPP`, then the amplitude walked ≤ `MAX_STEP_V` of peak a write.
  - unmodulate, off, park and a level change wind it down to DC first, as for the sine.
  - A new buffer (a new seq) winds the old one down to DC and starts the new one.
- Gates: the noise needs the controls enabled; a sine and noise exclude each other; the band top must be ≤ `MAX_MOD_HZ`; the trough and peak must sit inside the rails and 0..2 A.
- Bring-up adopts a USER channel inside the envelope (no frequency needed) without writing anything, and the next command winds it down.
- `state()` adds `modulation.kind` ("sine" or "noise") and `modulation.noise` (peak, rms, band, build). Notes say "playing noise …".
- **Bug found and fixed, in the sine too.** The target Vpp was not rounded, but the worker's writes are rounded to 6 places. A non-round amplitude never "arrived", so the worker rewrote it every 20 ms for ever. `modulate` and `modulate_noise` now round the target.

**Tests.** `tests/test_live_noise.py` (12): every write is bounded and the output never stops, using the simulator's per-write trace with the sine and the buffer both counted as swings. The suite is 93 passed.

**On the scope (not run yet).**
- `tools/live_noise_scope_check.py` is the twin of the sine's check: capture D through start and stop, report the largest jump against the buffer's own held-sample step, and the band and steady rms. Defaults: 0.5 A dark centre, 5-200 Hz, 20 mA rms, ×100 oversample.
- It ran end to end against a simulated panel; the simulated scope's D is synthetic, so the numbers there mean nothing.
- **Run it at a dark centre, on Lucas's word, before any noise on a lit laser.**

## 2026-11-17 (night) — The page drives CH2 too

Lucas: "in the dg1022 tab I only see ch 1". The page was written for the laser and always sent `channel: 1`.
CH2 now drives the tip-tilt mirror's Z input (the parent's `xsphere_daq/tiptilt.py`).
- The header has a **CH1 / CH2** switch, and a line with both channels' state (`CH1: DC 0.00 V, ON · CH2: ...`).
- Apply, Output and the reservation hints act on the selected channel. The laser banners stay on CH1.
- No server change: every route already took `channel`. The page is served from disk, so a reload brings it.
- Checked on the simulator: DC +1.5 V applied to CH2, its output toggled, and CH1 left as it was.

---

## 2026-11-06 (13:35) — Release CH1 from the laser, and take it back

**Why.** Lucas, testing the generator's noise into an SRS and a scope with MOD IN unplugged, hit the reservation's
refusal ("no bounded peak") and asked for a button to release it.

**Laser view.**
- `LaserPower.release()` lifts the CH1 reservation and stops driving CH1. It writes nothing, so the output stays as
  it is.
  - The controls lock.
  - Every command (enable, current, modulate, off) is refused with `RELEASED_TEXT`.
  - Refused while a ramp or a sine wind-down is running.
- `park()` does nothing while released. Teardown's last-resort `restore_dc(-10 V)` would otherwise land on whatever
  is plugged into CH1 now.
- `set_limits_amps` doesn't re-reserve; it only did so when `_reserved` was set.
- `reclaim()` re-runs the bring-up (`prepare(target_v=0.0)`): DC inside the envelope is adopted as it is; anything
  else becomes DC 0 V with the output ON, then reserved. Controls come back locked.
- A panel restart takes CH1 back too, as bring-up always has.
- `state()` gains `released` and `released_at`, plus a note saying so.

**Routes and page.**
- `POST /api/laser/release` and `POST /api/laser/reserve`.
- `/api/state` gains `laser_view {released, released_at}`, from flags only, with no instrument reads.
- The page's CH1 banner has **Release CH1**. Released, an orange banner says nothing guards MOD IN, with **Reserve
  CH1 for the laser**. Both ask for confirmation first.
- Banners are rewritten only when their text changes, so the 2 s refresh doesn't swallow a click.
- Like the page's other routes, these are not gated by the operator key.

**Tests:** 5 new (release moves nothing; commands refused; no park; reclaim claims at 0 V and re-reserves; the
routes). 81 pass. Checked on the simulated panel: release → generator noise 0.2 Vpp on 0.4 V applied on CH1 → the
dashboard card reads "CH1 released to the /wfg page" with its controls off → reserve → DC 0 V, reserved.

**Live after a panel restart.** The panel running since 13:22 has the noise code but not this.

## 2026-11-06 (13:20) — The Noise tab drives the generator's own Gaussian noise

**Why.** Lucas: the oscillator they want to excite may be narrower than 1 Hz, so a comb (the looped buffer, lines
0.244 Hz apart at best in 8192 points) can miss it. He has an SRS to band-limit, and asked for the Noise field to be
the generator's Gaussian noise, set the same way as on the front panel.

**Driver.**
- `DG1022Z.set_noise(amplitude=5.0, offset_v=0.0, unit="VPP"|"VRMS"|"DBM", channel)`, using `:APPL:NOIS`. The
  defaults are the front panel's (5 Vpp, 0 V).
  - Vrms and dBm are converted by the instrument; the unit goes back to Vpp afterwards, because every other read and
    the reservation watchdog take `:APPLy?` amplitudes as Vpp.
  - Returns what took in both units, and `clamped` if the instrument cut it.
  - dBm is refused at High-Z, as on the front panel.
  - Range-checked before sending, and nothing reaches the instrument on a refusal.
- `set_noise_levels(high, low)`: the HiLevel/LowLevel way in.
- A reserved channel refuses noise, on or off, as before: it has no bounded peak.
- Simulator: `:VOLT:UNIT`, `:APPL:NOIS`, unit conversions. Its noise Vpp/Vrms ratio (6.6) is an assumption: Rigol
  does not document it.

**Page and routes.**
- `kind: "noise"` is now the generator's noise, with front-panel fields: Ampl|HiLevel and Offset|LowLevel softkeys
  and the same units. Pressing the other softkey shows the same signal in the other terms where no Vrms/dBm
  conversion is needed.
  - Preview draws a Gaussian illustration and says the spectrum is continuous to ~25 MHz. 25 MHz is assumed: Rigol
    lists 30 and 60 MHz for the DG1032Z and DG1062Z.
  - Apply uploads nothing.
- The looped buffer moved to `kind: "bandnoise"`, under Source in the same tab.
- `webapp.noise_request` maps the front-panel pairs. Ampl in Vrms or dBm paired with LowLevel is refused: the offset
  would need the instrument's conversion.
- `state()` carries `generator_noise: true`. The page is served from disk, so a reload on a panel started earlier
  gets this page against old server code, which would read "noise" as a looped buffer. The page sees the flag
  missing and refuses (preview and apply both say "restart the panel").

**Tests:** 8 new; 76 pass. Checked on the simulated panel: the tab, both softkeys, the source switch, the old-server
refusal, and the CH1 refusal under the laser's reservation.

**Open: CH1.** The page drives CH1 only, and the laser's reservation holds CH1 while the panel's laser view is up,
so Apply on generator noise is refused there. Options for Lucas: let noise through when offset ± Vpp/2 fits the
envelope (Rigol's digital noise is probably bounded by its Vpp setting; to be measured on input D first), or a way
to hand CH1 from the laser view to the page. Neither is built.

## 2026-11-06 (11:50) — Noise is noise: the line spacing follows the cutoff

**Why.** Lucas, on the page's Noise builder at a 200 Hz cutoff: "looks like a few sines in a superposition". It was
exactly two. The buffer loops, so it can only hold lines at whole multiples of its repeat rate, and Repeat defaulted
to 100 Hz: lines at 100 and 200 Hz, nothing else.

**Fix.**
- `waveforms.noise(fundamental_hz=None)` now picks the repeat rate itself: `noise_repeat_hz` = `NOISE_OVERSAMPLE`
  (10) x cutoff / points, so the sample rate is 10x the cutoff. At 200 Hz and 8192 points that gives 819 equal lines
  0.244 Hz apart, a 4.10 s period and a 2.000 kSa/s sample rate. The lines are finer than the 0.305 Hz bins of a
  2^15-point ASD at 10 kHz, so the ASD reads flat. Crest factor ~3.4-3.9 (near Gaussian).
- The cost of a slow repeat is the DAC's sample-and-hold copy of the band at rate ± cutoff (1.8-2.2 kHz here, inside
  MOD IN's 5 kHz), ~19 dB below the top line. `detail` reports it as `image_db`, along with `line_spacing_hz`,
  `period_s`, `sample_rate_hz` and `repeat_auto`. A Repeat of 0.49 Hz puts it at 3.8-4.2 kHz and ~26 dB down.
- An explicit `fundamental_hz` is still obeyed.
- `webapp`: a missing or blank `fundamental_hz` means auto. `/api/apply` plays noise at its own repeat whatever
  `frequency_hz` says, because any other rate moves the cutoff.
- Page: choosing Noise, or changing the cutoff or the points, sets Repeat from the cutoff; a typed Repeat wins until
  then. The note under Repeat and the facts say lines, spacing and period. `fmtHz` keeps 3 digits below 10 Hz.

**Tests:** two new (`test_noise_without_a_repeat_rate_is_many_lines_not_a_few_sines`, and the routes). 68 pass.
Checked on the simulated panel (port 8040).

**Live already for previews.** The running panel serves the page from disk, so a reload shows the fix; a preview-only
build on it gave 819 lines. Applying to CH1 is still refused while the laser's reservation is driving. Playing it on
MOD IN without the output-off dip would need a live DC → arb handover like the sine's. Not built.

## 2026-11-05 — A live sine on the laser: DC to sine without the output stopping

**Why.** Lucas asked for the generator's own sine on MOD IN. The reservation let a driving channel change shape only
with its output OFF, and for MOD IN a stopped output is the 1.0 A dial current. At 1.9 A that is two ~0.9 A steps.
The other way to modulate today is to step `laser/current` in software; that is smooth but tops out near 2 Hz.

**The guard keeps its point and gains a narrow door.** `reserve(..., live_step_v=)` (needs `dc_level`) opens four
writes on a DRIVING channel. Each reads the channel first, is checked against the envelope, and can move the output
by at most `live_step_v` at the instant it lands:
- `start_sine_live`: only from DC, centred on that exact level, at ≤ 2·step Vpp. If the readback disagrees, it
  restores DC.
- `set_sine_amplitude_live`: ≤ 2·step Vpp per write; the centre does not move.
- `set_sine_frequency_live`: no level moves.
- `stop_sine_live`: back to DC at the centre, once the amplitude is ≤ 2·step. It also becomes the watchdog's restore
  level.

`seed_restore_level` covers taking over a channel already running a sine. The ordinary path is unchanged: `set_sine`
or `upload` on a driving reserved channel is still refused. Writes go out with 6 decimals, so the step checks allow
1 µV (`LIVE_WRITE_RESOLUTION_V`). Without that, a 0.5 V step landed 0.5 µV over and was refused, which stalled a park
into its hard fallback (found by the tests).

**Laser view.**
- `modulate(amps, hz)`: ±amps about the present level, ≤ 5 kHz (MOD IN's bandwidth). It needs the controls enabled,
  and the whole swing has to fit inside the guard rails.
- `unmodulate()`: never gated.
- How a sine starts and stops: DC turns into a 0.01 Vpp sine (±0.5 mA), and the amplitude is walked at the slew rate,
  ≤ 0.5 V of peak per write, the same bound as a level ramp. Stopping walks it down to 0.01 Vpp and then goes to DC.
- One worker owns the level and the modulation, so `off()`, `park()` and bring-up wind a sine down first. Its finish
  is decided under the lock, with a `_busy` flag, so a request arriving as it ends is never lost.
- A restart under a running sine adopts it instead of claiming the channel at 0 V through an output-off.
- Refused while modulating: `request_current`, and rails that would cut the swing.
- `state()` gains `modulation`, read from the instrument.
- Routes: `POST /api/laser/modulate {amps, hz}` and `POST /api/laser/unmodulate`.

**Tests:** `tests/test_live_sine.py` (21). The simulator now keeps `trace`, the state after every write. The tests
bound each write's worst instantaneous move, assert the output never stops, and check that both the DC→sine and the
sine→DC switch happen at 0.01 Vpp. 66 pass in this repo.

**Not yet measured.** The bound is on the states either side of each write. What the instrument does INSIDE a
function change (an attenuator relay, an `:APPLy` that briefly re-initialises) is unknown.
`tools/live_sine_scope_check.py` records PicoScope input D (the MOD IN tee) at 1 MS/s across start, retune and stop.
It has been dry-run on the simulator only, and needs the panel restarted onto this code. Run it at a dark centre
(0.5 A, −5 V) first: an output-off glitch would then show as a jump toward 0 V.

## 2026-11-03 (later still) — Channel reservations: the guard moves below the pages

Closing the gap the first entry left open, before the laser goes back on MOD
IN. The point in one line: **the laser view is policy, and policy only binds
the caller that goes through it.** Apply on the waveform page uploads an
arbitrary buffer at up to 20 Vpp onto the same CH1, past the enable lock, the
slew limit and the guard rails — with the Mephisto cabled that is 0–2 A of
pump current at whatever frequency was typed.

So the envelope now lives in `DG1022Z` itself (`reservation.py` for the
arithmetic and the wording, `device.py` for the enforcement), under every
caller rather than beside one of them. `laser.py` takes it out at bring-up and
re-takes it whenever a guard rail changes, so a ceiling typed on a page becomes
an instrument-level bound.

**Measured on the instrument**, CH1 reserved for −10…+5 V, the witness being
the instrument's own `:APPLy?` readback after each attempt (the scope was held
by another process, so there is no independent measurement in this run):
a 20 Vpp buffer, an 18 Vpp sine, DC +8 V and a 50 Ω load setting were all
refused with the instrument still reading DC +0.000 V, output ON; `set_dc_level`
to +1/+3/+5 V landed exactly and +9 V clamped to +5 V; a raw `:APPL:SIN
1000,18,0,0` forced past the guard was **restored to DC −10 V with the output
left driving** by the next `channel_state()`. Through HTTP the refusals are
409 with the same text.

**Three things found by building it**, all of which were wrong before:

- **`park()` would have turned the laser on.** The teardown was `lp.park()`
  (ramp dark, keep driving) and then `session.stop()` → `gen.park()` → output
  OFF. A stopped MOD IN reads 0 V, which is the front-panel dial current. So
  shutting the panel down undid the orderly ramp one call later. `park()` now
  lands a `restore_dc` channel on its envelope floor with the output driving;
  verified end to end through the panel's own `_wfg_safe_stop`: **DC −10.000 V,
  output ON**, where CH2 parks off as usual.
- **The simulator was wrong and said it was measured.** It turned the output
  ON for `:APPLy`, which would make "refuse writes while the output is on"
  worthless. Checked on firmware 03.01.12: `:APPLy:DC`, `:APPLy:SIN`,
  `:VOLTage:OFFSet` and `:FUNCtion` all leave a stopped channel stopped. Sim
  corrected. I had briefly written a justification on top of the simulator's
  claim; it is replaced with the real reason the check is stricter than the
  DG822's (a staged level is a level the instrument is *holding*, and the front
  panel can switch an output on without passing through this object).
- **`webapp.main()` passed `--resource` into the `laser` flag.** `serve()`
  takes `laser` between `port` and `resource`, and the call was positional. It
  had never bitten because the panel builds the app itself.

**Also changed:** `prepare()` now *adopts* a channel already driving DC inside
the envelope instead of switching it off and back on. Restarting the panel
under a running laser used to pulse MOD IN to 0 V — the dial current — on the
way through. Seen working: after a hard-killed process left CH1 at +3.00 V,
`_wfg_connect` took it over at +2.9999 V without a write.

The ramp is unchanged at **14.4–15.8 V/s** with 31 ms steps (13.8–15.1 before),
because the check is arithmetic and adds no round trip. 25 new tests, 45 in
this repo; the parent's 187 pass.

## 2026-11-03 (later) — Arbitrary playback was running 1.22× fast; `:FREQuency` lies in USER mode

The Scribe, reading the closed-loop figure for the lab book, spotted that the
comb's ten peaks sat ~122 Hz apart rather than on the 100 Hz grid and the noise
edge near 2.45 kHz rather than 2 kHz, and noted that 10000/8192 = 1.2207 fits.
That was right, and my own verification had been too loose to catch it.

**Confirmed by measurement.** One sine cycle per buffer, commanded 100 Hz:

| buffer | measured | ratio | implied length |
|---|---|---|---|
| 1024 | 976.43 Hz | 9.764 | 9999 |
| 2048 | 488.21 Hz | 4.882 | 9999 |
| 4096 | 244.11 Hz | 2.441 | 9999 |
| 8192 | 122.11 Hz | 1.221 | 10004 |

A **constant** implied length across four buffer sizes is the signature: in the
default `FREQ` arb mode the instrument derives the playback sample rate from a
fixed 10,000-point buffer regardless of what was uploaded. So `:SOURce1:FREQuency`
in USER mode means "rate / 10000", not "times round the buffer per second".

**Fix:** `upload()` now selects `:FUNC:ARB:MODE SRATE` and sets
`:FUNC:ARB:SRAT = points × repeat_hz`. Measured **100.00 Hz at every buffer
length**. `SRATe` takes 1 µSa/s–60 MSa/s and clamps silently above, so the
implied rate is range-checked before sending. A regression test asserts SRATE
mode, the right rate, and that `:FREQuency` is never sent for arb playback.

**Why my checks missed it**, which is the part worth keeping:
- the comb tone check took the max within ±3 bins (±75 Hz) of each expected
  tone — wide enough to catch a peak that had moved and call it a match. The
  tell was in my own output and I did not read it: 100 and 200 Hz reported
  *identical* amplitudes, and so did 900 and 1000;
- the noise stop-band was averaged from 2.6 kHz up, which skips an edge at
  2.45 kHz entirely;
- **RMS is frequency-blind.** The 99.4% / 99.9% / 100.1% agreements were all
  true and all survived the bug unchanged. They were never evidence about
  frequency, and I presented them as if the whole thing were verified.

**Also corrected:** "frequency exact to 0.01 Hz" for the sines was the FFT peak
bin. At 40000 samples and 1–2 MS/s the bins are 25–50 Hz and every test tone sat
on a bin centre, so it was good to about ±12 Hz. Fitted in the time domain over
a long record instead, the generator is within **5 ppm** (+0.0005 Hz at 100 Hz,
+0.026 Hz at 5 kHz) — and arb playback in SRATE mode matches it at 5 ppm too,
i.e. the arb path is now limited by the timebase, not by itself.

Re-measured after the fix: comb tones on 100…1000 Hz to **0.004 Hz**, noise
edge at **2002 Hz**, DC max error 6–8 mV across runs, RMS agreements unchanged. Figure
regenerated. 20 tests.

## 2026-11-03 — New repo: the DG1022Z that replaced the DG822 on the laser

Lucas swapped the generator driving the Mephisto's current modulation input.
The new one is a **DG1022Z**, not a plain DG1022:
`Rigol Technologies,DG1022Z,DG1ZA262302976,03.01.12`, USB PID **0x0642** where
the DG800 series is 0x0643. The old laser DG822 (DG8A253704064) is off the bus.

**What the instrument actually does** (all measured, not from a datasheet):

- the volatile arbitrary buffer holds **8192 points**; 16384 is refused;
- **ASCII waveform upload wedges it.** `:SOUR1:DATA VOLATILE,<csv>` is fine for
  a handful of points and at 16384 the instrument stopped answering entirely —
  every later command timed out. The driver therefore never sends waveform data
  as text, only the binary block `:SOUR1:TRAC:DATA:DAC16 VOLATILE,END,#…` with
  14-bit codes, which did 8192 points in 0.4 s;
- **a VISA device clear is the way back** from that state (`recover()`);
- **levels clamp silently**: `:APPL:DC 1,1,10.1` is accepted with no error and
  holds 10; 25 Vpp becomes 20. So the driver range-checks before sending;
- **a function change costs ~0.35 s** and a query sent sooner just times out —
  which is how the first closed-loop run died, on the DC→SIN transition;
- **for ramps, move the offset, not the function**: `:VOLT:OFFS` moves an
  already-DC level in **25 ms** against `:APPL:DC`'s **351 ms**, 13.9× faster.
  With the 0.5 V step cap that is 20 V/s versus 1.4 V/s.

**Synthesis** (`waveforms.py`). The one idea everything rests on: the buffer is
played in a loop, so a sum of sinusoids is seamless across the wrap **iff**
every tone is an integer harmonic of the buffer fundamental — and then *every*
derivative matches at the join exactly, not just the first two. So C1/C2
continuity is guaranteed by construction (snap the frequencies onto the
harmonic grid, make the buffer one period of the fundamental), not optimised
towards. Band-limited noise is built in the frequency domain on whole bins for
the same reason. `seam_residuals()` measures the join so the claim is checked:
~1 means seamless, ≫1 means a real discontinuity. A 7.5-cycle sine scores
`c0 1.41, c1 246, c2 21378` — its *value* is continuous and only the
derivatives betray it, which is the C0-but-not-C1 case exactly.

The **Monte Carlo is about crest factor, not continuity**: full scale is fixed
by the DAC, so minimising peak-to-RMS is maximising output power. 10 tones at
100…1000 Hz went from crest 3.397 (all phases zero) to **1.641**, i.e. **RMS
×1.887**. Zero-phase crest follows √(2K) as theory says.

**Closed-loop verification** against PicoScope input D, through the panel's
scope API (figure in `docs/closed-loop-verification.png`):

| | |
|---|---|
| DC −10…+10 V | max error **7.7 mV**, slope 1.00037 |
| sine, 1–8 Vpp, 100 Hz–20 kHz | RMS within **0.13%**, frequency exact to 0.01 Hz |
| comb, 10 tones | RMS **99.4%** of predicted, floor **6685×** below weakest tone |
| noise, 2 kHz brick wall | RMS **99.9%**, **63.4 dB** stop-band rejection |

Applied from the web page instead of a script, the comb measured **100.1%** of
what the page predicted.

**Laser power** (`laser.py`) keeps every rule the DG822 version established —
0 V is the dial not "off", so park leaves the output driving; ramped never
stepped; locked until enabled; `off()` gated by nothing. Measured ramp after
the offset fast path: **13.8–15.1 V/s** with 27–32 ms steps, landing exactly on
target. The state now reports the *achievable* rate (~16 V/s, set by the 0.5 V
cap over the observed step period) when the setting exceeds it, rather than
claiming 20 V/s it cannot hold.

Two bugs worth remembering, both mine, both caught by measurement:
- the first ramp used `set_dc` per step and crawled at 1.25 V/s;
- removing the loop's pacing wait made it free-run at 0.1 ms per iteration,
  take 0.002 V steps and flood the instrument until it stopped answering. A
  VISA write returns once buffered — it does **not** pace the loop.

18 tests, hardware-free. The parent's 187 pass.

**Not done:** the DG822's instrument-level channel *reservation* (which refused
out-of-envelope levels inside the generator session, with a watchdog) has no
equivalent here. While the laser is cabled to the scope rather than to MOD IN
that is tolerable; it should be closed before the laser goes back on.
*(Closed the same day — see the entry above.)*
