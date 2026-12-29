"""Recompute summary rows from the accompanying anonymous trial ledger using Python 3.12."""

import csv
import re
from collections import defaultdict
from itertools import product
from pathlib import Path
from statistics import mean, median


def summarize(path):
    instructions = ("native", "lean", "minimal", "guides")
    tasks = (
        "owner",
        "identity",
        "provenance",
        "interpreter",
        "preview",
        "socket",
        "parity",
        "offline",
    )
    plans = (
        ("instructions", tasks, instructions),
        ("maintenance", ("offline", "socket", "parity"), ("before", "after")),
        ("additional_lint", ("lint",), ("before", "after")),
    )
    remaining = {
        (experiment, task, condition, rep)
        for experiment, questions, conditions in plans
        for task, condition, rep in product(questions, conditions, range(1, 5))
    }
    groups = defaultdict(list)
    with path.open(encoding="utf-8", newline="") as stream:
        table = csv.DictReader(stream)
        fields = "experiment task arm rep passed input cached output seconds".split()
        if table.fieldnames != fields:
            raise ValueError("Unexpected columns")
        for row in table:
            if None in row or any(not row[k] for k in fields):
                raise ValueError("Unexpected field count or empty field")
            if any(not re.fullmatch(r"[0-9]+", row[k]) for k in fields[3:-1]):
                raise ValueError("Expected integer measurements")
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,3})?", row["seconds"]):
                raise ValueError("Unexpected duration format")
            exp, task, arm = row["experiment"], row["task"], row["arm"]
            key = (exp, task, arm, int(row["rep"]))
            if key not in remaining:
                raise ValueError(f"Unexpected or duplicate trial {key}")
            remaining.remove(key)
            passed, seconds = int(row["passed"]), float(row["seconds"])
            inputs, cached, outputs = int(row["input"]), int(row["cached"]), int(row["output"])
            if not (passed in (0, 1) and seconds > 0 and 0 <= cached <= inputs and outputs >= 0):
                raise ValueError(f"Invalid measurements {key}")
            groups[(exp, "all" if exp == "instructions" else task, arm)].append(
                (passed, inputs + outputs, inputs - cached + outputs, seconds)
            )
    if remaining:
        raise ValueError(f"{len(remaining)} missing trials")
    print(
        "experiment task arm passed/n total mean_tokens mean_uncached_plus_output median_s mean_s"
    )
    for label, data in sorted(groups.items()):
        passed, total, net, seconds = zip(*data, strict=True)
        maintenance = label[0] != "instructions"
        print(
            *label,
            f"{sum(passed)}/{len(passed)}",
            sum(total),
            f"{mean(total):.2f}" if maintenance else f"{mean(total):.1f}",
            f"{mean(net):.1f}",
            f"{median(seconds):.4f}" if maintenance else f"{median(seconds):.3f}",
            f"{mean(seconds):.3f}",
        )


if __name__ == "__main__":
    summarize(Path(__file__).with_name("runs.csv"))
