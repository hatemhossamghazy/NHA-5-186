"""Report V1 and V2 CWE family metrics from an existing comparison run."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow.parquet as pq
from sklearn.metrics import classification_report, confusion_matrix

from shield_core.extraction.graph_extractor import code_sha256

FAMILY_MAP = Path(__file__).with_name("cwe_family_map.json")
MODELS = ("v1", "v2")
CLEAN = "clean"
NO_FAMILY = "vulnerable_no_family"


def displayed_family(prediction, mapping, fallback):
    if not prediction["vulnerable"]:
        return CLEAN
    if "cwe_family" in prediction:
        return prediction["cwe_family"] or NO_FAMILY
    return mapping.get(prediction["cwe"], fallback) if prediction["cwe"] else NO_FAMILY


def family_report(predictions_path: Path, test_parquet: Path) -> str:
    spec = json.loads(FAMILY_MAP.read_text(encoding="utf-8"))
    mapping = spec["cwe_to_family"]
    fallback = spec["fallback_family"]
    rows = pq.read_table(test_parquet, columns=["code", "commit"])
    support = Counter()
    commits = defaultdict(set)
    predicted = Counter()
    correct = Counter()
    examples = Counter()
    for line in predictions_path.read_text(encoding="utf-8").splitlines():
        pair = json.loads(line)
        if pair["label"] != 1 or not pair["cwes"]:
            continue
        row = pair["row"]
        if not 0 <= row < len(rows) or code_sha256(rows["code"][row].as_py()) != pair["code_sha"]:
            raise ValueError(f"Test Parquet does not match the saved prediction at row {row}.")
        language = pair["language"]
        examples[language] += 1
        commit = rows["commit"][row].as_py()
        truth = {mapping.get(cwe, fallback) for cwe in pair["cwes"]}
        for family in truth:
            support[language, family] += 1
            if isinstance(commit, str) and commit.strip():
                commits[language, family].add(commit.strip().lower())
        for model in MODELS:
            family = displayed_family(pair[model], mapping, fallback)
            if family not in (CLEAN, NO_FAMILY):
                predicted[language, model, family] += 1
                if family in truth:
                    correct[language, model, family] += 1

    lines = [
        "# CWE family comparison",
        "",
        "Scores use held-out functions labeled vulnerable with at least one annotated CWE. "
        "Clean functions are excluded. Missed vulnerabilities and missing CWE predictions "
        "count against family recall. A prediction matches if it is among the annotated "
        "families. Each function can contribute to the support of multiple families.",
        "",
        "The reliable column follows the repository convention of at least three known commits. "
        "Both models are scored on the same functions.",
    ]
    for language, count in sorted(examples.items()):
        families = sorted(spec["families"], key=lambda family: (-support[language, family], family))
        for model in MODELS:
            hits = sum(correct[language, model, family] for family in families)
            lines.extend(
                [
                    "",
                    f"## {language} — {model.upper()}",
                    "",
                    f"Correct family: {hits:,} / {count:,} ({hits / count:.2%}).",
                    "",
                    "| family | support | commits | reliable | precision | recall | f1 |",
                    "| --- | ---: | ---: | --- | ---: | ---: | ---: |",
                ]
            )
            for family in families:
                n = support[language, family]
                guesses = predicted[language, model, family]
                if not (n or guesses):
                    continue
                tp = correct[language, model, family]
                groups = len(commits[language, family])
                precision = tp / guesses if guesses else 0.0
                recall = tp / n if n else 0.0
                f1 = 2 * tp / (n + guesses)
                lines.append(
                    f"| {family} | {n} | {groups} | {'yes' if groups >= 3 else 'no'} "
                    f"| {precision:.3f} | {recall:.3f} | {f1:.3f} |"
                )
    if not examples:
        raise ValueError("No annotated vulnerable functions in the saved predictions.")
    return "\n".join(lines) + "\n"


def end_to_end_report(predictions_path: Path) -> str:
    """Score the displayed label, including false alarms and missed vulnerabilities."""
    spec = json.loads(FAMILY_MAP.read_text(encoding="utf-8"))
    mapping, fallback = spec["cwe_to_family"], spec["fallback_family"]
    truth = []
    predictions = {model: [] for model in MODELS}
    excluded, multiple_families = 0, 0
    with predictions_path.open(encoding="utf-8") as stream:
        for line in stream:
            pair = json.loads(line)
            if pair["label"] == 1 and not pair["cwes"]:
                excluded += 1
                continue
            if pair["label"] == 0:
                truth.append(CLEAN)
            else:
                families = [mapping.get(cwe, fallback) for cwe in pair["cwes"]]
                multiple_families += len(set(families)) > 1
                truth.append(families[0])
            for model in MODELS:
                predictions[model].append(displayed_family(pair[model], mapping, fallback))

    if not truth:
        raise ValueError("No functions with a known clean or family label in the predictions.")
    observed = set(truth).union(*predictions.values())
    labels = [label for label in (CLEAN, *spec["families"], NO_FAMILY) if label in observed]
    lines = [
        "# End-to-end CWE family classification",
        "",
        f"Both models were scored on the same {len(truth):,} held-out functions. "
        f"Excluded {excluded:,} vulnerable functions without a reference CWE. "
        f"For the {multiple_families:,} functions with more than one annotated family, "
        "the first annotated CWE determines the reference family for both models.",
        "",
        "A missed vulnerability is predicted as `clean`. "
        "`vulnerable_no_family` means the model flagged a vulnerability without giving a CWE. "
        "The matrix lists actual labels in rows and predicted labels in columns. "
        "The macro average includes classes with reference examples. ",
    ]
    supported = set(truth)
    for model, predicted in predictions.items():
        matrix = confusion_matrix(truth, predicted, labels=labels)
        report = classification_report(
            truth, predicted, labels=labels, output_dict=True, zero_division=0
        )
        lines.extend(
            [
                "",
                f"## {model.upper()}",
                "",
                "### Confusion matrix",
                "",
                "| actual ↓ / predicted → | " + " | ".join(labels) + " |",
                "| --- |" + " ---: |" * len(labels),
            ]
        )
        for label, counts in zip(labels, matrix, strict=True):
            lines.append(f"| {label} | " + " | ".join(f"{n:,}" for n in counts) + " |")
        lines.extend(
            [
                "",
                "### Classification report",
                "",
                "| class | precision | recall | F1 | support |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for label in labels:
            row = report[label]
            lines.append(
                f"| {label} | {row['precision']:.4f} | {row['recall']:.4f} "
                f"| {row['f1-score']:.4f} | {int(row['support']):,} |"
            )
        macro = [
            sum(report[label][metric] for label in supported) / len(supported)
            for metric in ("precision", "recall", "f1-score")
        ]
        weighted = report["weighted avg"]
        lines.append(
            f"| Macro average | {macro[0]:.4f} | {macro[1]:.4f} | {macro[2]:.4f} | {len(truth):,} |"
        )
        lines.append(
            f"| Weighted average | {weighted['precision']:.4f} | {weighted['recall']:.4f} "
            f"| {weighted['f1-score']:.4f} | {len(truth):,} |"
        )
        lines.extend(["", f"Overall accuracy: {matrix.trace() / len(truth):.2%}."])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--test-parquet", type=Path, required=True)
    args = parser.parse_args()
    report = family_report(args.run_dir / "predictions.jsonl", args.test_parquet)
    path = args.run_dir / "cwe_family_report.md"
    path.write_text(report, encoding="utf-8")
    print(report)
    print(f"Saved to {path}")
    end_to_end = args.run_dir / "cwe_family_classification.md"
    end_to_end.write_text(end_to_end_report(args.run_dir / "predictions.jsonl"), encoding="utf-8")
    print(f"Saved to {end_to_end}")


if __name__ == "__main__":
    main()
