"""Screen recorded fixes attached to retained C++ training positives for label review."""

import argparse
import json
from collections import Counter
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from scripts.training.screen_fixed_pairs import screen_change
from shield_core.extraction.graph_extractor import code_sha256


def run(args):
    manifest = pd.read_csv(args.audit, usecols=["row", "code_sha", "label", "decision"])
    positives = manifest.loc[manifest.decision.eq("keep") & manifest.label.eq(1)]
    if positives.empty or not manifest.row.is_unique:
        raise ValueError("Expected unique audited training rows and retained positive examples")
    positives = positives.sort_values("row")
    columns = ["code", "fixed_code", "project", "commit", "cve", "source", "language", "label"]
    selected = pq.read_table(args.train_parquet, columns=columns).take(positives.row.to_numpy())
    kept_labels = manifest.loc[manifest.decision.eq("keep")].set_index("code_sha").label
    if not kept_labels.index.is_unique:
        raise ValueError("Expected unique retained code hashes")
    records = []
    for before, source in zip(positives.itertuples(), selected.to_pylist(), strict=True):
        code, fix = source["code"], source["fixed_code"]
        if (source["label"], source["language"], code_sha256(code)) != (1, "cpp", before.code_sha):
            raise ValueError(f"Training provenance mismatch at row {before.row}")
        digest = code_sha256(fix) if isinstance(fix, str) and fix.strip() else None
        if digest is None:
            change = "missing_fix"
        elif digest == before.code_sha:
            change = "identical_text"
        else:
            change = screen_change(code, fix)
        match = None if digest == before.code_sha else kept_labels.get(digest)
        records.append(
            dict(
                train_row=before.row,
                code_sha=before.code_sha,
                fixed_sha=digest,
                project=source["project"],
                commit=source["commit"],
                source=source["source"],
                cves=" ".join(source["cve"] or []),
                change=change,
                retained_fixed_text_label=int(match) if match is not None else None,
            )
        )
    args.output.mkdir(parents=True, exist_ok=False)
    frame = pd.DataFrame(records)
    frame.to_csv(args.output / "train_fix_screen.csv", index=False)
    summary = dict(
        training_positives=len(records),
        syntax_screen=dict(Counter(frame.change)),
        changed_fix_matches_retained_vulnerable=int(frame.retained_fixed_text_label.eq(1).sum()),
        changed_fix_matches_retained_clean=int(frame.retained_fixed_text_label.eq(0).sum()),
    )
    payload = json.dumps(summary, indent=2)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--audit", type=Path, default=Path("runs/cpp-train-graph-audit-full/train_decisions.csv")
    )
    parser.add_argument(
        "--train-parquet", type=Path, default=Path("data/interim/splits/train.parquet")
    )
    parser.add_argument("--output", type=Path, default=Path("runs/cpp-train-fix-label-screen"))
    run(parser.parse_args())
