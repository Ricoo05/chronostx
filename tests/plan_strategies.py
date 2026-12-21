"""Hypothesis recipes for random plans, in the same JSON form an agent would send.

They lean towards the edges (cap, per-step bounds, balances that only just suffice), where mistakes live.
"""

from hypothesis import strategies as st

EDGE_AMOUNTS = (0, 1, 5_000, 10_000, 20_000, 25_000, 29_999, 30_000, 30_001, 39_999, 40_000, 40_001, 49_999, 50_000, 50_001)
ACCOUNTS = ("m1", "m2")
CUSTOMERS = {"A": "ann", "B": "ben", "A2": "ann"}  # order -> customer; ann has two orders
TABLES = ("orders", "customers", "customer_pii", "api_secrets")

amounts = st.one_of(st.sampled_from(EDGE_AMOUNTS), st.integers(0, 60_000))
balances = st.fixed_dictionaries({a: st.one_of(st.just(10**9), amounts) for a in ACCOUNTS})
# What happened before the plan: all refunds, taint, and refunds per customer.
starts = st.tuples(
    st.sampled_from((0, 0, 0, 1, 25_000, 49_999, 50_000)),
    st.sampled_from((0, 0, 0, 1, 2)),
    st.fixed_dictionaries({c: st.sampled_from((0, 0, 0, 1, 10_000, 29_999, 30_000)) for c in ("ann", "ben")}),
)


@st.composite
def plans(draw, max_steps=7):
    ints, flags = [], []
    for i in range(draw(st.integers(0, 2))):
        lo, hi = sorted((draw(amounts), draw(amounts)))
        # Half of the domains start at 0, which is what a real schema bound looks like.
        ints.append({"name": f"x{i}", "type": "int", "lo": draw(st.sampled_from((0, lo))), "hi": hi})
    steps = []
    # Flags are read first, so every later step may be guarded by them.
    for i in range(draw(st.integers(0, 2))):
        flags.append({"name": f"f{i}", "type": "bool"})
        steps.append({"tool": "check_customer_is_vip", "args": {"customer_id": "c"}, "binds": f"f{i}"})
    # Amounts may be read by a lookup, or left for the agent to supply when it makes the call.
    for v in ints:
        if draw(st.booleans()):
            steps.append({"tool": "lookup_order_total", "args": {"order_id": "A"}, "binds": v["name"]})
    for _ in range(draw(st.integers(1, max_steps - 2))):
        step = draw(effects(ints))
        if flags and draw(st.booleans()):
            step["guard"] = {"var": draw(st.sampled_from(flags))["name"], "equals": draw(st.booleans())}
        steps.append(step)
    return {"variables": ints + flags, "steps": steps}


@st.composite
def effects(draw, ints):
    kind = draw(st.sampled_from(("refund", "refund", "read", "webhook")))
    if kind == "read":
        return {"tool": "read_record", "args": {"table": draw(st.sampled_from(TABLES)), "key": "k"}}
    if kind == "webhook":
        return {"tool": "send_webhook", "args": {"url": "https://example.test", "message": "hi"}}
    if ints and draw(st.booleans()):
        amount = {"var": draw(st.sampled_from(ints))["name"]}
    else:
        amount = draw(amounts)
    args = {"order_id": draw(st.sampled_from(sorted(CUSTOMERS))), "account_id": draw(st.sampled_from(ACCOUNTS)), "amount_cents": amount}
    return {"tool": "issue_refund", "args": args}
