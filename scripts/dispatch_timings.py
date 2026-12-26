"""Summarize one evaluation run from plain worker logs on stdin."""

import json
import math
import re
import sys
from collections import Counter
from collections.abc import Iterable

FIELDS = re.compile(r"\b(ready_wait_ms|reservation_ms|group_size)=(\d+)\b")


def summarize(lines: Iterable[str]) -> dict:
    groups = Counter()
    times = {"ready_wait_ms": [], "reservation_ms": []}
    for line in lines:
        if "dispatch_first_offer" not in line:
            continue
        row = {k: int(v) for k, v in FIELDS.findall(line)}
        if len(row) != 3:
            raise ValueError("Incomplete dispatch timing. Use plain worker logs.")
        groups[row["group_size"]] += 1
        for name, values in times.items():
            values.append(row[name])

    if not groups:
        raise ValueError("No first offers in the selected log interval.")
    report = {"first_offers": groups.total(), "orders_by_group_size": dict(groups)}
    for name, values in times.items():
        values.sort()
        report[name] = {
            f"p{p}": values[math.ceil(len(values) * p / 100) - 1] for p in (50, 95)
        }
    return report


if __name__ == "__main__":
    try:
        print(json.dumps(summarize(sys.stdin), indent=2))
    except ValueError as exc:
        sys.exit(str(exc))
