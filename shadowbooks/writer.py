"""Post the month into QuickBooks -- the writer half of shadowbooks.

    python -m shadowbooks.writer --month 2026-05           # dry run, prints the draft
    python -m shadowbooks.writer --month 2026-05 --post    # actually posts

THE ONE-WRITER RULE. There is exactly one writer per chart of accounts. This
module exists to BE that writer -- to replace a connector, never to run beside
one. Before posting it reads the period, and any journal entry it did not
write itself means another writer is active: it refuses, names the foreign
entries, and tells you to disconnect the other writer first. Two writers do
not hedge each other; they double the books.

THE AUDITOR CAME FIRST. The checker in this package predates the writer and
does not share its code: `qbo.py` remains read-only and is the only module the
checker trusts. Every draft is run through the checker BEFORE posting, and the
real books are re-checked after. A writer that ships a month its own auditor
would flag has no business posting it.

Idempotent by period identity: DocNumbers are deterministic per month
(SBK-YYYYMM-SALES, SBK-YYYYMM-PAYOUT), and an entry whose DocNumber already
exists in the books is skipped, never re-posted. Run it twice, get one month.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

from . import compare as cmp
from . import qbo, stripe

PREFIX = "SBK"
WRITER_BUCKETS = ("gross", "fees", "clearing", "payouts")


class WriterError(RuntimeError):
    pass


def _dollars(cents: int) -> float:
    # QBO wants a JSON number. Decimal division keeps two exact decimal places,
    # and the round-trip through to_cents is asserted in the self-test.
    return float(Decimal(cents) / 100)


def load_writer_accounts(path: str | Path) -> dict[str, str]:
    """The writer's target accounts, validated against the checker's mapping.

    An account the writer posts to must carry the same bucket in the checker's
    mapping -- otherwise the tool files entries its own auditor flags, every
    month, by configuration.
    """
    raw = json.loads(Path(path).read_text())
    writer = raw.get("writer")
    if not isinstance(writer, dict):
        raise WriterError(f"{path}: no 'writer' object; the writer needs one account "
                          f"per bucket {list(WRITER_BUCKETS)}")
    missing = [b for b in WRITER_BUCKETS if not writer.get(b)]
    if missing:
        raise WriterError(f"{path}: writer is missing bucket(s) {missing}")
    accounts = raw.get("accounts", {})
    for bucket, name in writer.items():
        if accounts.get(name) != bucket:
            raise WriterError(
                f"{path}: writer posts {name!r} as {bucket}, but the checker maps "
                f"that account to {accounts.get(name)!r}. The writer must satisfy "
                "its own checker; fix the mapping before posting anything.")
    return {b: writer[b] for b in WRITER_BUCKETS}


def _line(cents: int, posting: str, account: str, memo: str) -> dict:
    return {"Amount": _dollars(cents), "DetailType": "JournalEntryLineDetail",
            "Description": memo,
            "JournalEntryLineDetail": {"PostingType": posting,
                                       "AccountRef": {"name": account}}}


def build_entries(summary: dict, writer_accounts: dict[str, str]) -> list[dict]:
    """The month as journal entries. Pure; posts nothing.

    Sales entry: credit revenue, debit fees, debit clearing with the net.
    Payout entry: credit clearing, debit the bank -- the two halves the checker
    verifies as `clearing` (what left) and `payouts` (what arrived).
    """
    month, date = summary["month"], summary["period_end"]
    stamp = month.replace("-", "")
    gross, fees = summary["total_gross"], summary["total_fees"]
    movement = summary["total_movement"]
    w = writer_accounts

    if gross < 0 or fees < 0 or gross - fees < 0:
        # ponytail: refunds exceeding sales inverts every leg; post that rare
        # month by hand rather than trusting an untraveled code path with it.
        raise WriterError(f"{month}: gross {gross}c / fees {fees}c would need inverted "
                          "postings; this month wants a human, not a default")

    entries = []
    if gross or fees:
        lines = [_line(gross, "Credit", w["gross"], f"{month} gross (shadowbooks)")]
        if fees:
            lines.append(_line(fees, "Debit", w["fees"], f"{month} processor fees"))
        if gross - fees:
            lines.append(_line(gross - fees, "Debit", w["clearing"], f"{month} net to balance"))
        entries.append({"DocNumber": f"{PREFIX}-{stamp}-SALES", "TxnDate": date,
                        "PrivateNote": "posted by shadowbooks writer", "Line": lines})

    if movement:
        out = -movement  # a drain is negative on Stripe's side, a bank debit on ours
        posting = ("Debit", "Credit") if out > 0 else ("Credit", "Debit")
        out = abs(out)
        entries.append({"DocNumber": f"{PREFIX}-{stamp}-PAYOUT", "TxnDate": date,
                        "PrivateNote": "posted by shadowbooks writer",
                        "Line": [_line(out, posting[0], w["payouts"], f"{month} payout"),
                                 _line(out, posting[1], w["clearing"], f"{month} payout")]})

    for entry in entries:
        signed = sum(qbo.to_cents(ln["Amount"])
                     * (1 if ln["JournalEntryLineDetail"]["PostingType"] == "Debit" else -1)
                     for ln in entry["Line"])
        if signed != 0:
            raise WriterError(f"{entry['DocNumber']} does not balance ({signed}c); "
                              "refusing to post a corrupt entry")
    return entries


def missing_entries(entries: list[dict], existing_docnums: set) -> list[dict]:
    """Idempotency: only what the books do not already hold."""
    return [e for e in entries if e["DocNumber"] not in existing_docnums]


def foreign_docnums(docs: list[dict]) -> list[str]:
    """Journal entries this writer did not write. One of these in the period
    means another writer is active on this chart of accounts."""
    return sorted(str(d.get("DocNumber") or "(no DocNumber)") for d in docs
                  if not str(d.get("DocNumber", "")).startswith(f"{PREFIX}-"))


def _draft_verdict(summary: dict, entries: list[dict], mapping: dict) -> dict:
    """The checker's opinion of the draft, before Intuit ever sees it."""
    totals, lines = qbo.totals_from_docs(entries)
    booked = {"entity": "JournalEntry (draft)", "doc_count": len(entries),
              "line_count": lines, "by_account": totals,
              "period_start": summary["period_start"], "period_end": summary["period_end"]}
    return cmp.compare(summary, booked, mapping)


