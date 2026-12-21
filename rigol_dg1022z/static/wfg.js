/* DG1022Z page.
 *
 * Preview builds a waveform on the server WITHOUT touching the instrument and
 * draws it; Apply builds the same thing again and uploads it. Both go through
 * webapp.build_waveform, so what is plotted is what gets played.
 *
 * URLs are relative, so this works standalone and mounted under /wfg.
 */
'use strict';

const $ = (id) => document.getElementById(id);
let KIND = 'dc';
// Noise tab: the generator's own noise ('gen') or the looped buffer ('buf');
// for 'gen', which of the front panel's paired softkeys is lit.
let NZSRC = 'gen', AMODE = 'ampl', OMODE = 'offset';
let S = {};
let CH = 1;               // the channel Apply and Output act on (header buttons)
let LAST = null;          // last preview/apply payload, for the plots
let busy = false;

async function api(path, body) {
  const opts = body === undefined
    ? { method: 'GET' }
    : { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body) };
  const r = await fetch('api/' + path, opts);
  let j = null;
  try { j = await r.json(); } catch (e) { }
  if (!r.ok) throw new Error((j && (j.detail || j.error)) || `HTTP ${r.status}`);
  return j;
}

const esc = (s) => String(s).replace(/[&<>"]/g,
  c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const fmtV = (v) => `${v > 0 ? '+' : ''}${Number(v).toFixed(2)} V`;

let holdUntil = 0;
function say(text, kind, hold) {
  if (!hold && Date.now() < holdUntil) return;
  const el = $('status');
  el.textContent = text;
  el.className = 'status' + (kind ? ' ' + kind : '');
  el.title = text;
  if (hold) holdUntil = Date.now() + 6000;
}

/* ------------------------------------------------------------- building */

function payload() {
  const p = {
    kind: KIND,
    points: Number($('points').value),
    amplitude_vpp: Number($('amp').value),
    offset_v: Number($('off').value),
    frequency_hz: Number($('freq').value),
    channel: CH,
  };
  if (KIND === 'dc') { p.level_v = Number($('dc-level').value); p.level = p.level_v; }
  if (KIND === 'sine') {
    p.cycles = Number($('sin-cycles').value);
    p.phase_deg = Number($('sin-phase').value);
  }
  if (KIND === 'comb') {
    p.start_hz = Number($('cmb-start').value);
    p.stop_hz = Number($('cmb-stop').value);
    p.spacing_hz = Number($('cmb-space').value);
    p.iterations = Number($('cmb-iter').value);
    if ($('cmb-seed').value !== '') p.seed = Number($('cmb-seed').value);
    // The buffer is one period of the spacing, so that IS the repeat rate.
    p.frequency_hz = p.spacing_hz;
  }
  if (KIND === 'noise' && NZSRC === 'gen') Object.assign(p, genNoise());
  if (KIND === 'noise' && NZSRC === 'buf') {
    p.kind = 'bandnoise';
    p.cutoff_hz = Number($('nz-cut').value);
    p.order = Number($('nz-order').value);
    p.fundamental_hz = Number($('freq').value);
    if ($('nz-seed').value !== '') p.seed = Number($('nz-seed').value);
  }
  return p;
}

/* Generator noise, set like the front panel: Ampl (Vpp, mVpp, Vrms, mVrms,
 * dBm) or HiLevel (V, mV), paired with Offset or LowLevel (V, mV). */
const mscale = (u) => (u.startsWith('m') ? 1e-3 : 1);
const AMP_UNITS = { ampl: ['Vpp', 'mVpp', 'Vrms', 'mVrms', 'dBm'], high: ['V', 'mV'] };

function genNoise() {
  const p = { kind: 'noise', amp_mode: AMODE, offset_mode: OMODE };
  const a = Number($('nz-amp').value), au = $('nz-aunit').value;
  if (AMODE === 'ampl') {
    p.unit = au === 'dBm' ? 'DBM' : (au.endsWith('rms') ? 'VRMS' : 'VPP');
    p.amplitude = au === 'dBm' ? a : a * mscale(au);
  } else {
    p.high_v = a * mscale(au);
  }
  const o = Number($('nz-off').value) * mscale($('nz-ounit').value);
  if (OMODE === 'offset') p.offset_v = o; else p.low_v = o;
  return p;
}

// Vpp and offset as set, where they follow without the instrument's own
// Vrms/dBm conversion (null where they don't).
function genNoiseLevels() {
  const p = genNoise();
  let vpp = (p.amp_mode === 'ampl' && p.unit === 'VPP') ? p.amplitude : null;
  let off = p.offset_mode === 'offset' ? p.offset_v : null;
  if (p.amp_mode === 'high' && p.offset_mode === 'low') {
    vpp = p.high_v - p.low_v; off = (p.high_v + p.low_v) / 2;
  } else if (p.amp_mode === 'high' && off !== null) {
    vpp = 2 * (p.high_v - off);
  } else if (p.offset_mode === 'low' && vpp !== null) {
    off = p.low_v + vpp / 2;
  }
  return { vpp, off };
}

function fillAmpUnits() {
  $('nz-aunit').innerHTML = AMP_UNITS[AMODE].map(u => `<option>${u}</option>`).join('');
}

const tidy = (v) => Number(Number(v).toPrecision(6));

// Pressing the other softkey shows the same signal in the other terms, as the
// front panel does (where that follows without a Vrms/dBm conversion).
function setAmode(m) {
  if (m === AMODE) return;
  const { vpp, off } = genNoiseLevels();
  AMODE = m;
  fillAmpUnits();
  if (m === 'high') $('nz-amp').value = (vpp !== null && off !== null) ? tidy(off + vpp / 2) : 2.5;
  else $('nz-amp').value = vpp !== null ? tidy(vpp) : 5;
  document.querySelectorAll('#nz-amode button').forEach(b =>
    b.classList.toggle('on', b.dataset.m === m));
  preview();
}

function setOmode(m) {
  if (m === OMODE) return;
  const { vpp, off } = genNoiseLevels();
  OMODE = m;
  $('nz-ounit').value = 'V';
  if (m === 'low') $('nz-off').value = (vpp !== null && off !== null) ? tidy(off - vpp / 2) : -2.5;
  else $('nz-off').value = off !== null ? tidy(off) : 0;
  document.querySelectorAll('#nz-omode button').forEach(b =>
    b.classList.toggle('on', b.dataset.m === m));
  preview();
}

// The common Repeat/Points/Amplitude/Offset boxes mean nothing to the
// generator's noise, which has its own fields.
function noiseLayout() {
  const gen = KIND === 'noise' && NZSRC === 'gen';
  $('nz-gen').hidden = NZSRC !== 'gen';
  $('nz-buf').hidden = NZSRC !== 'buf';
  $('common-grid').hidden = gen;
  $('ratenote').hidden = gen;
}

// Noise: the repeat rate IS the spacing of its frequency lines (a looped
// buffer holds only whole multiples of it). At the old 100 Hz default a 200 Hz
// cutoff was two sines. So noise sets Repeat from the cutoff: sample rate =
// 10 x cutoff, as waveforms.noise_repeat_hz does. Typing a Repeat still wins
// until the cutoff or the points change.
const NOISE_OVERSAMPLE = 10;
function noiseRepeat() {
  const fc = Number($('nz-cut').value), pts = Number($('points').value);
  if (fc > 0 && pts > 0)
    $('freq').value = Number((NOISE_OVERSAMPLE * fc / pts).toPrecision(6));
}

// A panel started before generator noise existed reads kind "noise" as the
// looped buffer. The page is served from disk and can be newer than the
// server, so it asks first.
const genNoiseUnsupported = () =>
  KIND === 'noise' && NZSRC === 'gen' && S && S.ok && !S.generator_noise;

async function preview() {
  if (genNoiseUnsupported()) {
    LAST = null; draw(); facts(null);
    say('this panel predates generator noise: restart the panel to use it', 'err');
    return;
  }
  if (KIND === 'dc') {
    LAST = { kind: 'dc', samples: [Number($('dc-level').value)],
             frequency_hz: 0, spectrum: null };
    draw(); facts(null);
    say(`DC ${Number($('dc-level').value).toFixed(2)} V — press Apply to output it`);
    return;
  }
  busy = true; say('building…', 'busy');
  try {
    LAST = await api('preview', { ...payload(), max_points: 1400 });
    draw(); facts(LAST);
    say(`built ${LAST.points} points, ${LAST.kind}`);
  } catch (e) { say(e.message, 'err', true); }
  finally { busy = false; }
}

async function apply() {
  if (genNoiseUnsupported()) {
    say('not sent: this panel predates generator noise (restart the panel)', 'err', true);
    return;
  }
  busy = true; say('applying…', 'busy');
  try {
    const r = await api('apply', { ...payload(), output: true });
    S = r.state || S;
    if (KIND !== 'dc') { LAST = await api('preview', { ...payload(), max_points: 1400 }); draw(); }
    facts(r.applied);
    render();
    say(`applied: ${r.applied.kind}`, null, true);
  } catch (e) { say(e.message, 'err', true); }
  finally { busy = false; }
}

/* -------------------------------------------------------------- drawing */

function fit(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
    canvas.width = w * dpr; canvas.height = h * dpr;
  }
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return { ctx, w, h };
}

function axes(ctx, w, h, pad) {
  ctx.strokeStyle = '#1e1e1e'; ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = pad.t + (h - pad.t - pad.b) * i / 4;
    ctx.beginPath(); ctx.moveTo(pad.l, y + .5); ctx.lineTo(w - pad.r, y + .5); ctx.stroke();
  }
}

