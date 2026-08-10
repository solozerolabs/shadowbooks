# shadowbooks

An independent second opinion on your bookkeeping connector -- and, when you
are ready to fire the connector, a writer that must satisfy that second
opinion before it posts a cent.

The checker reads Stripe, reads QuickBooks, and writes to neither. Once a
month it tells you whether the entries your connector posted match what Stripe
actually did, and names every difference. The writer is a separate, optional
module that posts the same summary entries a connector would -- guarded by the
checker on both sides of every post.

No dependencies. Python 3.11+ and the standard library.

```
$ python -m shadowbooks --month 2026-07

# 2026-07 -- DISCREPANCY

| bucket | stripe    | quickbooks | delta   |
|--------|----------:|-----------:|--------:|
| gross  | 12,480.00 |  12,480.00 |    0.00 |
| fees   |    421.92 |     398.14 |   23.78 |  **<-**
| clearing |   458.08 |     481.86 |  -23.78 |
| payouts | 11,600.00 | 11,600.00 |    0.00 |
```

## Why the checker is read-only

There is exactly one writer per chart of accounts. Today that is probably
your connector; if you use the writer below, it becomes the writer -- but it
is never both, and the checker is never either.

This started as a script that posted its own summary journal entry, as the
cheap alternative to paying for one. That was wrong twice over. An adversarial
review returned thirteen findings against its money math -- enumerating balance
transaction types, attributing products through invoice lookups, splitting out
collected tax, inventing an idempotency key -- which is a connector, rebuilt
worse. And a second writer does not hedge the risk of the first: both credit
the same revenue account, so a $100 month reports as $200, and nobody finds out
until they reconcile by hand.

So it reads, and its value comes from being the only thing in the loop with no
stake in the answer. When the two sides disagree, the number derived from
Stripe is the one to trust.

`qbo.py` routes every Intuit call through a single function that will only hit
the read-only query endpoint. Read-only is a property of the module, not a
promise in a docstring.

## Setup

```bash
git clone https://github.com/YOU/shadowbooks && cd shadowbooks
cp mapping.example.json mapping.json   # then edit to match your account names
```

Environment:

| variable | what |
|---|---|
| `STRIPE_API_KEY` | restricted key, read access to balance transactions |
| `QBO_REALM_ID` | QuickBooks company id |
| `QBO_ACCESS_TOKEN` | current access token (expires hourly; refresh before a run) |

A restricted Stripe key with read scope is enough. Don't give it a live secret
key -- nothing here needs write access, so nothing here should hold it.

The QBO access token expires hourly. `shadowbooks.qbo_refresh` mints a fresh one
from `QBO_REFRESH_TOKEN`, `QBO_CLIENT_ID` and `QBO_CLIENT_SECRET`, and prints
`<access_token> <refresh_token>`. Intuit ROTATES the refresh token on use, so
persist BOTH values it prints -- keep only the access token and the next run
authenticates with a dead refresh token. `qbo.py` itself stays read-only and
never mints credentials; this is the one module that does.

```bash
python -m shadowbooks                    # last complete month
python -m shadowbooks --month 2026-07
python -m shadowbooks --tolerance 5      # allow a 5c rounding delta per bucket
python -m shadowbooks --self-test        # no network, no credentials
```

Exit codes suit a cron job: `0` agreed, `2` discrepancy, `3` nothing to
compare, `1` the run failed.

Reports land in `ledger/` -- markdown to read, JSON to diff, and
`history.jsonl` so a slow drift shows up as a trend instead of a surprise. That
directory is gitignored, because it contains your revenue.

## What a difference actually means

Not every delta is a defect.

**Timing.** Stripe balance transactions are cash-basis by nature. A connector
posting on accrual will legitimately disagree at month edges, and that
disagreement should reverse next month. A delta that holds direction across
adjacent months is the one worth chasing -- and the report chases it for you:
a **Persistent drift** section names any bucket whose delta kept its sign two
months running, judged against the last history row per month so a re-run that
cleared a false positive doesn't count as drift.

**Payouts are not revenue.** Stripe reports a payout as a negative balance
transaction. They are excluded from `gross` and folded into the balance change
that faces your clearing account -- otherwise every month money actually landed
in the bank reports a discrepancy the exact size of the payout. The bank account
on the far side belongs in the `payouts` bucket, which checks the deposit leg:
clearing verifies what left Stripe, `payouts` verifies the same money actually
arrived. With the bank account in `ignore` -- how earlier versions advised --
a connector writing the wrong deposit amount read as a clean month.

**Tax is a scheduled false positive.** The month your processor starts
collecting tax, it rides inside the charge, so Stripe-side gross includes it --
while a connector correctly credits it to a tax-liability account, posting
revenue net of tax. From that month on, `gross` reports a discrepancy of
exactly the tax collected, forever. The fix is one mapping line: move the tax
liability account from `ignore` into `gross`. It is credit-normal, so it sums
with revenue to face Stripe's tax-inclusive gross.

**Payments collected outside the processor.** A connector reading invoices sees
revenue that a connector reading balance transactions cannot -- an invoice paid
by wire or check moves no money through Stripe. Leave the suspense account it
lands in unmapped; the report then names the account and the amount, which is
the diagnosis. Mapping it to `ignore` hides half of it.

