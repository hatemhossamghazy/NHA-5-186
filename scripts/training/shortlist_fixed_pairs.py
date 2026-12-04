"""Shortlist recorded C/C++ fixes for human review using the repaired splits."""

import argparse
import csv
import difflib
import os
from collections import Counter, defaultdict, deque
from pathlib import Path

import pyarrow.parquet as pq

from shield_core.datasets.pipeline.project_normalization import normalize_project_name
from shield_core.extraction.graph_extractor import code_sha256

PRIORITIES = ("clean_pyg_available", "raw_graph_available", "needs_extraction")


def held_out_hashes(splits, candidates):
    reserved = set()
    for name in ("val", "test", "holdout"):
        path = splits / f"{name}.parquet"
        if not path.is_file():
            if name == "holdout":
                continue
            raise FileNotFoundError(path)
        for batch in pq.ParquetFile(path).iter_batches(columns=["code"]):
            for text in batch.column(0).to_pylist():
                if isinstance(text, str) and (sha := code_sha256(text)) in candidates:
                    reserved.add(sha)
    return reserved


def select_pairs(candidates, limit):
    result, seen_commits, seen_fixes = [], set(), set()
    for priority in PRIORITIES:
        by_project = defaultdict(deque)
        for pair in candidates:
            if pair["graph_status"] == priority:
                by_project[pair["project_group"]].append(pair)
        active = deque(by_project[project] for project in sorted(by_project))
        while active and len(result) < limit:
            group = active.popleft()
            while group:
                pair = group.popleft()
                if pair["commit"] in seen_commits or pair["fixed_sha"] in seen_fixes:
                    continue
                result.append(pair)
                seen_commits.add(pair["commit"])
                seen_fixes.add(pair["fixed_sha"])
                break
            if group:
                active.append(group)
    return result


def shortlist(args):
    report = pq.read_table(
        args.root / "reports" / "train_rows.parquet",
        columns=["row", "status", "label", "code_sha"],
    ).to_pylist()
    negative_graphs = {
        entry["code_sha"]: entry["row"]
        for entry in report
        if entry["status"] == "ok" and entry["label"] == 0
    }
    vulnerable_hashes = {entry["code_sha"] for entry in report if entry["label"] == 1}
    positives = [entry for entry in report if entry["status"] == "ok" and entry["label"] == 1]
    fields = ["code", "fixed_code", "label", "language", "project", "commit", "source", "cwe"]
    original = pq.read_table(args.splits_dir / "train.parquet", columns=fields)
    metadata = original.take([entry["row"] for entry in positives]).to_pylist()
    print(f"Checking {len(positives):,} usable vulnerable training graphs", flush=True)
    candidates = []
    for entry, row in zip(positives, metadata, strict=True):
        if row["language"] != "cpp" or row["label"] != 1:
            raise ValueError(
                f"Training split does not match the graph report at row {entry['row']}."
            )
        if code_sha256(row["code"]) != entry["code_sha"]:
            raise ValueError(f"Training code hash differs at row {entry['row']}.")
        fix = row["fixed_code"]
        commit = (row["commit"] or "").strip().lower()
        project = normalize_project_name(row["project"])
        if not isinstance(fix, str) or not fix.strip() or not commit or not project:
            continue
        fixed_sha = code_sha256(fix)
        if fixed_sha in vulnerable_hashes or fixed_sha == entry["code_sha"]:
            continue
        candidates.append(
            {
                "train_row": entry["row"],
                "project": row["project"],
                "project_group": project,
                "commit": commit,
                "source": row["source"],
                "cwes": " ".join(row["cwe"] or []),
                "vulnerable_sha": entry["code_sha"],
                "fixed_sha": fixed_sha,
                "fixed_clean_train_row": negative_graphs.get(fixed_sha, ""),
                "review": "pending",
                "notes": "",
            }
        )

    print("Checking held-out code and local graph coverage", flush=True)
    held = held_out_hashes(args.splits_dir, {pair["fixed_sha"] for pair in candidates})
    cache = {
        name.removesuffix(".json.gz").split("_", 1)[0]
        for _, _, names in os.walk(args.graphs)
        for name in names
        if name.endswith(".json.gz")
    }
    eligible = []
    for pair in candidates:
        fixed_sha = pair["fixed_sha"]
        if fixed_sha in held:
            continue
        if fixed_sha in negative_graphs:
            pair["graph_status"] = PRIORITIES[0]
        elif fixed_sha in cache:
            pair["graph_status"] = PRIORITIES[1]
        else:
            pair["graph_status"] = PRIORITIES[2]
        eligible.append(pair)
    chosen = select_pairs(eligible, args.limit)
    if not chosen:
        raise ValueError("No training pairs passed the shortlist checks.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(chosen[0]))
        writer.writeheader()
        writer.writerows(chosen)
    print(f"Saved {len(chosen):,} pairs to review in {args.output}")
    for label, count in Counter(pair["graph_status"] for pair in chosen).items():
        print(f"  {label}: {count:,}")


def show_pair(splits, row):
    rows = pq.read_table(splits / "train.parquet", columns=["code", "fixed_code", "label"])
    if not 0 <= row < len(rows):
        raise ValueError(f"Training row out of range: {row}")
    entry = rows.slice(row, 1).to_pylist()[0]
    if entry["label"] != 1 or not entry["fixed_code"]:
        raise ValueError(f"Training row {row} is missing a vulnerable/fixed pair.")
    print(
        "\n".join(
            difflib.unified_diff(
                entry["code"].splitlines(),
                entry["fixed_code"].splitlines(),
                fromfile="before",
                tofile="recorded_fix",
                lineterm="",
            )
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="full PyG dataset folder")
    parser.add_argument("--splits-dir", type=Path, default=Path("data/interim/splits"))
    parser.add_argument("--graphs", type=Path, default=Path("data/cache/graphs"))
    parser.add_argument("--output", type=Path, default=Path("runs/cpp-fixed-pairs-review.csv"))
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument("--show-row", type=int, help="show the recorded before/after diff")
    args = parser.parse_args()
    if args.show_row is not None:
        show_pair(args.splits_dir, args.show_row)
    elif args.root is None or args.limit < 1 or not args.graphs.is_dir():
        parser.error(
            "shortlisting requires --root, an existing --graphs folder and a positive limit"
        )
    else:
        shortlist(args)


if __name__ == "__main__":
    main()
