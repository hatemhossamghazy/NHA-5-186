"""Check size effects on verified train pairs and saved validation rankings."""

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score

from shield_core.graph_dataset.dataset import ShieldGraphDataset


def rows(root, split):
    table = pd.read_parquet(
        root / "reports" / f"{split}_rows.parquet",
        columns=["row", "label", "code_sha", "status", "n_nodes"],
    )
    return table.loc[table.status.eq("ok")].reset_index(drop=True)


def check_pairs(train, args):
    graphs = ShieldGraphDataset(args.root, "train", mmap=True)
    lookup = train.reset_index().set_index("row", verify_integrity=True)
    pairs = pd.read_csv(args.pairs)
    checked = []
    for pair in pairs.itertuples():
        if pair.upstream_review != "binary_candidate_verified":
            continue
        graphs_in_pair = []
        for row, sha, label in (
            (pair.train_row, pair.vulnerable_sha, 1),
            (pair.fixed_clean_train_row, pair.fixed_sha, 0),
        ):
            g = graphs.get(int(lookup.at[row, "index"]))
            if (int(g.row), g.code_sha, int(g.y)) != (row, sha, label):
                raise ValueError(f"Pair provenance mismatch at training row {row}")
            graphs_in_pair.append(g)
        vulnerable, fixed = graphs_in_pair
        before, after = (Counter(g.node_text_hash.tolist()) for g in graphs_in_pair)
        checked.append(
            dict(
                train_row=pair.train_row,
                source_url=pair.upstream_source_url,
                vulnerable_nodes=vulnerable.num_nodes,
                fixed_nodes=fixed.num_nodes,
                removed_node_text_occurrences=sum((before - after).values()),
                added_node_text_occurrences=sum((after - before).values()),
                score_change_fixed_minus_vulnerable=pair.fixed_raw_score
                - pair.vulnerable_raw_score,
            )
        )
    return pd.DataFrame(checked)


def run(args):
    train = rows(args.root, "train")
    val = rows(args.root, "val")
    with np.load(args.scores) as scores:
        if not (
            np.array_equal(val.row, scores["row"]) and np.array_equal(val.label, scores["label"])
        ):
            raise ValueError("Saved validation scores do not align with the graph report")
        raw = scores["raw_probability"].astype(float)
    # Fixed bins, chosen before looking at the validation results.
    edges = [0, 32, 64, 128, 256, 512, np.inf]
    train_bins = pd.cut(train.n_nodes, edges)
    bin_counts = pd.crosstab(train_bins, train.label).reindex(
        index=train_bins.cat.categories, columns=[0, 1], fill_value=0
    )
    log_odds = np.log((bin_counts[1] + 1) / (bin_counts[0] + 1))
    val_bins = pd.cut(val.n_nodes, edges)
    clipped = np.clip(raw, 1e-7, 1 - 1e-7)
    adjusted = np.log(clipped / (1 - clipped)) - log_odds.to_numpy()[val_bins.cat.codes]
    strata = val.assign(size=val_bins, score=raw).groupby(["size", "label"], observed=True)
    by_size = strata.score.agg(["size", "mean", "median"])
    budget = json.loads(args.baseline.read_text())["current"]["alerts"]
    summary = {}
    for name, scores in (("original", raw), ("adjusted", adjusted)):
        top = np.argsort(-scores, kind="stable")[:budget]
        true = int(val.label.iloc[top].sum())
        positives = int(val.label.sum())
        summary[name] = dict(
            average_precision=float(average_precision_score(val.label, scores)),
            alerts=budget,
            true_positives=true,
            precision=true / budget,
            recall=true / positives,
            f1=2 * true / (budget + positives),
        )
    pairs = check_pairs(train, args)
    args.output.mkdir(parents=True, exist_ok=False)
    pairs.to_csv(args.output / "pair_changes.csv", index=False)
    by_size.to_csv(args.output / "validation_by_size.csv")
    (args.output / "ranking.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    print(pairs.drop(columns=["source_url"]).to_string(index=False))
    print(by_size)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("root", "pairs", "scores", "baseline", "output"):
        parser.add_argument("--" + option, type=Path, required=True)
    run(parser.parse_args())
