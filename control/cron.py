"""Five-field cron expressions (minute hour day month weekday), evaluated in UTC.

Supports *, numbers, ranges (1-5), steps (*/15, 1-30/5) and lists (1,15). Weekday 0 and 7 are Sunday.
When both day and weekday are restricted, either may match, as in standard cron.
"""
from datetime import datetime, timedelta, timezone

FIELDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]


def parse(expr):
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError("a cron expression has five fields: minute hour day month weekday")
    sets = []
    for part, (lo, hi) in zip(parts, FIELDS):
        values = set()
        for item in part.split(","):
            rng, slash, step = item.partition("/")
            if rng == "*":
                a, b = lo, hi
            elif "-" in rng:
                a, b = (int(x) for x in rng.split("-", 1))
            else:
                a = b = int(rng)
                if slash:
                    b = hi  # "5/15" means 5-59/15
            s = int(step) if slash else 1
            if not lo <= a <= b <= hi or s < 1:
                raise ValueError(f"{item!r} is outside {lo}-{hi}")
            values.update(range(a, b + 1, s))
        sets.append(values)
    if 7 in sets[4]:
        sets[4].add(0)
    return sets, parts[2] != "*" and parts[4] != "*"


def next_after(expr, after):
    """The first time after `after` (an aware datetime) that expr matches."""
    (minutes, hours, days, months, weekdays), either_day = parse(expr)
    t = after.astimezone(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=1)
    end = t + timedelta(days=366 * 5)
    while t < end:
        if t.month not in months:
            t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
            continue
        dom, dow = t.day in days, t.isoweekday() % 7 in weekdays
        if not ((dom or dow) if either_day else (dom and dow)):
            t = t.replace(hour=0, minute=0) + timedelta(days=1)
            continue
        if t.hour not in hours:
            t = t.replace(minute=0) + timedelta(hours=1)
            continue
        if t.minute not in minutes:
            t += timedelta(minutes=1)
            continue
        return t
    raise ValueError("this schedule never runs")


if __name__ == "__main__":  # self-check: python cron.py
    base = datetime(2026, 12, 5, 10, 7, 30, tzinfo=timezone.utc)
    want = {
        "* * * * *": datetime(2026, 12, 5, 10, 8),
        "*/15 * * * *": datetime(2026, 12, 5, 10, 15),
        "0 2 * * *": datetime(2026, 12, 6, 2, 0),
        "30 9 * * 1-5": datetime(2026, 12, 7, 9, 30),  # 2026-12-05 is a Saturday
        "0 0 1 1 *": datetime(2027, 1, 1, 0, 0),
        "0 0 29 2 *": datetime(2028, 2, 29, 0, 0),
        "0 12 15 * 0": datetime(2026, 12, 6, 12, 0),  # Sunday matches before the 15th
        "5/20 10 * * 7": datetime(2026, 12, 6, 10, 5),
    }
    for expr, t in want.items():
        got = next_after(expr, base)
        assert got == t.replace(tzinfo=timezone.utc), (expr, got)
    for bad in ["* * * *", "60 * * * *", "a * * * *", "*/0 * * * *", "0 0 31 2 *", "5-1 * * * *"]:
        try:
            next_after(bad, base)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")
    print("cron ok")
