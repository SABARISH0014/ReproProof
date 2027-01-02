"""How long this computer slept, so that a job can say that sleep used up its time."""

import sys
import time

# The two clocks differ by less than this without any sleep.
SLEPT_SECONDS = 1.0


def asleep_seconds() -> float:
    """Return the sleep since the start of the system. Only differences matter."""
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.windll.kernel32
        kernel.GetTickCount64.restype = ctypes.c_ulonglong
        awake = ctypes.c_ulonglong()
        # The first clock goes on during sleep, the second one stands still.
        kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake))
        return float(kernel.GetTickCount64() / 1_000 - awake.value / 10_000_000)
    if sys.platform == "linux":
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(
            time.CLOCK_MONOTONIC
        )
    return 0.0
