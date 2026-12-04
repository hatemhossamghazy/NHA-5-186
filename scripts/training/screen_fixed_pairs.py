"""Screen a review shortlist in batch without assigning approval labels."""

import argparse
import csv
import difflib
import re
from collections import Counter
from pathlib import Path

import pyarrow.parquet as pq

from shield_core.extraction.graph_extractor import code_sha256
from shield_core.extraction.ts_utils import get_parser


def function_body(root):
    if root.has_error:
        return None
    pending = [root]
    bodies = []
    while pending:
        node = pending.pop()
        if node.type == "function_definition":
            bodies.append(node.child_by_field_name("body"))
        else:
            pending.extend(node.named_children)
    return bodies[0] if len(bodies) == 1 else None


def tokens(root):
    pending = [root]
    result = []
    while pending:
        node = pending.pop()
        if node.type == "comment":
            continue
        if node.child_count:
            pending.extend(reversed(node.children))
        else:
            result.append((node.type, node.text))
    return result


def screen_change(before, after):
    for extension in (".cpp", ".c"):
        parser = get_parser("cpp", extension)
        left = parser.parse(before.encode("utf-8"))
        right = parser.parse(after.encode("utf-8"))
        left_body, right_body = function_body(left.root_node), function_body(right.root_node)
        if left_body is None or right_body is None:
            continue
        if tokens(left_body) != tokens(right_body):
            return "body_code_changed"
        if tokens(left.root_node) != tokens(right.root_node):
            return "outside_body_only"
        return "same_code_tokens"
    return "manual_parse_review"


def commit_link(pair):
    project, commit = pair["project_group"], pair["commit"]
    if re.fullmatch(r"[\w.-]+/[\w.-]+", project) and re.fullmatch(r"[a-f0-9]{7,64}", commit):
        return f"https://github.com/{project}/commit/{commit}"
    return ""


def screen(args):
    with args.review_csv.open(newline="", encoding="utf-8-sig") as stream:
        pairs = list(csv.DictReader(stream))
    if not pairs:
        raise ValueError("The review shortlist is empty.")
    train = pq.read_table(args.train_parquet, columns=["code", "fixed_code", "label"])
    row_ids = [int(pair["train_row"]) for pair in pairs]
    if not all(0 <= i < len(train) for i in row_ids):
        raise ValueError("The review shortlist has an invalid training row.")
    source_rows = train.take(row_ids).to_pylist()
    screened = []
    for pair, row in zip(pairs, source_rows, strict=True):
        before, after = row["code"], row["fixed_code"]
        if (
            row["label"] != 1
            or code_sha256(before) != pair["vulnerable_sha"]
            or code_sha256(after) != pair["fixed_sha"]
        ):
            raise ValueError(f"Training row {pair['train_row']} does not match the review CSV.")
        tag = screen_change(before, after)
        diff = list(
            difflib.unified_diff(
                before.splitlines(), after.splitlines(), "before", "recorded_fix", lineterm=""
            )
        )
        pair.update(screen=tag, github_commit_candidate=commit_link(pair))
        screened.append((pair, "\n".join(diff)))

    priority = {"clean_pyg_available": 0, "raw_graph_available": 1, "needs_extraction": 2}
    screened.sort(
        key=lambda item: (
            priority.get(item[0]["graph_status"], 3),
            item[0]["screen"] != "body_code_changed",
        )
    )
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output / "screened_pairs.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(pairs[0]))
        writer.writeheader()
        writer.writerows(pair for pair, _ in screened)

    lines = [
        "# Batch review of recorded fixes",
        "",
        "The screen checks syntax and code changes. It does not verify that a change fixes "
        "the annotated vulnerability or approve a pair. GitHub links are inferred from "
        "repository names and may require correction.",
        "",
        "| Existing graph status | Body code changed | Outside body only | "
        "Same code tokens | Manual parse review |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    counts = Counter((p["graph_status"], p["screen"]) for p, _ in screened)
    for status in priority:
        cells = [
            str(counts[status, tag])
            for tag in (
                "body_code_changed",
                "outside_body_only",
                "same_code_tokens",
                "manual_parse_review",
            )
        ]
        lines.append(f"| {status} | " + " | ".join(cells) + " |")
    summary = "\n".join(lines)
    for pair, diff in screened:
        lines.extend(
            [
                "",
                f"## Row {pair['train_row']} — {pair['project']}",
                "",
                f"Screen `{pair['screen']}`, graph `{pair['graph_status']}`, "
                f"existing review `{pair['review']}`.",
                "",
                f"Commit `{pair['commit']}`. Labels: {pair['cwes'] or 'none'}.",
            ]
        )
        if pair["github_commit_candidate"]:
            lines.append(f"[Look up the patch]({pair['github_commit_candidate']}).")
        fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", diff)), default=0))
        lines.extend(["", fence + "diff", diff, fence])
    (args.output / "review_diffs.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(summary)
    print(f"Screened {len(screened)} pairs. Saved CSV and diffs to {args.output}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-csv", type=Path, required=True)
    parser.add_argument(
        "--train-parquet", type=Path, default=Path("data/interim/splits/train.parquet")
    )
    parser.add_argument("--output", type=Path, required=True)
    screen(parser.parse_args())


if __name__ == "__main__":
    main()
