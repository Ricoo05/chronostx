# Design decisions

Where the code differs from the original design, or fills a gap in it. "The spec" here and in code comments means that
original design document (V1.2), which is not part of this repository.

| # | Decision | Why |
|---|---|---|
| D1 | Z3 is pinned to 5.4.1.0, not the newest 5.5.0.0. | Windows Smart App Control blocked the 5.5.0.0 DLL on the development machine. Raise the pin once a newer release loads. |
| D2 | `outbox_events` has one extra column, `next_attempt_at`. | The spec's table had no place for the time of the next retry, so a restarted dispatcher would have forgotten its backoff. |
| D3 | The solver re-check in Phase B is only a safety net. | Phase A covered every value in D(x), and Phase B only narrows it, so no new violation can appear. Its violation path is tested with a faked solver answer. |
| D4 | Taint survives commit and abort for as long as the server process runs. | Otherwise an agent could read personal data, commit, and then send a webhook. |
| D5 | The refund cap counts all sessions of the last 24 hours, where the spec counts one session. | Refunds could otherwise be spread over sessions. Details below. |
| D6 | `issue_refund` names the account it is paid from, and those accounts are locked before Phase A. | The spec requires balances of at least zero, and the lock keeps the proof from going stale. |
| D7 | `z3_verifier.py` is about 270 lines, where the spec aimed for about 200. | Readable explanations and the third rule took more room. |
| D8 | A third rule, not in the spec, limits refunds to one customer to 30000 cents in 24 hours. | Without it, one customer could use up the whole shared cap. Details below. |

## The two refund rules that go beyond the spec

The spec has one refund rule: the refunds of a plan's steps add up to at most 50000 cents, within one agent session.
D5 and D8 both go further than that. Both are kept: without D5, opening a new session is enough to get around the cap,
and without D8, one customer can receive all of it. The price is that sessions with refunds run one at a time.

### D5: the cap counts every session of the last 24 hours

- **The spec says:** at most 50000 cents per session. A new session starts from zero.
- **The code does:** before Phase A it adds up all rows in `refunds` from the last 24 hours, whichever session wrote
  them, and the proof starts from that total.
- **It protects against:** an agent that commits, opens a new session and starts again from zero, and two sessions that
  run at the same time and spend the cap once each.
- **It costs:**
  - *A lock.* A plan with refunds takes one advisory lock that is shared by the whole database and held until commit or
    rollback. Only one session at a time can have such a plan. Plans without refunds do not take it.
  - *Waiting.* Another session with refunds waits up to 5 seconds (`LOCK_TIMEOUT`). After that its own transaction is
    rolled back, including steps it has already run, and it has to start again.
  - *An idle timeout.* A forgotten session would block refunds for everybody, so PostgreSQL ends a session that sits
    idle for 5 minutes (`IDLE_TIMEOUT`). A slow agent can lose its work that way.
  - *Database work.* One more query for each plan with refunds, and a `created_at` column in `refunds`.
  - *Solver work.* None. The starting total is a number in the formula either way.
  - *Real use.* All customers together share 50000 cents a day, which a busy shop would use up quickly.

### D8: at most 30000 cents per customer in 24 hours

- **The spec says:** nothing about customers.
- **The code does:** refunds are also added up per customer, over all of that customer's orders and all sessions of the
  last 24 hours. PostgreSQL says which customer placed an order, never the agent.
- **It protects against:** one customer receiving the whole shared cap, for example through several small refunds on
  different orders.
- **It costs:**
  - *Locks.* It relies on the lock from D5. It also locks the orders in the plan (`FOR SHARE`), so nobody can change
    those orders until the session ends.
  - *Database work.* One more query to find and lock the orders. The totals per customer come from the same query as D5.
  - *Solver work.* For each customer in a plan, one more running total and one more condition to prove. A refusal that
    breaks this rule as well as another needs one more explanation.
  - *Earlier refusals.* A plan that names an unknown order is refused before it starts. Without this rule, it would fail
    when the refund runs.
  - *A number nobody has confirmed.* The spec gives no amount. 30000 was chosen because the limit has to be below
    50000 to have any effect.

### If this is ever reversed

D8 can be removed without touching D5, by deleting its rule, its running totals and the order lock. Going back to a
cap per session means counting only the current session's refunds. The advisory lock is then no longer needed, but the
account locks are (D6), and the idle timeout is still useful for them.
