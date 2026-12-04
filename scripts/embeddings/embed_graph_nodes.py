"""Build a resumable CodeBERT node cache from cached Joern graphs."""

import argparse
import gzip
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

from shield_core.graph_dataset.schema import text_hash64

SKIP_TEXTS = {"", "<empty>"}


def _graph_node_texts(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for _, _, code, *_ in json.load(stream)["nodes"]:
            if code not in SKIP_TEXTS:
                yield code


def node_texts(graph_dir):
    """Yield nonempty node texts from all graph files in deterministic path order."""
    for path in sorted(Path(graph_dir).rglob("*.json.gz")):
        yield from _graph_node_texts(path)


def wanted_nodes(root, splits, cached, shard_index, shard_count):
    from shield_core.graph_dataset.dataset import ShieldGraphDataset

    ignored = cached.keys() | {text_hash64(text) for text in SKIP_TEXTS}
    wanted = {}
    for split in splits:
        dataset = ShieldGraphDataset(root, split)
        print(f"{split}: indexing node hashes from {len(dataset):,} PyG graphs", flush=True)
        for graph in dataset:
            missing = {
                key
                for key in graph.node_text_hash.tolist()
                if key % shard_count == shard_index and key not in ignored
            }
            if missing:
                wanted.setdefault(graph.code_sha, set()).update(missing)
    return wanted


def collect_texts(graph_dir, wanted, cached):
    texts = {}
    for index, path in enumerate(graph_dir.rglob("*.json.gz"), 1):
        if index % 20_000 == 0:
            print(f"Scanned {index:,} cache entries, found {len(texts):,} new texts", flush=True)
        sha = path.name.removesuffix(".json.gz").split("_", 1)[0]
        if wanted is not None and sha not in wanted:
            continue
        for code in _graph_node_texts(path):
            key = text_hash64(code)
            if key not in cached and (wanted is None or key in wanted[sha]):
                texts.setdefault(key, code)
    if wanted is not None:
        missing = sum(key not in texts for hashes in wanted.values() for key in hashes)
        if missing:
            raise ValueError(
                f"{missing:,} required graph/node pairs could not be matched. "
                "Check that --graphs points to the Joern cache used by the PyG converter."
            )
    return sorted(texts.items(), key=lambda entry: len(entry[1]))


def save_cache(cache, path):
    import torch

    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            torch.save(cache, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    print(f"Saved {len(cache):,} vectors to {path}", flush=True)


def embed(args):
    import torch

    cache = (
        torch.load(args.cache, map_location="cpu", weights_only=True)
        if args.cache.is_file()
        else {}
    )
    print(f"Loaded {len(cache):,} cached vectors", flush=True)
    if args.shard_count > 1 and any(key % args.shard_count != args.shard_index for key in cache):
        raise ValueError("Existing cache contains another shard's vectors. Use a separate path.")
    wanted = (
        wanted_nodes(args.pyg_root, args.splits, cache, args.shard_index, args.shard_count)
        if args.pyg_root
        else None
    )
    print(f"Finding missing node texts in {args.graphs}", flush=True)
    entries = collect_texts(args.graphs, wanted, cache) if wanted != {} else []
    total = len(entries)
    if not total:
        if not args.cache.exists():
            save_cache(cache, args.cache)
        print("No new node embeddings needed.", flush=True)
        return
    if args.require_cuda and not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable. Confirm PyTorch can see the NVIDIA GPU.")

    from shield_core.embeddings.node_embeddings import CPGNodeEmbedder

    print(f"Loading CodeBERT for {total:,} unique node texts", flush=True)
    embedder = CPGNodeEmbedder(eager_attention=args.eager_attention)
    print(f"Embedding on {embedder.device} with batches of {args.batch_size}", flush=True)
    start = last_update = last_save = monotonic()
    for offset in range(0, total, args.batch_size):
        batch = entries[offset : offset + args.batch_size]
        tokens = embedder.tokenizer(
            [text for _, text in batch],
            padding=True,
            truncation=True,
            max_length=512,
            return_tensors="pt",
        ).to(embedder.device)
        with torch.inference_mode():
            states = embedder.model(**tokens).last_hidden_state
            mask = tokens.attention_mask.unsqueeze(-1)
            vectors = ((states.float() * mask).sum(1) / mask.sum(1)).cpu().half()
        cache.update((key, vector) for (key, _), vector in zip(batch, vectors, strict=True))
        now = monotonic()
        done = offset + len(batch)
        if now - last_update >= 5 or done == total:
            rate = done / max(now - start, 0.001)
            print(
                f"Embedded {done:,}/{total:,} ({done / total:.1%}), "
                f"{rate:,.0f} texts/s, ETA {(total - done) / rate / 60:.1f} min",
                flush=True,
            )
            last_update = now
        if now - last_save >= args.save_every_seconds or done == total:
            save_cache(cache, args.cache)
            last_save = monotonic()


def merge_caches(inputs, output):
    import torch

    if output.exists():
        raise FileExistsError(f"Choose a new output cache: {output}")
    combined = {}
    for path in inputs:
        shard = torch.load(path, map_location="cpu", weights_only=True, mmap=True)
        if not combined.keys().isdisjoint(shard):
            raise ValueError(f"Overlapping node hashes in {path}. Check your shard indices.")
        combined.update(shard)
        print(f"Loaded {len(shard):,} vectors from {path}", flush=True)
    save_cache(combined, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graphs", type=Path, default=Path("tests/fixtures/graphs"))
    parser.add_argument("--cache", type=Path, default=Path("data/cache/node_embeddings.pt"))
    parser.add_argument("--pyg-root", type=Path, help="embed only nodes used by these PyG splits")
    parser.add_argument("--splits", nargs="+", default=["train", "val"])
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--save-every-seconds", type=int, default=300)
    parser.add_argument("--require-cuda", action="store_true")
    parser.add_argument("--eager-attention", action="store_true", help="bypass SDPA attention")
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--merge", type=Path, nargs="+", help="merge completed shard caches")
    parser.add_argument("--pack", type=Path, nargs="+", help="pack shard caches for mmap training")
    args = parser.parse_args()
    if args.pack:
        from shield_core.embeddings.packed_cache import pack_shards

        pack_shards(args.pack, args.cache)
        return
    if min(args.batch_size, args.save_every_seconds) < 1:
        parser.error("batch size and save interval must be positive")
    if args.merge:
        merge_caches(args.merge, args.cache)
        return
    if not 0 <= args.shard_index < args.shard_count:
        parser.error("shard index must be between zero and shard count minus one")
    if args.shard_count > 1 and not args.pyg_root:
        parser.error("sharding requires --pyg-root")
    if not args.graphs.is_dir():
        parser.error(f"graph directory does not exist: {args.graphs}")
    embed(args)


if __name__ == "__main__":
    main()
