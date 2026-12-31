# Reproducing the pilot producer

`profiles/pilot-980.json` is the versioned source lock for the first partial
index profile. Its source revisions, release tag, reader version, database
schema version, dependency image digest and seven-input order are distinct
fields. The lock does not move with producer branches. A changed input profile
requires a reviewed lock change.

The trusted producer job runs on Linux amd64. From a clean checkout with the
locked Python environment and Docker available, it runs:

```bash
uv sync --locked --extra test
python scripts/produce_pilot_inputs.py prepare \
  --profile profiles/pilot-980.json \
  --output "$RUNNER_TEMP/pilot-980" \
  --receipt "$RUNNER_TEMP/pilot-980-producer-receipt.json" \
  --dependency-image published \
  --build-commit "$GITHUB_SHA"
python scripts/produce_pilot_inputs.py verify-inputs \
  --profile profiles/pilot-980.json \
  --input "$RUNNER_TEMP/pilot-980"
export MCP_DEALII_INPUTS="$RUNNER_TEMP/pilot-980"
mcp-dealii build --profile pilot --input "$MCP_DEALII_INPUTS" \
  --snapshot pilot-980 --output build/pilot
mcp-dealii inspect --index build/pilot
mcp-dealii search --index build/pilot \
  --query 'KellyErrorEstimator.estimate' --json
```

`prepare` fetches detached source checkouts at the locked commits into a
temporary workspace, verifies the deal.II release tag and py-dealii catalog
pins, pulls the pinned dependency image, builds the `wheels` and `installed`
Docker targets, and extracts runtime/compiler inventories with networking
disabled. The producer checkout and the output mount are separate; producer
source mounts are read-only and no host home directory or credential is
mounted. The local dependency-image fallback is explicit. If the published
image pull fails, the job fails closed; only a deliberate rerun with
`--dependency-image local-rebuild` builds the pinned `.github/dependencies`
recipe. Its receipt uses the local image ID and records the two pinned base
references, recipe digest, installed image ID, platform and installed package
versions. It never labels that fallback with the GHCR image digest.

The output directory contains exactly `compiler.json`,
`dimension_capabilities.json`, `runtime.json`, `tutorials.json`,
`upstream.json`, `step-6.cc`, `step6.py`, and `SHA256SUMS`. The manifest uses
the source-lock order. The receipt is written separately and records the
build commit, producer commits, input hashes, both wheel hashes, container
facts, tutorial/Gallery counts and generation time. `verify-inputs` is an
offline check: it checks exact directory contents and checksum order, JSON
envelope hashes over the original UTF-8 document strings, schema and producer
revisions, catalog pins and the pilot catalog counts.

For live cross-file occurrence tests the CI job also checks out the pinned
deal.II repository into a separate path and sets
`MCP_DEALII_DEALII_REPO` to that checkout. This checkout must retain the Git
object for step-8; the seven-input directory does not include step-8 and the
test extracts its source into a temporary directory. The `MCP_DEALII_INPUTS`
and `MCP_DEALII_DEALII_REPO` variables are both set before running the full
pytest suite, so missing live input never turns into a skip in the trusted
producer job.

The pilot includes py-dealii runtime and dealii-ufl compiler signatures, the
pinned geometry matrix, tutorial and Gallery metadata/prerequisites, and
Step-6 source occurrences. Gallery content remains metadata-only. The pilot
does not claim complete Doxygen coverage, Clang-resolved references, or a
standalone fenics-ufl inventory. Step-8 is a test extension, not part of the
published seven-file input profile. The index build command and subsequent
reader packaging remain separate stages.