**A sync still in flight.** A partial ledger is indistinguishable from a
connector that dropped an entry -- both read as missing money. This is the most
likely false positive, and it happened on the very first real run here: the
payout entry had landed and the sales entry had not, reporting a discrepancy the
exact size of the month's revenue. Before investigating any discrepancy, re-run
it. `history.jsonl` makes a one-off obvious next to a delta that persists.

**Fees.** The most common real finding. Connectors that derive fees from charge
objects rather than balance transactions miss fee adjustments and Radar
charges.

**Timezone.** Books here are bounded in the timezone you name, not UTC. A
connector bounding in UTC moves every charge after 5pm Pacific on the last day
of the month into the next one -- month after month, in both directions, mostly
cancelling out and occasionally not.

## What it deliberately will not do

**It will not call a match on empty inputs.** A month with no Stripe activity
and no posted entries agrees perfectly and proves nothing. That reports as
`NO_DATA`, never `OK`. A green light earned by having nothing to check is the
most expensive kind of false confidence.

**It will not ignore an account it wasn't told about.** Money in an unmapped
account is named in the report and blocks `OK`. Summing only the accounts
somebody remembered to configure means the account nobody thought of is exactly
the one whose drift never surfaces.

**It will not guess what your connector posts.** It compares `JournalEntry`
documents by default. If yours posts sales receipts or deposits, pass
`--entity`. Either way the report prints how many of each transaction type sit
in the period, so a zero on the compared side can be told apart from a zero in
the books.

## The expense side

```bash
python -m shadowbooks.mercury --month 2026-08
python -m shadowbooks.mercury --month 2026-08 --no-audit   # reconciliation only
```

The Stripe checker watches money coming in. This watches money going out:
every settled bank transaction matched against the QuickBooks register for
that account -- Purchases, Deposits, and journal-entry legs -- by exact amount
within a date window. Rows that match nothing are named on whichever side they
came from. Pending transactions are listed but never matched; money that has
not settled is in nobody's ledger yet.

That layer is deterministic and owns the exit code (`0` agreed, `2`
discrepancy, `3` nothing to compare).

**The categorisation audit is advisory and separate.** Your bank categorises
transactions, your books categorise them again, and both can be wrong. Once a
month the matched rows -- merchant, amount, both categories -- go to a
frontier model along with `policy.md`, which flags disagreements that matter.
It reads and comments. It categorises nothing, posts nothing, and cannot turn
a red month green: no API key, no matched rows, or a failed call all render as
"the audit did not run," never as "nothing was wrong." An auditor that is 98%
right is not an auditor, which is exactly why the model sits on the advisory
side of this line and the arithmetic sits on the other.

Copy `policy.example.md` to `policy.md` and write the distinctions that are
easy and expensive to get wrong. `MERCURY_API_TOKEN` reads the bank;
`ANTHROPIC_API_KEY` enables the audit; the reconciliation runs without it.

## The writer

```bash
python -m shadowbooks.writer --month 2026-05          # dry run: draft + checker verdict
python -m shadowbooks.writer --month 2026-05 --post   # actually post
```

Posts the month as two summary journal entries -- sales (credit revenue, debit
fees, debit clearing) and payout (credit clearing, debit bank) -- the same
shape a connector posts. It exists to **replace** your connector, never to run
beside it. Four guards, all of which have to pass:

1. **The draft faces the checker first.** Entries are built, run through the
   same comparison the monthly check uses, and refused unless every bucket
   reads zero. A writer that ships a month its own auditor would flag has no
   business posting it.
2. **One writer per chart of accounts, enforced.** Before posting, the period
   is read; any journal entry the writer did not write itself means another
   writer is active, and it refuses -- naming the foreign entries. This
   refusal has been exercised against a live company with a commercial
   connector attached.
3. **Idempotent by period identity.** DocNumbers are deterministic per month
   (`SBK-YYYYMM-SALES`, `SBK-YYYYMM-PAYOUT`); an entry already in the books is
   skipped, never re-posted. Run it twice, get one month.
4. **The auditor gets the last word.** After posting, the REAL books are
   re-read and compared; the exit code is the checker's verdict, not the
   writer's optimism.

Configuration is a `writer` object in `mapping.json` naming one account per
bucket -- each must carry the same bucket in `accounts`, validated before
anything posts. Migrating off a connector: point `QBO_REALM_ID` at a sandbox
company first, run both in parallel for a full month, and let the checker
referee. A refunds-heavier-than-sales month is refused rather than guessed at;
post that one by hand.

The checker's independence survives the writer: `qbo.py` is still the only
module the checker trusts and still cannot write. The writer lives in
`writer.py`, does not share the checker's exit to Intuit, and needs a token
with write scope only when you actually `--post`.

## Tests

```bash
python -m shadowbooks --self-test
```

No network, no credentials, no framework. Every assertion was written by
breaking the thing it covers and checking it went red first -- a test that
passes against the bug is decoration.

## Limitations

- Stripe and QuickBooks only.
- One currency. A multi-currency account will sum presentment amounts that
  don't belong together.
- Compares one transaction type per run.
- Account matching is by name. Rename an account in QuickBooks and it becomes
  unmapped -- loudly, which is the intended failure mode.
- Two accounts sharing a name are summed together. QuickBooks permits duplicate
  names across parents; this cannot tell them apart.

## License

MIT.
