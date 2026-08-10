"""Assertions that fail when the logic breaks, not when it changes shape.

Every case here was written by breaking the thing it covers first and checking
the assertion went red. A test that passes against the bug is decoration, and
the expensive way to find that out is in production. Three of these exist
because a mutant survived an earlier version of this file.

    python -m shadowbooks --self-test
"""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import zoneinfo
from pathlib import Path

from . import compare as cmp
from . import qbo, stripe

TZ = stripe.DEFAULT_TZ


def _month_maths() -> None:
    # Adjacent months share one instant exactly: no gap, no overlap.
    for year, mon in [(2026, 1), (2026, 5), (2026, 12), (2026, 3), (2026, 11)]:
        _, end, _, _ = stripe.month_bounds(f"{year}-{mon:02d}")
        nxt, _, _, _ = stripe.month_bounds(f"{year + (mon == 12)}-{mon % 12 + 1:02d}")
        assert end == nxt, f"{year}-{mon} ends {end}, next starts {nxt}"

    # March and November cross a DST transition and are still real months.
    mar_start, mar_end, _, _ = stripe.month_bounds("2026-03")
    assert (mar_end - mar_start) == 31 * 86400 - 3600, "March runs an hour short (DST)"
    nov_start, nov_end, _, _ = stripe.month_bounds("2026-11")
    assert (nov_end - nov_start) == 30 * 86400 + 3600, "November runs an hour long (DST)"

    # 6pm Pacific on the last day is already next month in UTC. The bug this
    # bound replaced put every such charge into the following month.
    late = dt.datetime(2026, 5, 31, 18, 0, tzinfo=zoneinfo.ZoneInfo(TZ))
    may_start, may_end, _, _ = stripe.month_bounds("2026-05")
    assert may_start <= late.timestamp() < may_end, "evening Pacific on the 31st stays in May"

    assert stripe.canonical_month("2026-5") == stripe.canonical_month(" 2026-05 ") == "2026-05"
    assert stripe.month_bounds("2026-05")[3] == "2026-05-31"
    assert stripe.month_bounds("2026-02")[3] == "2026-02-28"  # not a leap year
    assert stripe.month_bounds("2024-02")[3] == "2024-02-29"  # this one is

    for bad in ("2026-13", "2026-0"):
        try:
            stripe.canonical_month(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{bad} should not parse as a month")


def _stripe_side() -> None:
    # An unrecognised row stays visible and stays summed. Dropping it is what
    # turns a $100 dispute into silence.
    rows = [{"reporting_category": "charge", "amount": 10000, "fee": 320},
            {"reporting_category": None, "type": "something_new", "amount": -5000, "fee": 0}]
    summary = stripe.summarise_rows(rows, "2026-05")
    assert summary["gross"]["uncategorised:something_new"] == -5000
    assert summary["total_gross"] == 5000
    assert summary["total_fees"] == 320
    assert summary["balance_change"] == 4680
    assert summary["total_movement"] == 0
    assert summary["uncategorised"] == ["uncategorised:something_new"]

    # A payout drains the balance. It is not a sale, and the revenue accounts
    # it would otherwise be compared against hold no trace of it.
    with_payout = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 100000, "fee": 3200},
         {"reporting_category": "payout", "amount": -96800, "fee": 0}], "2026-05")
    assert with_payout["total_gross"] == 100000, "a payout is not revenue"
    assert with_payout["total_movement"] == -96800
    assert with_payout["balance_change"] == 0, "everything collected was paid out"

    # An unknown category counts as gross rather than disappearing: visible as
    # a delta beats silently absent.
    novel = stripe.summarise_rows(
        [{"reporting_category": "some_new_thing", "amount": 500, "fee": 0}], "2026-05")
    assert novel["total_gross"] == 500 and novel["total_movement"] == 0


def _je(account: str, amount, posting: str) -> dict:
    return {"Line": [{"Amount": amount,
                      "JournalEntryLineDetail": {"PostingType": posting,
                                                 "AccountRef": {"name": account}}}]}


