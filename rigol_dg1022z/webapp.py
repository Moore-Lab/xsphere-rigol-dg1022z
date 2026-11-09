"""FastAPI surface for the DG1022Z: the page, the API, and the DAQ mount point.

Mounts into ``xsphere_daq.panel`` the way every other subsystem does — a
module-level :func:`create_app`, no reliance on its own lifespan (Starlette
does not run a mounted sub-app's), and cleanup published on
``app.state.shutdown_hooks``. The page derives its API base from
``window.location``, so any prefix works.

The interesting routes are the waveform ones. They all do the same two things
— build a normalised buffer with :mod:`rigol_dg1022z.waveforms`, then upload
it — and they all return what was built, including the seam residuals and the
crest factor, so the page can show that a waveform is seamless rather than
assert it.

``/api/preview`` builds without uploading, which is what the page's plots use:
it means the shape and the spectrum can be examined before anything reaches
the instrument.

**Two noises.** ``kind: "noise"`` is the instrument's own Gaussian noise, set as
on the front panel (Ampl or HiLevel, Offset or LowLevel; Vpp, Vrms or dBm). It
never repeats, so its spectrum is continuous, about 25 MHz wide; nothing is
uploaded. ``kind: "bandnoise"`` is the looped, band-limited buffer from
:func:`~rigol_dg1022z.waveforms.noise`: shaped to a cutoff, but a comb of lines
at the repeat rate.
"""

from __future__ import annotations

import os
import threading
from typing import Optional

from . import waveforms as wf
from .device import DG1022Z, DG1022ZError, ReservationError

_STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class WfgSession:
    """One generator plus the lock that serialises access to it.

    Constructed before the app exists (the panel builds it, then hands it
    over), never raises on construction, and records why it is unavailable
    rather than throwing — the same contract ``CameraSession`` keeps.
    """

    def __init__(self, resource: Optional[str] = None, *, simulate: bool = False):
        self.gen = DG1022Z(resource, simulate=simulate)
        self.lock = threading.RLock()
        self.ok = False
        self.error = ""
        self.last_build: dict = {}

    def start(self) -> None:
        with self.lock:
            try:
                self.gen.open()
                self.gen.set_load(1, "INF")
                self.gen.set_load(2, "INF")
                self.ok = True
                self.error = ""
            except Exception as exc:
                self.ok = False
                self.error = f"{type(exc).__name__}: {exc}"

    def stop(self) -> None:
        """Outputs off, then release. Never raises."""
        with self.lock:
            try:
                self.gen.park()
            except Exception:
                pass
            try:
                self.gen.close()
            except Exception:
                pass
            self.ok = False

    def state(self) -> dict:
        with self.lock:
            if not self.ok:
                return {"ok": False, "connected": False, "error": self.error,
                        "simulated": self.gen.simulate}
            try:
                s = self.gen.state()
                s["ok"] = True
                s["error"] = ""
                s["last_build"] = self.last_build
                # The page is served from disk, so after an update it can be
                # newer than the running server. A server without this would
                # read kind "noise" as the looped buffer; the page checks it.
                s["generator_noise"] = True
                return s
            except Exception as exc:
                self.ok = False
                self.error = f"{type(exc).__name__}: {exc}"
                return {"ok": False, "connected": False, "error": self.error}


#: The built-in noise's bandwidth, for the page. Rigol lists 30 / 60 MHz (-3 dB)
#: for the DG1032Z / DG1062Z; the DG1022Z's 25 MHz is assumed, not measured.
NOISE_BANDWIDTH_HZ = 25e6


