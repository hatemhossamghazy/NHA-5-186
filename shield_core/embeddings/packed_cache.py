"""Memory-mapped node vectors for full-scale GNN training."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

VECTOR_SIZE = 768


def pack_shards(inputs, output):
    """Publish a read-only cache directory after packing each input independently."""
    import torch

    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".embedding-pack-") as staging:
        packed = Path(staging) / "cache"
        packed.mkdir()
        indexes = []
        for index, source in enumerate(inputs):
            shard = torch.load(source, map_location="cpu", weights_only=True, mmap=True)
            keys = np.array(sorted(shard), dtype=np.int64)
            if not len(keys):
                raise ValueError(f"Empty embedding shard: {source}")
            if any(np.intersect1d(keys, previous, assume_unique=True).size for previous in indexes):
                raise ValueError(f"Overlapping node hashes in {source}")
            indexes.append(keys)
            np.save(packed / f"keys-{index}.npy", keys)
            vectors = np.lib.format.open_memmap(
                packed / f"vectors-{index}.npy",
                mode="w+",
                dtype=np.float16,
                shape=(len(keys), VECTOR_SIZE),
            )
            for start in range(0, len(keys), 4096):
                stop = min(start + 4096, len(keys))
                vectors[start:stop] = torch.stack(
                    [shard[int(key)] for key in keys[start:stop]]
                ).numpy()
            vectors.flush()
            del vectors, shard
            print(f"Packed {len(keys):,} vectors from {source}", flush=True)
        packed.rename(output)
    print(f"Saved {sum(map(len, indexes)):,} vectors to {output}", flush=True)


class PackedNodeCache:
    def __init__(self, root):
        indexes = sorted(root.glob("keys-*.npy"))
        if not indexes:
            raise ValueError(f"No packed embedding shards in {root}")
        self.parts = []
        checksum = hashlib.sha256()
        for index in indexes:
            vectors = index.with_name(index.name.replace("keys-", "vectors-", 1))
            for path in (index, vectors):
                checksum.update(path.name.encode("utf-8"))
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        checksum.update(block)
            self.parts.append((np.load(index, mmap_mode="r"), np.load(vectors, mmap_mode="r")))
        self.digest = checksum.hexdigest()

    def lookup(self, hashes, empty_hashes):
        keys = np.asarray(hashes, dtype=np.int64)
        vectors = np.zeros((len(keys), VECTOR_SIZE), dtype=np.float16)
        found = np.isin(keys, list(empty_hashes))
        for index, values in self.parts:
            positions = np.searchsorted(index, keys).clip(max=len(index) - 1)
            selected = index[positions] == keys
            vectors[selected] = values[positions[selected]]
            found |= selected
        if not found.all():
            raise KeyError(int(keys[~found][0]))
        return vectors
