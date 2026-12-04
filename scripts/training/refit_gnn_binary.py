"""Fit binary ranking candidates on frozen GNN features, using train and validation only."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import torch
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits
from xgboost import XGBClassifier

from scripts.data_audit.split_qa import _canonical
from scripts.training.diagnose_gnn_binary import compare_thresholds, summarize
from scripts.training.diagnose_gnn_families import aligned_rows, extract
from scripts.training.evaluate_gnn_families import FAMILY_MAP
from scripts.training.train_gnn import configure_inputs, save_checkpoint
from shield_core.extraction.graph_extractor import code_sha256
from shield_core.graph_dataset.dataset import ShieldGraphDataset
from shield_core.models.gnn import SemanticGraphDetector


def binary_features(frozen):
    # Retain the original binary signal alongside the shallow and contextual features.
    return np.column_stack((frozen["combined"], frozen["binary"]))


def at_existing_alert_rate(truth, scores, existing, projects):
    predicted = np.zeros(len(scores), dtype=bool)
    for tune, check in StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42).split(
        scores, truth, projects
    ):
        budget = int(existing[tune].sum())
        if budget:
            cutoff = np.sort(scores[tune])[-budget]
            predicted[check] = scores[check] >= cutoff
    return summarize(truth, predicted)


def run(args):
    args.output.mkdir(parents=True, exist_ok=False)
    device = args.device
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    checkpoint = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    if checkpoint.get("architecture") != "semantic":
        raise ValueError("The binary refit requires a semantic GNN checkpoint.")
    spec = json.loads(FAMILY_MAP.read_text(encoding="utf-8"))
    train, val = [ShieldGraphDataset(args.root, split, mmap=True) for split in ("train", "val")]
    print(f"Opening the frozen encoder and verifying the node cache on {device}", flush=True)
    configure_inputs(args, "semantic", (train, val), checkpoint["cache_digest"])
    model = SemanticGraphDetector(
        checkpoint["features"],
        checkpoint["relations"],
        len(checkpoint["vocab"]),
        **checkpoint.get("model_options", {}),
    ).to(device)
    model.load_state_dict(checkpoint["weights"])
    model.eval()
    train_rows, train_truth, _ = aligned_rows(args.root, "train", train, spec)
    val_rows, val_truth, _ = aligned_rows(args.root, "val", val, spec)
    negatives = np.flatnonzero(train_truth == 0)
    rng = np.random.default_rng(args.seed)
    selected = np.sort(
        np.concatenate(
            (
                np.flatnonzero(train_truth == 1),
                rng.choice(negatives, size=min(args.negatives, len(negatives)), replace=False),
            )
        )
    )
    training_frozen = extract(model, train, selected, train_rows, args, device)
    validation_frozen = extract(model, val, np.arange(len(val)), val_rows, args, device)
    training_x, validation_x = map(binary_features, (training_frozen, validation_frozen))
    training_y = train_truth[selected]
    original = validation_frozen["binary"]
    existing = (
        np.interp(original, checkpoint["calibration_x"], checkpoint["calibration_y"])
        >= checkpoint["threshold"]
    )

    metadata = pq.read_table(args.val_parquet, columns=["project", "code", "label"])
    rows = metadata.take(val_rows.tolist()).to_pydict()
    if not np.array_equal(rows["label"], val_truth):
        raise ValueError("Validation labels do not match the PyG dataset.")
    for i, code in enumerate(rows["code"]):
        if val.get(i).code_sha != code_sha256(code):
            raise ValueError(f"Validation Parquet code hash mismatch at PyG graph {i}.")
    projects = _canonical(pd.Series(rows["project"])).fillna("(unknown project)").to_numpy()

    print("Fitting the two binary classifiers on training features", flush=True)
    with threadpool_limits(limits=4):
        scaler = StandardScaler().fit(training_x)
        linear = LogisticRegression(C=0.1, max_iter=1500).fit(
            scaler.transform(training_x), training_y
        )
        tree = XGBClassifier(
            n_estimators=180,
            max_depth=4,
            learning_rate=0.05,
            subsample=0.85,
            colsample_bytree=0.85,
            eval_metric="logloss",
            n_jobs=4,
            random_state=args.seed,
        ).fit(training_x, training_y)
    ranking_scores = {
        "original": original,
        "logistic_refit": linear.predict_proba(scaler.transform(validation_x))[:, 1],
        "tree_refit": tree.predict_proba(validation_x)[:, 1],
    }
    metrics = {}
    for name, scores in ranking_scores.items():
        metrics[name] = compare_thresholds(val_truth, scores, existing, projects)
        metrics[name]["at_existing_alert_rate"] = (
            summarize(val_truth, existing)
            if name == "original"
            else at_existing_alert_rate(val_truth, scores, existing, projects)
        )
        result = metrics[name]["at_existing_alert_rate"]
        ap = metrics[name]["average_precision"]
        print(
            f"{name}: AP {ap:.4f}, {result['true_positives']} true alerts, "
            f"{result['false_positives']} false alerts at a similar alert budget",
            flush=True,
        )
    state = {
        "encoder_sha256": hashlib.sha256(args.checkpoint.read_bytes()).hexdigest(),
        "center": torch.tensor(scaler.mean_, dtype=torch.float32),
        "scale": torch.tensor(scaler.scale_, dtype=torch.float32),
        "weights": torch.tensor(linear.coef_, dtype=torch.float32),
        "bias": torch.tensor(linear.intercept_, dtype=torch.float32),
    }
    save_checkpoint(state, args.output / "logistic_binary_head.pt")
    tree.save_model(args.output / "tree_binary_head.json")
    report = {
        "training_vulnerable": int(training_y.sum()),
        "training_clean_sample": int(len(training_y) - training_y.sum()),
        "candidates": metrics,
        "encoder_sha256": state["encoder_sha256"],
        "evaluation_limits": (
            "The original encoder was already selected on validation. "
            "The new binary heads saw only training examples. Per-project fold comparisons select "
            "thresholds without the projects being scored, and use no test rows."
        ),
    }
    (args.output / "binary_refit_validation.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "cache", "checkpoint", "val-parquet", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--negatives", type=int, default=24_000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    args = parser.parse_args()
    if min(args.batch_size, args.negatives) < 1:
        parser.error("batch size and negative sample count must be positive")
    run(args)


if __name__ == "__main__":
    main()
