"""Audit C++ training graphs and compare binary neighborhoods on a balanced sample."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from sklearn.cluster import KMeans
from sklearn.decomposition import PCA
from sklearn.ensemble import IsolationForest
from sklearn.manifold import TSNE
from sklearn.neighbors import NearestNeighbors
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from shield_core.graph_dataset.dataset import ShieldGraphDataset
from shield_core.graph_dataset.schema import EDGE_TYPES, NODE_TYPES, NUM_NODE_FEATURES


def inspect_graph(graph, entry, vocab):
    if (int(graph.row), graph.code_sha, int(graph.y)) != (entry.row, entry.code_sha, entry.label):
        raise ValueError(f"Train report and tensor provenance differ at row {entry.row}")
    if graph.cwe_multihot.shape != (1, len(vocab)):
        return "cwe_shape"
    targets = torch.zeros_like(graph.cwe_multihot)
    for name in entry.cwe:
        if name in vocab:
            targets[0, vocab[name]] = 1
    if not torch.equal(graph.cwe_multihot, targets):
        return "cwe_target"
    n, e = entry.n_nodes, entry.n_edges
    if n < 1 or tuple(graph.x.shape) != (n, NUM_NODE_FEATURES):
        return "node_shape"
    if graph.node_type.shape != (n,) or graph.node_text_hash.shape != (n,):
        return "node_attributes"
    if not torch.isfinite(graph.x).all():
        return "nonfinite_features"
    if graph.node_type.min() < 0 or graph.node_type.max() >= len(NODE_TYPES):
        return "node_type"
    if graph.edge_index.shape != (2, e) or graph.edge_type.shape != (e,):
        return "edge_shape"
    if e and (graph.edge_index.min() < 0 or graph.edge_index.max() >= n):
        return "edge_endpoint"
    if e and (graph.edge_type.min() < 0 or graph.edge_type.max() >= len(EDGE_TYPES)):
        return "edge_type"
    return ""


def fingerprint(graph):
    digest = hashlib.sha256()
    for tensor in (graph.x, graph.node_text_hash, graph.edge_index, graph.edge_type):
        array = tensor.contiguous().numpy()
        digest.update(str((array.dtype, array.shape)).encode())
        digest.update(array.tobytes())
    return digest.hexdigest()


def scatter(path, points, labels, title):
    # Embed vector points directly so plots work with the project's base dependencies.
    xy = (points - points.min(axis=0)) / np.maximum(np.ptp(points, axis=0), 1e-12)
    dots = []
    for (x, y), label in zip(xy, labels, strict=True):
        color = "#1263a6" if label == 0 else "#d4561c"
        dots.append(
            f'<circle cx="{25 + 550 * x:.2f}" cy="{365 - 310 * y:.2f}" '
            f'r="2.8" fill="{color}" opacity=".55"/>'
        )
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 390">'
        '<rect width="600" height="390" fill="white"/>'
        f'<text x="18" y="22">{title}</text>'
        '<text x="18" y="44" fill="#1263a6">Clean</text>'
        '<text x="85" y="44" fill="#d4561c">Vulnerable</text>' + "".join(dots) + "</svg>"
    )


def analyze(features, rows, name, args):
    x = StandardScaler().fit_transform(features)
    y = rows.label.to_numpy()
    pca = PCA(n_components=2, random_state=args.seed).fit(x)
    coords = pca.transform(x)
    tsne = TSNE(
        perplexity=min(30, (len(y) - 1) / 3), init="random", random_state=args.seed
    ).fit_transform(x)
    neighbors = (
        NearestNeighbors(n_neighbors=min(10, len(y) - 1)).fit(x).kneighbors(return_distance=False)
    )
    mixing = (y[neighbors] != y[:, None]).mean(axis=1)
    rng = np.random.default_rng(args.seed)
    null = []
    for _ in range(100):
        shuffled = rng.permutation(y)
        null.append((shuffled[neighbors] != shuffled[:, None]).mean())
    detail = rows[["row", "code_sha", "label", "cwe"]].copy()
    detail["opposite_neighbor_share"] = mixing
    detail["cluster"] = KMeans(
        n_clusters=min(8, len(y)), n_init=10, random_state=args.seed
    ).fit_predict(x)
    detail["anomaly_score"] = -IsolationForest(random_state=args.seed).fit(x).score_samples(x)
    detail["outlier_review"] = detail.anomaly_score >= detail.anomaly_score.quantile(0.99)
    detail[["pc1", "pc2"]] = coords
    detail[["tsne1", "tsne2"]] = tsne
    detail.sort_values("anomaly_score", ascending=False).to_csv(
        args.output / f"{name}.csv", index=False
    )
    pd.crosstab(detail.cluster, detail.label).to_csv(args.output / f"{name}_cluster_counts.csv")
    for method, xy in [("PCA", coords), ("t-SNE", tsne)]:
        scatter(args.output / f"{name}_{method}.svg", xy, y, f"{name} | {method}")
    return {
        "support_by_class": detail.label.value_counts().to_dict(),
        "opposite_neighbor_share_by_class": detail.groupby("label")
        .opposite_neighbor_share.mean()
        .to_dict(),
        "permuted_mixing_95pct_interval": np.quantile(null, [0.025, 0.975]).tolist(),
        "pca_explained_variance": pca.explained_variance_ratio_.tolist(),
    }


def run(args):
    args.output.mkdir(parents=True, exist_ok=False)
    report = pd.read_parquet(args.root / "reports/train_rows.parquet")
    train = ShieldGraphDataset(args.root, "train", mmap=True)
    rows = report.loc[report.status.eq("ok")].reset_index(drop=True)
    if len(rows) != len(train) or not rows.label.isin([0, 1]).all():
        raise ValueError("Unexpected train dataset or labels")
    size = min(args.per_class, int(rows.label.value_counts().reindex([0, 1], fill_value=0).min()))
    if size < 6:
        raise ValueError("Need at least six training graphs per class")
    sample = (
        rows.groupby("label")
        .sample(n=size, random_state=args.seed)
        .sample(frac=1, random_state=args.seed)
    )
    scan = rows if args.all_graphs else sample
    manifest = scan[["row", "code_sha", "label"]].copy()
    vocab = {cwe: i for i, cwe in enumerate(json.loads((args.root / "cwe_vocab.json").read_text()))}
    issues, keys = [], []
    for idx, entry in zip(scan.index, scan.itertuples(), strict=True):
        graph = train.get(int(idx))
        issue = inspect_graph(graph, entry, vocab)
        issues.append(issue)
        keys.append(None if issue else fingerprint(graph))
    manifest["integrity_issue"] = issues
    manifest["input_sha"] = keys
    valid = manifest.loc[manifest.integrity_issue.eq("")].sort_values("row")
    targets = [
        (label, tuple(sorted(set(cwes))) if label else ())
        for label, cwes in zip(valid.label, rows.loc[valid.index, "cwe"], strict=True)
    ]
    conflicts = valid.assign(target=targets).groupby("input_sha").target.transform("nunique").gt(1)
    manifest["decision"] = "keep"
    manifest.loc[valid[valid.input_sha.duplicated()].index, "decision"] = "duplicate"
    manifest.loc[valid[conflicts].index, "decision"] = "pending_label_conflict"
    manifest.loc[manifest.integrity_issue.ne(""), "decision"] = "quarantine_invalid"
    manifest.to_csv(args.output / "train_decisions.csv", index_label="pyg_index")
    selected = sample.loc[manifest.loc[sample.index, "decision"].eq("keep")]
    count = int(selected.label.value_counts().reindex([0, 1], fill_value=0).min())
    if count < 6:
        raise ValueError("Insufficient distinct valid graphs per class after cleaning")
    selected = (
        selected.groupby("label")
        .sample(n=count, random_state=args.seed)
        .sample(frac=1, random_state=args.seed)
    )
    features = []
    for idx in selected.index:
        g = train.get(int(idx))
        nodes = np.bincount(g.node_type.numpy(), minlength=len(NODE_TYPES))
        edges = np.bincount(g.edge_type.numpy(), minlength=len(EDGE_TYPES))
        features.append(
            np.r_[
                np.log1p([nodes.sum(), edges.sum()]),
                nodes / nodes.sum(),
                edges / max(1, edges.sum()),
            ]
        )
    summary = {
        "scope": "train",
        "seed": args.seed,
        "pyg_graphs": len(train),
        "tensor_rows_checked": len(scan),
        "decisions": manifest.decision.value_counts().to_dict(),
        "conversion_counts": pd.crosstab(report.status, report.label).to_dict(),
        "structure": analyze(np.array(features), selected, "structure", args),
    }
    if args.checkpoint:
        from scripts.training.diagnose_gnn_families import extract
        from scripts.training.train_gnn import configure_inputs
        from shield_core.models.gnn import SemanticGraphDetector

        state = torch.load(args.checkpoint, weights_only=True, map_location="cpu")
        configure_inputs(args, "semantic", (train,), state["cache_digest"])
        model = SemanticGraphDetector(
            state["features"], state["relations"], len(state["vocab"]), **state["model_options"]
        ).to(args.device)
        model.load_state_dict(state["weights"])
        frozen = extract(
            model.eval(), train, selected.index.to_numpy(), rows.row.to_numpy(), args, args.device
        )
        summary["gnn_readout"] = analyze(frozen["readout"], selected, "gnn_readout", args)
    payload = json.dumps(summary, indent=2)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--per-class", type=int, default=1000)
    parser.add_argument("--all-graphs", action="store_true", help="Validate every train tensor")
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--cache", type=Path, default=Path("data/cache/node_embeddings_packed"))
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--seed", type=int, default=42)
    torch.set_num_threads(1)
    with threadpool_limits(limits=1):
        run(parser.parse_args())
