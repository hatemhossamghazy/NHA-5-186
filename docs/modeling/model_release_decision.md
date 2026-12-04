# SHIELD model release decision

Keep V1 as the default model for Python and C/C++. Use the existing GitHub Release bundle `shield-v1.zip` on tag `v1` and the checksum-verifying installer.

## Held-out C/C++ results

The comparison covered 37,200 functions with processed graphs, including 1,643 labeled vulnerable functions. Each model used its existing decision threshold.

| Model | Precision | Recall | F1 |
| --- | ---: | ---: | ---: |
| V1 | 20.61% | 18.08% | 19.26% |
| V2 GNN | 17.76% | 22.95% | 20.02% |

V2 caught more vulnerabilities, with 4.87 percentage points higher recall and 2.85 percentage points lower precision. Its F1 gain was 0.76 percentage points. For the default release, prioritize higher alert precision, support for both languages, and the established installer. The comparison covers C/C++ only. It cannot establish comparative Python performance.

The C++ graph repair restored missing information in three Asylo examples. The frozen V2 model still assigned higher scores to the fixed versions in all three. The repair has no measured effect on dataset-level precision or recall.

## Install the release

```bash
python -m pip install -e ".[ml]"
python -m shield_core.models.install --tag v1
```

See the [model installation guide](../../shield_core/models/README.md) for artifact and authentication details. The evaluation source was the saved `comparison.json` from the C/C++ run `cpp-full-depth-3-final-20261130-032530`.

## Optional V2 prerelease

The experimental C/C++ checkpoint can be distributed as `shield-v2.zip` on GitHub prerelease tag `v2-experimental`. Use a separate prerelease so the V1 installer continues to find the V1 release. The ZIP contains the inference checkpoint, the held-out comparison summary, and per-file SHA-256 checksums. The runner expects one C/C++ function per input file and uses Joern 4.0.647 plus CodeBERT.

From a checkout containing this change, download the ZIP and its companion `shield-v2.zip.sha256` to the repository root, then run:

```bash
sha256sum -c shield-v2.zip.sha256 &&
  unzip shield-v2.zip -d model_artifacts/v2 &&
  python -m pip install -e '.[gnn]' &&
  python -m scripts.graphs.predict_gnn_v2 path/to/function.cpp
```

Put the local Joern binaries on PATH or make the `shield-joern` Docker image available. CodeBERT downloads on first use when uncached. This entry point is separate from SHIELD's default scanner.
