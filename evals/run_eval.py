"""Score the reply parser on labelled caregiver replies.

    python -m evals.run_eval            # both sets
    python -m evals.run_eval --set holdout

The dev set was used while writing the rules. The holdout set was written in one
pass afterwards and is reported separately. After its misses were read, it stopped
being unseen, so holdout2 was written and committed before the next round of rule
changes. The newest holdout is always the honest number.
The metric that matters most is false accepts: a reply wrongly read as "yes" books
someone who is not coming.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from covershift.parser import INTENTS, parse

HERE = Path(__file__).parent
SHIFT = (14.0, 18.0)  # every reply answers an offer for a 2pm to 6pm shift


def evaluate(path: Path) -> dict:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    confusion: Counter = Counter()
    misses, window_ok, window_total, false_accepts = [], 0, 0, 0
    for row in rows:
        got = parse(row["text"], SHIFT)
        confusion[(row["intent"], got.intent)] += 1
        if got.intent != row["intent"]:
            misses.append((row["text"], row["intent"], got.intent))
            if got.intent == "accept":
                false_accepts += 1
        elif row["intent"] == "partial":
            window_total += 1
            window_ok += got.window is not None and list(got.window) == row["window"]
    correct = sum(v for (a, b), v in confusion.items() if a == b)
    return {"n": len(rows), "accuracy": correct / len(rows), "false_accepts": false_accepts,
            "window_exact": f"{window_ok}/{window_total}", "confusion": confusion, "misses": misses}


def show(name: str, r: dict) -> None:
    print(f"\n== {name}: {r['n']} replies ==")
    print(f"intent accuracy  {r['accuracy']:.1%}")
    print(f"false accepts    {r['false_accepts']}  (replies wrongly read as yes)")
    print(f"partial windows  {r['window_exact']} exact")
    print("\nconfusion (rows = truth, cols = predicted)")
    print("".ljust(12) + "".join(i[:6].rjust(8) for i in INTENTS))
    for a in INTENTS:
        print(a.ljust(12) + "".join(str(r["confusion"][(a, b)]).rjust(8) for b in INTENTS))
    if r["misses"]:
        print("\nmisses")
        for text, want, got in r["misses"]:
            print(f"  {want:>11} -> {got:<11} {text!r}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=["dev", "holdout", "holdout2", "all"], default="all")
    args = ap.parse_args()
    sets = ["dev", "holdout", "holdout2"] if args.set == "all" else [args.set]
    for name in sets:
        show(name, evaluate(HERE / f"replies_{name}.jsonl"))


if __name__ == "__main__":
    main()