function draw() {
  drawWave();
  drawSpec();
}

function drawWave() {
  const { ctx, w, h } = fit($('wave'));
  const pad = { l: 44, r: 8, t: 8, b: 18 };
  axes(ctx, w, h, pad);
  if (!LAST || !LAST.samples || !LAST.samples.length) return;
  const s = LAST.samples;
  const amp = Number($('amp').value) / 2, off = Number($('off').value);

  if (LAST.kind === 'dc') {
    const v = Number($('dc-level').value);
    const y = pad.t + (h - pad.t - pad.b) * (1 - (v + 10) / 20);
    ctx.strokeStyle = '#fd8'; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
    label(ctx, pad, w, h, 10, -10, 'V');
    $('wavenote').textContent = `${v.toFixed(2)} V constant`;
    return;
  }
  if (LAST.source === 'generator') {
    const { vpp, off } = genNoiseLevels();
    const known = vpp !== null && off !== null;
    const half = known ? vpp / 2 : 1, mid = known ? off : 0;
    const n = s.length, top = mid + half, bot = mid - half;
    const x = (i) => pad.l + (w - pad.l - pad.r) * i / (n - 1);
    const y = (v) => pad.t + (h - pad.t - pad.b) * (1 - (v - bot) / (top - bot || 1));
    ctx.strokeStyle = '#5cf'; ctx.lineWidth = 1;
    ctx.beginPath();
    s.forEach((v, i) => (i ? ctx.lineTo(x(i), y(mid + v * half))
                           : ctx.moveTo(x(i), y(mid + v * half))));
    ctx.stroke();
    label(ctx, pad, w, h, top, bot, known ? 'V' : '(scale)');
    $('wavenote').textContent = 'an illustration: the generator makes its own, and it never repeats'
      + (known ? '' : ' (Vrms/dBm: the instrument sets the Vpp)');
    return;
  }
  // Two periods, so the wrap is visible — the whole point of the seam work.
  const n = s.length, span = Math.max(...s.map(Math.abs)) || 1;
  const top = amp * span + off, bot = -amp * span + off;
  const x = (i) => pad.l + (w - pad.l - pad.r) * i / (2 * n - 1);
  const y = (v) => pad.t + (h - pad.t - pad.b) * (1 - (v - bot) / (top - bot || 1));
  ctx.strokeStyle = '#5cf'; ctx.lineWidth = 1.1;
  ctx.beginPath();
  for (let r = 0; r < 2; r++) {
    for (let i = 0; i < n; i++) {
      const px = x(r * n + i), py = y(s[i] * amp + off);
      (r === 0 && i === 0) ? ctx.moveTo(px, py) : ctx.lineTo(px, py);
    }
  }
  ctx.stroke();
  // Mark the wrap.
  ctx.strokeStyle = '#c93'; ctx.setLineDash([4, 3]);
  ctx.beginPath(); ctx.moveTo(x(n), pad.t); ctx.lineTo(x(n), h - pad.b); ctx.stroke();
  ctx.setLineDash([]);
  label(ctx, pad, w, h, top, bot, 'V');
  $('wavenote').textContent = `two periods — the dashed line is the wrap`;
}