def _qbo_side() -> None:
    # Money, not floats: 0.29 * 100 is 28.999999999999996 in binary.
    assert qbo.to_cents(0.29) == 29
    assert qbo.to_cents("0.07") == 7
    assert qbo.to_cents(1234.56) == 123456

    # Debit positive, credit negative -- asserted on the real function.
    totals, lines = qbo.totals_from_docs([_je("Sales", 100.00, "Credit"),
                                          _je("Stripe Fees", 3.20, "Debit")])
    assert totals == {"Sales": -10000, "Stripe Fees": 320}, totals
    assert lines == 2

    # A description-only line carries no money and must not count as one.
    totals, lines = qbo.totals_from_docs([{"Line": [{"Description": "memo"}]}])
    assert totals == {} and lines == 0

    # Two documents hitting one account accumulate rather than overwrite.
    totals, _ = qbo.totals_from_docs([_je("Sales", 10.00, "Credit"),
                                      _je("Sales", 5.00, "Credit")])
    assert totals == {"Sales": -1500}, totals


MAPPING = {"Sales": "gross", "Stripe Fees": "fees",
           "Stripe Clearing": "clearing", "Sales Tax Payable": "ignore"}


def _books(gross: int, fees: int) -> dict:
    """A connector's entry for a month: credit revenue, debit fees, debit cash."""
    return {"entity": "JournalEntry", "period_start": "2026-05-01", "period_end": "2026-05-31",
            "doc_count": 1, "line_count": 3,
            "by_account": {"Sales": -gross, "Stripe Fees": fees,
                           "Stripe Clearing": gross - fees}}


