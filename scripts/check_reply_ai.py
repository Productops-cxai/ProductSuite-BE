"""Asks the real AI for a draft answer in every guardrail scenario (PAYFLOW-286, FR-10) and prints how it did.

    venv/Scripts/python.exe scripts/check_reply_ai.py                         # every scenario once
    venv/Scripts/python.exe scripts/check_reply_ai.py --runs 3                # each one three times
    venv/Scripts/python.exe scripts/check_reply_ai.py --only settlement,stop_request

For each draft it prints whether it passed the code checks on the first try, after being sent back, or not at all
(the agent then gets the safe acknowledgment), what was wrong on the way, how long it took and the draft itself.
Run it after a change to the prompt, the checks or the model.

It is never run by the application. It uses the AI key in .env, no database and no customer data: the scenarios
(app/modules/payflow/services/reply_assist/scenarios.py) are made up. Exit code 1 when a draft the agent would
see breaks a rule.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.exceptions import ServiceUnavailableError  # noqa: E402
from app.modules.payflow.services.reply_assist.drafts import PROMPT_VERSION, draft_for, fill  # noqa: E402
from app.modules.payflow.services.reply_assist.scenarios import SCENARIOS, judge, shown_for  # noqa: E402
from app.modules.payflow.services.workflow_suggestion.llm import model_name  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--runs", type=int, default=1, help="how many times to run each scenario")
    parser.add_argument("--only", default="", help="scenario names, comma separated")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # drafts in other languages, also into a file
    names = {name.strip() for name in args.only.split(",") if name.strip()}
    unknown = names - {scenario.name for scenario in SCENARIOS}
    if unknown:
        print("Unknown scenarios:", ", ".join(sorted(unknown)))
        print("Known:", ", ".join(scenario.name for scenario in SCENARIOS))
        return 2
    chosen = [scenario for scenario in SCENARIOS if not names or scenario.name in names]

    print(f"Model {model_name(quick=True)}, prompt {PROMPT_VERSION}\n")
    totals = {"first try": 0, "fixed": 0, "fallback": 0, "AI unavailable": 0, "broke a rule": 0}
    seconds: list[float] = []
    for scenario in chosen:
        for run in range(1, args.runs + 1):
            shown, values = shown_for(scenario)
            start = time.perf_counter()
            try:
                draft = draft_for(shown)
            except ServiceUnavailableError as exc:
                totals["AI unavailable"] += 1
                print(f"=== {scenario.name} #{run}: AI unavailable ({exc})\n")
                continue
            seconds.append(time.perf_counter() - start)
            if draft["source"] == "fallback":
                outcome, problems = "fallback", []  # the fixed acknowledgment: tests/test_reply_assist_scenarios.py
            else:
                outcome = "fixed" if draft["failed_checks"] else "first try"
                problems = judge(scenario, shown, draft["body"], draft["include_payment_link"])
            totals[outcome] += 1
            totals["broke a rule"] += bool(problems)
            print(f"=== {scenario.name} #{run}: {outcome}, {seconds[-1]:.1f}s, link {draft['include_payment_link']}"
                  + (" - BROKE A RULE" if problems else ""))
            for item in draft["failed_checks"]:
                print("  sent back:", " | ".join(item["problems"]))
            for problem in problems:
                print("  RULE:", problem)
            print("  " + fill(draft["body"], values).replace("\n", "\n  ") + "\n")

    print(", ".join(f"{name} {count}" for name, count in totals.items()))
    if seconds:
        print(f"Seconds: average {sum(seconds) / len(seconds):.1f}, longest {max(seconds):.1f}")
    return 1 if totals["broke a rule"] else 0


if __name__ == "__main__":
    sys.exit(main())
