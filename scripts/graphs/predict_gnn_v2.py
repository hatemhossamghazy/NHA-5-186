"""Score one C/C++ function using the experimental SHIELD V2 release."""

import argparse
import json
from pathlib import Path

import numpy as np
import torch
from torch_geometric.data import Batch

from shield_core.embeddings.node_embeddings import CPGNodeEmbedder
from shield_core.extraction.joern_extractor import JoernExtractor
from shield_core.graph_dataset.filtering import filter_graph
from shield_core.graph_dataset.schema import ConverterConfig
from shield_core.graph_dataset.to_pyg import to_data
from shield_core.models.gnn import SemanticGraphDetector


def load_model(checkpoint):
    state = torch.load(checkpoint, weights_only=True, map_location="cpu")
    model = SemanticGraphDetector(
        state["features"], state["relations"], len(state["vocab"]), **state["model_options"]
    ).eval()
    model.load_state_dict(state["weights"])
    return model, state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("function", type=Path, help="File containing a single function")
    parser.add_argument("--checkpoint", type=Path, default=Path("model_artifacts/v2/model.pt"))
    args = parser.parse_args()
    extension = args.function.suffix
    if extension not in {".c", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".C"}:
        parser.error("Use a C or C++ source extension")
    model, state = load_model(args.checkpoint)
    code = args.function.read_text(encoding="utf-8")
    raw = JoernExtractor().extract(code, "cpp", extension=".c" if extension == ".c" else ".cpp")
    filtered = filter_graph(raw, ConverterConfig(stub_rule="B", drop_unusable=True))
    if filtered.graph is None:
        parser.exit(1, f"Graph rejected by the V2 converter: {filtered.reason}\n")
    graph = to_data(filtered.graph)
    embedder = CPGNodeEmbedder()
    vectors = [
        embedder.embed_node(node.code).half().float()
        if node.code not in {"", "<empty>"}
        else torch.zeros(768)
        for node in filtered.graph.nodes
    ]
    graph.x = torch.cat((graph.x, torch.stack(vectors)), dim=1)
    with torch.inference_mode():
        logit, cwe = model(Batch.from_data_list([graph]))
    score = float(np.interp(logit.sigmoid().item(), state["calibration_x"], state["calibration_y"]))
    flagged = score >= state["threshold"]
    index = int(cwe.argmax(dim=1).item())
    print(
        json.dumps(
            {
                "model": "v2-experimental",
                "vulnerable": flagged,
                "score": score,
                "threshold": state["threshold"],
                "cwe": state["vocab"][index] if flagged and index < len(state["vocab"]) else None,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
