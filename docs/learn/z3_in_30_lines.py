"""The core idea of ChronosTx, standalone. Run: python docs/learn/z3_in_30_lines.py"""
from z3 import And, BitVec, BitVecVal, Bool, If, Implies, Int, Not, Or, Solver, sat, unsat

# Unknowns: two refund amounts and one branch. Nobody has asked the database yet.
a, b, vip = Int("a"), Int("b"), Bool("vip")
total, taint = Int("total"), BitVec("taint", 2)

def facts(limit):  # F: the limits on the inputs, and what the plan's steps do
    return {"bounds": And(0 <= a, a <= limit, 0 <= b, b <= limit),
            "refunds": total == a + b,
            "read_pii_if_vip": taint == If(vip, BitVecVal(1, 2), BitVecVal(0, 2))}

cap = total <= 50_000                        # rule 1
clean_send = Implies(Not(vip), taint == 0)   # rule 2: the webhook is sent only if the customer is not a VIP

# 1. Ask for a way to BREAK a rule. SAT means there is one, and the model is an example.
s = Solver()
s.add(*facts(40_000).values(), Or(Not(cap), Not(clean_send)))
assert s.check() == sat
w = s.model()
print("limit 40000: blocked, for example a =", w[a], "and b =", w[b])

# 2. Why? Fix the example, claim the rule holds anyway, and ask which facts clash.
why = Solver()
why.set("unsat_core", True)
why.set(":core.minimize", True)
for name, fact in {**facts(40_000), "a_value": a == w[a], "b_value": b == w[b], "cap": cap}.items():
    why.assert_and_track(fact, name)
assert why.check() == unsat
print("because of:", sorted(map(str, why.unsat_core())))

# 3. With tighter limits nothing can break a rule: UNSAT, so the plan is proven safe.
s = Solver()
s.add(*facts(25_000).values(), Or(Not(cap), Not(clean_send)))
assert s.check() == unsat
print("limit 25000: proven safe")

# 4. One push per step: add what the database really said, re-check, and pop to undo.
s = Solver()
s.add(*facts(25_000).values())
s.push()                                     # pairs with SAVEPOINT sp_1
s.add(a == 20_000)
assert s.check(Not(cap)) == unsat
s.pop()                                      # pairs with ROLLBACK TO SAVEPOINT sp_1
print("after pop, open scopes:", s.num_scopes())
