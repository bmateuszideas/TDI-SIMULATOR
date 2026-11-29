from __future__ import annotations

import numpy as np

# numpy 2.0 renamed trapz -> trapezoid. The repo supports numpy>=1.26,<3
# (either name may exist). Import `trapezoid` from this module instead of
# using np.trapezoid/np.trapz directly, so results are identical across
# supported numpy versions.
trapezoid = np.trapezoid if hasattr(np, "trapezoid") else np.trapz

__all__ = ["trapezoid"]