def _comparison() -> None:
    stripe_side = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 100000, "fee": 3200}], "2026-05")

    agreed = cmp.compare(stripe_side, _books(100000, 3200), MAPPING)
    assert agreed["status"] == "OK", agreed["deltas"]
    assert all(d["delta_cents"] == 0 for d in agreed["deltas"])

    # The sign flip is real: had gross NOT been negated, a correct month would
    # read as a 2,000.00 delta. This is the assertion that caught it.
    naive = [d for d in agreed["deltas"] if d["bucket"] == "gross"][0]
    assert naive["qbo_cents"] == 100000, "revenue is credit-normal and must be flipped once"

    # A connector that drops a penny is caught.
    off = cmp.compare(stripe_side, _books(99999, 3200), MAPPING)
    assert off["status"] == "DISCREPANCY"
    assert [d for d in off["deltas"] if d["bucket"] == "gross"][0]["delta_cents"] == 1

    # ...unless the run was told a penny is acceptable.
    assert cmp.compare(stripe_side, _books(99999, 3200), MAPPING,
                       tolerance_cents=1)["status"] == "OK"

    # Every bucket is checked, and each is pinned by value. Asserting only the
    # overall status let two mutants live: one that stopped comparing fees and
    # one that stopped comparing net both kept the suite green, because gross
    # alone was enough to fail the cases above.
    for gross_c, fees_c, expect in [(100000, 3300, "fees"), (100000, 3200, None)]:
        got = cmp.compare(stripe_side, _books(gross_c, fees_c), MAPPING)
        by = {d["bucket"]: d["delta_cents"] for d in got["deltas"]}
        assert set(by) == {"gross", "fees", "clearing", "payouts"}, by
        if expect == "fees":
            assert by["fees"] == -100, by      # books overstate the fee by $1
            assert by["clearing"] == 100, by   # and understate the balance by the same
            assert got["status"] == "DISCREPANCY"
        else:
            assert by == {"gross": 0, "fees": 0, "clearing": 0, "payouts": 0}, by

    # A fee-only error must be caught even though gross agrees exactly.
    fee_only = cmp.compare(stripe_side, _books(100000, 4000), MAPPING)
    assert fee_only["status"] == "DISCREPANCY"
    assert [d for d in fee_only["deltas"] if d["bucket"] == "gross"][0]["delta_cents"] == 0

    # BOTH directions, and the overstatement is the one that matters. A
    # tolerance compared without abs() lets every negative delta through, so
    # books reporting MORE revenue than Stripe collected would read as OK --
    # precisely the damage a second writer does. A mutation probe found this
    # hole; the original test only ever under-reported.
    over = cmp.compare(stripe_side, _books(100500, 3200), MAPPING)
    over_gross = [d for d in over["deltas"] if d["bucket"] == "gross"][0]
    assert over["status"] == "DISCREPANCY"
    assert over_gross["delta_cents"] == -500
    assert not over_gross["within_tolerance"], "an overstatement must not pass tolerance"

    # The same thing at full size: a doubled month, the signature of two
    # writers on one chart of accounts.
    assert cmp.compare(stripe_side, _books(200000, 6400), MAPPING)["status"] == "DISCREPANCY"

    # Tolerance is symmetric or it is not a tolerance.
    assert cmp.compare(stripe_side, _books(100001, 3200), MAPPING,
                       tolerance_cents=1)["status"] == "OK"
    assert cmp.compare(stripe_side, _books(100002, 3200), MAPPING,
                       tolerance_cents=1)["status"] == "DISCREPANCY"

    # Money in an account nobody mapped blocks OK and gets named.
    stray = _books(100000, 3200)
    stray["by_account"]["Some New Account"] = 4200
    strayed = cmp.compare(stripe_side, stray, MAPPING)
    assert strayed["status"] == "DISCREPANCY"
    assert strayed["unmapped_accounts"] == ["Some New Account"]
    # ...and its money is NOT folded into a bucket, which would hide it as zero.
    assert all(d["delta_cents"] == 0 for d in strayed["deltas"]), \
        "an unmapped account must not silently land in a bucket"

    # An ignored account is excluded from every bucket without blocking OK.
    taxed = _books(100000, 3200)
    taxed["by_account"]["Sales Tax Payable"] = -900
    assert cmp.compare(stripe_side, taxed, MAPPING)["status"] == "OK"

    # A Stripe row with no reporting_category blocks OK even when totals agree.
    odd_rows = [{"reporting_category": "charge", "amount": 100000, "fee": 3200},
                {"reporting_category": None, "type": "mystery", "amount": 0, "fee": 0}]
    odd = cmp.compare(stripe.summarise_rows(odd_rows, "2026-05"), _books(100000, 3200), MAPPING)
    assert odd["status"] == "DISCREPANCY", "an unclassified Stripe row is not a clean month"

    # THE REGRESSION. A month where the money actually landed in the bank.
    # Stripe reports the payout as a negative balance transaction; the books
    # record the charge in revenue and the payout as the clearing account
    # draining into Mercury. Summing the payout into gross -- which this did
    # until a screenshot of the real payout mapping exposed it -- reported a
    # false discrepancy the exact size of the payout, every single month.
    paid_out = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 100000, "fee": 3200},
         {"reporting_category": "payout", "amount": -96800, "fee": 0}], "2026-05")
    real_books = {"entity": "JournalEntry", "period_start": "2026-05-01",
                  "period_end": "2026-05-31", "doc_count": 2, "line_count": 4,
                  "by_account": {"Sales": -100000, "Stripe Fees": 3200,
                                 "Stripe Clearing": 0,     # filled then drained
                                 "Mercury Checking": 96800}}
    mapping = {**MAPPING, "Mercury Checking": "payouts"}
    settled = cmp.compare(paid_out, real_books, mapping)
    assert settled["status"] == "OK", settled["deltas"]
    assert {d["bucket"]: d["delta_cents"] for d in settled["deltas"]} == \
        {"gross": 0, "fees": 0, "clearing": 0, "payouts": 0}

    # And a payout the books never recorded still shows up.
    lost = {**real_books, "by_account": {**real_books["by_account"], "Stripe Clearing": 96800,
                                         "Mercury Checking": 0}}
    assert cmp.compare(paid_out, lost, mapping)["status"] == "DISCREPANCY"

    # THE BANK LEG. Before the payouts bucket, the deposit side of a payout was
    # mapped to ignore and therefore invisible: books writing the WRONG amount
    # into the bank account read as a clean month, because clearing only checks
    # what left Stripe, never what arrived. This is the hole the bucket closes.
    short_deposit = {**real_books,
                     "by_account": {**real_books["by_account"], "Mercury Checking": 90000}}
    shorted = cmp.compare(paid_out, short_deposit, mapping)
    assert shorted["status"] == "DISCREPANCY", "a wrong bank deposit must not read OK"
    assert [d for d in shorted["deltas"] if d["bucket"] == "payouts"][0]["delta_cents"] == 6800

    # The stripe side faces movement with ONE sign flip: a payout drains the
    # balance (negative), and lands in the bank as a debit (positive).
    ok_payouts = [d for d in settled["deltas"] if d["bucket"] == "payouts"][0]
    assert ok_payouts["stripe_cents"] == 96800, "movement must be flipped to face the bank debit"

    # A bank account still mapped to ignore keeps the old blindness -- the
    # payouts bucket then reads 96,800 against nothing, which is the report
    # telling you the mapping predates the bucket rather than staying silent.
    legacy = cmp.compare(paid_out, real_books, {**MAPPING, "Mercury Checking": "ignore"})
    assert legacy["status"] == "DISCREPANCY", "an unmapped bank leg must surface, not vanish"

    # THE IMPORTANT ONE. Two empty sides agree perfectly and prove nothing.
    nothing = {"entity": "JournalEntry", "doc_count": 0, "line_count": 0,
               "by_account": {}, "period_start": "", "period_end": ""}
    empty = cmp.compare(stripe.summarise_rows([], "2026-05"), nothing, MAPPING)
    assert empty["status"] == "NO_DATA", "nothing-vs-nothing must never report OK"

    # One-sided, which is what a wrongly-guessed entity type looks like: Stripe
    # moved money and the compared side read nothing. This must NOT collapse
    # into NO_DATA -- the books being silent about a real month is the finding.
    one_sided = cmp.compare(stripe_side, nothing, MAPPING)
    assert one_sided["status"] == "DISCREPANCY", "a silent ledger for a real month is a finding"
    assert [d for d in one_sided["deltas"] if d["bucket"] == "gross"][0]["delta_cents"] == 100000

    # And the reverse: books posted a month Stripe knows nothing about.
    ghost = cmp.compare(stripe.summarise_rows([], "2026-05"), _books(100000, 3200), MAPPING)
    assert ghost["status"] == "DISCREPANCY", "entries with no Stripe activity behind them"


