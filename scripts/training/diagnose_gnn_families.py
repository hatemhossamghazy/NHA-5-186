"""Diagnose the frozen semantic GNN and fit a family head using train and validation only."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

import numpy as np
import pyarrow.compute as pc
import pyarrow.parquet as pq
import torch
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, precision_score, recall_score
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits
from torch_geometric.loader import DataLoader

from scripts.training.evaluate_gnn_families import FAMILY_MAP
from scripts.training.train_gnn import configure_inputs, report_batches, save_checkpoint
from shield_core.graph_dataset.dataset import ShieldGraphDataset
from shield_core.models.family_head import family_features
from shield_core.models.gnn import SemanticGraphDetector

UNKNOWN = "vulnerable_no_family"
CLEAN = "clean"
FEATURES = ("shallow", "contextual", "readout", "combined")


def aligned_rows(root, split, dataset, spec):
    fields = ["status", "row", "label", "cwe"]
    report = pq.read_table(root / "reports" / f"{split}_rows.parquet", columns=fields)
    selected = report.filter(pc.equal(report["status"], "ok"))
    if len(selected) != len(dataset):
        raise ValueError(f"{split} conversion report and PyG dataset have different lengths.")
    mapping, fallback = spec["cwe_to_family"], spec["fallback_family"]
    labels = selected["label"].to_numpy()
    families = [
        sorted({mapping.get(cwe, fallback) for cwe in (cwes or [])}) if label else [CLEAN]
        for label, cwes in zip(labels, selected["cwe"].to_pylist(), strict=True)
    ]
    return selected["row"].to_numpy(), labels, families


@torch.inference_mode()
def extract(model, dataset, indices, row_ids, args, device):
    loader = DataLoader(dataset[indices.tolist()], batch_size=args.batch_size)
    output = {k: [] for k in (*FEATURES, "binary", "cwe", "row")}
    for batch in report_batches(loader, f"Frozen encoder: {dataset.split}"):
        batch = batch.to(device)
        levels = model.node_levels(batch)
        readout = model.pool_levels(levels, batch.batch)
        for source in FEATURES:
            features = family_features(levels, readout, batch.batch, source)
            output[source].append(features.cpu().numpy())
        output["binary"].append(model.binary(readout).flatten().sigmoid().cpu().numpy())
        output["cwe"].append(model.cwe(readout).softmax(dim=-1).cpu().numpy())
        output["row"].append(batch.row.cpu().numpy())
    observed = np.concatenate(output.pop("row"))
    if not np.array_equal(observed, row_ids[indices]):
        raise ValueError(f"{dataset.split} conversion report is out of order.")
    return {name: np.concatenate(values) for name, values in output.items()}


def fit_head(features, truth, *, balanced):
    scaler = StandardScaler().fit(features)
    counts = Counter(family for families in truth for family in families)
    source = np.repeat(np.arange(len(truth)), [len(families) for families in truth])
    target = [family for families in truth for family in families]
    weights = np.array(
        [
            (min(4.0, (max(counts.values()) / counts[label]) ** 0.5) if balanced else 1.0)
            / len(truth[index])
            for index, label in zip(source, target, strict=True)
        ]
    )
    weights /= weights.mean()
    scaled = scaler.transform(features)
    classifier = LogisticRegression(C=0.1, max_iter=1500).fit(
        scaled[source], target, sample_weight=weights
    )
    return scaler, classifier


def family_metrics(truth, labels):
    support = Counter(family for families in truth for family in families if family != CLEAN)
    guesses = Counter(labels)
    hits = Counter(
        label
        for families, label in zip(truth, labels, strict=True)
        if label in families and label != CLEAN
    )
    by_family = {}
    for family, n in sorted(support.items()):
        tp, predicted = hits[family], guesses[family]
        by_family[family] = {
            "support": n,
            "predicted": predicted,
            "correct": tp,
            "precision": tp / predicted if predicted else 0.0,
            "recall": tp / n,
            "f1": 2 * tp / (n + predicted),
        }
    positives = sum(bool(families) and families != [CLEAN] for families in truth)
    return {
        "macro_family_f1": float(np.mean([row["f1"] for row in by_family.values()])),
        "correct_family": sum(hits.values()),
        "annotated_positives": positives,
        "predicted_labels": dict(guesses),
        "per_family": by_family,
    }


def assess(truth, families, flagged):
    annotated = [i for i, row in enumerate(truth) if row and row != [CLEAN]]
    eligible = [i for i, row in enumerate(truth) if row]
    return {
        "before_binary_gate": family_metrics(
            [truth[i] for i in annotated], [families[i] for i in annotated]
        ),
        "end_to_end": family_metrics(
            [truth[i] for i in eligible],
            [families[i] if flagged[i] else CLEAN for i in eligible],
        ),
    }


def run(args):
    args.output.mkdir(parents=True, exist_ok=False)
    device = args.device
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"Diagnosing on {device}, using only train and validation", flush=True)
    spec = json.loads(FAMILY_MAP.read_text(encoding="utf-8"))
    checkpoint = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    if checkpoint.get("architecture") != "semantic":
        raise ValueError("The family probe requires a semantic GNN checkpoint.")
    train, validation = [ShieldGraphDataset(args.root, s, mmap=True) for s in ("train", "val")]
    print("Opening and verifying the embedding cache", flush=True)
    configure_inputs(args, "semantic", (train, validation), checkpoint["cache_digest"])
    model = SemanticGraphDetector(
        checkpoint["features"],
        checkpoint["relations"],
        len(checkpoint["vocab"]),
        **checkpoint.get("model_options", {}),
    )
    model.load_state_dict(checkpoint["weights"])
    model.to(device).eval()
    train_rows, _, train_truth = aligned_rows(args.root, "train", train, spec)
    val_rows, val_binary, val_truth = aligned_rows(args.root, "val", validation, spec)
    training_ids = np.array(
        [i for i, row in enumerate(train_truth) if row and row != [CLEAN]], dtype=np.int64
    )
    train_features = extract(model, train, training_ids, train_rows, args, device)
    val_features = extract(model, validation, np.arange(len(validation)), val_rows, args, device)
    training_labels = [train_truth[i] for i in training_ids]
    calibrated = np.interp(
        val_features["binary"], checkpoint["calibration_x"], checkpoint["calibration_y"]
    )
    flagged = calibrated >= checkpoint["threshold"]
    mapping, fallback = spec["cwe_to_family"], spec["fallback_family"]
    cwe_families = [mapping.get(cwe, fallback) for cwe in checkpoint["vocab"]] + [UNKNOWN]
    family_names = sorted(set(cwe_families))
    cwe_labels = [cwe_families[i] for i in val_features["cwe"].argmax(1)]
    grouped = np.stack(
        [
            val_features["cwe"][:, np.array(cwe_families) == family].sum(1)
            for family in family_names
        ],
        axis=1,
    )
    report = {
        "binary_validation_ap": float(average_precision_score(val_binary, val_features["binary"])),
        "binary_threshold": checkpoint["threshold"],
        "binary_validation_precision": float(precision_score(val_binary, flagged, zero_division=0)),
        "binary_validation_recall": float(recall_score(val_binary, flagged, zero_division=0)),
        "training_annotated_positives": int(len(training_ids)),
        "validation_functions": len(validation),
        "candidates": {
            "existing_cwe_argmax": assess(val_truth, cwe_labels, flagged),
            "sum_cwe_probabilities_by_family": assess(
                val_truth, [family_names[i] for i in grouped.argmax(1)], flagged
            ),
        },
    }
    heads = {}
    with threadpool_limits(limits=4):
        for name, feature, balance in (
            ("probe_before_message_passing", "shallow", True),
            ("probe_after_message_passing", "contextual", True),
            ("readout_family_head", "readout", False),
            ("balanced_readout_family_head", "readout", True),
            ("balanced_shallow_plus_readout", "combined", True),
        ):
            scaler, classifier = fit_head(
                train_features[feature], training_labels, balanced=balance
            )
            decoded = classifier.predict(scaler.transform(val_features[feature])).tolist()
            report["candidates"][name] = assess(val_truth, decoded, flagged)
            heads[name] = (feature, scaler, classifier)

    def end_to_end_f1(name):
        return report["candidates"][name]["end_to_end"]["macro_family_f1"]

    best_head = max(heads, key=end_to_end_f1)
    report["selected_family_head"] = best_head
    feature, scaler, classifier = heads[best_head]
    save_checkpoint(
        {
            "classes": classifier.classes_.tolist(),
            "center": torch.tensor(scaler.mean_, dtype=torch.float32),
            "scale": torch.tensor(scaler.scale_, dtype=torch.float32),
            "weights": torch.tensor(classifier.coef_, dtype=torch.float32),
            "bias": torch.tensor(classifier.intercept_, dtype=torch.float32),
            "encoder_sha256": hashlib.sha256(args.checkpoint.read_bytes()).hexdigest(),
            "selection": best_head,
            "feature_source": feature,
        },
        args.output / "family_head.pt",
    )
    (args.output / "validation_diagnosis.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    for name, scores in report["candidates"].items():
        conditional = scores["before_binary_gate"]["macro_family_f1"]
        pipeline = scores["end_to_end"]["macro_family_f1"]
        print(f"{name}: pre-gate macro F1 {conditional:.4f}, end-to-end {pipeline:.4f}")
    print(f"Saved validation diagnosis and candidate family head to {args.output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "cache", "checkpoint", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("batch size must be positive")
    run(args)


if __name__ == "__main__":
    main()