function drawSpec() {
  const { ctx, w, h } = fit($('spec'));
  const pad = { l: 44, r: 8, t: 8, b: 18 };
  axes(ctx, w, h, pad);
  if (LAST && LAST.source === 'generator') {
    $('specnote').textContent = 'continuous: flat to about 25 MHz, no lines';
    return;
  }
  if (!LAST || !LAST.spectrum) { $('specnote').textContent = ''; return; }
  const f = LAST.spectrum.frequencies_hz, a = LAST.spectrum.amplitude;
  const amp = Number($('amp').value) / 2;
  let hi = 0, lastBin = 1;
  for (let i = 1; i < a.length; i++) if (a[i] > 1e-6) { lastBin = i; }
  for (let i = 1; i <= lastBin; i++) hi = Math.max(hi, a[i]);
  if (hi <= 0) { $('specnote').textContent = 'no content'; return; }
  const show = Math.min(a.length - 1, Math.ceil(lastBin * 1.6) + 4);
  const x = (i) => pad.l + (w - pad.l - pad.r) * i / show;
  const y = (v) => {
    const db = 20 * Math.log10(Math.max(v, hi * 1e-5) / hi);   // 100 dB window
    return pad.t + (h - pad.t - pad.b) * Math.min(1, -db / 100);
  };
  ctx.strokeStyle = '#8d8'; ctx.lineWidth = 1;
  for (let i = 1; i <= show; i++) {
    ctx.beginPath(); ctx.moveTo(x(i), h - pad.b); ctx.lineTo(x(i), y(a[i])); ctx.stroke();
  }
  ctx.fillStyle = '#666'; ctx.font = '10px system-ui'; ctx.textAlign = 'right';
  ctx.fillText((hi * amp).toExponential(1) + ' V', pad.l - 5, pad.t + 9);
  ctx.fillText('−100 dB', pad.l - 5, h - pad.b - 2);
  ctx.textAlign = 'center';
  ctx.fillText('0', pad.l, h - 5);
  ctx.fillText(`${Math.round(f[show])} Hz`, w - pad.r - 20, h - 5);
  $('specnote').textContent = `to ${Math.round(f[show])} Hz, 100 dB range`;
}

