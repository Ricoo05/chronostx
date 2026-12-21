# Design decisions

Where the code differs from the original design, or fills a gap in it. "The spec" here and in code comments means that
original design document (V1.2), which is not part of this repository.

| # | Decision | Why |
|---|---|---|
| D1 | Z3 is pinned to 5.4.1.0, not the newest 5.5.0.0. | Windows Smart App Control blocked the 5.5.0.0 DLL on the development machine. Raise the pin once a newer release loads. |
| D2 | `outbox_events` has one extra column, `next_attempt_at`. | The spec's table had no place for the time of the next retry, so a restarted dispatcher would have forgotten its backoff. |
| D3 | The solver re-check in Phase B is only a safety net. | Phase A covered every value in D(x), and Phase B only narrows it, so no new violation can appear. Its violation path is tested with a faked solver answer. |
| D4 | Taint survives commit and abort for as long as the server process runs. | Otherwise an agent could read personal data, commit, and then send a webhook. |
| D5 | The refund cap counts all sessions of the last 24 hours, where the spec counts one session. | Refunds could otherwise be spread over sessions. The total is read under an advisory lock held until commit or rollback. Idle sessions end after 5 minutes, because one would block refunds for everybody. |
| D6 | `issue_refund` names the account it is paid from, and those accounts are locked before Phase A. | The spec requires balances of at least zero, and the lock keeps the proof from going stale. |
| D7 | `z3_verifier.py` is about 270 lines, where the spec aimed for about 200. | Readable explanations and the third rule took more room. |
| D8 | A third rule limits refunds to one customer to 30000 cents in 24 hours. | Without it, one customer could use up the whole shared cap. The amount is one constant, `CUSTOMER_REFUND_CAP_CENTS`, restated on purpose in the oracle. Orders are locked, so an order cannot move to another customer during a session. |
