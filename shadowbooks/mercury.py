"""The expense side: what the bank says happened vs what the books recorded.

    python -m shadowbooks.mercury --month 2026-08
    python -m shadowbooks.mercury --month 2026-08 --no-audit

Two layers, deliberately separate:

DETERMINISTIC (drives the exit code): every settled Mercury transaction is
matched against the QuickBooks register for that bank account -- Purchases,
Deposits, and journal-entry legs -- by exact amount within a date window.
Unmatched rows on either side are named. Money the bank moved that the books
never recorded, or books entries no bank transaction backs, is a discrepancy
no opinion can argue with.

ADVISORY (never touches the exit code): both Mercury and QuickBooks attach a
category to each transaction, and both can be wrong. Once a month the matched
rows -- merchant, amount, and both categories -- are handed to a frontier
model to flag misclassifications against your written policy. The model reads
and comments; it categorises nothing, posts nothing, and its silence or
absence (no API key, --no-audit) never turns a red month green. The checker
stays a checker.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.request
import zoneinfo
from pathlib import Path

from . import qbo, stripe

MERCURY = "https://api.mercury.com/api/v1"
AUDIT_MODEL = os.environ.get("SHADOWBOOKS_AUDIT_MODEL", "claude-fable-5")


class MercuryError(RuntimeError):
    pass


# ---------------------------------------------------------------- mercury side

def _mercury_get(path: str) -> dict:
    token = os.environ.get("MERCURY_API_TOKEN", "")
    if not token:
        raise MercuryError("MERCURY_API_TOKEN is not set")
    req = urllib.request.Request(f"{MERCURY}/{path}")
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise MercuryError(f"mercury {path.split('?')[0]} failed {exc.code}: "
                           f"{exc.read().decode()[:300]}") from exc


def split_settled(txns: list[dict], month: str,
                  tz_name: str = stripe.DEFAULT_TZ) -> tuple[list[dict], list[dict]]:
    """Settled-in-month vs still-pending. Only settled money reconciles.

    postedAt is UTC; the month boundary lives in the books' timezone -- the
    same edge the Stripe side defends, defended again here.
    """
    tz = zoneinfo.ZoneInfo(tz_name)
    settled, pending = [], []
    for txn in txns:
        if txn.get("status") == "pending":
            pending.append(txn)
            continue
        posted = txn.get("postedAt")
        if txn.get("status") != "sent" or not posted:
            continue  # failed / cancelled move no money
        local = dt.datetime.fromisoformat(posted.replace("Z", "+00:00")).astimezone(tz)
        if local.strftime("%Y-%m") == month:
            settled.append({**txn, "_local_date": local.strftime("%Y-%m-%d")})
    return settled, pending


def mercury_rows(settled: list[dict]) -> list[dict]:
    return [{"date": t["_local_date"],
             "cents": qbo.to_cents(t["amount"]),
             "merchant": t.get("counterpartyName") or t.get("bankDescription") or "(unknown)",
             "mercury_category": t.get("mercuryCategory") or t.get("generalLedgerCodeName")}
            for t in settled]


def default_qbo_name(mercury_name: str) -> str:
    """'Mercury Checking ••7227' is 'Mercury Checking 7227' in QuickBooks."""
    return " ".join(mercury_name.replace("•", "").split())


# -------------------------------------------------------------------- qbo side

def qbo_register(purchases: list[dict], deposits: list[dict], bank: str) -> list[dict]:
    """The bank account's register: money out via Purchase, in via Deposit."""
    rows = []
    for doc in purchases:
        if (doc.get("AccountRef") or {}).get("name") != bank:
            continue
        line = next((ln for ln in doc.get("Line", [])
                     if "AccountBasedExpenseLineDetail" in ln), {})
        category = ((line.get("AccountBasedExpenseLineDetail") or {})
                    .get("AccountRef") or {}).get("name")
        rows.append({"date": doc["TxnDate"], "cents": -qbo.to_cents(doc.get("TotalAmt", 0)),
                     "payee": (doc.get("EntityRef") or {}).get("name"),
                     "category": category})
    for doc in deposits:
        if (doc.get("DepositToAccountRef") or {}).get("name") != bank:
            continue
        line = next((ln for ln in doc.get("Line", []) if "DepositLineDetail" in ln), {})
        category = ((line.get("DepositLineDetail") or {})
                    .get("AccountRef") or {}).get("name")
        rows.append({"date": doc["TxnDate"], "cents": qbo.to_cents(doc.get("TotalAmt", 0)),
                     "payee": None, "category": category})
    return rows


