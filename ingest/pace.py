"""How long to wait between Instagram requests.

Its own module, with no imports beyond the standard library, so the
browser-driving code can use it without dragging yt-dlp in at load time.
"""

import random

# A uniform delay in a tight band is the wrong shape: repeated a few
# thousand times it is a metronome, and what gives it away is the missing
# spread, not the mean. Gaps between a person's
# actions are right-skewed -- mostly quick, occasionally very long because
# they stopped to read something.
LONG_BREAK_ODDS = 1 / 12          # about one gap in twelve
LONG_BREAK_RANGE = (4.0, 10.0)    # multiplied onto that gap


def jitter(lo: float, hi: float) -> float:
    """Seconds to wait: right-skewed across [lo, hi], occasionally far longer.

    Returns instead of sleeping because the callers wait differently -- code
    inside Playwright must use page.wait_for_timeout so the browser keeps
    servicing the page, while the batch loop uses time.sleep.
    """
    if hi < lo:
        lo, hi = hi, lo
    # Beta(2,5) clusters near lo with a natural tail toward hi; uniform is a
    # flat slab with hard edges, which is exactly the shape being avoided.
    delay = lo + (hi - lo) * random.betavariate(2, 5)
    if random.random() < LONG_BREAK_ODDS:
        delay *= random.uniform(*LONG_BREAK_RANGE)
    return delay
