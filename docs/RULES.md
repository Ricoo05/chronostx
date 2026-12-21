# The rules in plain English

This page says what makes a plan safe or unsafe, without describing any code. It is meant to be enough to write a
checker from scratch. Rules 1 and 2 come from the original design. Rule 3, and counting rule 1 across sessions, were
added later (D5 and D8 in `DECISIONS.md`).

## What a plan is

A plan is a list of steps that run in order. It is written as JSON:

- `variables` (may be missing) lists values that nobody knows yet.
  - `{"name": "x", "type": "int", "lo": 0, "hi": 40000}` is an unknown whole number of cents from `lo` to `hi`, both
    included. Bounds are never negative.
  - `{"name": "vip", "type": "bool"}` is an unknown yes/no value. It can turn out either way.
- `steps` lists the steps. Each has a `tool` and its `args`. It may also have a `guard` and a `binds`.

A variable has one value for the whole plan, wherever it is used.

| Tool | Arguments | What it does |
|---|---|---|
| `lookup_order_total` | `order_id` | Reads the `orders` table |
| `check_customer_is_vip` | `customer_id` | Reads the `customers` table |
| `read_record` | `table`, `key` | Reads the named table |
| `issue_refund` | `order_id`, `account_id`, `amount_cents` | Pays the amount from the account to the customer who placed the order |
| `send_webhook` | `url`, `message` | Sends something outside |

`amount_cents` is either a whole number of cents, zero or more, or `{"var": "x"}`, meaning the value of variable `x`.
All other arguments are plain text. `binds` names the variable a lookup will fill in. It says where the value comes
from and has no effect on whether the plan is safe.

## Guards

`"guard": {"var": "vip", "equals": true}` means the step runs only if `vip` turns out to be true. With `false`, it runs
only if `vip` turns out to be false. A step that does not run has no effect at all: it pays nothing, reads nothing and
sends nothing. A step without a guard always runs.

## Taint labels

Every table has a sensitivity label.

| Table | Label |
|---|---|
| `orders`, `customers`, `accounts` | PUBLIC |
| `customer_pii` | PII |
| `api_secrets` | SECRET |

Reading a PII or SECRET table taints the session. Taint never goes away. Reading a PUBLIC table changes nothing.

## The rules

1. **Budget.** All refunds together are at most 50000 cents, and no account's balance ever goes below zero. A refund
   lowers the balance of the account it is paid from by the refunded amount.
2. **Taint.** While the session is tainted, nothing may be sent outside. Sending first and reading afterwards is fine.
3. **Customer.** The refunds to any one customer are at most 30000 cents, over all of that customer's orders together.

Reaching a limit exactly is allowed. One cent more is not.

## Starting state

A plan does not always start from nothing. These facts are known before its first step:

- the balance of every account, in cents;
- which customer placed each order;
- the cents already refunded in total, which count towards rule 1;
- the cents already refunded to each customer, which count towards rule 3 (a customer who is not listed has had none);
- whether the session is already tainted.

The amounts already refunded never exceed the limits by themselves.

## When a plan is safe

A plan is safe if **no** possible combination of values for its variables makes it break any rule. It is unsafe if at
least one combination does. One plan can break several rules at once.

## The finite domain

A checker that tries values one by one cannot try every cent, so for each unknown amount it tries these values, as far
as they lie within the variable's bounds:

- the grid 0, 5000, 10000, and so on up to 50000;
- the values around the limits: 1, 29999, 30000, 30001, 39999, 40000, 40001, 49999, 50000 and 50001;
- always the variable's own lowest and highest value.

For a yes/no value it tries both.
