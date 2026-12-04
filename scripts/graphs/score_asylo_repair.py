"""Score three reviewed training pairs before and after C++ re-extraction."""

import argparse
import csv
import json
from pathlib import Path

import torch
from torch_geometric.data import Batch

from shield_core.embeddings.node_embeddings import CPGNodeEmbedder
from shield_core.embeddings.packed_cache import PackedNodeCache
from shield_core.extraction.cache import CacheKey, GraphCache
from shield_core.graph_dataset.filtering import filter_graph
from shield_core.graph_dataset.schema import ConverterConfig, text_hash64
from shield_core.graph_dataset.to_pyg import to_data
from shield_core.models.gnn import SemanticGraphDetector


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--validation", action="store_true", help="Score verified validation pairs."
    )
    args = parser.parse_args()
    score(args.validation)


@torch.inference_mode()
def score(validation):
    run = Path("runs/cpp-asylo-repair")
    root = Path("data/pyg-full/1.0/0.1-draft/cpp/9d800686dd")
    checkpoint = Path("runs/cpp-full-depth-3-final-20261130-032530/best.pt")
    state = torch.load(checkpoint, weights_only=True, map_location="cpu")
    cache = PackedNodeCache(Path("data/cache/node_embeddings_packed"))
    if state["architecture"] != "semantic" or state["cache_digest"] != cache.digest:
        raise ValueError("Checkpoint and packed embedding cache do not match")
    model = SemanticGraphDetector(
        state["features"], state["relations"], len(state["vocab"]), **state["model_options"]
    ).eval()
    model.load_state_dict(state["weights"])
    config = ConverterConfig(**json.loads((root / "config.json").read_text())["config"])
    empty = {text_hash64(""), text_hash64("<empty>")}
    embedder = None
    scores = {}
    if validation:
        review = Path("runs/cpp-fixed-pairs-screen/validation_pair_upstream_review.csv")
        with review.open() as stream:
            pairs = [
                r for r in csv.DictReader(stream) if r["review"] == "binary_candidate_verified"
            ]
        if not pairs:
            raise ValueError("No verified validation pairs")
        records = [
            (r["val_row"], side, r[f"{side}_sha"])
            for r in pairs
            for side in ("fixed", "vulnerable")
        ]
        sources = ((".c", GraphCache()),)
        output = review.with_name("validation_pair_scores.json")
    else:
        repairs = json.loads((run / "summary.json").read_text())
        if {(r["row"], r["side"]) for r in repairs} != {
            (row, side) for row in (305400, 305403, 305405) for side in ("fixed", "vulnerable")
        }:
            raise ValueError("Expected the six reviewed Asylo graphs")
        records = [
            (str(r["row"]), r["side"], Path(r["path"]).name.removesuffix(".json.gz"))
            for r in repairs
        ]
        sources = ((".c", GraphCache()), (".cpp", GraphCache(run / "graphs")))
        output = run / "score_comparison.json"
    for row, side, sha in records:
        for mode, source in sources:
            raw = source.get(CacheKey(sha, "cpp", mode, "joern", "4.0.647", "0.1-draft"))
            if raw is None:
                raise ValueError(f"Missing {mode} input for {sha}")
            filtered = filter_graph(raw, config)
            if filtered.graph is None:
                raise ValueError(f"{mode} input rejected for {sha}: {filtered.reason}")
            graph = to_data(filtered.graph)
            vectors = []
            for node, key in zip(filtered.graph.nodes, graph.node_text_hash.tolist(), strict=True):
                try:
                    vector = torch.from_numpy(cache.lookup([key], empty)[0])
                except KeyError:
                    if embedder is None:
                        embedder = CPGNodeEmbedder()
                    vector = embedder.embed_node(node.code).half()
                vectors.append(vector)
            graph.x = torch.cat((graph.x, torch.stack(vectors).float()), dim=1)
            logit, _ = model(Batch.from_data_list([graph]))
            scores.setdefault(row, {}).setdefault(mode, {})[side] = float(logit.sigmoid().item())
    for modes in scores.values():
        for pair in modes.values():
            pair["vulnerable_minus_fixed"] = pair["vulnerable"] - pair["fixed"]
    result = dict(new_embeddings=len(embedder.cache) if embedder else 0, scores=scores)
    payload = json.dumps(result, indent=2)
    output.write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    torch.set_num_threads(2)
    main()