def _period_guard() -> None:
    # A month that ends before the books begin cannot belong to this entity in
    # this period, however perfectly the two sides agree about the number.
    # Every bucket read 0.00 and the status read OK while the books carried a
    # personal transaction from three months before the company file existed;
    # arithmetic agreement is not entity membership, and nothing was asking.
    stripe_side = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 50000, "fee": 1480}], "2026-05")
    books = {"entity": "JournalEntry", "period_start": "2026-05-01",
             "period_end": "2026-05-31", "doc_count": 1, "line_count": 3,
             "by_account": {"Sales": -50000, "Stripe Fees": 1480,
                            "Stripe Clearing": 48520}}

    clean = cmp.compare(stripe_side, books, MAPPING)
    assert clean["status"] == "OK", "control: without a start date this still reconciles"

    guarded = cmp.compare(stripe_side, books, MAPPING, books_start="2026-08-01")
    assert guarded["status"] == "DISCREPANCY", "a pre-start month must not read OK"
    assert guarded["before_books_start"] == "2026-08-01"
    assert "2026-08-01" in cmp.render(guarded)
    assert "before" in cmp.render(guarded).lower()

    # A month that STARTS before but ends after is a partial period, still worth
    # naming -- half its transactions cannot belong to the entity.
    aug = cmp.compare(stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 50000, "fee": 1480}], "2026-07"),
        {**books, "period_start": "2026-07-01", "period_end": "2026-07-31"},
        MAPPING, books_start="2026-07-15")
    assert aug["status"] == "DISCREPANCY", "a period straddling the start date is a finding"

    # A month wholly after the start date is unaffected.
    ok = cmp.compare(stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 50000, "fee": 1480}], "2026-09"),
        {**books, "period_start": "2026-09-01", "period_end": "2026-09-30"},
        MAPPING, books_start="2026-08-01")
    assert ok["status"] == "OK", ok.get("before_books_start")
    assert ok["before_books_start"] is None

    # No start date supplied: the guard is silent, never a false alarm.
    assert cmp.compare(stripe_side, books, MAPPING, books_start=None)["status"] == "OK"

    # THE WIRING, not just the logic. The first version of company_start_date
    # asked QBO for one column; QBO 400s that ("Property CompanyStartDate not
    # found for Entity CompanyInfo"), the except swallowed it, None came back,
    # and the guard above was silently inert against real books while every
    # assertion in this function still passed. The unit tests were green and
    # the feature did nothing. So: pin the query shape, and pin that a failure
    # is announced rather than quietly disarming the guard.
    seen = []
    real_query = qbo.query
    try:
        qbo.query = lambda sql: seen.append(sql) or {
            "CompanyInfo": [{"CompanyStartDate": "2026-08-01"}]}
        assert qbo.company_start_date() == "2026-08-01"
        assert seen == ["select * from CompanyInfo"], \
            f"CompanyInfo rejects column projection; must select *, got {seen}"

        def boom(sql):
            raise qbo.QBOError("simulated 400")
        qbo.query = boom
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert qbo.company_start_date() is None
        assert "guard is OFF" in err.getvalue(), \
            "a guard that disarms itself must say so; silence reads as coverage"
    finally:
        qbo.query = real_query


