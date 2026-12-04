"""Fit a residual ranking head on similarly sized training functions from the same commit."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from scipy.optimize import minimize
from scipy.special import expit

from scripts.data_audit.split_qa import _canonical
from scripts.training.check_gnn_size_bias import rows
from scripts.training.diagnose_gnn_families import extract
from scripts.training.probe_local_graph_evidence import metrics
from scripts.training.train_gnn import configure_inputs
from shield_core.graph_dataset.dataset import ShieldGraphDataset
from shield_core.models.gnn import SemanticGraphDetector


def matched(frame):
    pairs = []
    for _, group in frame.groupby(["project", "commit"], sort=False):
        clean = group[group.label.eq(0)].n_nodes
        pos = group[group.label.eq(1)].n_nodes
        if clean.empty or pos.empty:
            continue
        sizes = np.log(clean.to_numpy())
        for idx, size in pos.items():
            distances = np.abs(sizes - np.log(size))
            nearest = np.argmin(distances)
            if distances[nearest] <= np.log(1.25) + 1e-12:
                pairs.append((idx, clean.index[nearest]))
    if not pairs:
        raise ValueError("No eligible matched training pairs.")
    return np.asarray(pairs)


def train_weights(deltas, offset):
    # Pairwise logistic loss with a fixed penalty around the original GNN.
    def objective(w):
        margin = offset + deltas @ w
        loss = np.logaddexp(0, -margin).mean() + 0.05 * (w @ w)
        grad = -(expit(-margin) @ deltas) / len(margin) + 0.1 * w
        return loss, grad

    result = minimize(objective, np.zeros(deltas.shape[1]), jac=True, method="L-BFGS-B")
    if not result.success:
        raise ValueError(result.message)
    return result.x


def raw_logits(p):
    p = np.clip(p.astype(float), 1e-7, 1 - 1e-7)
    return np.log(p / (1 - p))


def run(args):
    train = rows(args.root, "train")
    val = rows(args.root, "val")
    if set(train.code_sha) & set(val.code_sha):
        raise ValueError("Source overlaps the validation split")
    audit = pd.read_csv(args.audit).set_index("pyg_index").sort_index()
    identity = ["row", "label", "code_sha"]
    if not audit[identity].equals(train[identity]):
        raise ValueError("Training audit mismatch")
    expected_hash = json.loads((args.root / "config.json").read_text())["split_sha256"]["train"]
    digest = hashlib.sha256()
    with args.train_parquet.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected_hash:
        raise ValueError("Training metadata must come from the split used to build the graphs")
    metadata = pd.read_parquet(args.train_parquet, columns=["label", "project", "commit"])
    meta = metadata.iloc[train.row].reset_index(drop=True)
    if not np.array_equal(meta.label, train.label):
        raise ValueError("Training metadata mismatch")
    train["project"] = _canonical(meta.project)
    train["commit"] = meta.commit.str.strip().str.lower()
    eligible = train[
        audit.decision.eq("keep") & train.commit.str.fullmatch("[0-9a-f]{7,64}", na=False)
    ]
    pairs = matched(eligible)
    indices, mapped = np.unique(pairs, return_inverse=True)
    a, b = mapped.reshape(-1, 2).T
    print(
        f"{len(pairs)} matched comparisons from {len(indices)} distinct training graphs", flush=True
    )
    if args.inventory_only:
        return
    with np.load(args.scores) as baseline:
        if not (
            np.array_equal(val.row, baseline["row"])
            and np.array_equal(val.label, baseline["label"])
        ):
            raise ValueError("Validation score mismatch")
        expected = baseline["raw_probability"]
    budget = json.loads(args.baseline.read_text())["current"]["alerts"]
    args.output.mkdir(parents=True, exist_ok=False)
    t, v = [ShieldGraphDataset(args.root, split, mmap=True) for split in ("train", "val")]
    state = torch.load(args.checkpoint, weights_only=True, map_location="cpu")
    model = SemanticGraphDetector(
        state["features"], state["relations"], len(state["vocab"]), **state["model_options"]
    ).to(args.device)
    model.load_state_dict(state["weights"])
    model.eval()
    configure_inputs(args, "semantic", (t, v), state["cache_digest"])
    frozen = extract(model, t, indices, train.row.to_numpy(), args, args.device)
    x = frozen["combined"].astype(float)
    scale = x.std(axis=0)
    scale[scale < 1e-6] = 1
    # Centering cancels in the pair loss, and a constant has no effect on validation ranks.
    base = raw_logits(frozen["binary"])
    weights = train_weights((x[a] - x[b]) / scale, base[a] - base[b])
    frozen = extract(model, v, np.arange(len(val)), val.row.to_numpy(), args, args.device)
    if not np.allclose(frozen["binary"], expected, atol=0.001):
        raise ValueError("Frozen encoder differs from saved validation baseline")
    candidate = raw_logits(frozen["binary"]) + frozen["combined"] @ (weights / scale)
    summary = dict(
        training_pairs=len(pairs),
        distinct_training_graphs=len(indices),
        gnn=metrics(val.label.to_numpy(), frozen["binary"], budget),
        matched_head=metrics(val.label.to_numpy(), candidate, budget),
    )
    val[["row", "label"]].assign(gnn=frozen["binary"], matched=candidate).to_parquet(
        args.output / "validation_scores.parquet", index=False
    )
    np.savez(
        args.output / "head.npz",
        weights=weights / scale,
        encoder_sha256=hashlib.sha256(args.checkpoint.read_bytes()).hexdigest(),
    )
    payload = json.dumps(summary, indent=2)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key, value in dict(
        root="data/pyg-full/1.0/0.1-draft/cpp/9d800686dd",
        audit="runs/cpp-train-graph-audit-full/train_decisions.csv",
        train_parquet="data/interim/splits/train.parquet",
        scores="runs/cpp-binary-validation/validation_scores.npz",
        baseline="runs/cpp-binary-validation/validation_thresholds.json",
        checkpoint="runs/cpp-full-depth-3-final-20261130-032530/best.pt",
        cache="data/cache/node_embeddings_packed",
        output="runs/cpp-matched-ranking-validation",
    ).items():
        parser.add_argument("--" + key.replace("_", "-"), type=Path, default=Path(value))
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--inventory-only", action="store_true")
    run(parser.parse_args())