def _resolve_account_ids(names: list[str]) -> dict[str, str]:
    quoted = ", ".join(f"'{qbo._escape(n)}'" for n in names)
    got = qbo.query(f"select Id, Name from Account where Name in ({quoted})")
    found = {a["Name"]: a["Id"] for a in got.get("Account", [])}
    missing = sorted(set(names) - set(found))
    if missing:
        raise WriterError(f"accounts not found in QuickBooks: {missing}")
    return found


def _post_entry(entry: dict, account_ids: dict[str, str]) -> str:
    for line in entry["Line"]:
        ref = line["JournalEntryLineDetail"]["AccountRef"]
        ref["value"] = account_ids[ref["name"]]
    url = (f"{qbo.API}/{qbo._realm()}/journalentry"
           f"?minorversion={qbo.MINOR_VERSION}")
    req = urllib.request.Request(url, data=json.dumps(entry).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {qbo._token()}",
                                          "Accept": "application/json",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)["JournalEntry"]["Id"]
    except urllib.error.HTTPError as exc:
        raise WriterError(f"posting {entry['DocNumber']} failed {exc.code}: "
                          f"{exc.read().decode()[:300]}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="shadowbooks.writer", description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--month", help="YYYY-MM (default: last complete month)")
    parser.add_argument("--tz", default=stripe.DEFAULT_TZ)
    parser.add_argument("--mapping", default="mapping.json")
    parser.add_argument("--post", action="store_true",
                        help="actually post; the default is a dry run")
    parser.add_argument("--json", action="store_true", help="print the draft entries")
    args = parser.parse_args(argv)

    try:
        writer_accounts = load_writer_accounts(args.mapping)
        mapping = cmp.load_mapping(args.mapping)
        month = stripe.canonical_month(args.month or stripe.last_complete_month(args.tz))
        summary = stripe.summarise(month, args.tz)
        entries = build_entries(summary, writer_accounts)
    except (WriterError, cmp.MappingError, stripe.StripeError, ValueError) as exc:
        print(f"writer: {exc}", file=sys.stderr)
        return 1

    if not entries:
        print(f"{month}: nothing happened on Stripe; nothing to post")
        return 0

    # The draft faces the checker before Intuit ever sees it.
    verdict = _draft_verdict(summary, entries, mapping)
    print(cmp.render(verdict))
    if args.json:
        print(json.dumps(entries, indent=2))
    if verdict["status"] != "OK":
        print(f"\nwriter: the draft does not satisfy the checker "
              f"({verdict['status']}); not posting", file=sys.stderr)
        return 1

    if not args.post:
        print(f"\ndry run: would post {len(entries)} entries "
              f"({', '.join(e['DocNumber'] for e in entries)}). Pass --post to do it.")
        return 0

    try:
        period_docs = qbo._fetch_all("JournalEntry", summary["period_start"],
                                     summary["period_end"])
        foreign = foreign_docnums(period_docs)
        if foreign:
            print("writer: another writer is active on this chart of accounts.\n"
                  "Refusing to post beside it -- two writers double the books.\n"
                  "Foreign entries this period:\n  "
                  + "\n  ".join(foreign)
                  + "\nDisconnect the other writer (or point QBO_REALM_ID at your "
                    "sandbox company), then re-run.", file=sys.stderr)
            return 1

        todo = missing_entries(entries, {d.get("DocNumber") for d in period_docs})
        for entry in entries:
            if entry not in todo:
                print(f"{entry['DocNumber']}: already in the books; skipped")
        if todo:
            ids = _resolve_account_ids(
                sorted({ln["JournalEntryLineDetail"]["AccountRef"]["name"]
                        for e in todo for ln in e["Line"]}))
            for entry in todo:
                print(f"{entry['DocNumber']}: posted as Id {_post_entry(entry, ids)}")

        # And the auditor gets the last word, against the REAL books.
        after = qbo.account_totals(summary["period_start"], summary["period_end"])
        final = cmp.compare(summary, after, mapping)
        print("\n" + cmp.render(final))
        return 0 if final["status"] == "OK" else 2
    except (WriterError, qbo.QBOError) as exc:
        print(f"writer: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
