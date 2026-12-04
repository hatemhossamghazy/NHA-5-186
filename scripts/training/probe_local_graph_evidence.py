"""Test whether scoring individual contextual nodes adds to the frozen binary GNN."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from sklearn.metrics import average_precision_score
from torch import nn
from torch_geometric.loader import DataLoader
from torch_geometric.utils import to_dense_batch

from scripts.training.check_gnn_size_bias import rows
from scripts.training.train_gnn import configure_inputs, report_batches
from shield_core.graph_dataset.dataset import ShieldGraphDataset
from shield_core.models.gnn import SemanticGraphDetector


class LocalEvidence(nn.Module):
    def __init__(self, hidden):
        super().__init__()
        self.node_score = nn.Sequential(
            nn.LayerNorm(hidden), nn.Linear(hidden, 32), nn.GELU(), nn.Linear(32, 1)
        )
        nn.init.zeros_(self.node_score[-1].weight)
        nn.init.zeros_(self.node_score[-1].bias)

    def forward(self, nodes, batch):
        scores, valid = to_dense_batch(self.node_score(nodes).flatten(), batch)
        scores = scores.masked_fill(~valid, -torch.inf)
        top = scores.topk(min(3, scores.shape[1]), dim=1).values
        return top.masked_fill(~top.isfinite(), 0).sum(1) / valid.sum(1).clamp(max=3)


def logits(model, head, graph):
    with torch.no_grad():
        levels = model.node_levels(graph)
        original = model.binary(model.pool_levels(levels, graph.batch)).flatten()
    return original, original + head(levels[-1], graph.batch)


def metrics(y, score, budget):
    order = np.argsort(-score, kind="stable")[:budget]
    hits = int(y[order].sum())
    positives = int(y.sum())
    return dict(
        average_precision=float(average_precision_score(y, score)),
        alerts=budget,
        true_positives=hits,
        precision=hits / budget,
        recall=hits / positives,
        f1=2 * hits / (budget + positives),
    )


def run(args):
    torch.manual_seed(42)
    rng = np.random.default_rng(42)
    train, val = [ShieldGraphDataset(args.root, split, mmap=True) for split in ("train", "val")]
    report = rows(args.root, "train")
    manifest = pd.read_csv(args.decisions).set_index("pyg_index").sort_index()
    identity = ["row", "code_sha", "label"]
    if len(train) != len(report) or not manifest[identity].equals(report[identity]):
        raise ValueError("The experiment requires the matching full train audit.")
    vr = rows(args.root, "val")
    if len(val) != len(vr) or set(vr.code_sha) & set(report.code_sha):
        raise ValueError("Unexpected validation dataset or shared source hashes.")
    with np.load(args.scores) as saved:
        if not (np.array_equal(vr.row, saved["row"]) and np.array_equal(vr.label, saved["label"])):
            raise ValueError("Saved baseline and validation graphs differ.")
        expected = saved["raw_probability"]
    budget = json.loads(args.baseline.read_text())["current"]["alerts"]
    state = torch.load(args.checkpoint, weights_only=True, map_location="cpu")
    if state["architecture"] != "semantic":
        raise ValueError("Expected a semantic GNN checkpoint")
    model = SemanticGraphDetector(
        state["features"], state["relations"], len(state["vocab"]), **state["model_options"]
    ).to(args.device)
    model.load_state_dict(state["weights"])
    model.eval().requires_grad_(False)
    head = LocalEvidence(model.binary.in_features).to(args.device)
    configure_inputs(args, "semantic", (train, val), state["cache_digest"])
    eligible = manifest[manifest.decision.eq("keep")]
    positives = eligible.index[eligible.label.eq(1)].to_numpy()
    clean = eligible.index[eligible.label.eq(0)].to_numpy()
    negatives = rng.choice(clean, min(3 * len(positives), len(clean)), replace=False)
    selected = np.concatenate((positives, negatives))
    args.output.mkdir(parents=True, exist_ok=False)
    optimizer = torch.optim.AdamW(head.parameters(), lr=0.0003)
    for epoch in range(2):
        indices = rng.permutation(selected)
        loader = DataLoader(train[indices.tolist()], batch_size=args.batch_size)
        for batch in report_batches(loader, f"Local head train pass {epoch + 1}/2"):
            batch = batch.to(args.device)
            _, adjusted = logits(model, head, batch)
            loss = nn.functional.binary_cross_entropy_with_logits(
                adjusted, batch.y.float().flatten()
            )
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
    original, candidate, seen = [], [], []
    head.eval()
    with torch.no_grad():
        for batch in report_batches(DataLoader(val, batch_size=args.batch_size), "Validation"):
            seen.extend(batch.row.tolist())
            old, new = logits(model, head, batch.to(args.device))
            original.extend(old.sigmoid().cpu().tolist())
            candidate.extend(new.sigmoid().cpu().tolist())
    if not np.array_equal(seen, vr.row) or not np.allclose(original, expected, atol=0.001):
        raise ValueError("Frozen validation scores or row order differ from the saved baseline.")
    summary = dict(train_vulnerable=len(positives), train_clean=len(negatives))
    for name, values in (("gnn", original), ("gnn_local", candidate)):
        summary[name] = metrics(vr.label.to_numpy(), np.asarray(values), budget)
    torch.save(
        dict(
            weights=head.state_dict(),
            encoder_sha256=hashlib.sha256(args.checkpoint.read_bytes()).hexdigest(),
        ),
        args.output / "local_head.pt",
    )
    vr[["row", "label"]].assign(gnn=original, gnn_local=candidate).to_parquet(
        args.output / "validation_scores.parquet", index=False
    )
    payload = json.dumps(summary, indent=2)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    paths = dict(
        root="data/pyg-full/1.0/0.1-draft/cpp/9d800686dd",
        checkpoint="runs/cpp-full-depth-3-final-20261130-032530/best.pt",
        cache="data/cache/node_embeddings_packed",
        decisions="runs/cpp-train-graph-audit-full/train_decisions.csv",
        scores="runs/cpp-binary-validation/validation_scores.npz",
        baseline="runs/cpp-binary-validation/validation_thresholds.json",
    )
    for name, default in paths.items():
        parser.add_argument("--" + name, type=Path, default=Path(default))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--batch-size", type=int, default=8)
    run(parser.parse_args())
