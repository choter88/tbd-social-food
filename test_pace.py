"""Smallest check that fails if the working-day clock breaks.

Run with: python test_pace.py
"""

from datetime import datetime

from ingest.pace import night_length


def test_night_length() -> None:
    wake, bed = 7.0, 18.0
    day = lambda h, m=0: datetime(2026, 9, 17, h, m)
    assert night_length(day(12), wake, bed) == 0          # midday: awake
    assert night_length(day(7), wake, bed) == 0           # exactly wake: awake
    assert night_length(day(3), wake, bed) == 4 * 3600    # small hours: until 7
    assert night_length(day(18), wake, bed) == 13 * 3600  # bedtime: until 7 tomorrow
    assert night_length(day(23, 30), wake, bed) == 7.5 * 3600
    assert night_length(day(6, 50), 6.75, 18.5) == 0      # fractional hours work
    # waking in the same second as the drawn wake time is morning, not night
    wake = 7 + 16 / 60 + 0.4 / 3600                       # 07:16:00.4
    woke = datetime(2026, 9, 21, 7, 16, 0, 400000)
    assert night_length(woke, wake, 18.0) == 0
    assert night_length(woke, wake + 1 / 3600, 18.0) == 1.0   # one second early: 1s


def test_until_wake() -> None:
    from ingest.pace import until_wake
    day = lambda h, m=0: datetime(2026, 9, 17, h, m)
    assert until_wake(day(3), 7.0) == 4 * 3600            # before wake: today
    assert until_wake(day(12), 7.0) == 19 * 3600          # after wake: tomorrow
    assert until_wake(day(7), 7.0) == 24 * 3600           # exactly wake: tomorrow


if __name__ == "__main__":
    test_night_length()
    test_until_wake()
    print("pace checks passed")