function label(ctx, pad, w, h, top, bot, unit) {
  ctx.fillStyle = '#666'; ctx.font = '10px system-ui'; ctx.textAlign = 'right';
  ctx.fillText(top.toFixed(2) + ' ' + unit, pad.l - 5, pad.t + 9);
  ctx.fillText(bot.toFixed(2) + ' ' + unit, pad.l - 5, h - pad.b - 2);
}

/* ---------------------------------------------------------------- facts */

function facts(info) {
  const host = $('facts');
  host.innerHTML = '';
  const add = (label, value, cls) => {
    const el = document.createElement('div');
    el.className = 'fact' + (cls ? ' ' + cls : '');
    el.innerHTML = `${label} <b>${value}</b>`;
    host.appendChild(el);
  };
  if (!info) return;
  if (info.source === 'generator') {
    add('source', 'generator noise');
    add('spectrum', 'continuous, ≈25 MHz');
    add('repeats', 'never');
    if (info.amplitude_vpp !== undefined) {
      const lab = { VPP: 'Vpp', VRMS: 'Vrms', DBM: 'dBm' }[info.unit] || info.unit;
      add('took', `${tidy(info.amplitude)} ${lab}`, info.clamped ? 'bad' : 'good');
      if (info.unit !== 'VPP') add('=', `${tidy(info.amplitude_vpp)} Vpp`);
      add('offset', fmtV(info.offset_v));
      if (info.clamped) add('clamped', `asked ${info.requested.amplitude} ${lab}`, 'bad');
    }
    return;
  }
  const amp = Number($('amp').value) / 2;
  if (info.points) add('points', info.points);
  if (info.sample_rate_hz) add('sample rate', fmtHz(info.sample_rate_hz));
  if (info.crest_factor) add('crest factor', info.crest_factor.toFixed(3));
  if (info.rms !== undefined) add('RMS', (info.rms * amp).toFixed(4) + ' V');
  if (info.expected_rms_v !== undefined)
    add('expected RMS', info.expected_rms_v.toFixed(4) + ' V');
  if (info.crest_zero_phase)
    add('MC gain', `${info.crest_zero_phase.toFixed(2)} → ${info.crest_factor.toFixed(2)} crest`);
  if (info.tones) add('tones', info.tones);
  if (info.bins_kept) add(info.kind === 'noise' ? 'lines' : 'bins kept', info.bins_kept);
  if (info.kind === 'noise' && info.line_spacing_hz) {
    add('line spacing', fmtHz(info.line_spacing_hz));
    add('repeats every', info.period_s >= 1 ? info.period_s.toFixed(2) + ' s'
                                            : (info.period_s * 1e3).toFixed(1) + ' ms');
    if (info.image_db !== null && info.image_db !== undefined)
      add('sample-rate image', info.image_db.toFixed(0) + ' dB');
  }
  if (info.snap_drift_hz !== undefined)
    add('snap drift', info.snap_drift_hz.toExponential(1) + ' Hz');
  if (info.seam) {
    const ok = info.seamless !== false;
    add('seam c0/c1/c2',
        [info.seam.c0, info.seam.c1, info.seam.c2]
          .map(v => v === null ? '–' : v.toFixed(2)).join(' / '),
        ok ? 'good' : 'bad');
    add('continuity', ok ? 'seamless' : 'BROKEN', ok ? 'good' : 'bad');
  }
}

