"""Train a binary graph detector and compare its locked checkpoint with deployed V1."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import torch
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import (
    average_precision_score,
    precision_recall_curve,
    precision_recall_fscore_support,
)
from torch_geometric.loader import DataLoader

from shield_core.graph_dataset.dataset import ShieldGraphDataset
from shield_core.models.gnn import GraphDetector, SemanticGraphDetector


def configure_inputs(args, architecture, datasets, expected_digest=None):
    if architecture == "structural":
        return 0, None
    from shield_core.graph_dataset.schema import text_hash64

    if not args.cache.is_file():
        raise FileNotFoundError(f"Build the node embedding cache first: {args.cache}")
    with args.cache.open("rb") as stream:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
        digest = checksum.hexdigest()
    if expected_digest and digest != expected_digest:
        raise ValueError("Embedding cache differs from training.")
    cache = torch.load(args.cache, weights_only=True, map_location="cpu")
    zero = torch.zeros(768)
    for empty in ("", "<empty>"):
        cache.setdefault(text_hash64(empty), zero)

    def attach(graph):
        try:
            vectors = torch.stack([cache[key] for key in graph.node_text_hash.tolist()])
        except KeyError as exc:
            raise ValueError(f"Missing node vector {exc}. Build the cache for all splits.") from exc
        graph.x = torch.cat((graph.x, vectors.float()), dim=1)
        return graph

    for dataset in datasets:
        dataset.transform = attach
    return 768, digest


MODELS = {"structural": GraphDetector, "semantic": SemanticGraphDetector}


def hashes(dataset):
    return {graph.code_sha for graph in dataset}


@torch.inference_mode()
def scores(model, loader, device):
    model.eval()
    binary, classes = [], []
    for batch in loader:
        logits, cwes = model(batch.to(device))
        binary.append(logits.sigmoid().cpu())
        classes.append(cwes.argmax(dim=1).cpu())
    return torch.cat(binary).numpy(), torch.cat(classes).numpy()


def labels(dataset):
    return np.array([int(graph.y.item()) for graph in dataset])


def train(args, device):
    train_set, val = [ShieldGraphDataset(args.root, split) for split in ("train", "val")]
    train_hashes, val_hashes = hashes(train_set), hashes(val)
    if train_hashes & val_hashes:
        raise ValueError("Training and validation contain overlapping code.")
    y, truth = labels(train_set), labels(val)
    if any(set(values) != {0, 1} for values in (y, truth)):
        raise ValueError("Both classes are required in training and validation.")
    torch.manual_seed(args.seed)
    vocab = json.loads((args.root / "cwe_vocab.json").read_text())
    extra, digest = configure_inputs(args, args.architecture, (train_set, val))
    features = train_set.num_node_features + extra
    model_options = {
        name: getattr(args, name)
        for name in (
            "num_layers",
            "hidden",
            "heads",
            "dropout",
            "attention_dropout",
            "readout_dropout",
        )
        if getattr(args, name) is not None
    }
    model = MODELS[args.architecture](
        features, train_set.num_relations, len(vocab), **model_options
    ).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    loss_fn = torch.nn.BCEWithLogitsLoss(
        pos_weight=torch.tensor(sum(y == 0) / sum(y), device=device)
    )
    loader = DataLoader(train_set, batch_size=args.batch_size, shuffle=True)
    best, stale = -1, 0
    args.output.mkdir(parents=True, exist_ok=False)
    for epoch in range(args.epochs):
        model.train()
        for batch in loader:
            batch = batch.to(device)
            optimizer.zero_grad()
            logits, cwes = model(batch)
            target = batch.y.flatten()
            loss = loss_fn(logits, target.float())
            positive = target.bool()
            if positive.any():
                known = batch.cwe_multihot[positive]
                unknown = (known.sum(dim=1, keepdim=True) == 0).float()
                distribution = torch.cat((known, unknown), dim=1)
                distribution /= distribution.sum(dim=1, keepdim=True)
                loss += args.cwe_weight * torch.nn.functional.cross_entropy(
                    cwes[positive], distribution
                )
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
        probabilities, _ = scores(model, DataLoader(val, batch_size=args.batch_size), device)
        ap = float(average_precision_score(truth, probabilities))
        print(f"Epoch {epoch + 1}: validation average precision {ap:.4f}", flush=True)
        if ap > best:
            best, stale = ap, 0
            calibration = IsotonicRegression(out_of_bounds="clip").fit(probabilities, truth)
            probabilities = calibration.predict(probabilities)
            p, r, thresholds = precision_recall_curve(truth, probabilities)
            threshold = thresholds[np.argmax((2 * p * r / np.maximum(p + r, 1e-12))[:-1])]
            torch.save(
                dict(
                    weights=model.state_dict(),
                    threshold=float(threshold),
                    vocab=vocab,
                    calibration_x=calibration.X_thresholds_.tolist(),
                    calibration_y=calibration.y_thresholds_.tolist(),
                    architecture=args.architecture,
                    model_options=model_options,
                    training_options=dict(
                        lr=args.lr,
                        weight_decay=args.weight_decay,
                        cwe_weight=args.cwe_weight,
                        patience=args.patience,
                        epochs=args.epochs,
                    ),
                    cache_digest=digest,
                    features=features,
                    relations=train_set.num_relations,
                    seen=sorted(train_hashes | val_hashes),
                    seed=args.seed,
                    epoch=epoch + 1,
                    validation_ap=ap,
                    batch_size=args.batch_size,
                ),
                args.output / "best.pt",
            )
        else:
            stale += 1
            if stale >= args.patience:
                break


def compare(args, device):
    import pyarrow.parquet as pq

    from shield_core.extraction.graph_extractor import code_sha256
    from shield_core.interface import Finding, Result, predict

    checkpoint = torch.load(args.output / "best.pt", map_location=device, weights_only=True)
    test = ShieldGraphDataset(args.root, "test")
    if hashes(test).intersection(checkpoint["seen"]):
        raise ValueError("Test code overlaps training or validation.")
    if "vocab" not in checkpoint:
        raise ValueError("Retrain V2 to create a checkpoint with the CWE head.")
    vocab = checkpoint["vocab"]
    architecture = checkpoint.get("architecture", "structural")
    configure_inputs(args, architecture, (test,), checkpoint.get("cache_digest"))
    model = MODELS[architecture](
        checkpoint["features"],
        checkpoint["relations"],
        len(vocab),
        **checkpoint.get("model_options", {}),
    ).to(device)
    model.load_state_dict(checkpoint["weights"])
    prob, indices = scores(model, DataLoader(test, batch_size=args.batch_size), device)
    prob = np.interp(prob, checkpoint["calibration_x"], checkpoint["calibration_y"])
    truth = labels(test)
    rows = pq.read_table(args.test_parquet, columns=["code", "label", "language", "cwe"])
    baseline = []
    pairs = []
    for graph, probability, index in zip(test, prob, indices, strict=True):
        row = rows.slice(int(graph.row), 1).to_pylist()[0]
        if code_sha256(row["code"]) != graph.code_sha or row["label"] != int(graph.y):
            raise ValueError("Test parquet does not match the graph build.")
        result = predict(row["code"], row["language"])
        if result.model_version != "v1":
            raise ValueError(f"Expected V1, got {result.model_version}")
        vulnerable = bool(probability >= checkpoint["threshold"])
        cwe = vocab[index] if vulnerable and index < len(vocab) else None
        confidence = float(probability if vulnerable else 1 - probability)
        candidate = Result(
            vulnerable=vulnerable,
            cwe=cwe,
            confidence=confidence,
            findings=[Finding(cwe=cwe, confidence=confidence, language=row["language"])]
            if cwe
            else [],
            model_version="v2-gnn",
        )
        pairs.append(
            dict(
                code_sha=graph.code_sha,
                row=int(graph.row),
                language=row["language"],
                label=row["label"],
                cwes=row["cwe"],
                v1=result.to_dict(),
                v2=candidate.to_dict(),
            )
        )
        baseline.append(result.vulnerable)
    with (args.output / "predictions.jsonl").open("w") as output:
        for pair in pairs:
            print(json.dumps(pair), file=output)
    report = dict(samples=len(test), positives=int(truth.sum()))
    for name, predictions in [("v1", baseline), ("v2", prob >= checkpoint["threshold"])]:
        p, r, f, _ = precision_recall_fscore_support(
            truth, predictions, average="binary", zero_division=0
        )
        annotated = [item for item in pairs if item["label"] and item["cwes"]]
        hits = sum(item[name]["cwe"] in item["cwes"] for item in annotated)
        report[name] = dict(
            precision=p,
            recall=r,
            f1=f,
            annotated_positives=len(annotated),
            top_cwe_accuracy=hits / len(annotated) if annotated else None,
        )
    result = json.dumps(report, indent=2)
    (args.output / "comparison.json").write_text(result)
    print(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["train", "compare"])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--test-parquet", type=Path)
    parser.add_argument("--architecture", choices=MODELS, default="semantic")
    parser.add_argument("--cache", type=Path, default=Path("data/cache/node_embeddings.pt"))
    parser.add_argument("--epochs", default=40, type=int)
    parser.add_argument("--batch-size", default=16, type=int)
    parser.add_argument("--seed", default=42, type=int)
    parser.add_argument("--num-layers", type=int)
    parser.add_argument("--hidden", type=int)
    parser.add_argument("--heads", type=int)
    parser.add_argument("--dropout", type=float)
    parser.add_argument("--attention-dropout", type=float)
    parser.add_argument("--readout-dropout", type=float)
    parser.add_argument("--lr", type=float, default=0.001)
    parser.add_argument("--weight-decay", type=float, default=0.01)
    parser.add_argument("--cwe-weight", type=float, default=1.0)
    parser.add_argument("--patience", type=int, default=5)
    args = parser.parse_args()
    if args.action == "compare" and not args.test_parquet:
        parser.error("compare requires --test-parquet from the graph build")
    if min(args.epochs, args.batch_size) < 1:
        parser.error("epochs and batch size must be positive")
    for name in ("num_layers", "hidden", "heads", "patience"):
        value = getattr(args, name)
        if value is not None and value < 1:
            parser.error(f"{name.replace('_', '-')} must be positive")
    for name in ("dropout", "attention_dropout", "readout_dropout"):
        value = getattr(args, name)
        if value is not None and not 0 <= value < 1:
            parser.error(f"{name.replace('_', '-')} must be in [0, 1)")
    if not (
        0 < args.lr < float("inf")
        and 0 <= args.weight_decay < float("inf")
        and 0 <= args.cwe_weight < float("inf")
    ):
        parser.error("learning rate must be positive and loss/decay weights nonnegative and finite")
    if args.action == "train":
        if args.architecture == "semantic":
            if (args.hidden or 128) % (args.heads or 4):
                parser.error("--hidden must be divisible by --heads")
        elif any(
            value is not None
            for value in (args.heads, args.attention_dropout, args.readout_dropout)
        ):
            parser.error(
                "heads, attention dropout and readout dropout require the semantic architecture"
            )
    device = "cuda" if torch.cuda.is_available() else "cpu"
    (train if args.action == "train" else compare)(args, device)


if __name__ == "__main__":
    main()
