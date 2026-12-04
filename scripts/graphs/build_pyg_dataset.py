"""Build a versioned PyG dataset from cached CodeGraphs."""

import argparse
import sys
from pathlib import Path
from time import monotonic

from shield_core.graph_dataset.builder import build_all
from shield_core.graph_dataset.schema import ConverterConfig


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", choices=("python", "cpp"), required=True)
    parser.add_argument("--splits", nargs="+", default=["train", "val", "test", "holdout"])
    parser.add_argument("--stub-rule", choices=("A", "B"), default="A")
    parser.add_argument("--max-nodes", default="750", help="positive integer or 'none'")
    parser.add_argument("--drop-unusable", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--out", default=None)
    parser.add_argument(
        "--train-cpp-cache", type=Path, help="Verified C++ cache overrides for train"
    )
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--quiet", action="store_true", help="suppress live conversion progress")
    args = parser.parse_args()
    if args.train_cpp_cache and (args.language != "cpp" or not args.out or args.overwrite):
        parser.error("--train-cpp-cache requires C++ and a fresh explicit --out")
    cap = None if args.max_nodes.lower() == "none" else int(args.max_nodes)
    config = ConverterConfig(args.stub_rule, cap, drop_unusable=args.drop_unusable)
    last_update = monotonic()

    def status(message):
        nonlocal last_update
        print(message, file=sys.stderr, flush=True)
        last_update = monotonic()

    def progress(phase, checked, kept):
        if monotonic() - last_update >= 5:
            target = f" / {args.limit:,}" if args.limit is not None else ""
            status(f"{phase}: checked {checked:,}{target} rows, kept {kept:,} graphs")

    output = build_all(
        args.language,
        config,
        args.splits,
        args.limit,
        args.out,
        args.overwrite,
        status=None if args.quiet else status,
        progress=None if args.quiet else progress,
        train_cpp_cache=args.train_cpp_cache,
    )
    report = output / "pyg_dataset_report.md"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report.read_text(encoding="utf-8"), encoding="utf-8")
    print(output)
    print(report.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
