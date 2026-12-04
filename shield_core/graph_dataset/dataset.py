"""Access a previously built graph split through the PyG dataset interface."""

from copy import copy
from pathlib import Path

from torch_geometric.data import InMemoryDataset

from shield_core.graph_dataset.schema import NUM_NODE_FEATURES


class ShieldGraphDataset(InMemoryDataset):
    """A read-only view of one processed split; building remains an explicit CLI action."""

    def __init__(self, root, split: str, *, mmap: bool = False):
        self.split = split
        path = Path(root) / "processed" / f"{split}.pt"
        if not path.is_file():
            raise FileNotFoundError(
                f"Missing {path}; run scripts/graphs/build_pyg_dataset.py first"
            )
        super().__init__(str(root))
        self._mmap = mmap
        if mmap:
            import torch
            from torch_geometric.data import Data

            # The local PyG builder serializes a Data class along with its tensors.
            saved = torch.load(path, map_location="cpu", mmap=True, weights_only=False)
            data, self.slices = saved[:2]
            data_class = saved[2] if len(saved) == 3 else Data
            self.data = data_class.from_dict(data) if isinstance(data, dict) else data
        else:
            self.load(str(path))
        self._replacements = {}
        overlay = path.with_name("train_overrides.pt")
        if split == "train" and overlay.is_file():
            import torch
            from torch_geometric.data import Data

            for index, fields in torch.load(overlay, map_location="cpu", weights_only=True).items():
                original = self.get(index)
                if (int(original.row), original.code_sha, int(original.y)) != (
                    int(fields["row"]),
                    fields["code_sha"],
                    int(fields["y"]),
                ):
                    raise ValueError(f"Training override provenance mismatch at index {index}")
                self._replacements[index] = Data.from_dict(fields)

    def get(self, idx):
        if idx in self._replacements:
            return copy(self._replacements[idx])
        if not self._mmap:
            return super().get(idx)
        if self.len() == 1:
            return copy(self._data)
        from torch_geometric.data.separate import separate

        # Avoid retaining one Python Data object per graph in PyG's default cache.
        return separate(
            cls=type(self._data),
            batch=self._data,
            idx=idx,
            slice_dict=self.slices,
            decrement=False,
        )

    @property
    def num_node_features(self) -> int:
        return NUM_NODE_FEATURES

    @property
    def num_relations(self) -> int:
        return 6

    @classmethod
    def from_config(cls, language, config, split):
        from shield_core.paths import PYG_DATASET_DIR

        root = PYG_DATASET_DIR / "1.0" / "0.1-draft" / language / config.fingerprint()
        return cls(root, split)
