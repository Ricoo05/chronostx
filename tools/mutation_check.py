"""Do the tests notice when the verifier or the policy is wrong? Run: python -m tools.mutation_check

Each mutation below is one small, realistic bug. For each one, this script copies the code to a temporary folder,
plants the bug there, and runs the two solver test files against the copy. The working tree is never changed.

A mutation is "caught" if a test in at least one of the two files fails because of an assertion. It is "missed" if every
test still passes. "Crashed" means that a file stopped for another reason. On its own that does not count as caught,
because code that cannot even run would prove nothing about the tests. The
unchanged code is run first in the same way and has to pass, or "caught" would mean nothing either.

No database is needed. The exit code is 1 if any mutation is missed.
"""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COPIED = ("chronostx", "tests", "pyproject.toml")
TEST_FILES = ("tests/test_differential.py", "tests/test_verifier.py")
POLICY = "chronostx/policy.py"
VERIFIER = "chronostx/z3_verifier.py"

# Added to the copy's conftest.py. Hypothesis tries the same plans as always, but does not spend time on simplifying a
# failing one, because only the fact that it failed matters here.
NO_SHRINKING = """

from hypothesis import Phase, settings

settings.register_profile("no-shrinking", phases=[Phase.explicit, Phase.reuse, Phase.generate])
settings.load_profile("no-shrinking")
"""


@dataclass(frozen=True)
class Mutation:
    name: str
    description: str
    file: str
    old: str  # must occur exactly once in the file, so a mutation cannot silently stop applying
    new: str


MUTATIONS = (
    # The nine bugs the README has always described.
    Mutation(
        "cap_one_cent_high",
        "The shared refund cap is 50001 cents",
        POLICY,
        "\nREFUND_CAP_CENTS = 50_000\n",
        "\nREFUND_CAP_CENTS = 50_001\n",
    ),
    Mutation(
        "guard_ignored_for_refunds",
        "A refund counts even on a branch that is not taken",
        VERIFIER,
        "paid = z3.If(runs, amount, 0)",
        "paid = amount",
    ),
    Mutation(
        "empty_account_refused",
        "A balance has to stay above zero instead of at least zero",
        VERIFIER,
        "balances[a] >= 0) for a in balances]",
        "balances[a] > 0) for a in balances]",
    ),
    Mutation(
        "secrets_are_public",
        "Reading api_secrets does not taint the session",
        POLICY,
        '"api_secrets": SECRET',
        '"api_secrets": PUBLIC',
    ),
    Mutation(
        "all_rules_must_break",
        "A plan is blocked only if every rule clause is broken at once",
        VERIFIER,
        "z3.Not(z3.And(holds))",
        "z3.Not(z3.Or(holds))",
    ),
    Mutation(
        "forgets_earlier_total",
        "Refunds from before the plan do not count towards the shared cap",
        VERIFIER,
        "refunded == start.refunded_cents",
        "refunded == 0",
    ),
    Mutation(
        "customer_limit_one_cent_high",
        "The limit per customer is 30001 cents",
        POLICY,
        "\nCUSTOMER_REFUND_CAP_CENTS = 30_000\n",
        "\nCUSTOMER_REFUND_CAP_CENTS = 30_001\n",
    ),
    Mutation(
        "limit_per_order",
        "Every order is treated as a customer of its own",
        VERIFIER,
        "start = replace(facts, taint=self.state.taint)\n",
        "start = replace(facts, taint=self.state.taint, customer_of={o: o for o in facts.customer_of},"
        " refunded_to={o: facts.refunded_to[c] for o, c in facts.customer_of.items()})\n",
    ),
    Mutation(
        "forgets_earlier_customer_refunds",
        "Refunds from before the plan do not count towards the customer limit",
        VERIFIER,
        "refunded_to[c] == start.refunded_to[c]",
        "refunded_to[c] == 0",
    ),
    # Added together with this script.
    Mutation(
        "guard_ignored_for_webhooks",
        "A webhook counts as sent even on a branch that is not taken",
        VERIFIER,
        "z3.Implies(runs, clean)",
        "clean",
    ),
    Mutation(
        "taint_overwritten",
        "Only the last sensitive read counts, so a skipped read clears the taint",
        VERIFIER,
        "taint == before | z3.If(",
        "taint == z3.If(",
    ),
    Mutation(
        "timeout_means_safe",
        "A plan is approved when Z3 gives up",
        VERIFIER,
        "return Outcome.VIOLATION if answer == z3.sat else Outcome.TIMEOUT",
        "return Outcome.VIOLATION if answer == z3.sat else Outcome.SAFE",
    ),
)


def plant(mutation: Mutation, folder: Path) -> None:
    target = folder / mutation.file
    source = target.read_text(encoding="utf-8")
    if source.count(mutation.old) != 1:
        raise SystemExit(f"{mutation.name}: the text to change occurs {source.count(mutation.old)} times, not once")
    target.write_text(source.replace(mutation.old, mutation.new), encoding="utf-8", newline="\n")


def run_test_file(folder: Path, test_file: str) -> str:
    """Return "passed", "failed" or "crashed"."""
    # -x stops at the first failure. "pythonpath" in pyproject.toml makes pytest import the copy, not the original.
    command = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", test_file]
    result = subprocess.run(command, cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode == 0:
        return "passed"
    # pytest also exits with 1 when the code under test crashes. Only a failed assertion shows that a test noticed.
    if result.returncode == 1 and re.search(r"AssertionError|^E\s+assert ", result.stdout, re.MULTILINE):
        return "failed"
    return "crashed"


def try_out(mutation: Mutation | None) -> dict[str, str]:
    """Run both test files against a fresh copy of the code, with the mutation planted if there is one."""
    with tempfile.TemporaryDirectory(prefix="chronostx-mutation-") as name:
        folder = Path(name)
        for item in COPIED:
            source = ROOT / item
            if source.is_dir():
                shutil.copytree(source, folder / item, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source, folder / item)
        with (folder / "tests/conftest.py").open("a", encoding="utf-8") as conftest:
            conftest.write(NO_SHRINKING)
        if mutation is not None:
            plant(mutation, folder)
        return {test_file: run_test_file(folder, test_file) for test_file in TEST_FILES}


def verdict(outcomes: dict[str, str]) -> str:
    if "failed" in outcomes.values():
        return "caught"
    return "CRASHED" if "crashed" in outcomes.values() else "MISSED"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--jobs", type=int, default=4, help="how many mutations to try at the same time")
    jobs = parser.parse_args().jobs

    with ThreadPoolExecutor(jobs) as pool:
        unchanged = pool.submit(try_out, None)
        results = list(pool.map(try_out, MUTATIONS))
    if set(unchanged.result().values()) != {"passed"}:
        print(f"The unchanged code does not pass its own tests: {unchanged.result()}")
        return 1

    print("The unchanged code passes both test files.\n")
    print("| Mutation | What is wrong | Result | Differential tests | Verifier tests |\n|---|---|---|---|---|")
    for mutation, outcomes in zip(MUTATIONS, results):
        cells = (mutation.name, mutation.description, verdict(outcomes), *outcomes.values())
        print("| " + " | ".join(cells) + " |")
    caught = sum(verdict(outcomes) == "caught" for outcomes in results)
    print(f"\n{caught} of {len(MUTATIONS)} mutations caught.")
    return 0 if caught == len(MUTATIONS) else 1


if __name__ == "__main__":
    sys.exit(main())
