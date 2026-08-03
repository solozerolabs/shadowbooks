"""Read what the connector actually posted into QuickBooks.

READ ONLY, enforced rather than promised: `query()` is the single exit to
Intuit and it refuses any path but the read-only query endpoint. Nothing in this
package can create, update, or delete a QuickBooks object.

That restraint is the whole point of the tool. There is exactly one writer per
chart of accounts, and it is the connector -- a second writer does not hedge the
risk, it doubles the books. Two systems crediting the same revenue account turn
a $100 month into $200, and the damage stays invisible until somebody
reconciles by hand.
"""
from __future__ import annotations

import collections
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

# Prod by default. Point QBO_API_BASE at
# https://sandbox-quickbooks.api.intuit.com/v3/company to rehearse against a
# sandbox company -- the writer's --post belongs there until the checker has
# refereed it for a full month.
API = os.environ.get("QBO_API_BASE", "https://quickbooks.api.intuit.com/v3/company")
MINOR_VERSION = "75"

# Scanned to tell "the connector posted nothing" apart from "the connector
# posted something we did not look at". Both read as zero; only one is fine.
KNOWN_TXN_ENTITIES = ("JournalEntry", "Deposit", "SalesReceipt", "Invoice", "Purchase", "Payment")

PAGE = 200


class QBOError(RuntimeError):
    pass


def _realm() -> str:
    realm = os.environ.get("QBO_REALM_ID", "")
    if not realm.isdigit():
        raise QBOError(f"QBO_REALM_ID is missing or not numeric: {realm!r}")
    return realm


def _token() -> str:
    token = os.environ.get("QBO_ACCESS_TOKEN", "")
    if not token:
        raise QBOError("QBO_ACCESS_TOKEN is not set (refresh it first)")
    return token


def query(sql: str) -> dict:
    """The only call this package makes to Intuit, and it is a read.

    Everything else in here goes through this function, so read-only is a
    property of the module rather than a habit of its callers.
    """
    url = (
        f"{API}/{_realm()}/query"
        f"?query={urllib.parse.quote(sql)}&minorversion={MINOR_VERSION}"
    )
    req = urllib.request.Request(url)  # GET; no data= anywhere in this module
    req.add_header("Authorization", f"Bearer {_token()}")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp).get("QueryResponse", {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()[:300]
        if exc.code == 401:
            raise QBOError(f"QBO rejected the token (401). Refresh it. {body}") from exc
        raise QBOError(f"QBO query failed {exc.code}: {body}") from exc


def _escape(value: str) -> str:
    """QBO's SQL dialect takes single-quoted literals and escapes with a backslash."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def entity_counts(start: str, end: str) -> dict[str, int]:
    """How many of each transaction type sit in the period.

    A zero on the mapped side is ambiguous on its own. This is what makes it
    readable: no JournalEntry rows but forty SalesReceipt rows means the
    connector posts a shape this run did not compare, not that it posted
    nothing.
    """
    counts: dict[str, int] = {}
    for entity in KNOWN_TXN_ENTITIES:
        sql = (
            f"select count(*) from {entity} "
            f"where TxnDate >= '{_escape(start)}' and TxnDate <= '{_escape(end)}'"
        )
        try:
            counts[entity] = int(query(sql).get("totalCount", 0))
        except QBOError:
            # Not every entity is queryable on every company file. An entity we
            # cannot count is recorded as unknown, never as zero.
            counts[entity] = -1
    return counts


def _fetch_all(entity: str, start: str, end: str) -> list[dict]:
    rows: list[dict] = []
    position = 1
    while True:
        sql = (
            f"select * from {entity} "
            f"where TxnDate >= '{_escape(start)}' and TxnDate <= '{_escape(end)}' "
            f"startposition {position} maxresults {PAGE}"
        )
        page = query(sql).get(entity, [])
        rows.extend(page)
        if len(page) < PAGE:
            return rows
        position += PAGE


def to_cents(amount) -> int:
    """Money, so Decimal(str(...)) rather than float arithmetic.

    `0.29 * 100` is 28.999999999999996 in binary floating point, and int() of
    that is 28 -- a penny lost per line, silently, forever.
    """
    return int((Decimal(str(amount)) * 100).to_integral_value())


def totals_from_docs(docs: list[dict]) -> tuple[dict[str, int], int]:
    """Fold documents into signed cents per account. Pure; no network.

    Sign convention: DEBIT positive, CREDIT negative -- the ordinary accounting
    one. Revenue accounts are credit-normal, so a month of sales appears here as
    a NEGATIVE number. The comparison layer flips that once, in one place,
    instead of every caller guessing.

    Split out from the fetch so the test exercises THIS function rather than a
    copy of it -- the sign convention is the single likeliest thing to get
    wrong, and a test that reimplements it proves only that the copy agrees.
    """
    totals: collections.Counter[str] = collections.Counter()
    lines_seen = 0
    for doc in docs:
        for line in doc.get("Line", []):
            detail = line.get("JournalEntryLineDetail") or {}
            posting = detail.get("PostingType")
            account = (detail.get("AccountRef") or {}).get("name")
            if not posting or not account:
                continue  # a description-only line carries no money
            cents = to_cents(line.get("Amount", 0))
            totals[account] += cents if posting == "Debit" else -cents
            lines_seen += 1
    return dict(totals), lines_seen


def company_start_date() -> str | None:
    """When this company file begins. A connector importing transactions from
    before it is importing somebody else's history.

    `select *`, not a column projection: QBO answers
    "Property CompanyStartDate not found for Entity CompanyInfo" with a 400 to
    the narrower query. The first version of this asked for the column, caught
    the 400, and returned None -- so the guard downstream was silently inert
    and every pre-start month kept reading OK. A guard that fails open without
    saying so is worse than no guard: it looks like coverage.
    """
    try:
        got = query("select * from CompanyInfo")
    except QBOError as exc:
        print(f"shadowbooks: could not read the company start date ({exc}); "
              "the pre-start-date guard is OFF for this run.", file=sys.stderr)
        return None
    rows = got.get("CompanyInfo") or []
    return (rows[0].get("CompanyStartDate") or None) if rows else None


def account_totals(start: str, end: str, entity: str = "JournalEntry") -> dict:
    docs = _fetch_all(entity, start, end)
    by_account, lines_seen = totals_from_docs(docs)
    return {
        "entity": entity,
        "period_start": start,
        "period_end": end,
        "doc_count": len(docs),
        "line_count": lines_seen,
        "by_account": by_account,
    }
