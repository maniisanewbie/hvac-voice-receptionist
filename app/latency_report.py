"""Aggregate server timing logs: python -m app.latency_report /path/to/log.txt.

Offline only. Output excludes call IDs, transcripts, phone numbers and secrets.
"""

import argparse
import json
import math
import re
import statistics
from collections import defaultdict
from pathlib import Path

PATTERN = re.compile(r"call_timing phase=([a-z_]+) elapsed_ms=([0-9.]+) outcome=(ok|error)")


def summarize(text: str) -> dict:
    values = defaultdict(list)
    errors = defaultdict(int)
    for phase, elapsed, outcome in PATTERN.findall(text):
        values[phase].append(float(elapsed))
        errors[phase] += outcome == "error"
    return {
        phase: {
            "count": len(samples),
            "errors": errors[phase],
            "p50_ms": round(statistics.median(samples), 3),
            "p95_ms": round(sorted(samples)[math.ceil(0.95 * len(samples)) - 1], 3),
        }
        for phase, samples in sorted(values.items())
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.path.read_text()), indent=2))


if __name__ == "__main__":
    main()
