"""Read one month of Stripe activity, classified the way Stripe classifies it.

READ ONLY, and that is the design rather than a limitation.

This started life as a script that WROTE a summary journal entry into
QuickBooks, as the cheap alternative to a connector. One adversarial review
returned thirteen findings against its money math, every one the same shape: we
were decoding Stripe's data ourselves. Enumerating balance-transaction types,
attributing products through invoice lookups, splitting out collected tax,
allocating multi-product invoices, inventing a period identity and an
idempotency key to go with it. That is a connector, rebuilt worse.

So it reads. Stripe publishes `reporting_category` as the accounting-
authoritative classification of a balance transaction -- the same field its own
Balance report groups by. Summing that field needs no type enumeration, no
product attribution, and no opinion from us about what a dispute means.
Whatever Stripe invents next lands in its own bucket instead of vanishing.
"""
from __future__ import annotations

import calendar
import collections
import datetime as dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo

STRIPE = "https://api.stripe.com/v1"

# Books are kept on wall-clock time; Stripe stamps everything UTC. Bounding the
# month in UTC pushed every charge after 5pm Pacific on the last day into the
# next month, every month.
DEFAULT_TZ = "America/Los_Angeles"


class StripeError(RuntimeError):
    pass


def _key() -> str:
    for name in ("STRIPE_API_KEY", "STRIPE_SECRET_KEY", "STRIPE_SETUP_KEY"):
        if os.environ.get(name):
            return os.environ[name]
    raise StripeError(
        "no Stripe key in the environment (tried STRIPE_API_KEY, "
        "STRIPE_SECRET_KEY, STRIPE_SETUP_KEY)"
    )


def get(path: str, **params) -> dict:
    url = f"{STRIPE}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {_key()}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise StripeError(f"stripe {path} failed {exc.code}: {exc.read().decode()[:300]}") from exc


def get_all(path: str, **params) -> list[dict]:
    """Page fully. A partial read here would understate the month in silence."""
    out: list[dict] = []
    after = None
    while True:
        page = get(path, limit=100, **({"starting_after": after} if after else {}), **params)
        out.extend(page["data"])
        if not page.get("has_more") or not page["data"]:
            return out
        after = page["data"][-1]["id"]


def month_bounds(month: str, tz_name: str = DEFAULT_TZ) -> tuple[int, int, str, str]:
    """Half-open [start, end) in the books' timezone, as Unix seconds.

    Half-open deliberately: an inclusive end at 23:59:59 drops anything in the
    final second, and two months built that way share no boundary instant to
    check against each other.

    Also returns the first and last calendar day, which is how QuickBooks wants
    a period expressed -- it has no notion of an instant.
    """
    year, mon = (int(x) for x in month.split("-"))
    if not 1 <= mon <= 12:
        raise ValueError(f"not a month: {month!r}")
    tz = zoneinfo.ZoneInfo(tz_name)
    start = dt.datetime(year, mon, 1, tzinfo=tz)
    end = dt.datetime(year + (mon == 12), mon % 12 + 1, 1, tzinfo=tz)
    last = calendar.monthrange(year, mon)[1]
    return (
        int(start.timestamp()),
        int(end.timestamp()),
        f"{year:04d}-{mon:02d}-01",
        f"{year:04d}-{mon:02d}-{last:02d}",
    )


# Categories that move money between the Stripe balance and somewhere external
# -- a bank account, or a Stripe Capital loan. They are not revenue and not
# expense; they are the balance draining. Summing them alongside charges makes
# `gross` come out as "charges minus payouts", which matches no account in any
# chart and reports a false discrepancy every month that money actually landed.
#
# A category absent from this set counts as gross. That is the deliberate
# default: an unknown category shows up as a delta rather than vanishing, and a
# visible delta gets investigated where a silent omission does not.
MOVEMENT_CATEGORIES = frozenset({
    "payout", "payout_reversal",
    "topup", "topup_reversal",
    "transfer", "transfer_reversal",
    "financing_payout", "financing_payout_reversal",
    "financing_paydown", "financing_paydown_reversal",
})


def category_of(txn: dict) -> str:
    """The bucket a balance transaction belongs to.

    Falls back to `type` so an unrecognised row stays VISIBLE and stays summed.
    Dropping it is what turns a $100 dispute into silence. This lives in its own
    function so the test exercises THIS code rather than a copy of it -- inlined,
    a mutant that dropped uncategorised rows passed the test that was meant to
    catch exactly that.
    """
    return txn.get("reporting_category") or f"uncategorised:{txn['type']}"


def summarise_rows(txns: list[dict], month: str, tz_name: str = DEFAULT_TZ) -> dict:
    """Sum already-fetched rows. Split from the fetch so tests need no network."""
    gross: collections.Counter[str] = collections.Counter()
    fees: collections.Counter[str] = collections.Counter()
    for txn in txns:
        category = category_of(txn)
        gross[category] += txn["amount"]
        fees[category] += txn["fee"]

    # Split before summing. Payouts and transfers drain the balance; they are
    # not sales, and the revenue accounts they would otherwise contaminate hold
    # no record of them.
    total_gross = sum(v for c, v in gross.items() if c not in MOVEMENT_CATEGORIES)
    total_movement = sum(v for c, v in gross.items() if c in MOVEMENT_CATEGORIES)
    total_fees = sum(fees.values())

    _, _, first_day, last_day = month_bounds(month, tz_name)
    return {
        "month": month,
        "period_start": first_day,
        "period_end": last_day,
        "tz": tz_name,
        "txn_count": len(txns),
        "gross": dict(gross),
        "fees": dict(fees),
        "total_gross": total_gross,
        "total_fees": total_fees,
        "total_movement": total_movement,
        # What the Stripe balance did over the month: what came in, less what
        # Stripe took, less what was paid out. This is the number that faces
        # the clearing account, and it is the only one of the three that a
        # payout is allowed to touch.
        "balance_change": total_gross - total_fees + total_movement,
        "uncategorised": sorted(c for c in gross if c.startswith("uncategorised:")),
    }


def summarise(month: str, tz_name: str = DEFAULT_TZ) -> dict:
    start, end, _, _ = month_bounds(month, tz_name)
    # `created[lt]`, not `[lte]` -- the half-open bound above is only honest if
    # the query using it is half-open too.
    txns = get_all("balance_transactions", **{"created[gte]": start, "created[lt]": end})
    return summarise_rows(txns, month, tz_name)


def canonical_month(value: str) -> str:
    """'2026-5' and ' 2026-05 ' are the same month; make them the same string."""
    year, mon = (int(x) for x in value.strip().split("-"))
    if not 1 <= mon <= 12:
        raise ValueError(f"not a month: {value!r}")
    return f"{year:04d}-{mon:02d}"


def last_complete_month(tz_name: str = DEFAULT_TZ) -> str:
    """The last month that has actually finished, in the books' timezone.

    Computed in the books' zone, not UTC: at 6pm Pacific on August 31 it is
    already September in UTC, and the UTC answer would name August -- a month
    still in progress.
    """
    today = dt.datetime.now(zoneinfo.ZoneInfo(tz_name))
    return (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