def _mapping_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "m.json"
        path.write_text(json.dumps({"accounts": {"Sales": "gross"}}))
        assert cmp.load_mapping(path) == {"Sales": "gross"}

        path.write_text(json.dumps({"accounts": {"Sales": "revenue"}}))
        try:
            cmp.load_mapping(path)
        except cmp.MappingError:
            pass
        else:
            raise AssertionError("a typo'd bucket must be rejected, not ignored")

        path.write_text(json.dumps({"accounts": {}}))
        try:
            cmp.load_mapping(path)
        except cmp.MappingError:
            pass
        else:
            raise AssertionError("an empty mapping maps nothing and must be rejected")


def _mercury() -> None:
    from . import mercury as mc

    # Only settled money reconciles: pending, failed, cancelled are listed,
    # never matched -- a pending $25k transfer is not in any ledger yet.
    txns = [
        {"status": "sent", "postedAt": "2026-05-10T17:00:00Z", "amount": -100.0,
         "counterpartyName": "Fly.io", "mercuryCategory": "Software",
         "generalLedgerCodeName": None, "kind": "externalTransfer"},
        {"status": "pending", "postedAt": None, "amount": 25000.0,
         "counterpartyName": "Bank of America", "mercuryCategory": None,
         "generalLedgerCodeName": None, "kind": "externalTransfer"},
        # 2026-06-01T02:00Z is still May 31 in Los Angeles -- the same
        # boundary the stripe side already defends.
        {"status": "sent", "postedAt": "2026-06-01T02:00:00Z", "amount": -50.0,
         "counterpartyName": "Anthropic", "mercuryCategory": "Software",
         "generalLedgerCodeName": None, "kind": "cardTransaction"},
    ]
    settled, pending = mc.split_settled(txns, "2026-05")
    assert [t["counterpartyName"] for t in settled] == ["Fly.io", "Anthropic"], settled
    assert len(pending) == 1 and pending[0]["amount"] == 25000.0

    # QBO register extraction: Purchases are money out, Deposits money in,
    # and only rows on the named bank account count.
    purchases = [{"TxnDate": "2026-05-10", "TotalAmt": 100.0,
                  "AccountRef": {"name": "Mercury Checking 7227"},
                  "EntityRef": {"name": "Fly.io"},
                  "Line": [{"AccountBasedExpenseLineDetail":
                            {"AccountRef": {"name": "Hosting"}}}]},
                 {"TxnDate": "2026-05-11", "TotalAmt": 60.0,
                  "AccountRef": {"name": "Some Other Bank"},
                  "Line": []}]
    deposits = [{"TxnDate": "2026-05-12", "TotalAmt": 485.20,
                 "DepositToAccountRef": {"name": "Mercury Checking 7227"},
                 "Line": [{"DepositLineDetail": {"AccountRef": {"name": "Stripe Balance"}}}]}]
    rows = mc.qbo_register(purchases, deposits, "Mercury Checking 7227")
    assert [(r["cents"], r["category"]) for r in rows] == \
        [(-10000, "Hosting"), (48520, "Stripe Balance")], rows

    # Matching: amount must agree exactly, dates within the window; every
    # unmatched row is NAMED on its own side. Two same-amount rows consume
    # one match each rather than sharing it.
    mrows = [{"date": "2026-05-10", "cents": -10000, "merchant": "Fly.io",
              "mercury_category": "Software"},
             {"date": "2026-05-20", "cents": -10000, "merchant": "Fly.io",
              "mercury_category": "Software"},
             {"date": "2026-05-25", "cents": -7500, "merchant": "Namespace",
              "mercury_category": None}]
    qrows = [{"date": "2026-05-11", "cents": -10000, "category": "Hosting"},
             {"date": "2026-05-21", "cents": -10000, "category": "Hosting"}]
    matched, mercury_only, qbo_only = mc.match(mrows, qrows, window_days=3)
    assert len(matched) == 2
    assert [r["merchant"] for r in mercury_only] == ["Namespace"]
    assert qbo_only == []

    # A date outside the window is not the same transaction.
    _, m_only, q_only = mc.match(
        [{"date": "2026-05-01", "cents": -10000, "merchant": "Fly.io",
          "mercury_category": None}],
        [{"date": "2026-05-30", "cents": -10000, "category": "Hosting"}], window_days=3)
    assert len(m_only) == 1 and len(q_only) == 1, "a month apart is two findings, not a match"

    # A payout booked twice -- the bank-feed deposit AND the connector's JE leg
    # for the same $485.20 -- is a double count, not a missing transaction. One
    # matches the single bank deposit; the leftover is a duplicate, not an orphan.
    matched2, m2, q2 = mc.match(
        [{"date": "2026-05-12", "cents": 48520, "merchant": "Stripe payout",
          "mercury_category": None}],
        [{"date": "2026-05-12", "cents": 48520, "category": "Stripe Balance"},
         {"date": "2026-05-12", "cents": 48520, "category": "(journal entry)"}],
        window_days=3)
    assert len(matched2) == 1 and not m2 and len(q2) == 1
    dupes, orphans = mc.flag_double_posts(matched2, q2, window_days=3)
    assert len(dupes) == 1 and dupes[0]["duplicate_of"] == "Stripe payout"
    assert orphans == [], "the twin of a matched bank row is a double-post, not an orphan"

    # A leftover with no matching bank movement is a genuine orphan, never mislabelled.
    d3, o3 = mc.flag_double_posts(
        [{"date": "2026-05-10", "cents": -10000, "merchant": "Fly.io"}],
        [{"date": "2026-05-20", "cents": -5000, "category": "External Payment"}], window_days=3)
    assert d3 == [] and len(o3) == 1, "a different amount is not a duplicate"

    # The double-post must reach the READER under its own heading, not hide as a
    # generic 'no bank transaction backs it' orphan.
    _, body = mc.render("2026-05", "Mercury Checking 7227", matched2, [], q2, [], None)
    assert "Booked twice" in body and "duplicates the Stripe payout match" in body, \
        "a double count must be named as one, not read as a missing transaction"

    # The audit prompt carries every row and the policy verbatim; the response
    # parser survives prose around the JSON and refuses garbage.
    prompt = mc.audit_prompt(
        [{"date": "2026-05-10", "merchant": "Fly.io", "cents": -10000,
          "mercury_category": "Software", "qbo_category": "Hosting"}],
        policy="Compute for the product is COGS, not R&D.")
    assert "Fly.io" in prompt and "COGS" in prompt and "Hosting" in prompt

    good = 'Here are the findings:\n[{"merchant": "Fly.io", "issue": "x", ' \
           '"suggested_account": "COGS compute"}]\nDone.'
    parsed = mc.parse_findings(good)
    assert parsed == [{"merchant": "Fly.io", "issue": "x",
                       "suggested_account": "COGS compute"}]
    assert mc.parse_findings("no json here") is None, "garbage must read as unavailable, not empty"
    assert mc.parse_findings("[]") == []

    # Journal entries touching the bank account are register rows too --
    # Bookkeep's payout leg IS the deposit; reading only Purchase/Deposit
    # would report the arrived payout as missing from the books.
    je = [{"TxnDate": "2026-05-12", "Line": [
        {"Amount": 485.20, "JournalEntryLineDetail": {
            "PostingType": "Debit", "AccountRef": {"name": "Mercury Checking 7227"}}},
        {"Amount": 485.20, "JournalEntryLineDetail": {
            "PostingType": "Credit", "AccountRef": {"name": "Stripe Balance"}}}]}]
    jrows = mc.je_register(je, "Mercury Checking 7227")
    assert [(r["cents"], r["category"]) for r in jrows] == [(48520, "(journal entry)")], jrows

    # Default account translation: Mercury's bullets become the QBO name.
    assert mc.default_qbo_name("Mercury Checking ••7227") == "Mercury Checking 7227"


