"""NYSE trading calendar (regular full-day holidays). Unscheduled closures cannot be
predicted; the price-freshness check in run.py catches them (the run then stops or
falls back to a late run using the last close the data actually has)."""
import datetime as dt


def _easter(year):
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return dt.date(year, month, day)


def _nth_weekday(year, month, weekday, n):
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(year, month, weekday):
    d = dt.date(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d, saturday_rule=True):
    if d.weekday() == 5:
        return d - dt.timedelta(days=1) if saturday_rule else None
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


def holidays(year):
    h = set()
    ny = _observed(dt.date(year, 1, 1), saturday_rule=False)  # NYSE does not close Fri Dec 31
    if ny:
        h.add(ny)
    h.add(_nth_weekday(year, 1, 0, 3))          # Martin Luther King Jr. Day
    h.add(_nth_weekday(year, 2, 0, 3))          # Washington's Birthday
    h.add(_easter(year) - dt.timedelta(days=2))  # Good Friday
    h.add(_last_weekday(year, 5, 0))            # Memorial Day
    if year >= 2022:
        h.add(_observed(dt.date(year, 6, 19)))  # Juneteenth
    h.add(_observed(dt.date(year, 7, 4)))       # Independence Day
    h.add(_nth_weekday(year, 9, 0, 1))          # Labor Day
    h.add(_nth_weekday(year, 11, 3, 4))         # Thanksgiving
    h.add(_observed(dt.date(year, 12, 25)))     # Christmas
    return h


def is_trading_day(d):
    return d.weekday() < 5 and d not in holidays(d.year)


def last_trading_day(year, month):
    d = dt.date(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d
