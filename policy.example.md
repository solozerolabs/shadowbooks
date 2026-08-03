# Categorisation policy

Plain prose, handed verbatim to the monthly categorisation audit. Write the
rules you would give a new bookkeeper -- the distinctions that are easy to get
wrong and expensive to get wrong.

The audit is ADVISORY. It never changes the exit code and never posts
anything; it reads your transactions and tells you where the bank's category
and your books disagree with this file.

## Examples

- Inference and compute that serves the product is COGS, not R&D. Compute for
  internal experiments is R&D.
- Contractor payments for product work are COGS; for internal tooling, R&D.
- Anything under $25 from a marketplace is likely a subscription, not supplies.
- Transfers between our own accounts are never expenses.
- Money the founder puts into the company is owner's capital (equity), never
  income. This is the most expensive line here to get wrong: a funding
  transfer filed as income overstates revenue by its full amount and creates
  tax on money nobody earned. Flag any large inbound transfer sitting in an
  income account.
