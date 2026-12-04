# Train the SHIELD V2 GNN

Use one language per run. Supply the frozen train, val and test parquet files in the repository split directory and their cached Joern graphs. Run the existing split QA before training. The 300-row smoke builds exercise the loader but contain only train and validation. An independent test partition with both classes is needed for the comparison.

From the repository root in the training environment:

```bash
python -m pip install -e '.[data,ml,gnn]'
python -m scripts.embeddings.embed_graph_nodes --graphs data/cache/graphs --cache data/cache/node_embeddings.pt
python -m scripts.graphs.build_pyg_dataset --language cpp --splits train val test --drop-unusable
```

Use the dataset directory printed by the builder (the parent of processed) below. Review the generated report for dropped graphs, class balance and usable coverage. Use python as the language argument for a separate Python run.

```bash
GRAPH_ROOT=/path/to/printed/dataset
python -m scripts.training.train_gnn train --root "$GRAPH_ROOT" --output runs/cpp-gnn-01
python -m scripts.training.train_gnn compare --root "$GRAPH_ROOT" --output runs/cpp-gnn-01 --test-parquet data/interim/splits/test.parquet
```

The default semantic model combines node types with frozen CodeBERT vectors, adds distinct reverse relations, and applies three residual four-head graph attention layers. The readout learns a mixture of message-passing depths and pools nodes with attention and max pooling. Build the text cache from the graph directory covering all splits before training. The checkpoint records the cache checksum for inference. Use --cache for a custom location in both commands. Reduce --batch-size if GPU memory is limited.

For the original two-layer relational convolution baseline, train with --architecture structural and a different output directory. Compare validation performance across fixed seeds (for example 42, 43 and 44) on identical grouped splits. Select architecture on validation before the final held-out comparison. Both models use binary cross entropy weighted by training prevalence. It selects the checkpoint by validation average precision and its decision threshold by validation F1. Keep the split manifest, graph build report and code revision with best.pt. Start a fresh output directory for each experiment. GPU execution is automatic when CUDA is available.

Install the existing real V1 artifact before comparison. Compare once after locking the model and threshold. The comparison reports positive-class precision, recall and F1 on the same retained functions and checks their source hashes. Interpret these scores alongside graph coverage. Retrain older binary checkpoints. The new model learns a CWE head from annotated vulnerable functions and an unknown class for unlabeled positives. Validation data fits the probability calibrator and decision threshold. The comparison writes predictions.jsonl with both complete SHIELD Result objects per function, plus the ground truth and code hash. Top-CWE accuracy counts a hit when the returned CWE matches any annotated label on a vulnerable function. A missed vulnerability counts as a miss. API integration is separate.

## Compare model depths

Use the same dataset, cache and seed for each run. Start with 3, 5 and 7 layers.

```bash
for depth in 3 5 7; do
  python -m scripts.training.train_gnn train --root "$GRAPH_ROOT" \
    --num-layers "$depth" --output "runs/semantic-depth-$depth"
done
```

The semantic defaults are 3 layers, hidden width 128, 4 heads, residual dropout 0.15, attention dropout 0.10 and readout dropout 0.20. Change these with `--num-layers`, `--hidden`, `--heads`, `--dropout`, `--attention-dropout` and `--readout-dropout`. Hidden width must divide evenly by the number of heads. Training controls include `--lr`, `--weight-decay`, `--cwe-weight`, `--patience`, `--epochs`, `--batch-size` and `--seed`.

Compare the validation average precision recorded in the checkpoints, then run the held-out comparison on the selected run. The compare command restores model settings from the checkpoint.

## Diagnose and fit a CWE family head

Keep the original semantic checkpoint and its matching packed embedding cache. This command uses
only train and validation. It checks the existing head before the binary threshold, measures a
linear probe before and after message passing, and fits family heads on frozen graph features.
It reports macro F1 separately for annotated vulnerable functions and for the full prediction
path, including false alerts on clean functions.

```bash
python -m scripts.training.diagnose_gnn_families \
  --root "$GRAPH_ROOT" --cache data/cache/node_embeddings_packed \
  --checkpoint "$RUN/best.pt" --output runs/family-diagnosis \
  --device cuda --batch-size 8
```

`validation_diagnosis.json` contains the comparison and `family_head.pt` contains the fitted
candidate. The family head is tied to the exact encoder checkpoint. It leaves the vulnerability
threshold and original leaf CWE in place. A caller can use the separate `cwe_family` field
for the displayed label.

For an independent evaluation, supply the family checkpoint with `--family-head` to the
GNN comparison command. With that flag, comparison files are written to
`$RUN/family-comparison/`. Use that directory as the input to
`scripts.training.evaluate_gnn_families` to generate the family tables. The original comparison
files stay in `$RUN/`.

## Diagnose binary false alerts

Use the repaired validation Parquet. The following commands keep the original checkpoint and
test results available. Thresholds are chosen on groups of validation projects and checked
on projects outside that threshold fit. The original encoder already used this validation
split for checkpoint selection, so these are development results.

```bash
python -m scripts.training.diagnose_gnn_binary \
  --root "$GRAPH_ROOT" --cache data/cache/node_embeddings_packed \
  --checkpoint "$RUN/best.pt" --val-parquet data/interim/splits/val.parquet \
  --output runs/binary-validation --device cuda

python -m scripts.training.refit_gnn_binary \
  --root "$GRAPH_ROOT" --cache data/cache/node_embeddings_packed \
  --checkpoint "$RUN/best.pt" --val-parquet data/interim/splits/val.parquet \
  --output runs/binary-refit-validation --device cuda
```

The second command fits logistic and tree ranking heads using frozen GNN features and a
seeded sample of clean training functions. Compare validation AP, false alerts and recall
at a similar alert workload. The scores from the sampled classifiers are ranking scores.
A production probability and threshold need separate calibration.
