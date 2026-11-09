"""rigol-dg1022z — driver, waveform synthesis and web surface for a Rigol DG1022Z.

The generator that drives the Mephisto laser's current modulation input on the
xsphere rig, replacing the DG822 that was there before. Two parts worth knowing
apart:

* :mod:`rigol_dg1022z.waveforms` builds normalised buffers — DC, sine, a Dirac
  comb of sinusoids with Monte-Carlo phases, and band-limited noise — all of
  them periodic in the buffer by construction, so the wrap is seamless. Pure
  numpy; no instrument needed.
* :mod:`rigol_dg1022z.device` is the instrument itself: VISA, binary arbitrary
  upload, and the hard-won details (8192-point buffer, ASCII upload wedges it,
  a device clear is the way back). It also holds channel RESERVATIONS: an
  envelope the session itself enforces on a channel wired to something a
  wrong level would damage, so no caller can get round it. See
  :mod:`rigol_dg1022z.reservation`.

::

    from rigol_dg1022z import DG1022Z, waveforms as wf

    with DG1022Z(simulate=True) as gen:
        gen.set_load(1, "INF")
        comb = wf.dirac_comb(100, 1000, 100, iterations=2000)
        gen.upload(comb, amplitude_vpp=4.0)
        gen.set_output(1, True)
"""

from .device import (CHANNELS, DAC_MAX, MAX_AMPLITUDE_VPP, MAX_DC_V, DG1022Z,
                     DG1022ZError, ReservationError, discover,
                     resource_for_serial)
from .waveforms import (MAX_POINTS, MIN_POINTS, SEAM_OK, Waveform, comb, dc,
                        dirac_comb, is_seamless, noise, seam_residuals, sine,
                        spectrum)

__version__ = "0.1.0"

__all__ = [
    "DG1022Z", "DG1022ZError", "ReservationError", "discover",
    "resource_for_serial",
    "CHANNELS", "DAC_MAX", "MAX_DC_V", "MAX_AMPLITUDE_VPP",
    "Waveform", "dc", "sine", "comb", "dirac_comb", "noise",
    "seam_residuals", "is_seamless", "spectrum",
    "MAX_POINTS", "MIN_POINTS", "SEAM_OK",
    "__version__",
]