def _writer() -> None:
    from . import writer as wr

    w = {"gross": "Sales", "fees": "Stripe Fees",
         "clearing": "Stripe Clearing", "payouts": "Mercury Checking"}
    summary = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 100000, "fee": 3200},
         {"reporting_category": "payout", "amount": -96800, "fee": 0}], "2026-05")
    entries = wr.build_entries(summary, w)

    # Period identity is deterministic and fits QBO's 21-char DocNumber.
    assert [e["DocNumber"] for e in entries] == ["SBK-202605-SALES", "SBK-202605-PAYOUT"]
    assert all(len(e["DocNumber"]) <= 21 for e in entries)
    assert all(e["TxnDate"] == "2026-05-31" for e in entries)

    # Every entry balances: a JE whose debits and credits disagree is not
    # bookkeeping, it is corruption with a DocNumber.
    for e in entries:
        signed = sum(qbo.to_cents(ln["Amount"])
                     * (1 if ln["JournalEntryLineDetail"]["PostingType"] == "Debit" else -1)
                     for ln in e["Line"])
        assert signed == 0, (e["DocNumber"], signed)

    # THE ACCEPTANCE HARNESS. The writer's output, fed through the checker,
    # must read OK with zero delta in every bucket. This is the whole design:
    # the auditor existed before the bookkeeper, and the bookkeeper does not
    # ship a month the auditor would flag.
    totals, lines = qbo.totals_from_docs(entries)
    booked = {"entity": "JournalEntry", "doc_count": len(entries), "line_count": lines,
              "by_account": totals, "period_start": "2026-05-01", "period_end": "2026-05-31"}
    verdict = cmp.compare(summary, booked, {**MAPPING, "Mercury Checking": "payouts"})
    assert verdict["status"] == "OK", verdict["deltas"]
    assert all(d["delta_cents"] == 0 for d in verdict["deltas"]), verdict["deltas"]

    # A month with nothing paid out posts no payout entry.
    quiet = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 100000, "fee": 3200}], "2026-05")
    assert [e["DocNumber"] for e in wr.build_entries(quiet, w)] == ["SBK-202605-SALES"]

    # A net topup month flips the payout legs rather than posting a negative.
    topped = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 100000, "fee": 3200},
         {"reporting_category": "topup", "amount": 50000, "fee": 0}], "2026-05")
    totals_t, lines_t = qbo.totals_from_docs(wr.build_entries(topped, w))
    booked_t = {"entity": "JournalEntry", "doc_count": 2, "line_count": lines_t,
                "by_account": totals_t, "period_start": "2026-05-01",
                "period_end": "2026-05-31"}
    flipped = cmp.compare(topped, booked_t, {**MAPPING, "Mercury Checking": "payouts"})
    assert flipped["status"] == "OK", flipped["deltas"]

    # Refunds exceeding sales is a shape this writer refuses to guess at.
    refundy = stripe.summarise_rows(
        [{"reporting_category": "refund", "amount": -5000, "fee": 0}], "2026-05")
    try:
        wr.build_entries(refundy, w)
    except wr.WriterError:
        pass
    else:
        raise AssertionError("a negative-gross month must be refused, not posted")

    # Idempotency: an entry whose DocNumber already exists is not re-posted.
    assert wr.missing_entries(entries, {"SBK-202605-SALES"}) == [entries[1]]
    assert wr.missing_entries(entries, set()) == entries

    # THE ONE-WRITER RULE, as code. Foreign entries in the period mean another
    # writer is active on this chart of accounts, and a second writer does not
    # hedge the first -- it doubles the books.
    docs = [{"DocNumber": "BKStrSale050126usdVgb"}, {"DocNumber": "SBK-202605-SALES"}, {}]
    assert wr.foreign_docnums(docs) == ["(no DocNumber)", "BKStrSale050126usdVgb"]

    # The writer must satisfy its own checker BY CONFIGURATION: an account it
    # posts to must carry the same bucket in the checker's mapping, or the
    # tool would flag its own entries every month.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "m.json"
        path.write_text(json.dumps({
            "accounts": {"Sales": "gross", "Stripe Fees": "fees",
                         "Stripe Clearing": "clearing", "Mercury Checking": "ignore"},
            "writer": w}))
        try:
            wr.load_writer_accounts(path)
        except wr.WriterError as exc:
            assert "Mercury Checking" in str(exc)
        else:
            raise AssertionError("a writer/checker bucket mismatch must be rejected")

        path.write_text(json.dumps({"accounts": {"Sales": "gross"}}))
        try:
            wr.load_writer_accounts(path)
        except wr.WriterError:
            pass
        else:
            raise AssertionError("a mapping with no writer block cannot post")


