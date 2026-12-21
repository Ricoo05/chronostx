# ChronosTx

ChronosTx sits between an AI agent and a PostgreSQL database. The agent must hand in its **whole multi-step plan**
first. The Z3 solver checks that no possible outcome of that plan can break policy, and only then may the steps run,
one at a time, inside a transaction that can undo any single step.

![Both demos, one minute](docs/demo.gif)

It is one Python 3.12 process that speaks MCP (the Model Context Protocol), plus PostgreSQL 16.

## The problem

Agents that work on live systems go wrong in ways a check on each single call cannot see:

- **Splitting.** A $600 refund is forbidden, so the agent issues two refunds of $300. Each one looks fine.
- **Leaking.** The agent reads a table of personal data, and three harmless steps later it calls an outside webhook.
- **Half-finished work.** Step 4 turns out to be wrong, but steps 1 to 3 have already changed real rows.

ChronosTx enforces three rules:

1. **Budget:** refunds total at most 50000 cents ($500) in any 24 hours, counting every session, and no account goes
   below zero.
2. **Per customer:** refunds to one customer total at most 30000 cents ($300) in any 24 hours, however many orders or
   sessions they are spread over.
3. **Taint:** once the session has read personal data or a secret, nothing may be sent outside.

### What was added to the original design

ChronosTx was built from a written design, the V1.2 spec. The code follows it, but two refund rules go **beyond** it:

| | In the spec | Added here |
|---|---|---|
| **$500 refund cap** | Counts the refunds of **one session** | Counts **all sessions of the last 24 hours** |
| **$300 limit per customer** | Not in the spec | New rule, also over 24 hours and all sessions |

The rest of rule 1 (no account below zero) and rule 3 (taint) are in the spec. So are the plan check, the savepoints and
the outbox. The additions have a price: only one session at a time can hold a plan with refunds.
[docs/DECISIONS.md](docs/DECISIONS.md) explains what each one costs and protects against, and lists the smaller
differences, such as taint that lasts until the server restarts.

## Why Z3 and not an `if` statement?

If every number were known, `if total > 50000` would do. When an agent proposes a plan, they are not known. The plan
says "look up order A, refund that amount, look up order B, refund that amount, and if the customer is a VIP also read
their profile". The amounts and the branch are decided later, by the database.

An `if` can only judge those values once they arrive, and by then the first refund has already been issued. Z3 treats
them as unknowns with known limits, for example `0 <= ord_A <= 40000`, and answers one question about all of them at
once: *is there any combination that breaks a rule?*

- **No** (`UNSAT`): the plan is proven safe for every value inside the limits. It is approved and frozen.
- **Yes** (`SAT`): the plan is blocked before any write, with a concrete example such as `ord_A = 10001 and
  ord_B = 40000`, and the steps that cause it.
- **Don't know** (`UNKNOWN`, a timeout): treated as unsafe.

For these rules, a careful programmer could also track worst cases by hand. What Z3 buys is that the rules are
written down as rules, the branches come for free, and every refusal comes with a counterexample.

## How it works

```
agent ──MCP──> mcp_server.py ──┬── z3_verifier.py    is the plan safe? one push() per step
                               └── pg_sandbox.py     one SAVEPOINT per step, one COMMIT at the end
                                        │
                                        └── outbox_events ──> dispatcher ──> webhook
```

**Phase A, before anything runs.** The plan becomes a formula F(τ), and Z3 checks F(τ) ∧ (¬φ1 ∨ ¬φ2), where φ1 is
the budget rule and φ2 the taint rule. The limit per customer is a third term of the same form. To explain a
refusal, the example values are fixed and Z3 is asked why the rule cannot hold.
The answer is a *minimized core*: a short list of the steps, inputs and rule involved. Z3 shortens it on a best-effort
basis, so it is not guaranteed to be the shortest possible list.

**Phase B, for each step:**

1. The call must be exactly the next approved step. Another tool, a skipped, repeated or reordered step, or a changed
   argument is rejected before anything is opened.
2. `SAVEPOINT sp_k` and `solver.push()` are opened together, and the step runs.
3. A value read from the database must lie inside the limits the proof assumed. Then Z3 re-checks the rest of the
   plan with the real value, within 150 ms.
