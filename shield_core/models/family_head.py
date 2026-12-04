"""A trained family classifier for a particular frozen semantic GNN."""

import hashlib
from pathlib import Path

import torch
from torch import nn
from torch_geometric.nn import global_mean_pool


def family_features(levels, readout, batch, source):
    """Use the same family feature representation at fit and inference time."""
    if source == "readout":
        return readout
    if source == "shallow":
        return global_mean_pool(levels[0], batch)
    if source == "contextual":
        return global_mean_pool(levels[-1], batch)
    if source == "combined":
        return torch.cat((global_mean_pool(levels[0], batch), readout), dim=-1)
    raise ValueError(f"Unknown family feature source: {source}")


class FrozenFamilyHead(nn.Module):
    def __init__(self, state):
        super().__init__()
        self.classes = tuple(state["classes"])
        self.source = state.get("feature_source", "readout")
        for name in ("center", "scale", "weights", "bias"):
            self.register_buffer(name, state[name])

    @classmethod
    def load(cls, path: Path, encoder_checkpoint: Path):
        state = torch.load(path, map_location="cpu", weights_only=True)
        digest = hashlib.sha256(encoder_checkpoint.read_bytes()).hexdigest()
        if digest != state["encoder_sha256"]:
            raise ValueError("The family head was fitted for a different encoder checkpoint.")
        return cls(state)

    def forward(self, representation):
        standardized = (representation - self.center) / self.scale
        logits = nn.functional.linear(standardized, self.weights, self.bias)
        if len(self.classes) == 2:
            return (logits.flatten() > 0).long()
        return logits.argmax(dim=1)
