"""Add embeddings for the three repaired training graphs to a separate packed cache."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import torch

from shield_core.embeddings.node_embeddings import CPGNodeEmbedder
from shield_core.embeddings.packed_cache import PackedNodeCache, pack_shards
from shield_core.extraction.cache import CacheKey, GraphCache
from shield_core.graph_dataset.schema import text_hash64


def main():
    original = Path("data/cache/node_embeddings_packed").resolve()
    output = Path("data/cache/node_embeddings_asylo")
    if output.exists():
        raise FileExistsError(output)
    run = Path("runs/cpp-asylo-repair")
    overrides = torch.load(
        "data/pyg-cpp-repaired-overlay/processed/train_overrides.pt", weights_only=True
    )
    graphs = {int(g["row"]): g for g in overrides.values()}
    cache = PackedNodeCache(original)
    empty = {text_hash64(""), text_hash64("<empty>")}
    missing = {}
    for row, graph in graphs.items():
        sha = graph["code_sha"]
        raw = GraphCache(run / "graphs").get(
            CacheKey(sha, "cpp", ".cpp", "joern", "4.0.647", "0.1-draft")
        )
        if raw is None or int(graph["y"]) != 1:
            raise ValueError(f"Missing verified training graph for row {row}")
        text = {text_hash64(node.code): node.code for node in raw.nodes}
        for key in set(graph["node_text_hash"].tolist()):
            try:
                cache.lookup([key], empty)
            except KeyError:
                missing[key] = text[key]

    with TemporaryDirectory(dir=output.parent) as work:
        stage = Path(work) / "cache"
        if missing:
            embedder = CPGNodeEmbedder()
            shard = Path(work) / "repair.pt"
            torch.save(
                {key: embedder.embed_node(code).half() for key, code in missing.items()}, shard
            )
            pack_shards([shard], stage)
            (stage / "keys-0.npy").rename(stage / "keys-asylo.npy")
            (stage / "vectors-0.npy").rename(stage / "vectors-asylo.npy")
        else:
            stage.mkdir()
        for path in original.glob("*.npy"):
            (stage / path.name).symlink_to(path)
        stage.rename(output)
    print(
        json.dumps(
            {"training_graphs": len(graphs), "new_embeddings": len(missing), "cache": str(output)}
        )
    )


if __name__ == "__main__":
    main()