def noise_request(payload: dict) -> dict:
    """Front-panel noise settings -> ``DG1022Z.set_noise`` arguments.

    The front panel pairs one of Ampl / HiLevel with one of Offset / LowLevel.
    ``amp_mode`` is "ampl" (``amplitude`` in ``unit``: VPP, VRMS or DBM) or
    "high" (``high_v``); ``offset_mode`` is "offset" (``offset_v``) or "low"
    (``low_v``). Defaults are the front panel's: 5 Vpp on 0 V.
    """
    amp_mode = str(payload.get("amp_mode", "ampl")).lower()
    off_mode = str(payload.get("offset_mode", "offset")).lower()
    if amp_mode not in ("ampl", "high") or off_mode not in ("offset", "low"):
        raise ValueError("amp_mode is ampl or high; offset_mode is offset or low")
    unit = str(payload.get("unit", "VPP")).upper()

    def num(key, default=None):
        v = payload.get(key, default)
        if v in (None, ""):
            raise ValueError(f"{key} is missing")
        return float(v)

    if amp_mode == "high" and off_mode == "low":
        high, low = num("high_v"), num("low_v")
        if not high - low >= 0.001:
            raise ValueError(f"the high level must be at least 1 mV above the "
                             f"low level (got {high:g} V and {low:g} V)")
        return {"amplitude": high - low, "offset_v": (high + low) / 2,
                "unit": "VPP"}
    if amp_mode == "high":
        high, off = num("high_v"), num("offset_v", 0.0)
        if not high > off:
            raise ValueError(f"the high level ({high:g} V) must be above the "
                             f"offset ({off:g} V)")
        return {"amplitude": 2 * (high - off), "offset_v": off, "unit": "VPP"}
    amp = num("amplitude", 5.0)
    if off_mode == "low":
        if unit != "VPP":
            raise ValueError(
                "pair a low level with an amplitude in Vpp: for noise the "
                "Vrms or dBm to Vpp conversion is the instrument's own, so "
                "the offset cannot be worked out here")
        return {"amplitude": amp, "offset_v": num("low_v") + amp / 2,
                "unit": "VPP"}
    return {"amplitude": amp, "offset_v": num("offset_v", 0.0), "unit": unit}


def noise_illustration(points: int = 1400, seed: int = 7) -> dict:
    """What the page draws for the built-in noise: Gaussian, peak at 1.

    An illustration, not the instrument's samples: the real thing is ~25 MHz
    wide and never repeats.
    """
    import numpy as np
    x = np.random.default_rng(seed).standard_normal(int(points))
    x /= np.max(np.abs(x))
    return {"kind": "noise", "source": "generator", "points": int(points),
            "samples": x.tolist(), "sample_step": 1, "spectrum": None,
            "bandwidth_hz": NOISE_BANDWIDTH_HZ, "repeats": False,
            "note": ("the generator's own Gaussian noise: continuous spectrum, "
                     "about 25 MHz wide, never repeats")}


def build_waveform(payload: dict):
    """Turn a page request into a :class:`~rigol_dg1022z.waveforms.Waveform`.

    One place, used by both ``/api/preview`` and ``/api/apply``, so what you
    see plotted is exactly what gets uploaded.
    """
    kind = str(payload.get("kind", "sine")).lower()
    points = int(payload.get("points", 8192))

    if kind == "dc":
        return wf.dc(float(payload.get("level", 0.0)), points=min(points, 512))
    if kind == "sine":
        return wf.sine(points=points, cycles=int(payload.get("cycles", 1)),
                       phase_deg=float(payload.get("phase_deg", 0.0)))
    if kind in ("comb", "dirac_comb"):
        iterations = int(payload.get("iterations", 2000))
        seed = payload.get("seed")
        seed = int(seed) if seed not in (None, "") else None
        if payload.get("frequencies"):
            freqs = [float(f) for f in payload["frequencies"]]
            return wf.comb(freqs, points=points, iterations=iterations, seed=seed)
        return wf.dirac_comb(float(payload.get("start_hz", 100.0)),
                             float(payload.get("stop_hz", 1000.0)),
                             float(payload.get("spacing_hz", 100.0)),
                             points=points, iterations=iterations, seed=seed)
    if kind == "noise":
        raise ValueError("generator noise is the instrument's own function, "
                         "not a buffer; the looped buffer is kind 'bandnoise'")
    if kind == "bandnoise":
        seed = payload.get("seed")
        seed = int(seed) if seed not in (None, "") else None
        # No repeat rate given: the builder picks one fine enough to be noise
        # (see waveforms.noise_repeat_hz). A given one is the line spacing.
        f0 = payload.get("fundamental_hz")
        f0 = float(f0) if f0 not in (None, "", 0) else None
        return wf.noise(float(payload.get("cutoff_hz", 2000.0)), points=points,
                        fundamental_hz=f0, seed=seed,
                        order=int(payload.get("order", 0)))
    raise ValueError(f"unknown waveform kind {kind!r}: "
                     f"expected dc, sine, comb, noise or bandnoise")


