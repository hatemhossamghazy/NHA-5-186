"""Re-extract the three upstream-confirmed Asylo training pairs into a separate cache."""

import csv
import json
import shutil
from pathlib import Path

import pyarrow.parquet as pq

from scripts.graphs.check_asylo_pair import inspect
from shield_core.extraction.cache import CacheKey, GraphCache
from shield_core.extraction.graph_extractor import code_sha256
from shield_core.extraction.joern_extractor import JoernExtractor
from shield_core.graph_dataset.filtering import filter_graph
from shield_core.graph_dataset.schema import ConverterConfig


def main():
    if not all(shutil.which(cmd) for cmd in ("joern-parse", "joern-export")):
        raise SystemExit("Put the local Joern binaries on PATH before running this script.")
    review_dir = Path("runs/cpp-fixed-pairs-screen")
    row_ids = {305400, 305403, 305405}
    with (review_dir / "upstream_review_raw_graphs.csv").open() as stream:
        records = {
            int(r["train_row"]): r
            for r in csv.DictReader(stream)
            if int(r["train_row"]) in row_ids
            and r["upstream_review"] == "binary_candidate_verified"
        }
    if set(records) != row_ids:
        raise ValueError("Missing a verified Asylo training pair")
    config_path = Path("data/pyg-full/1.0/0.1-draft/cpp/9d800686dd/config.json")
    config = ConverterConfig(**json.loads(config_path.read_text())["config"])
    train = pq.read_table(
        "data/interim/splits/train.parquet", columns=["code", "fixed_code", "label", "language"]
    )
    extractor = JoernExtractor()
    output = Path("runs/cpp-asylo-repair")
    cache = GraphCache(output / "graphs")
    report = []
    for row_id, row in zip(records, train.take(list(records)).to_pylist(), strict=True):
        record = records[row_id]
        if row["label"] != 1 or row["language"] != "cpp":
            raise ValueError(f"Unexpected training label or language at row {row_id}")
        for side, field in (("vulnerable", "code"), ("fixed", "fixed_code")):
            code = row[field]
            if code_sha256(code) != record[f"{side}_sha"]:
                raise ValueError(f"{side} source differs from the review at row {row_id}")
            key = CacheKey.for_code(code, "cpp", extractor, extension=".cpp")
            graph = cache.get(key)
            if graph is None:
                graph = extractor.extract(code, "cpp", extension=".cpp")
            filtered = filter_graph(graph, config)
            saved = cache.put(key, graph) if filtered.graph is not None else None
            report.append(
                dict(
                    row=row_id,
                    side=side,
                    filter_status=filtered.reason,
                    nodes=filtered.diagnostics.n_nodes,
                    edge_counts=filtered.diagnostics.edge_counts,
                    copy_check=inspect(filtered) if row_id == 305400 else None,
                    path=str(saved) if saved else None,
                )
            )
    output.mkdir(parents=True, exist_ok=True)
    result = json.dumps(report, indent=2)
    (output / "summary.json").write_text(result + "\n")
    print(result)


if __name__ == "__main__":
    main()