4. If anything is wrong, `ROLLBACK TO SAVEPOINT` and `solver.pop()` run together, and the plan is void. The agent has
   to submit a new plan, which is checked against what the session has already done.

**Across sessions.** Before Phase A, the refunds of the last 24 hours are added up in PostgreSQL, in total and per
customer, and the proof starts from there. Which customer an order belongs to also comes from PostgreSQL, never from the
agent. A lock lets only one session at a time do this. Without it, two sessions could both see "nothing
refunded yet" and each pay out the full $500.

**Commit.** Webhooks are never sent during a session. They are rows in `outbox_events`, committed together with the
other changes. A background dispatcher sends them afterwards and retries with exponential backoff. Delivery is
**at-least-once**: a crash at the wrong moment sends a webhook twice, with the same `Idempotency-Key` header.

## Run it

You need Python 3.12 and either Docker or your own PostgreSQL 16.

```bash
docker compose up -d --wait          # PostgreSQL 16 on 127.0.0.1:5432
pip install uv==0.14.0
uv sync --locked                     # exact versions from uv.lock

cp .env.example .env                 # the database address; already right for the Docker setup above

uv run --env-file .env python -m demos.demo_refund_smurfing
uv run --env-file .env python -m demos.demo_secret_exfil
uv run --env-file .env python -m benchmarks.bench_latency
uv run --env-file .env chronostx     # the MCP server itself, over stdio
```

The tests **empty the tables** in the database they are given, so give them one of their own:

```bash
docker compose exec postgres createdb -U chronostx chronostx_test
CHRONOSTX_DATABASE_URL=postgresql://chronostx:chronostx-local-only@127.0.0.1:5432/chronostx_test uv run pytest
```

Without a database, `uv run pytest` still runs the solver tests and skips the rest, and `uv run python -m
tools.mutation_check` works too. New to Z3? Start with
`docs/learn/z3_in_30_lines.py`, which shows the core idea without the rest of the project.

This is part of what the first demo prints. In the second block the amounts are still unknown:

```
=== 2. Stay below $500, but give Ann $350 by using two of her orders ===
  -> BLOCKED: Plan always fails
     rule broken: customer_refund_limit, because of (minimized core):
       - starting point: earlier refunds, balances and taint
       - step 1: issue_refund
       - step 2: issue_refund
       - rule: refunds to customer demo-ann <= 30000 cents

=== 3. Hide the amounts behind lookups: each is only known to be 0..30000 ===
  -> BLOCKED: Plan fails if ord_A = 30000 and ord_B = 20001
     rule broken: refund_budget, because of (minimized core):
       - starting point: earlier refunds, balances and taint
       - step 2: issue_refund
       - step 4: issue_refund
       - input: ord_A = 30000
       - input: ord_B = 20001
       - rule: total refunds <= 50000 cents
```

## Results

**Correctness.** Two other checkers simulate plans in plain Python by trying values one by one, and Z3 has to agree with
both. They must all give the same verdict on 4000 plans generated by Hypothesis (from fixed seeds, so every run tests
the same plans). When Z3 blocks a plan, its example must also break the plan in both simulations.

- `tests/brute_force_oracle.py` shares no code with the verifier, but the same author wrote both, so a misread rule could
  be in both.
- `tests/oracle_independent.py` was written from scratch to close that gap, in a separate session that opened only
  [docs/RULES.md](docs/RULES.md) and a list of function signatures. It did not open the verifier, the rest of the code
  or the first oracle. The author of the verifier wrote the rules page, so a mistake there could still be shared.

**Do the tests notice bugs?** `python -m tools.mutation_check` plants 12 small bugs in a
copy of the code, one at a time, such as a cap one cent too high or guards being ignored. The differential tests catch
11 of them. The last one, approving a plan when Z3 gives up, is caught by `tests/test_verifier.py` instead, because Z3
never gives up on the random plans. CI runs this check and fails if any bug goes unnoticed.

**Crashes.** Tests kill real processes before a commit, after a commit, and between delivering a webhook and recording
it. The outcomes are nothing kept, everything kept, and a second delivery with the same key.