def create_app(session: WfgSession, *, manage_lifecycle: bool = True,
               laser: bool = False, laser_channel: int = 1):
    """Build the FastAPI app for one :class:`WfgSession`.

    ``laser=True`` adds the ``/api/laser/*`` routes, which drive the same
    channel in amps through :class:`rigol_dg1022z.laser.LaserPower`.
    """
    from fastapi import Body, FastAPI, HTTPException
    from fastapi.responses import FileResponse, JSONResponse

    app = FastAPI(title="Rigol DG1022Z")
    app.state.session = session
    app.state.laser = None
    if laser:
        from .laser import LaserPower
        app.state.laser = LaserPower(session, channel=laser_channel)
    app.state.shutdown_hooks = [session.stop]

    if manage_lifecycle:
        @app.on_event("startup")
        def _startup():
            session.start()
            # Same bring-up the panel does in _wfg_connect: claim the laser
            # channel at 0 V, which is what MOD IN already reads with the
            # output off, so nothing moves. Without this, running standalone
            # would leave every laser call answering "not up yet" while the
            # mounted panel worked — the two must behave the same.
            lp = app.state.laser
            if lp is not None and session.ok:
                try:
                    lp.prepare(target_v=0.0)
                except Exception:
                    pass

        @app.on_event("shutdown")
        def _shutdown():
            # Park the laser channel dark but STILL DRIVING before the session
            # goes: an output that stops is the front-panel current.
            lp = app.state.laser
            if lp is not None:
                try:
                    lp.park(timeout_s=8.0)
                except Exception:
                    pass
            session.stop()

    def _page(path: str):
        # Never cached: a stale wfg.js silently reverts a fix on the page that
        # commands this instrument. Same policy as the rest of the panel.
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    def index():
        return _page(os.path.join(_STATIC, "index.html"))

    @app.get("/static/{fname}", include_in_schema=False)
    def static_file(fname: str):
        path = os.path.join(_STATIC, os.path.basename(fname))
        if not os.path.isfile(path):
            raise HTTPException(404)
        return _page(path)

    def _need():
        if not session.ok:
            raise HTTPException(503, session.error or "generator not connected")
        return session.gen

    def _guard(fn):
        try:
            return fn()
        except ReservationError as exc:
            # 409 Conflict, not 400: nothing is wrong with the request. The
            # channel is spoken for, and the page shows this verbatim because
            # the refusal says what to change.
            raise HTTPException(409, str(exc))
        except DG1022ZError as exc:
            raise HTTPException(400, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    # -- state -------------------------------------------------------------

    @app.get("/api/state")
    def state():
        s = session.state()
        lp = getattr(app.state, "laser", None)
        if lp is not None and s.get("ok"):
            # Flags only (no instrument reads): the page's banner needs to
            # know whether CH1 can be released or reserved again.
            s["laser_view"] = {"released": lp.released,
                               "released_at": lp._released_at,
                               "owner": "the laser's MOD IN"}
        return s

    @app.get("/api/limits")
    def limits():
        from .device import MAX_AMPLITUDE_VPP, MAX_DC_V
        return {"max_points": wf.MAX_POINTS, "min_points": wf.MIN_POINTS,
                "max_dc_v": MAX_DC_V, "max_amplitude_vpp": MAX_AMPLITUDE_VPP,
                "seam_ok": wf.SEAM_OK,
                "note": ("the buffer holds 8192 points; levels clamp silently "
                         "on the instrument, so they are checked here first")}

    # -- building ----------------------------------------------------------

    @app.post("/api/preview")
    def preview(payload: dict = Body(default_factory=dict)):
        """Build a waveform and return it, WITHOUT touching the instrument."""
        if str(payload.get("kind", "")).lower() == "noise":
            _guard(lambda: noise_request(payload))      # same checks as apply
            return noise_illustration(int(payload.get("max_points", 1400)))
        w = _guard(lambda: build_waveform(payload))
        out = w.to_dict(include_samples=True,
                        max_points=int(payload.get("max_points", 1200)))
        out["spectrum"] = wf.spectrum(w.samples, w.frequency_hz)
        return out

    @app.post("/api/apply")
    def apply(payload: dict = Body(default_factory=dict)):
        """Build, upload and play. The one route that moves the output."""
        gen = _need()
        channel = int(payload.get("channel", 1))
        amplitude = float(payload.get("amplitude_vpp", 2.0))
        offset = float(payload.get("offset_v", 0.0))
        kind = str(payload.get("kind", "sine")).lower()

        with session.lock:
            if kind == "dc":
                # Real DC mode: steadier than a flat buffer and it leaves the
                # arbitrary memory alone.
                level = float(payload.get("level_v", payload.get("level", 0.0)))
                took = _guard(lambda: gen.set_dc(level, channel))
                session.last_build = {"kind": "dc", "level_v": took}
                if payload.get("output") is not None:
                    gen.set_output(channel, bool(payload["output"]))
                return {"applied": session.last_build, "state": session.state()}

            if kind == "noise":
                # The instrument's own noise: nothing to upload.
                kw = _guard(lambda: noise_request(payload))
                info = _guard(lambda: gen.set_noise(channel=channel, **kw))
                info.update(kind="noise", source="generator",
                            bandwidth_hz=NOISE_BANDWIDTH_HZ)
                session.last_build = info
                if payload.get("output") is not None:
                    _guard(lambda: gen.set_output(channel, bool(payload["output"])))
                return {"applied": info, "state": session.state()}

            w = _guard(lambda: build_waveform(payload))
            # Noise was built on its own line spacing; playing it at any other
            # repeat would move its cutoff, so it always plays at its own.
            freq = None if w.kind == "noise" else payload.get("frequency_hz")
            info = _guard(lambda: gen.upload(
                w, amplitude_vpp=amplitude, offset_v=offset,
                frequency_hz=float(freq) if freq else None, channel=channel))
            info["seam"] = wf.seam_residuals(w.samples)
            info["seamless"] = wf.is_seamless(w.samples)
            session.last_build = info
            if payload.get("output") is not None:
                gen.set_output(channel, bool(payload["output"]))
            return {"applied": info, "state": session.state()}

    # -- output ------------------------------------------------------------

    @app.post("/api/output")
    def output(payload: dict = Body(default_factory=dict)):
        gen = _need()
        ch = int(payload.get("channel", 1))
        on = bool(payload.get("on", False))
        with session.lock:
            _guard(lambda: gen.set_output(ch, on))
        return session.state()

    @app.post("/api/load")
    def load(payload: dict = Body(default_factory=dict)):
        gen = _need()
        ch = int(payload.get("channel", 1))
        value = payload.get("load", "INF")
        with session.lock:
            _guard(lambda: gen.set_load(ch, str(value)))
        return session.state()

    @app.post("/api/park")
    def park():
        """Outputs off, DC 0 V. Never fails — it is the way out of trouble."""
        with session.lock:
            try:
                session.gen.park()
            except Exception:
                pass
        return session.state()

    @app.post("/api/recover")
    def recover():
        """Device-clear a wedged instrument. The way back without the cable."""
        with session.lock:
            ok = session.gen.recover()
        return {"recovered": bool(ok), "state": session.state()}

    # -- laser power -------------------------------------------------------
    # The same CH1 output, commanded in amps. It lives here rather than in its
    # own process because only one owner can hold the VISA session, and it
    # takes the session's lock so a ramp and a waveform upload cannot
    # interleave on the wire. See rigol_dg1022z.laser for the physics.

    @app.get("/api/laser")
    def laser_state():
        lp = getattr(app.state, "laser", None)
        if lp is None:
            return {"available": False, "reason": "laser control not enabled "
                                                  "on this generator"}
        if not session.ok:
            return {"available": False, "reason": session.error or "not connected"}
        return lp.state()

    def _laser():
        lp = getattr(app.state, "laser", None)
        if lp is None:
            raise HTTPException(503, "laser control not enabled on this generator")
        _need()
        return lp

    def _laser_guard(fn):
        try:
            return fn()
        except (PermissionError, ReservationError) as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(503, str(exc))

    @app.post("/api/laser/enable")
    def laser_enable():
        return _laser_guard(lambda: _laser().enable())

    @app.post("/api/laser/disable")
    def laser_disable():
        return _laser_guard(lambda: _laser().disable())

    @app.post("/api/laser/current")
    def laser_current(payload: dict = Body(default_factory=dict)):
        """Ramp to an injection current, in amps. Needs the controls enabled."""
        lp = _laser()
        if payload.get("amps") is None:
            raise HTTPException(400, "give amps")
        return _laser_guard(lambda: lp.request_current(float(payload["amps"])))

    @app.post("/api/laser/modulate")
    def laser_modulate(payload: dict = Body(default_factory=dict)):
        """A sine of +/- amps (peak) at hz about the present current, no step.

        Needs the controls enabled. Again while modulating: retune.
        """
        lp = _laser()
        if payload.get("amps") is None or payload.get("hz") is None:
            raise HTTPException(400, "give amps (the peak, e.g. 0.1 for "
                                     "+/-0.1 A) and hz")
        return _laser_guard(lambda: lp.modulate(float(payload["amps"]),
                                                float(payload["hz"])))

    @app.post("/api/laser/unmodulate")
    def laser_unmodulate():
        """Wind the modulation down to the steady current. Gated by nothing."""
        return _laser_guard(lambda: _laser().unmodulate())

    @app.post("/api/laser/off")
    def laser_off():
        """Ramp to -10 V. Gated by nothing at all."""
        return _laser_guard(lambda: _laser().off())

    @app.post("/api/laser/release")
    def laser_release():
        """Hand CH1 to the waveform page: lift the reservation, drive nothing.

        For bench work with MOD IN unplugged. Moves nothing; the laser view
        refuses every command until /api/laser/reserve.
        """
        return _laser_guard(lambda: _laser().release())

    @app.post("/api/laser/reserve")
    def laser_reserve():
        """Take CH1 back for the laser, as the panel's bring-up does.

        DC inside the envelope is adopted as it is; anything else becomes DC
        0 V with the output on (1.0 A on the dial, if MOD IN is plugged in).
        """
        return _laser_guard(lambda: _laser().reclaim())

    @app.post("/api/laser/config")
    def laser_config(payload: dict = Body(default_factory=dict)):
        """Dial reading, slew rate and guard rails."""
        lp = _laser()

        def apply_all():
            if payload.get("front_panel_a") is not None:
                lp.set_front_panel_current(float(payload["front_panel_a"]))
            if payload.get("slew_v_per_s") is not None:
                lp.set_slew(float(payload["slew_v_per_s"]))
            if (payload.get("min_amps") is not None
                    or payload.get("max_amps") is not None):
                lp.set_limits_amps(payload.get("min_amps"), payload.get("max_amps"))
            return lp.state()
        return _laser_guard(apply_all)

    return app


def start(session: WfgSession) -> None:
    """Bring the generator up. Never raises — mirrors the panel's other starts."""
    session.start()


def stop(session: WfgSession) -> None:
    """Outputs off, then release. Never raises."""
    session.stop()


def serve(host: str = "127.0.0.1", port: int = 8090,
          laser: bool = True,
          resource: Optional[str] = None, simulate: bool = False) -> None:
    """Run the page standalone."""
    import uvicorn
    session = WfgSession(resource, simulate=simulate)
    app = create_app(session, manage_lifecycle=True, laser=laser)
    print(f"DG1022Z page on http://{host}:{port}/"
          + ("  [SIMULATED]" if simulate else ""))
    uvicorn.run(app, host=host, port=port, timeout_graceful_shutdown=5)


def main() -> None:
    import argparse
    p = argparse.ArgumentParser(description="Run the DG1022Z web page.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--resource", default=None,
                   help="VISA resource; omitted means discover")
    p.add_argument("--sim", action="store_true")
    p.add_argument("--no-laser", action="store_true",
                   help="omit /api/laser/* and do not reserve the channel")
    a = p.parse_args()
    # By keyword: `laser` sits between `port` and `resource`, so positional
    # arguments put the resource string into the laser flag and the sim flag
    # into the resource. It had never bitten because the panel builds the app
    # itself and never calls this.
    serve(host=a.host, port=a.port, laser=not a.no_laser,
          resource=a.resource, simulate=a.sim)


if __name__ == "__main__":
    main()
