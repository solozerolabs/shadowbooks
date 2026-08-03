"""Diff what Stripe says happened against what the connector posted.

Two things this deliberately refuses to do.

It does not call a match on empty inputs. A month with no Stripe activity and no
posted entries agrees perfectly and proves nothing; that is reported as NO_DATA,
never as OK. A green light earned by having nothing to check is the most
expensive kind of false confidence.

It does not quietly ignore an account it was not told about. Anything posted to
an unmapped account is named in the report and blocks OK. The alternative --
summing only the accounts in the mapping -- means the one account nobody thought
to configure is exactly the one whose drift never surfaces.
"""
from __future__ import annotations

import json
from pathlib import Path

# Where each side's money is expected to land.
#   gross    -- revenue accounts, credit-normal
#   fees     -- processor fee expense, debit-normal
#   clearing -- the Stripe balance/undeposited-funds asset, debit-normal
#   payouts  -- the far side of balance movement: the bank account a payout
#               lands in, the loan a paydown services. Debit-normal.
#   ignore   -- known and deliberately excluded (tax liability)
BUCKETS = ("gross", "fees", "clearing", "payouts", "ignore")


class MappingError(ValueError):
    pass


def load_mapping(path: str | Path) -> dict[str, str]:
    raw = json.loads(Path(path).read_text())
    accounts = raw.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        raise MappingError(f"{path}: expected a non-empty object under 'accounts'")
    bad = {a: b for a, b in accounts.items() if b not in BUCKETS}
    if bad:
        raise MappingError(f"{path}: unknown bucket(s) {bad}; valid buckets are {list(BUCKETS)}")
    return accounts


def _bucket_totals(by_account: dict[str, int], mapping: dict[str, str]) -> tuple[dict, list[str]]:
    """Fold QBO's signed cents into buckets, and name what fell outside them."""
    totals = dict.fromkeys(BUCKETS, 0)
    unmapped = []
    for account, signed in by_account.items():
        bucket = mapping.get(account)
        if bucket is None:
            unmapped.append(account)
            continue
        totals[bucket] += signed
    return totals, sorted(unmapped)


def compare(stripe_summary: dict, qbo_totals: dict, mapping: dict[str, str],
            tolerance_cents: int = 0, books_start: str | None = None) -> dict:
    """Line the two sides up in one sign convention and subtract.

    QBO arrives debit-positive. Revenue is credit-normal, so the gross bucket is
    negated exactly once, here, to face Stripe's money-in-is-positive gross.
    Fees and clearing are debit-normal and need no flip.

    `books_start` is the company file's start date. A period reaching back
    before it cannot belong to this entity in this period no matter how
    exactly the two sides agree, and agreement is all the arithmetic can see.
    This exists because a month once read OK on every bucket while the books
    carried a personal transaction from three months before the company file
    began: two systems agreeing about a number says nothing about whose number
    it is.
    """
    buckets, unmapped = _bucket_totals(qbo_totals["by_account"], mapping)

    lines = [
        ("gross", stripe_summary["total_gross"], -buckets["gross"]),
        ("fees", stripe_summary["total_fees"], buckets["fees"]),
        # The clearing account tracks the Stripe balance, so it faces the
        # balance CHANGE -- gross less fees less payouts -- not gross less fees.
        # Comparing it against the latter reports a false discrepancy the exact
        # size of the month's payouts, every month money actually landed.
        ("clearing", stripe_summary["balance_change"], buckets["clearing"]),
        # The bank leg. Clearing checks what LEFT Stripe; this checks what
        # ARRIVED. With the bank account in ignore, books writing the wrong
        # deposit amount read as a clean month -- exactly the half of the payout
        # nobody was watching. Movement is negative when money drains, and it
        # lands in the bank as a debit, so one flip here and nowhere else.
        #
        # This only stays honest because account_totals reads the CONNECTOR's
        # entity, not the whole bank ledger: a bank-feed expense hitting the
        # same account posts as Purchase, never as the connector's JournalEntry.
        ("payouts", -stripe_summary["total_movement"], buckets["payouts"]),
    ]
    deltas = [
        {"bucket": name, "stripe_cents": s, "qbo_cents": q, "delta_cents": s - q,
         "within_tolerance": abs(s - q) <= tolerance_cents}
        for name, s, q in lines
    ]

    empty = stripe_summary["txn_count"] == 0 and qbo_totals["line_count"] == 0
    uncategorised = stripe_summary.get("uncategorised", [])
    # Straddling counts: half a period's transactions predating the books is
    # still half a period that cannot belong here.
    pre_start = (books_start
                 if books_start and stripe_summary["period_start"] < books_start
                 else None)
    if empty:
        status = "NO_DATA"
    elif (all(d["within_tolerance"] for d in deltas) and not unmapped
          and not uncategorised and not pre_start):
        status = "OK"
    else:
        status = "DISCREPANCY"

    return {
        "month": stripe_summary["month"],
        "period": [stripe_summary["period_start"], stripe_summary["period_end"]],
        "tz": stripe_summary["tz"],
        "status": status,
        "tolerance_cents": tolerance_cents,
        "deltas": deltas,
        "unmapped_accounts": unmapped,
        "uncategorised_stripe": uncategorised,
        "before_books_start": pre_start,
        "stripe": {"txn_count": stripe_summary["txn_count"],
                   "by_category": stripe_summary["gross"],
                   "fees_by_category": stripe_summary["fees"],
                   "total_movement": stripe_summary["total_movement"]},
        "qbo": {"entity": qbo_totals["entity"], "doc_count": qbo_totals["doc_count"],
                "line_count": qbo_totals["line_count"],
                "by_account": qbo_totals["by_account"],
                "entity_counts": qbo_totals.get("entity_counts", {})},
    }