def je_register(journal_docs: list[dict], bank: str) -> list[dict]:
    """Journal-entry legs on the bank account. A connector's payout entry IS
    the deposit; skipping these reports every arrived payout as missing."""
    rows = []
    for doc in journal_docs:
        for line in doc.get("Line", []):
            detail = line.get("JournalEntryLineDetail") or {}
            if (detail.get("AccountRef") or {}).get("name") != bank:
                continue
            cents = qbo.to_cents(line.get("Amount", 0))
            rows.append({"date": doc.get("TxnDate", ""),
                         "cents": cents if detail.get("PostingType") == "Debit" else -cents,
                         "payee": None, "category": "(journal entry)"})
    return rows


# -------------------------------------------------------------------- matching

def _days(a: str, b: str) -> int:
    return abs((dt.date.fromisoformat(a) - dt.date.fromisoformat(b)).days)


def match(mercury_side: list[dict], qbo_side: list[dict],
          window_days: int = 3) -> tuple[list[dict], list[dict], list[dict]]:
    """Pair rows by exact amount within a date window; name every leftover.

    Greedy nearest-date, each row consumed once: two $100 charges need two
    $100 register entries, never one entry vouching for both.
    """
    unused = list(qbo_side)
    matched, mercury_only = [], []
    for mrow in sorted(mercury_side, key=lambda r: r["date"]):
        best = min((q for q in unused if q["cents"] == mrow["cents"]
                    and _days(q["date"], mrow["date"]) <= window_days
                    ),
                   key=lambda q: _days(q["date"], mrow["date"]), default=None)
        if best is None:
            mercury_only.append(mrow)
        else:
            unused.remove(best)
            matched.append({**mrow, "qbo_category": best["category"],
                            "qbo_date": best["date"]})
    return matched, mercury_only, unused


def flag_double_posts(matched: list[dict], qbo_only: list[dict],
                      window_days: int = 3) -> tuple[list[dict], list[dict]]:
    """Split leftover book entries into likely double-posts and genuine orphans.

    A book entry left unmatched whose amount and date coincide with a bank
    transaction that ALREADY matched a different book entry is the signature of
    two connectors posting the same item -- the bank-feed deposit of a Stripe
    payout AND the Stripe connector's journal-entry leg, both landing on this
    account. One matches the single bank row; the other has no bank movement of
    its own because there was only ever one. That is a double count, not a
    missing transaction, and 'no bank transaction backs it' would misread it.
    """
    dupes, orphans = [], []
    for q in qbo_only:
        twin = next((m for m in matched if m["cents"] == q["cents"]
                     and _days(m["date"], q["date"]) <= window_days), None)
        if twin:
            dupes.append({**q, "duplicate_of": twin["merchant"]})
        else:
            orphans.append(q)
    return dupes, orphans


# ----------------------------------------------------------------------- audit

def audit_prompt(rows: list[dict], policy: str) -> str:
    table = "\n".join(
        f"- {r['date']} | {r['merchant']} | {r['cents'] / 100:,.2f} | "
        f"mercury: {r.get('mercury_category') or '(none)'} | "
        f"qbo: {r.get('qbo_category') or '(none)'}"
        for r in rows)
    return (
        "You are auditing one month of a small company's bank-transaction "
        "categorisation. Each row shows the merchant, the amount (negative = "
        "money out), the category the bank assigned, and the account the "
        "bookkeeping system filed it under.\n\n"
        f"Company policy:\n{policy or '(none provided)'}\n\n"
        f"Transactions:\n{table}\n\n"
        "Flag ONLY rows where a categorisation is likely wrong or the two "
        "disagree in a way that matters for the books. An empty list is a "
        "fine answer. Respond with a JSON array (and nothing else): "
        '[{"merchant": ..., "date": ..., "issue": ..., "suggested_account": ...}]')


def parse_findings(text: str) -> list | None:
    """The JSON array out of a model reply; None when there isn't one.

    None and [] are different verdicts: [] is 'audited, nothing wrong',
    None is 'no audit happened' -- and the report says which.
    """
    start = text.find("[")
    if start == -1:
        return None
    depth = 0
    for i, ch in enumerate(text[start:], start):
        depth += {"[": 1, "]": -1}.get(ch, 0)
        if depth == 0:
            try:
                out = json.loads(text[start:i + 1])
                return out if isinstance(out, list) else None
            except json.JSONDecodeError:
                return None
    return None


def run_audit(rows: list[dict], policy: str) -> list | None:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key or not rows:
        return None
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({"model": AUDIT_MODEL, "max_tokens": 2000,
                         "messages": [{"role": "user",
                                       "content": audit_prompt(rows, policy)}]}).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            reply = json.load(resp)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError):
        return None  # advisory: an audit that failed is an audit that didn't happen
    return parse_findings("".join(b.get("text", "") for b in reply.get("content", [])))


# ---------------------------------------------------------------------- report

