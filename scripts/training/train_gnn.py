"""Train a binary graph detector and compare its locked checkpoint with deployed V1."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

import numpy as np
import torch
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import (
    average_precision_score,
    classification_report,
    confusion_matrix,
    precision_recall_curve,
    precision_recall_fscore_support,
)
from torch_geometric.loader import DataLoader

from shield_core.graph_dataset.dataset import ShieldGraphDataset
from shield_core.models.family_head import FrozenFamilyHead, family_features
from shield_core.models.gnn import GraphDetector, SemanticGraphDetector


def configure_inputs(args, architecture, datasets, expected_digest=None):
    if architecture == "structural":
        return 0, None
    from shield_core.graph_dataset.schema import text_hash64

    empty_hashes = {text_hash64(text) for text in ("", "<empty>")}
    if args.cache.is_dir():
        from shield_core.embeddings.packed_cache import PackedNodeCache

        cache = PackedNodeCache(args.cache)
        digest = cache.digest

        def lookup(hashes):
            return torch.from_numpy(cache.lookup(hashes, empty_hashes))
    else:
        if not args.cache.is_file():
            raise FileNotFoundError(f"Build the node embedding cache first: {args.cache}")
        with args.cache.open("rb") as stream:
            checksum = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(chunk)
            digest = checksum.hexdigest()
        cache = torch.load(args.cache, weights_only=True, map_location="cpu", mmap=True)
        zero = torch.zeros(768)
        for key in empty_hashes:
            cache.setdefault(key, zero)

        def lookup(hashes):
            return torch.stack([cache[key] for key in hashes])

    if expected_digest and digest != expected_digest:
        raise ValueError("Embedding cache differs from training.")

    def attach(graph):
        try:
            vectors = lookup(graph.node_text_hash.tolist())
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


def report_progress(items, phase, *, total, unit):
    print(f"{phase}: starting {total:,} {unit}", flush=True)
    start = last_update = monotonic()
    for completed, item in enumerate(items, 1):
        yield item
        now = monotonic()
        if now - last_update >= 10 or completed == total:
            rate = completed / max(now - start, 0.001)
            eta = (total - completed) / rate / 60
            print(
                f"{phase}: {completed:,}/{total:,} {unit} "
                f"({completed / total:.1%}), {rate:.1f} {unit}/s, ETA {eta:.1f} min",
                flush=True,
            )
            last_update = now


def report_batches(loader, phase):
    return report_progress(loader, phase, total=len(loader), unit="batches")


@torch.inference_mode()
def scores(model, loader, device, *, phase=None, family_head=None):
    model.eval()
    binary, classes, families = [], [], []
    for batch in report_batches(loader, phase) if phase else loader:
        batch = batch.to(device)
        if family_head is None:
            logits, cwes = model(batch)
        else:
            levels = model.node_levels(batch)
            representation = model.pool_levels(levels, batch.batch)
            logits, cwes = model.binary(representation).flatten(), model.cwe(representation)
            features = family_features(levels, representation, batch.batch, family_head.source)
            families.extend(family_head(features).cpu().tolist())
        binary.append(logits.sigmoid().cpu())
        classes.append(cwes.argmax(dim=1).cpu())
    return torch.cat(binary).numpy(), torch.cat(classes).numpy(), families


def labels(dataset):
    return np.array([int(dataset.get(i).y.item()) for i in range(len(dataset))])


def write_classification_report(output, truth, predictions, model_name):
    tn, fp, fn, tp = confusion_matrix(truth, predictions, labels=[0, 1]).ravel()
    report = classification_report(
        truth,
        predictions,
        labels=[0, 1],
        target_names=["Clean", "Vulnerable"],
        digits=4,
        zero_division=0,
    )
    (output / f"{model_name}_classification_report.txt").write_text(
        f"{model_name.upper()} binary classification on the held-out C/C++ test set\n\n"
        "Confusion matrix (rows = actual, columns = predicted)\n"
        f"{'':<18}{'Clean':>12}{'Vulnerable':>12}\n"
        f"{'Actual clean':<18}{tn:>12,d}{fp:>12,d}\n"
        f"{'Actual vulnerable':<18}{fn:>12,d}{tp:>12,d}\n\n"
        f"{report}",
        encoding="utf-8",
    )


def save_checkpoint(state, path):
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            torch.save(state, stream)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def train(args, device):
    print(f"Loading train and validation graph splits for {device}", flush=True)
    train_set, val = [ShieldGraphDataset(args.root, split, mmap=True) for split in ("train", "val")]
    train_hashes, val_hashes = hashes(train_set), hashes(val)
    if train_hashes & val_hashes:
        raise ValueError("Training and validation contain overlapping code.")
    y, truth = labels(train_set), labels(val)
    if any(set(values) != {0, 1} for values in (y, truth)):
        raise ValueError("Both classes are required in training and validation.")
    torch.manual_seed(args.seed)
    vocab = json.loads((args.root / "cwe_vocab.json").read_text())
    if args.architecture == "semantic":
        print(f"Opening and checking embedding cache: {args.cache}", flush=True)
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
    best, stale, start_epoch = -1, 0, 0
    last_path = args.output / "last.pt"
    settings = {
        key: getattr(args, key)
        for key in (
            "architecture",
            "batch_size",
            "seed",
            "lr",
            "weight_decay",
            "cwe_weight",
            "patience",
        )
    }
    settings.update(model_options=model_options, cache_digest=digest, vocab=vocab, device=device)
    settings["splits"] = [
        (str(path.resolve()), path.stat().st_size, path.stat().st_mtime_ns)
        for path in (args.root / "processed" / f"{split}.pt" for split in ("train", "val"))
    ]
    overlay = args.root / "processed" / "train_overrides.pt"
    if overlay.is_file():
        settings["train_override_sha256"] = hashlib.sha256(overlay.read_bytes()).hexdigest()
    if args.resume:
        state = torch.load(last_path, map_location="cpu", weights_only=True)
        saved_settings = state["settings"]
        saved_batch_size = saved_settings["batch_size"]
        if args.allow_batch_size_change:
            saved_settings = {**saved_settings, "batch_size": args.batch_size}
        if saved_settings != settings:
            raise ValueError("Resume requires the same data, model, device and training settings.")
        start_epoch, best, stale = state["epoch"], state["best"], state["stale"]
        if stale >= args.patience or start_epoch >= args.epochs:
            print(f"Training already stopped after epoch {start_epoch}.", flush=True)
            return
        model.load_state_dict(state["weights"])
        optimizer.load_state_dict(state["optimizer"])
        torch.set_rng_state(state["rng"])
        if device == "cuda":
            torch.cuda.set_rng_state(state["cuda_rng"])
        del state
        print(f"Resuming at epoch {start_epoch + 1} from {last_path}", flush=True)
        if saved_batch_size != args.batch_size:
            print(f"Batch size changed from {saved_batch_size} to {args.batch_size}", flush=True)
    else:
        args.output.mkdir(parents=True, exist_ok=False)
    for epoch in range(start_epoch, args.epochs):
        model.train()
        for batch in report_batches(loader, f"Epoch {epoch + 1}/{args.epochs} train"):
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
        probabilities, _, _ = scores(
            model,
            DataLoader(val, batch_size=args.batch_size),
            device,
            phase=f"Epoch {epoch + 1}/{args.epochs} validation",
        )
        ap = float(average_precision_score(truth, probabilities))
        print(f"Epoch {epoch + 1}: validation average precision {ap:.4f}", flush=True)
        budget = min(args.validation_alert_budget, len(truth))
        if budget:
            top = np.argsort(-probabilities, kind="stable")[:budget]
            hits = int(truth[top].sum())
            print(
                f"Validation at {budget} alerts: {hits} true positives, "
                f"precision {hits / budget:.4f}, recall {hits / truth.sum():.4f}, "
                f"F1 {2 * hits / (budget + truth.sum()):.4f}",
                flush=True,
            )
        if ap > best:
            best, stale = ap, 0
            calibration = IsotonicRegression(out_of_bounds="clip").fit(probabilities, truth)
            probabilities = calibration.predict(probabilities)
            p, r, thresholds = precision_recall_curve(truth, probabilities)
            threshold = thresholds[np.argmax((2 * p * r / np.maximum(p + r, 1e-12))[:-1])]
            save_checkpoint(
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
        save_checkpoint(
            dict(
                weights=model.state_dict(),
                optimizer=optimizer.state_dict(),
                epoch=epoch + 1,
                best=best,
                stale=stale,
                settings=settings,
                rng=torch.get_rng_state(),
                cuda_rng=torch.cuda.get_rng_state() if device == "cuda" else None,
            ),
            last_path,
        )
        print(f"Saved epoch {epoch + 1} to {last_path}", flush=True)
        if stale >= args.patience:
            break


def compare(args, device):
    import pyarrow.parquet as pq

    from shield_core.extraction.graph_extractor import code_sha256
    from shield_core.interface import Finding, Result, predict

    print(f"Comparison: loading the V2 checkpoint and test graphs on {device}", flush=True)
    checkpoint_path = args.output / "best.pt"
    checkpoint = torch.load(checkpoint_path, map_location=device, weights_only=True)
    test = ShieldGraphDataset(args.root, "test", mmap=True)
    if hashes(test).intersection(checkpoint["seen"]):
        raise ValueError("Test code overlaps training or validation.")
    if "vocab" not in checkpoint:
        raise ValueError("Retrain V2 to create a checkpoint with the CWE head.")
    vocab = checkpoint["vocab"]
    architecture = checkpoint.get("architecture", "structural")
    if architecture == "semantic":
        print(f"Comparison: opening and checking embedding cache: {args.cache}", flush=True)
    configure_inputs(args, architecture, (test,), checkpoint.get("cache_digest"))
    model = MODELS[architecture](
        checkpoint["features"],
        checkpoint["relations"],
        len(vocab),
        **checkpoint.get("model_options", {}),
    ).to(device)
    model.load_state_dict(checkpoint["weights"])
    family_head = None
    if args.family_head is not None:
        if architecture != "semantic":
            raise ValueError("A family head requires a semantic GNN checkpoint.")
        family_head = FrozenFamilyHead.load(args.family_head, checkpoint_path).to(device)
    report_dir = args.output if family_head is None else args.output / "family-comparison"
    prob, indices, families = scores(
        model,
        DataLoader(test, batch_size=args.batch_size),
        device,
        phase="V2 test inference",
        family_head=family_head,
    )
    prob = np.interp(prob, checkpoint["calibration_x"], checkpoint["calibration_y"])
    truth = labels(test)
    rows = pq.read_table(args.test_parquet, columns=["code", "label", "language", "cwe"])
    baseline = []
    pairs = []
    source_graphs = (test.get(i) for i in range(len(test)))
    examples = zip(source_graphs, prob, indices, strict=True)
    for graph, probability, index in report_progress(
        examples, "V1 test inference", total=len(test), unit="functions"
    ):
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
        payload = candidate.to_dict()
        if family_head is not None:
            payload["cwe_family"] = (
                family_head.classes[families[len(pairs)]] if vulnerable else None
            )
        pairs.append(
            dict(
                code_sha=graph.code_sha,
                row=int(graph.row),
                language=row["language"],
                label=row["label"],
                cwes=row["cwe"],
                v1=result.to_dict(),
                v2=payload,
            )
        )
        baseline.append(result.vulnerable)
    print("Comparison: writing predictions and computing metrics", flush=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    with (report_dir / "predictions.jsonl").open("w") as output:
        for pair in pairs:
            print(json.dumps(pair), file=output)
    report = dict(samples=len(test), positives=int(truth.sum()))
    for name, predictions in [("v1", baseline), ("v2", prob >= checkpoint["threshold"])]:
        write_classification_report(report_dir, truth, predictions, name)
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
    (report_dir / "comparison.json").write_text(result)
    print(result)
    print(f"Saved comparison reports to {report_dir}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["train", "compare"])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--test-parquet", type=Path)
    parser.add_argument(
        "--family-head", type=Path, help="optional frozen V2 family head for compare"
    )
    parser.add_argument("--architecture", choices=MODELS, default="semantic")
    parser.add_argument("--cache", type=Path, default=Path("data/cache/node_embeddings.pt"))
    parser.add_argument("--epochs", default=40, type=int)
    parser.add_argument("--batch-size", default=16, type=int)
    parser.add_argument("--validation-alert-budget", type=int, default=0)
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
    parser.add_argument("--resume", action="store_true", help="resume from OUTPUT/last.pt")
    parser.add_argument(
        "--allow-batch-size-change",
        action="store_true",
        help="allow a different batch size when resuming",
    )
    args = parser.parse_args()
    if args.action == "compare" and not args.test_parquet:
        parser.error("compare requires --test-parquet from the graph build")
    if args.family_head is not None and args.action != "compare":
        parser.error("--family-head requires compare")
    if args.resume and args.action != "train":
        parser.error("--resume requires train")
    if args.allow_batch_size_change and not args.resume:
        parser.error("--allow-batch-size-change requires --resume")
    if args.resume and not (args.output / "last.pt").is_file():
        parser.error(f"resume checkpoint does not exist: {args.output / 'last.pt'}")
    if args.validation_alert_budget < 0:
        parser.error("--validation-alert-budget must be nonnegative")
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
