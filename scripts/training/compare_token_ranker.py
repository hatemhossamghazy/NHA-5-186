"""Compare a train-only C++ token ranker with saved GNN validation scores."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from sklearn.feature_extraction.text import HashingVectorizer
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import average_precision_score

from scripts.training.check_gnn_size_bias import rows
from shield_core.extraction.graph_extractor import code_sha256


def load_code(split_dir, split, report):
    table = pq.read_table(split_dir / f"{split}.parquet", columns=["code", "language", "label"])
    selected = table.take(report.row.to_numpy()).to_pandas()
    hashes = selected.code.map(code_sha256)
    if not (
        selected.language.eq("cpp").all()
        and np.array_equal(hashes, report.code_sha)
        and np.array_equal(selected.label, report.label)
    ):
        raise ValueError(f"{split} source does not match conversion report")
    return selected.code.to_numpy()


def compare(args):
    train = rows(args.root, "train")
    val = rows(args.root, "val")
    decisions = pd.read_csv(args.decisions).set_index("pyg_index").sort_index()
    if not decisions.index.equals(train.index) or not decisions[
        ["row", "code_sha", "label"]
    ].equals(train[["row", "code_sha", "label"]]):
        raise ValueError("Need full training audit matching this dataset")
    train = train.loc[decisions.decision.eq("keep")]
    if set(train.code_sha) & set(val.code_sha):
        raise ValueError("Source overlap between training and validation")
    with np.load(args.scores) as data:
        if not (np.array_equal(data["row"], val.row) and np.array_equal(data["label"], val.label)):
            raise ValueError("Validation score provenance mismatch")
        gnn = data["raw_probability"]
    vectorizer = HashingVectorizer(
        lowercase=False,
        token_pattern=r"\w+|->|::|<<|>>|[=!<>+&|*-]=|&&|\|\||[^\w\s]",
        ngram_range=(1, 2),
        n_features=2**20,
        dtype=np.float32,
    )
    args.output.mkdir(parents=True, exist_ok=False)
    code = load_code(args.splits, "train", train)
    labels = train.label.to_numpy()
    ranker = SGDClassifier(loss="log_loss", alpha=1e-5, random_state=42, average=True)
    rng = np.random.default_rng(42)
    for epoch in range(3):
        order = rng.permutation(len(code))
        for start in range(0, len(code), 512):
            idx = order[start : start + 512]
            ranker.partial_fit(vectorizer.transform(code[idx]), labels[idx], classes=[0, 1])
        print(f"Finished training pass {epoch + 1}/3", flush=True)
    code = load_code(args.splits, "val", val)
    lexical = np.concatenate(
        [
            ranker.decision_function(vectorizer.transform(code[i : i + 512]))
            for i in range(0, len(code), 512)
        ]
    )
    blend = (pd.Series(gnn).rank(pct=True) + pd.Series(lexical).rank(pct=True)) / 2
    budget = json.loads(args.baseline.read_text())["current"]["alerts"]
    summary = {}
    for name, score in (("gnn", gnn), ("tokens", lexical), ("equal_rank_blend", blend)):
        top = np.argsort(-np.asarray(score), kind="stable")[:budget]
        hits = int(val.label.iloc[top].sum())
        positives = int(val.label.sum())
        summary[name] = dict(
            average_precision=float(average_precision_score(val.label, score)),
            alerts=budget,
            true_positives=hits,
            precision=hits / budget,
            recall=hits / positives,
            f1=2 * hits / (budget + positives),
        )
    val[["row", "label"]].assign(gnn=gnn, tokens=lexical, blend=blend).to_parquet(
        args.output / "validation_scores.parquet", index=False
    )
    payload = json.dumps(summary, indent=2)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path("data/pyg-full/1.0/0.1-draft/cpp/9d800686dd")
    )
    parser.add_argument("--splits", type=Path, default=Path("data/interim/splits"))
    parser.add_argument(
        "--decisions",
        type=Path,
        default=Path("runs/cpp-train-graph-audit-full/train_decisions.csv"),
    )
    parser.add_argument(
        "--scores", type=Path, default=Path("runs/cpp-binary-validation/validation_scores.npz")
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=Path("runs/cpp-binary-validation/validation_thresholds.json"),
    )
    parser.add_argument("--output", type=Path, required=True)
    compare(parser.parse_args())