def _drift() -> None:
    # A delta that reverses next month is timing. One that holds direction two
    # months running is the finding the README told the reader to chase by
    # hand; this makes the report do the chasing.
    def result_with(month: str, deltas: dict) -> dict:
        return {"month": month,
                "deltas": [{"bucket": b, "delta_cents": c} for b, c in deltas.items()]}

    history = [{"month": "2026-05", "status": "DISCREPANCY",
                "deltas": {"gross": 0, "fees": -2378, "clearing": 2378}}]

    # Same bucket, same direction, adjacent months: flagged.
    warned = cmp.drift_warnings(history, result_with("2026-06", {"fees": -1900}))
    assert len(warned) == 1 and "fees" in warned[0], warned

    # A delta that REVERSED is timing doing what timing does: silence.
    assert cmp.drift_warnings(history, result_with("2026-06", {"fees": 1900})) == []

    # A gap between months proves nothing about persistence: silence.
    assert cmp.drift_warnings(history, result_with("2026-08", {"fees": -1900})) == []

    # December-to-January crosses a year boundary and is still adjacent.
    dec = [{"month": "2026-12", "status": "DISCREPANCY", "deltas": {"gross": 500}}]
    assert len(cmp.drift_warnings(dec, result_with("2027-01", {"gross": 300}))) == 1

    # A re-run supersedes: the month's LAST row is its verdict, so a
    # discrepancy that a re-run cleared (the in-flight-sync false positive,
    # which happened on the first real run here) must not count as drift.
    rerun = history + [{"month": "2026-05", "status": "OK",
                        "deltas": {"gross": 0, "fees": 0, "clearing": 0}}]
    assert cmp.drift_warnings(rerun, result_with("2026-06", {"fees": -1900})) == []

    # A bucket the old history never recorded (payouts predates it): silence,
    # not a KeyError.
    assert cmp.drift_warnings(history, result_with("2026-06", {"payouts": -1900})) == []

    # No history at all -- the first month ever run: silence.
    assert cmp.drift_warnings([], result_with("2026-06", {"fees": -1900})) == []