def _money(cents: int) -> str:
    return f"{cents / 100:,.2f}"


def render(result: dict) -> str:
    head = {"OK": "OK -- the two sides agree",
            "NO_DATA": "NO DATA -- nothing on either side; this is not a pass",
            "DISCREPANCY": "DISCREPANCY"}[result["status"]]
    out = [f"# {result['month']} -- {head}", "",
           f"Period {result['period'][0]} .. {result['period'][1]} ({result['tz']})", "",
           "| bucket | stripe | quickbooks | delta |", "|---|---:|---:|---:|"]
    for d in result["deltas"]:
        flag = "" if d["within_tolerance"] else "  **<-**"
        out.append(f"| {d['bucket']} | {_money(d['stripe_cents'])} | "
                   f"{_money(d['qbo_cents'])} | {_money(d['delta_cents'])}{flag} |")

    stripe, qbo = result["stripe"], result["qbo"]
    out += ["", f"Stripe balance transactions: {stripe['txn_count']}  |  "
                f"QuickBooks {qbo['entity']} lines: {qbo['line_count']} "
                f"across {qbo['doc_count']} documents"]

    counts = {k: v for k, v in (qbo.get("entity_counts") or {}).items() if v}
    if counts and not qbo["line_count"]:
        out += ["", "Nothing was compared, but the period is not empty in QuickBooks. "
                    "The connector may post a shape this run did not read:",
                "", "".join(f"- {k}: {'unknown' if v < 0 else v}\n" for k, v in counts.items())]

    if result.get("before_books_start"):
        out += ["", "## This period reaches back before the books begin", "",
                f"The company file starts {result['before_books_start']}, and this period "
                f"starts {result['period'][0]}. Whatever the two sides agree about, these "
                "transactions cannot belong to this entity in this period -- they are a "
                "connector importing history that predates the books. Agreement about a "
                "number is not evidence about whose number it is."]

    if result["unmapped_accounts"]:
        out += ["", "## Unmapped accounts", "",
                "Money landed here and the mapping does not say what it is. "
                "Until each is mapped or explicitly ignored, this month cannot read OK.", ""]
        out += [f"- `{a}` ({_money(qbo['by_account'][a])})" for a in result["unmapped_accounts"]]

    if result["uncategorised_stripe"]:
        out += ["", "## Stripe rows with no reporting_category", "",
                "Summed and shown, never dropped:", ""]
        out += [f"- `{c}`" for c in result["uncategorised_stripe"]]

    if stripe["by_category"]:
        out += ["", "## Stripe by reporting_category", "",
                "| category | gross | fees | net |", "|---|---:|---:|---:|"]
        for cat in sorted(stripe["by_category"]):
            g = stripe["by_category"][cat]
            f = stripe["fees_by_category"].get(cat, 0)
            out.append(f"| {cat} | {_money(g)} | {_money(f)} | {_money(g - f)} |")

    if qbo["by_account"]:
        out += ["", "## QuickBooks by account (debit-positive)", "",
                "| account | signed |", "|---|---:|"]
        out += [f"| {a} | {_money(v)} |" for a, v in sorted(qbo["by_account"].items())]

    out += ["", "---", "",
            "Net across all Stripe categories tends to zero once every payout settles; "
            "a standing balance is money still held at Stripe, not an error.",
            "",
            "A timing delta is not automatically a defect. Stripe's balance transactions "
            "are cash-basis by nature; a connector posting on accrual will legitimately "
            "disagree at month edges. Persistent deltas in the same direction are the "
            "signal worth chasing."]
    return "\n".join(out)


def _prev_month(month: str) -> str:
    year, mon = (int(x) for x in month.split("-"))
    return f"{year - (mon == 1):04d}-{mon - 1 or 12:02d}"


def drift_warnings(history_rows: list[dict], result: dict) -> list[str]:
    """Name the deltas that held direction across adjacent months.

    The README's guidance -- a delta that reverses is timing, a delta that
    persists is real -- was prose, and prose has no oracle. This executes it.

    Each month's LAST history row is its verdict: the in-flight-sync false
    positive reads as a discrepancy that a re-run clears, and counting the
    superseded row would flag drift that a human already ruled out.
    """
    latest: dict[str, dict] = {}
    for row in history_rows:
        latest[row["month"]] = row
    prev = latest.get(_prev_month(result["month"]))
    if prev is None:  # a gap proves nothing about persistence
        return []
    out = []
    for d in result["deltas"]:
        now = d["delta_cents"]
        before = prev["deltas"].get(d["bucket"], 0)
        if now and before and (now > 0) == (before > 0):
            out.append(f"`{d['bucket']}`: {_money(before)} last month, {_money(now)} now -- "
                       "same direction two months running. This is not month-edge timing; "
                       "timing reverses.")
    return out


def write_reports(result: dict, out_dir: str | Path) -> dict[str, Path]:
    """Markdown to read, JSON to diff, JSONL to watch a trend build."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    month = result["month"]

    history_path = out_dir / "history.jsonl"
    prior = [json.loads(line) for line in
             history_path.read_text().splitlines()] if history_path.exists() else []
    drift = drift_warnings(prior, result)

    body = render(result)
    if drift:
        body += "\n\n## Persistent drift\n\n" + "\n".join(f"- {w}" for w in drift)

    paths = {"markdown": out_dir / f"{month}.md", "json": out_dir / f"{month}.json"}
    paths["markdown"].write_text(body + "\n")
    paths["json"].write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")

    row = {"month": month, "status": result["status"],
           "deltas": {d["bucket"]: d["delta_cents"] for d in result["deltas"]},
           "unmapped": result["unmapped_accounts"]}
    with history_path.open("a") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    paths["history"] = history_path
    return paths
