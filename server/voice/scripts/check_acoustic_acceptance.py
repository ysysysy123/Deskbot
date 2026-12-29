"""Assess manually annotated external recordings, without reading audio or logs."""

import argparse
import csv
import json
from pathlib import Path

from benchmark_voice_segments import distribution


MINIMUM = {"reply": 30, "interrupt": 10, "interrupt_loud": 10, "echo": 10}
FIELDS = ("scenario", "result", "start_ms", "end_ms")


def summarize(rows):
    groups = {name: {"samples": [], "failed": 0, "pending": 0} for name in MINIMUM}
    for row in rows:
        name = row["scenario"]
        group = groups[name]
        result = row["result"]
        if result in ("", "failed"):
            group["pending" if not result else "failed"] += 1
        elif result == "ok":
            if name == "echo":
                group["samples"].append(None)
            else:
                start, end = int(row["start_ms"]), int(row["end_ms"])
                if start < 0 or end < start:
                    raise ValueError("invalid recording interval")
                group["samples"].append(end - start)
        else:
            raise ValueError("expected ok, failed or blank")
    for name, group in groups.items():
        samples = group.pop("samples")
        group["successful"] = len(samples)
        group["required"] = MINIMUM[name]
        passed = len(samples) >= MINIMUM[name] and not (group["failed"] or group["pending"])
        if samples and name != "echo":
            group["latency_ms"] = distribution(samples)
            if name.startswith("interrupt"):
                passed = passed and group["latency_ms"]["p95"] <= 300
        group["ok"] = passed
    return {"ok": all(group["ok"] for group in groups.values()), "groups": groups}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", type=Path)
    parser.add_argument("--template", action="store_true", help="create blank worksheet")
    args = parser.parse_args()
    if args.template:
        with args.csv_file.open("x", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(FIELDS)
            for name, count in MINIMUM.items():
                writer.writerows((name, "", "", "") for _ in range(count))
        return 0
    try:
        with args.csv_file.open(encoding="utf-8-sig", newline="") as source:
            report = summarize(csv.DictReader(source))
    except (ValueError, TypeError, KeyError):
        parser.error("Check scenario, result and integer timestamps against the CSV template.")
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