def _reports() -> None:
    stripe_side = stripe.summarise_rows(
        [{"reporting_category": "charge", "amount": 100000, "fee": 3200}], "2026-05")
    result = cmp.compare(stripe_side, _books(99999, 3200), MAPPING)
    with tempfile.TemporaryDirectory() as tmp:
        paths = cmp.write_reports(result, tmp)
        body = paths["markdown"].read_text()
        assert "DISCREPANCY" in body and "0.01" in body
        assert json.loads(paths["json"].read_text())["status"] == "DISCREPANCY"

        cmp.write_reports(result, tmp)  # a second run appends rather than truncates
        assert len(paths["history"].read_text().strip().splitlines()) == 2

    # Drift must reach the READER, not just the return value. A mutation probe
    # that cut the markdown wiring stayed green against the _drift tests above,
    # because they only ever called drift_warnings directly.
    with tempfile.TemporaryDirectory() as tmp:
        june = cmp.compare(stripe.summarise_rows(
            [{"reporting_category": "charge", "amount": 100000, "fee": 3200}], "2026-06"),
            _books(99999, 3200), MAPPING)
        Path(tmp, "history.jsonl").write_text(json.dumps(
            {"month": "2026-05", "status": "DISCREPANCY",
             "deltas": {"gross": 1, "fees": 0, "clearing": -1, "payouts": 0}}) + "\n")
        drifted = cmp.write_reports(june, tmp)["markdown"].read_text()
        assert "Persistent drift" in drifted and "`gross`" in drifted, \
            "a two-month same-direction delta must be named in the report"

    # Rendering must survive an empty month rather than dividing by zero widths.
    blank = cmp.compare(stripe.summarise_rows([], "2026-05"),
                        {"entity": "JournalEntry", "doc_count": 0, "line_count": 0,
                         "by_account": {}, "period_start": "", "period_end": ""}, MAPPING)
    assert "NO DATA" in cmp.render(blank)


def _qbo_refresh() -> None:
    import base64
    import urllib.parse
    from . import qbo_refresh as qr

    # The whole failure surface is the auth encoding: a wrong Basic header or an
    # unencoded body. Build the request and read it back -- no network.
    req = qr.build_refresh_request("client-abc", "secret-xyz", "RT-123")
    assert req.method == "POST" and req.full_url == qr.TOKEN_ENDPOINT
    basic = req.get_header("Authorization").split(" ", 1)[1]
    assert base64.b64decode(basic).decode() == "client-abc:secret-xyz", "Basic auth must be id:secret"
    assert req.get_header("Content-type") == "application/x-www-form-urlencoded"
    parsed = urllib.parse.parse_qs(req.data.decode())
    assert parsed == {"grant_type": ["refresh_token"], "refresh_token": ["RT-123"]}, parsed

    # A refresh token in the URL or query string would leak it into logs; it
    # belongs in the POST body only.
    assert "RT-123" not in req.full_url, "the refresh token must never ride in the URL"


def run() -> int:
    for check in (_month_maths, _stripe_side, _qbo_side, _comparison,
                  _period_guard, _mapping_file, _mercury, _qbo_refresh, _writer,
                  _drift, _reports):
        check()
    print("self-test OK")
    return 0
