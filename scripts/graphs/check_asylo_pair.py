"""Re-extract the reviewed inet_ntop pair as C++ and check copy-length argument edges."""

import argparse
import csv
import json
import shutil
from pathlib import Path

import pyarrow.parquet as pq

from shield_core.extraction.graph_extractor import code_sha256
from shield_core.extraction.joern_extractor import JoernExtractor
from shield_core.graph_dataset.filtering import filter_graph
from shield_core.graph_dataset.schema import EDGE_TYPES, ConverterConfig


def inspect(filtered):
    if filtered.graph is None:
        return {"filter_status": filtered.reason}
    nodes = filtered.graph.nodes
    children = {}
    for parent, child, relation in filtered.graph.edges:
        if relation == EDGE_TYPES["ARGUMENT"]:
            children.setdefault(parent, set()).add(child)
    calls = [i for i, n in enumerate(nodes) if n.type == "CALL" and n.name == "memcpy"]
    limits = {
        i
        for i, n in enumerate(nodes)
        if n.type == "CALL" and "".join(n.code.split()) == "result.size()"
    }
    seen = set()
    todo = list(calls)
    while todo:
        node = todo.pop()
        if node not in seen:
            seen.add(node)
            todo.extend(children.get(node, ()))
    return dict(
        filter_status=filtered.reason,
        memcpy_calls=len(calls),
        result_size_calls=len(limits),
        copy_argument_reaches_result_size=bool(seen & limits),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-joern", action="store_true", help="Use Joern from PATH.")
    args = parser.parse_args()
    if args.local_joern and not all(shutil.which(cmd) for cmd in ("joern-parse", "joern-export")):
        parser.error("--local-joern requires joern-parse and joern-export on PATH")
    folder = Path("runs/cpp-fixed-pairs-screen")
    with (folder / "upstream_review_raw_graphs.csv").open() as file:
        record = next(r for r in csv.DictReader(file) if r["train_row"] == "305400")
    columns = ["code", "fixed_code", "label", "language"]
    table = pq.ParquetFile("data/interim/splits/train.parquet")
    row_id = int(record["train_row"])
    for batch in table.iter_batches(columns=columns, batch_size=1024):
        if row_id < len(batch):
            row = batch.slice(row_id, 1).to_pylist()[0]
            break
        row_id -= len(batch)
    else:
        raise ValueError("Training row missing")
    if (
        row["language"],
        row["label"],
        code_sha256(row["code"]),
        code_sha256(row["fixed_code"]),
    ) != ("cpp", 1, record["vulnerable_sha"], record["fixed_sha"]):
        raise ValueError("Training provenance mismatch")
    config_file = Path("data/pyg-full/1.0/0.1-draft/cpp/9d800686dd/config.json")
    config = ConverterConfig(**json.loads(config_file.read_text())["config"])
    extractor = JoernExtractor(docker_image=None if args.local_joern else "shield-joern")
    results = {}
    for side, field in [("vulnerable", "code"), ("fixed", "fixed_code")]:
        graph = extractor.extract(row[field], "cpp", extension=".cpp")
        results[side] = inspect(filter_graph(graph, config))
    payload = json.dumps(results, indent=2)
    (folder / "asylo_cpp_reextraction.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    main()