def render(month: str, account: str, matched: list, mercury_only: list,
           qbo_only: list, pending: list, findings: list | None) -> tuple[str, str]:
    if not matched and not mercury_only and not qbo_only:
        status = "NO_DATA"
    elif mercury_only or qbo_only:
        status = "DISCREPANCY"
    else:
        status = "OK"
    head = {"OK": "OK -- every settled transaction is in the books",
            "NO_DATA": "NO DATA -- nothing settled and nothing booked; this is not a pass",
            "DISCREPANCY": "DISCREPANCY"}[status]
    out = [f"# {month} {account} -- {head}", "",
           f"{len(matched)} matched | {len(mercury_only)} only at Mercury | "
           f"{len(qbo_only)} only in QuickBooks | {len(pending)} pending"]

    if mercury_only:
        out += ["", "## The bank moved this money; the books have no record", ""]
        out += [f"- {r['date']} {r['merchant']} {r['cents'] / 100:,.2f}" for r in mercury_only]
    dupes, orphans = flag_double_posts(matched, qbo_only)
    if orphans:
        out += ["", "## The books record this; no bank transaction backs it", ""]
        out += [f"- {r['date']} {r.get('payee') or r['category']} {r['cents'] / 100:,.2f}"
                for r in orphans]
    if dupes:
        out += ["", "## Booked twice -- one bank transaction, two book entries", "",
                "The bank moved this money once; the books record it twice. This is the "
                "signature of two connectors posting the same item -- e.g. the bank-feed "
                "deposit AND the Stripe connector's payout journal entry. Match them in "
                "QuickBooks so one entry remains, not two.", ""]
        out += [f"- {r['date']} {r.get('payee') or r['category']} {r['cents'] / 100:,.2f} "
                f"(duplicates the {r['duplicate_of']} match)" for r in dupes]
    if pending:
        out += ["", "## Pending (not yet anyone's ledger)", ""]
        out += [f"- {t.get('counterpartyName', '?')} {t['amount']:,.2f}" for t in pending]

    if findings is None:
        out += ["", "_Categorisation audit did not run (no API key, no matched rows, "
                    "or the model call failed). The reconciliation above stands on its own._"]
    elif not findings:
        out += ["", "_Categorisation audit: nothing flagged._"]
    else:
        out += ["", "## Categorisation findings (advisory)", ""]
        out += [f"- **{f.get('merchant', '?')}** ({f.get('date', '?')}): "
                f"{f.get('issue', '?')} -> `{f.get('suggested_account', '?')}`"
                for f in findings]
    return status, "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shadowbooks.mercury",
                                     description=__doc__.splitlines()[0])
    parser.add_argument("--month", help="YYYY-MM (default: last complete month)")
    parser.add_argument("--tz", default=stripe.DEFAULT_TZ)
    parser.add_argument("--policy", default="policy.md",
                        help="categorisation policy file fed to the audit")
    parser.add_argument("--no-audit", action="store_true",
                        help="skip the model audit; reconciliation only")
    parser.add_argument("--out", default="ledger")
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)

    month = stripe.canonical_month(args.month or stripe.last_complete_month(args.tz))
    _, _, first_day, last_day = stripe.month_bounds(month, args.tz)
    policy = Path(args.policy).read_text() if Path(args.policy).exists() else ""

    try:
        accounts = [a for a in _mercury_get("accounts")["accounts"]
                    if a.get("kind") in ("checking", "savings")]
        purchases = qbo._fetch_all("Purchase", first_day, last_day)
        deposits = qbo._fetch_all("Deposit", first_day, last_day)
        journals = qbo._fetch_all("JournalEntry", first_day, last_day)
    except (MercuryError, qbo.QBOError) as exc:
        print(f"mercury: {exc}", file=sys.stderr)
        return 1

    worst = "NO_DATA"
    for account in accounts:
        txns = _mercury_get(
            f"account/{account['id']}/transactions?limit=500"
            f"&start={first_day}&end={last_day}").get("transactions", [])
        settled, pending = split_settled(txns, month, args.tz)
        bank = default_qbo_name(account["name"])
        register = (qbo_register(purchases, deposits, bank)
                    + je_register(journals, bank))
        matched, mercury_only, qbo_only = match(mercury_rows(settled), register)
        findings = None if args.no_audit else run_audit(matched, policy)
        status, body = render(month, bank, matched, mercury_only, qbo_only,
                              pending, findings)
        print(body + "\n")
        if not args.no_write:
            out_dir = Path(args.out)
            out_dir.mkdir(parents=True, exist_ok=True)
            slug = bank.lower().replace(" ", "-")
            (out_dir / f"{month}-{slug}.md").write_text(body + "\n")
        rank = ["NO_DATA", "OK", "DISCREPANCY"]
        worst = max(worst, status, key=rank.index)

    return {"OK": 0, "DISCREPANCY": 2, "NO_DATA": 3}[worst]


if __name__ == "__main__":
    sys.exit(main())
