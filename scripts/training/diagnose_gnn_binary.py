"""Audit V2 false alerts and evaluate precision targets on project-grouped validation folds."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import torch
from sklearn.metrics import average_precision_score, confusion_matrix, precision_recall_curve
from sklearn.model_selection import StratifiedGroupKFold
from torch_geometric.loader import DataLoader

from scripts.data_audit.split_qa import _canonical
from scripts.training.train_gnn import MODELS, configure_inputs, report_batches
from shield_core.extraction.graph_extractor import code_sha256
from shield_core.graph_dataset.dataset import ShieldGraphDataset

TARGETS = (0.20, 0.25, 0.30)
MIN_TUNING_ALERTS = 100


def summarize(truth, alerts):
    tn, fp, fn, tp = map(int, confusion_matrix(truth, alerts, labels=[0, 1]).ravel())
    return {
        "true_positives": tp,
        "false_positives": fp,
        "true_negatives": tn,
        "false_negatives": fn,
        "alerts": tp + fp,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.0,
    }


def choose_cutoff(truth, scores, target):
    precision, recall, thresholds = precision_recall_curve(truth, scores)
    ascending = np.sort(scores)
    count = len(scores) - np.searchsorted(ascending, thresholds, side="left")
    feasible = np.flatnonzero((precision[:-1] >= target) & (count >= MIN_TUNING_ALERTS))
    if not len(feasible):
        return None
    # The thresholds are sorted. Within the precision constraint, maximize recall.
    index = max(feasible, key=lambda i: (recall[i], precision[i], thresholds[i]))
    return float(thresholds[index])


def compare_thresholds(truth, raw, current, groups):
    splitter = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42)
    folds = list(splitter.split(raw, truth, groups))
    results = {}
    for target in TARGETS:
        predicted = np.zeros(len(raw), dtype=bool)
        fold_results = []
        for tuning, check in folds:
            cutoff = choose_cutoff(truth[tuning], raw[tuning], target)
            if cutoff is not None:
                predicted[check] = raw[check] >= cutoff
            fold_results.append(
                {
                    "threshold": cutoff,
                    "projects": int(len(set(groups[check]))),
                    "metrics": summarize(truth[check], predicted[check]),
                }
            )
        results[f"{target:.2f}"] = {
            "project_held_out_metrics": summarize(truth, predicted),
            "folds": fold_results,
            "full_validation_candidate_cutoff": choose_cutoff(truth, raw, target),
        }
    return {
        "functions": len(truth),
        "projects": int(len(set(groups))),
        "positives": int(truth.sum()),
        "average_precision": float(average_precision_score(truth, raw)),
        "current": summarize(truth, current),
        "targets": results,
    }


@torch.inference_mode()
def score_validation(model, dataset, device, batch_size):
    loader = DataLoader(dataset, batch_size=batch_size)
    parts = []
    for batch in report_batches(loader, "V2 validation ranking"):
        batch = batch.to(device)
        logits, _ = model(batch)
        parts.append(
            (
                batch.row.cpu().numpy(),
                batch.y.flatten().cpu().numpy(),
                logits.sigmoid().cpu().numpy(),
            )
        )
    return tuple(np.concatenate(part) for part in zip(*parts, strict=True))


def run(args):
    args.output.mkdir(parents=True, exist_ok=False)
    device = args.device
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    checkpoint = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    dataset = ShieldGraphDataset(args.root, "val", mmap=True)
    architecture = checkpoint["architecture"]
    print(f"Opening the validation graphs and checking the cache on {device}", flush=True)
    configure_inputs(args, architecture, (dataset,), checkpoint.get("cache_digest"))
    model = MODELS[architecture](
        checkpoint["features"],
        checkpoint["relations"],
        len(checkpoint["vocab"]),
        **checkpoint.get("model_options", {}),
    ).to(device)
    model.load_state_dict(checkpoint["weights"])
    model.eval()
    ids, truth, raw = score_validation(model, dataset, device, args.batch_size)
    calibrated = np.interp(raw, checkpoint["calibration_x"], checkpoint["calibration_y"])
    current = calibrated >= checkpoint["threshold"]

    meta = pq.read_table(args.val_parquet, columns=["code", "project", "label", "source"])
    rows = meta.take(ids.tolist()).to_pydict()
    if not np.array_equal(rows["label"], truth):
        raise ValueError("Validation labels do not match the PyG dataset.")
    for index, code in enumerate(rows["code"]):
        graph = dataset.get(index)
        if graph.row != ids[index] or graph.code_sha != code_sha256(code):
            raise ValueError("Validation row IDs or hashes do not match the PyG dataset.")
    projects = _canonical(pd.Series(rows["project"])).fillna("(unknown project)").to_numpy()
    if len(set(truth)) != 2:
        raise ValueError("Validation must contain both vulnerable and clean functions.")
    result = compare_thresholds(truth, raw, current, projects)
    result["encoder_sha256"] = hashlib.sha256(args.checkpoint.read_bytes()).hexdigest()
    result["current_false_alerts_by_source"] = {
        source: summarize(truth[mask], current[mask])
        for source in sorted({str(s) for s in rows["source"]})
        if (mask := np.array([str(s) == source for s in rows["source"]])).any()
    }
    result["evaluation_limits"] = (
        "Project folds check threshold selection only. The GNN was selected using this validation "
        "split. Results are development estimates, not independent test results. "
        "A fold with no feasible threshold issues no alerts."
    )
    (args.output / "validation_thresholds.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    np.savez(args.output / "validation_scores.npz", row=ids, label=truth, raw_probability=raw)
    print(json.dumps(result["current"], indent=2))
    for target, policy in result["targets"].items():
        print(f"Target {target}: {policy['project_held_out_metrics']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "cache", "checkpoint", "val-parquet", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("batch size must be positive")
    run(args)


if __name__ == "__main__":
    main()