function fmtHz(v) {
  if (v >= 1e6) return (v / 1e6).toFixed(3) + ' MHz';
  if (v >= 1e3) return (v / 1e3).toFixed(3) + ' kHz';
  if (v < 10) return Number(v.toPrecision(3)) + ' Hz';
  return v.toFixed(1) + ' Hz';
}

/* ----------------------------------------------------------- state/boot */

function render() {
  const ok = S && S.ok;
  $('main').hidden = !ok;
  $('unavailable').hidden = !!ok;
  if (!ok) {
    $('unavailable').textContent = (S && S.error) || 'generator not connected';
    $('identity').textContent = 'not connected';
    return;
  }
  $('identity').textContent =
    `${S.idn || ''}${S.simulated ? '  [SIMULATED]' : ''}`;
  // Every channel's state in the header; Apply and Output act on the selected one.
  const chans = S.channels || [];
  $('chsum').textContent = chans.map(c => {
    const what = String(c.function || '?').startsWith('DC')
      ? `DC ${fmtV(c.dc_volts ?? c.offset_v ?? 0)}`
      : `${c.function || '?'} ${c.amplitude_vpp != null ? Number(c.amplitude_vpp).toPrecision(3) + ' Vpp' : ''}`
        + `${c.frequency_hz != null ? ' @ ' + fmtHz(c.frequency_hz) : ''}`
        + `${c.offset_v ? ' on ' + fmtV(c.offset_v) : ''}`;
    return `CH${c.channel}: ${what}, ${c.output_on ? 'ON' : 'off'}`;
  }).join('   ·   ');
  document.querySelectorAll('#chsel button').forEach(b =>
    b.classList.toggle('on', Number(b.dataset.ch) === CH));
  const ch1 = chans.find(c => c.channel === CH) || chans[CH - 1] || {};
  $('btn-out').textContent = `CH${CH} ` + (ch1.output_on ? 'Output OFF' : 'Output ON');
  $('btn-out').classList.toggle('on', !!ch1.output_on);
  $('btn-apply').textContent = `Apply to CH${CH}`;

  // Reservations. The instrument session enforces these; the page only has
  // to make sure nobody is surprised when Apply comes back 409.
  const res = (S.reservations && Object.entries(S.reservations)) || [];
  const rEl = $('reserved');
  const lv = S.laser_view;
  rEl.hidden = res.length === 0;
  if (res.length) {
    setHtml(rEl, res.map(([n, r]) =>
      `<b>CH${n} is reserved by ${esc(r.owner)}</b> — levels are held inside `
      + `${fmtV(r.vmin)}…${fmtV(r.vmax)} open-circuit at `
      + `${r.load === 'high-z' ? 'High-Z' : r.load + ' Ω'}. Applying a `
      + `waveform outside that is refused by the instrument session, not by `
      + `this page.`
      + (r.on_violation === 'restore_dc'
         ? ` An output that <i>stops</i> is the unsafe state here, so the `
           + `channel is never switched off to make it safe.`
         : '')
      + (n === '1' && lv
         ? ` <button id="btn-release" class="warn" title="Lift the laser's `
           + `reservation so this page can drive CH1 freely (MOD IN unplugged)">`
           + `Release CH1</button>`
         : '')).join('<br>'));
  }
  // CH1 handed over by the laser view: say so loudly, with the way back.
  const relEl = $('released');
  relEl.hidden = !(lv && lv.released);
  if (lv && lv.released) {
    const since = lv.released_at
      ? new Date(lv.released_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
      : '';
    setHtml(relEl,
      `<b>CH1 is released from the laser</b>${since ? ' (since ' + since + ')' : ''}: `
      + `nothing guards MOD IN and the laser card cannot drive CH1. Reserve it `
      + `again before plugging MOD IN back in; a panel restart also takes it back.`
      + ` <button id="btn-reclaim">Reserve CH1 for the laser</button>`);
  }
  const warn = (S.warnings || []);
  $('tripped').hidden = warn.length === 0;
  $('tripped').textContent = warn.join('  •  ');

  // Apply/Output would be refused on a reserved channel that is driving;
  // say so on the button rather than letting it look broken.
  const ch1res = S.reservations && S.reservations[String(CH)];
  const genNoiseOn = KIND === 'noise' && NZSRC === 'gen';
  const blocked = !!(ch1res && (ch1.output_on || genNoiseOn));
  $('btn-apply').classList.toggle('blocked', blocked);
  $('btn-apply').title = !blocked ? ''
    : genNoiseOn
      ? `CH${CH} is reserved by ${ch1res.owner}: Gaussian noise has no hard peak, `
        + `so the reservation refuses it on CH${CH}, output on or off.`
      : `CH${CH} is reserved by ${ch1res.owner} and driving: switch the output off `
        + `first, and only a waveform inside its envelope will be accepted.`;
  const pts = Number($('points').value), f = Number($('freq').value);
  $('ratenote').textContent = KIND === 'noise'
    ? `noise lines every ${fmtHz(f)} up to the cutoff (the repeat rate) → `
      + `repeats every ${(1 / f).toFixed(2)} s · sample rate ${fmtHz(pts * f)}`
    : `buffer repeats at ${f} Hz → sample rate ${fmtHz(pts * f)} · `
      + `max ${S.max_points || 8192} points`;
}

// Only rewrite a banner when its text changed: it is redrawn every 2 s, and
// rebuilding it each time would swallow a click on its button.
function setHtml(el, html) {
  if (el.dataset.html !== html) { el.innerHTML = html; el.dataset.html = html; }
}

async function releaseCh1() {
  if (!confirm('Release CH1 from the laser?\n\n'
      + 'This lifts the reservation that keeps CH1 inside the laser\'s envelope, '
      + 'and the laser card stops driving CH1. Nothing moves now.\n\n'
      + 'Only with MOD IN unplugged. Reserve CH1 again before plugging the laser '
      + 'back in (a panel restart also takes it back).')) return;
  try {
    await api('laser/release', {});
    await refresh();
    say('CH1 released: this page can drive it freely', null, true);
  } catch (e) { say(e.message, 'err', true); }
}

async function reclaimCh1() {
  if (!confirm('Reserve CH1 for the laser again?\n\n'
      + 'If CH1 is on DC inside the envelope it stays as it is. Otherwise it goes '
      + 'to DC 0 V with the output ON, which is 1.0 A on the dial if MOD IN is '
      + 'plugged in. The laser controls come back locked.')) return;
  try {
    await api('laser/reserve', {});
    await refresh();
    say('CH1 reserved for the laser again', null, true);
  } catch (e) { say(e.message, 'err', true); }
}

async function refresh() {
  try { S = await api('state'); render(); }
  catch (e) { say(e.message, 'err'); }
}

function selectKind(kind) {
  KIND = kind;
  document.querySelectorAll('#tabs button').forEach(b =>
    b.classList.toggle('on', b.dataset.kind === kind));
  document.querySelectorAll('.pane').forEach(p =>
    p.hidden = p.dataset.kind !== kind);
  if (kind === 'noise' && NZSRC === 'buf') noiseRepeat();
  noiseLayout();
  render();
  preview();
}

function boot() {
  document.querySelectorAll('#tabs button').forEach(b =>
    b.addEventListener('click', () => selectKind(b.dataset.kind)));
  $('btn-preview').addEventListener('click', preview);
  $('btn-apply').addEventListener('click', apply);
  $('btn-out').addEventListener('click', async () => {
    const chans = S.channels || [];
    const ch = chans.find(c => c.channel === CH) || chans[CH - 1] || {};
    try { S = await api('output', { channel: CH, on: !ch.output_on }); render(); }
    catch (e) { say(e.message, 'err', true); }
  });
  document.querySelectorAll('#chsel button').forEach(b =>
    b.addEventListener('click', () => { CH = Number(b.dataset.ch); render(); }));
  $('btn-park').addEventListener('click', async () => {
    try { S = await api('park', {}); render(); say('parked: outputs off, 0 V', null, true); }
    catch (e) { say(e.message, 'err', true); }
  });
  $('btn-recover').addEventListener('click', async () => {
    say('device clear…', 'busy');
    try {
      const r = await api('recover', {});
      S = r.state; render();
      say(r.recovered ? 'recovered' : 'still not answering — re-plug the USB cable',
          r.recovered ? null : 'err', true);
    } catch (e) { say(e.message, 'err', true); }
  });
  ['points', 'freq', 'amp', 'off'].forEach(id =>
    $(id).addEventListener('change', () => {
      if (id === 'points' && KIND === 'noise') noiseRepeat();
      render(); preview();
    }));
  // Banner buttons are redrawn with their banners, so listen on the banners.
  $('reserved').addEventListener('click', (e) => {
    if (e.target && e.target.id === 'btn-release') releaseCh1();
  });
  $('released').addEventListener('click', (e) => {
    if (e.target && e.target.id === 'btn-reclaim') reclaimCh1();
  });
  fillAmpUnits();
  $('nz-src').addEventListener('change', () => {
    NZSRC = $('nz-src').value;
    if (NZSRC === 'buf') noiseRepeat();
    noiseLayout(); render(); preview();
  });
  document.querySelectorAll('#nz-amode button').forEach(b =>
    b.addEventListener('click', () => setAmode(b.dataset.m)));
  document.querySelectorAll('#nz-omode button').forEach(b =>
    b.addEventListener('click', () => setOmode(b.dataset.m)));
  ['nz-amp', 'nz-aunit', 'nz-off', 'nz-ounit'].forEach(id =>
    $(id).addEventListener('change', preview));
  ['nz-cut', 'nz-order'].forEach(id =>
    $(id).addEventListener('change', () => {
      if (id === 'nz-cut') noiseRepeat();
      render(); preview();
    }));
  window.addEventListener('resize', draw);

  refresh().then(preview);
  setInterval(() => { if (!document.hidden && !busy) refresh(); }, 2000);
}

boot();
