"""How long to wait between Instagram requests.

Its own module, with no imports beyond the standard library, so the
browser-driving code can use it without dragging yt-dlp in at load time.
"""

import random
from datetime import datetime, timedelta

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


# A working day, local time, as fractional hours: up between 6:45 and 7:30,
# in bed between 5:45 and 6:30pm. The scheduled run draws fresh from both
# every night so bedtime is never the same minute twice.
WAKE_RANGE = (6.75, 7.5)
BED_RANGE = (17.75, 18.5)


def night_length(now: datetime, wake: float, bed: float) -> float:
    """Seconds to sleep until `wake` o'clock if `now` is outside [wake, bed);
    0 during the day. Pure so it can be checked without waiting a night.

    Compared as datetimes, not fractional hours: the hours version dropped
    microseconds, so a sleep that ended in the same second as the drawn
    wake time read as still-night and logged a zero-length "bed"."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    morning = midnight + timedelta(hours=wake)
    bedtime = midnight + timedelta(hours=bed)
    if morning <= now < bedtime:
        return 0.0
    if now >= bedtime:
        morning += timedelta(days=1)
    return (morning - now).total_seconds()


def until_wake(now: datetime, wake: float) -> float:
    """Seconds until the next `wake` o'clock -- tomorrow's if today's has
    passed. For ending a day early (reel budget spent, roster done)."""
    morning = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=wake)
    if morning <= now:
        morning += timedelta(days=1)
    return (morning - now).total_seconds()
