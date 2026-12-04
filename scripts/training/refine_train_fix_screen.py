"""Recover isolated body edits when Tree-sitter cannot parse a complete training snippet."""

import argparse
import json
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from scripts.training.screen_fixed_pairs import tokens
from shield_core.extraction.graph_extractor import code_sha256
from shield_core.extraction.ts_utils import get_parser


def isolated_body(root, source):
    # Count every outer definition, including definitions inside parser recovery nodes.
    stack = [root]
    functions = []
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            functions.append(node)
        elif node.has_error or node.named_child_count:
            stack.extend(node.named_children)
    if len(functions) != 1:
        return None
    body = functions[0].child_by_field_name("body")
    if body is None or body.type != "compound_statement" or body.has_error:
        return None
    if not body.text.startswith(b"{") or not body.text.endswith(b"}"):
        return None
    return source[: body.start_byte], source[body.end_byte :], body


def refine(code, fix):
    left, right = code.encode(), fix.encode()
    results = set()
    for ext in (".cpp", ".c"):
        parser = get_parser("cpp", ext)
        a = isolated_body(parser.parse(left).root_node, left)
        b = isolated_body(parser.parse(right).root_node, right)
        if a is None or b is None or a[:2] != b[:2]:
            continue
        results.add("body_code_changed" if tokens(a[2]) != tokens(b[2]) else "same_body_tokens")
    return results.pop() if len(results) == 1 else "manual_parse_review"


def run(args):
    screen = pd.read_csv(args.screen)
    ambiguous = screen.loc[screen.change.eq("manual_parse_review")]
    if args.sample:
        ambiguous = ambiguous.sample(min(len(ambiguous), args.sample), random_state=42)
    table = pq.read_table(args.train, columns=["code", "fixed_code", "label", "language"])
    selected = table.take(ambiguous.train_row.to_numpy())
    records = []
    for row, src in zip(ambiguous.itertuples(), selected.to_pylist(), strict=True):
        code, fix = src["code"], src["fixed_code"]
        if (src["label"], src["language"], code_sha256(code), code_sha256(fix)) != (
            1,
            "cpp",
            row.code_sha,
            row.fixed_sha,
        ):
            raise ValueError(f"Training data mismatch at row {row.train_row}")
        records.append(refine(code, fix))
    result = ambiguous.assign(body_review=records)
    args.output.mkdir(parents=True, exist_ok=False)
    result.to_csv(args.output / "body_review.csv", index=False)
    summary = dict(
        checked=len(result),
        original_ambiguous=len(screen[screen.change.eq("manual_parse_review")]),
        body_review=result.body_review.value_counts().to_dict(),
    )
    payload = json.dumps(summary, indent=2)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, default=Path("data/interim/splits/train.parquet"))
    parser.add_argument(
        "--screen", type=Path, default=Path("runs/cpp-train-fix-label-screen/train_fix_screen.csv")
    )
    parser.add_argument("--sample", type=int)
    parser.add_argument("--output", type=Path, default=Path("runs/cpp-train-fix-body-review"))
    run(parser.parse_args())
