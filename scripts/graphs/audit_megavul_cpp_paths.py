"""Recover original filenames for C-only MegaVul training graphs."""

import argparse
import csv
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

import pyarrow.parquet as pq

from shield_core.datasets.loaders.megavul_loader import _iter_records, _project
from shield_core.datasets.pipeline.project_normalization import normalize_project_name
from shield_core.extraction.graph_extractor import code_sha256


def identity(project, commit, label, sha):
    return normalize_project_name(project), str(commit or "").strip().lower(), int(label), sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("megavul", type=Path, help="Original MegaVul JSON or JSON-lines")
    args = parser.parse_args()
    directory = Path("runs/cpp-fixed-pairs-screen")
    inventory = pq.read_table(directory / "training_c_only_cache_inventory.parquet").to_pylist()
    fields = ["source", "project", "commit", "label"]
    train = pq.read_table("data/interim/splits/train.parquet", columns=fields)
    metadata = train.take([r["row"] for r in inventory]).to_pylist()
    targets = defaultdict(list)
    for row, meta in zip(inventory, metadata, strict=True):
        if meta["source"] == "megavul":
            key = identity(meta["project"], meta["commit"], meta["label"], row["code_sha"])
            if key[0] and key[1]:
                targets[key].append(row)
    commits = {key[1] for key in targets}
    paths = defaultdict(set)
    for entry in _iter_records(args.megavul):
        if str(entry.get("commit_hash") or "").strip().lower() not in commits:
            continue
        label = int(bool(entry["is_vul"]))
        code = entry.get("func_before" if label else "func")
        if not isinstance(code, str):
            continue
        key = identity(_project(entry), entry.get("commit_hash"), label, code_sha256(code))
        if key in targets:
            paths[key].add(entry.get("file_path") or "")
    counts = Counter()
    output = directory / "megavul_cpp_path_review.csv"
    with output.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["train_row", "code_sha", "project", "commit", "source_path", "decision"])
        for key, rows in targets.items():
            matches = paths[key]
            path = next(iter(matches)) if len(matches) == 1 else ""
            suffix = PurePosixPath(path).suffix
            if suffix in {".cc", ".cpp", ".cxx", ".c++", ".C"}:
                decision = "reextract_cpp"
            elif suffix == ".c":
                decision = "keep_c"
            else:
                decision = "pending"
            for row in rows:
                writer.writerow([row["row"], row["code_sha"], key[0], key[1], path, decision])
                counts[decision] += 1
    counts["missing_project_or_commit"] = sum(
        meta["source"] == "megavul" for meta in metadata
    ) - sum(counts.values())
    print(dict(counts))
    print(output)


if __name__ == "__main__":
    main()