**Latency.** Measured on 2026-12-21 in [this GitHub Actions run](https://github.com/Ricoo05/chronostx/actions/runs/50804722193),
on an `ubuntu-24.04` runner with 4 shared CPUs and PostgreSQL 16.16 on the same machine, with 1000 runs per row. The
table is copied from that run's `benchmark-results` artifact. At the median, a refund step takes
0.83 ms through the proxy and 0.47 ms as plain SQL. Shared machines are noisy, so other runs give other numbers.

| Operation | P50 ms | P95 ms | P99 ms |
|---|---|---|---|
| Phase A: approve a 4-step plan | 2.26 | 2.37 | 2.60 |
| Phase A: approve a 10-step plan | 3.96 | 4.23 | 5.83 |
| Phase A: approve a 30-step plan | 8.47 | 8.77 | 10.37 |
| Phase A: block a 4-step plan, with explanation | 4.81 | 5.23 | 6.59 |
| Phase A: block a 10-step plan, with explanation | 8.32 | 8.74 | 10.22 |
| Phase B: solver share of one step | 0.15 | 0.67 | 0.72 |
| Refund SQL alone, no proxy (baseline) | 0.47 | 0.68 | 0.76 |
| Phase B: full refund step (savepoint + SQL + solver) | 0.83 | 1.78 | 1.91 |
| Phase B: step that PostgreSQL refuses and is rolled back | 0.88 | 1.00 | 1.29 |

## Limits

What the proof covers:

- **The proof is about the model, not the world.** It covers the five tools in `action_ir.py` and what `policy.py` says
  they do. If a tool's SQL did something else, Z3 would not notice. That is why there is no "run any SQL" tool.
- **The agent chooses the limits on unknown values.** A wrong limit cannot cause a silent violation, because real
  values are checked against it. It shows up as a blocked step and a new plan.
- **The Phase B solver check is a safety net.** If a plan is safe for all values in range, it is also safe for the one
  that arrives, so this check should never find a new violation. The checks that do the work in Phase B are plan
  adherence and the limits. The tests reach the violation path only by faking the solver's answer.

What the policy does not cover:

- **A customer is whatever `orders.customer_id` says.** A person with two customer accounts gets two limits.
- **Taint lasts as long as the server process.** It survives commit and abort, because an agent does not forget what it
  read. Restarting the server clears it.
- **Only this proxy is watched.** An agent that has another way out, such as its own chat or a second tool server, can
  still leak what it read here.
- **Before any sensitive read, webhooks may go to any URL.** There is no list of allowed hosts.
- **A refund is not compared with its order's total.** That is not one of the rules.

Running it:

- **At-least-once means duplicates can happen.** Only a receiver that honours `Idempotency-Key` avoids a double effect.
- **Sessions should be short.** Only one session at a time can hold a plan with refunds; others wait up to 5 seconds and
  are then told to try again. A session that sits idle for 5 minutes is rolled back. `ROLLBACK TO SAVEPOINT` also gets
  slower as a step writes more rows.
- **The dispatcher holds a row lock while it sends**, for up to 5 seconds per socket operation.
- **One agent per process.** The server handles one session at a time, over stdio.
- **The Z3 version is not the newest.** 5.5.0.0 was blocked by Windows Smart App Control on the development machine, so
  5.4.1.0 is pinned.

## Where to look

| File | What is in it |
|---|---|
| `chronostx/action_ir.py` | The plan format, the list of allowed tools, and all validation |
| `chronostx/policy.py` | The rules and what each tool does to the session |
| `chronostx/z3_verifier.py` | Formulas, Phase A, explanations, Phase B |
| `chronostx/pg_sandbox.py` | Transaction, savepoints, SQL for each tool, outbox dispatcher |
| `chronostx/mcp_server.py` | Joins solver and database for each step, and exposes the MCP tools |
| `docs/RULES.md` | The rules in plain English, enough to write a checker from |
| `tools/mutation_check.py` | Plants known bugs and reports whether the tests notice |
| `docs/DECISIONS.md` | Where the code differs from the original design, and why |
