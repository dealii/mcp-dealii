# mcp-dealii

`mcp-dealii` builds and reads versioned, evidence-backed SQLite indexes for
local use. This initial pilot targets deal.II 9.8.0 and py-dealii at pinned
source revisions. It does not provide a hosted service, an MCP stdio server,
full Doxygen declarations, Clang-resolved C++ references, or a standalone
`fenics-ufl` inventory. A natural-language paraphrase absent from curated
terminology and indexed source text may not be found.

## Pilot coverage

The `pilot-980` profile contains py-dealii runtime and `dealii-ufl` compiler
signatures, the pinned dimension capability matrix, numbered tutorial and
Code Gallery metadata with prerequisite links, and selected Step-6 C++ and
Python textual occurrences. It includes 91 tutorials, 32 Gallery records, 179
prerequisite relations, 1,645 capability records and 4,562 unique database
records. The Step-8 occurrence is a regression extension, not part of the
published input profile. Occurrences are textual evidence; this pilot does not
claim complete C++ declarations or overload sets.

## Development and local checks

Use Python 3.11 or newer. With `uv` installed:

```bash
uv sync --locked --extra test
uv run --locked --extra test python -m pytest -q -rs
uv run --locked --extra test mcp-dealii doctor
```

The ordinary test suite uses synthetic fixtures. Live producer checks require
the seven pilot input files and a separate pinned deal.II checkout:

```bash
export MCP_DEALII_INPUTS=/path/to/pilot-980-inputs
export MCP_DEALII_DEALII_REPO=/path/to/pinned-dealii-checkout
uv run --locked --extra test python -m pytest -q -rs
```

`docs/producer.md` explains the immutable source lock and the Linux amd64
producer job. The repository does not modify producer repositories.

## Build and query a local index

After preparing and validating producer inputs as documented in
[`docs/producer.md`](docs/producer.md):

```bash
uv run --locked mcp-dealii build --profile pilot \
  --input "$MCP_DEALII_INPUTS" --snapshot pilot-980 --output build/pilot
uv run --locked mcp-dealii inspect --index build/pilot
uv run --locked mcp-dealii search --index build/pilot \
  --query 'KellyErrorEstimator.estimate' --json
```

The current reader also supports a four-asset release bundle. Install only
when a public release and its manifest digest have been independently
approved and published:

```bash
mcp-dealii index install --tag index-pilot-980-v1 \
  --manifest-sha256 <trusted-manifest-sha256>
mcp-dealii index inspect
mcp-dealii search --index <installation_path-from-inspect> \
  --query 'KellyErrorEstimator.estimate' --json
```

Offline installation accepts exactly `manifest.json`, `SHA256SUMS`, the
manifest-named compressed database, and `THIRD-PARTY-NOTICES.md` in one local
directory. Add `--offline-dir /path/to/assets` to `index install`. The trusted
manifest digest must come from an independent trusted channel, not an
untrusted checksum stored beside the payload. Asset limits and digests, schema,
snapshot and database integrity are checked before atomic activation; failed
activation preserves the previous index.

The first public release is not available yet. Publication stays gated until
all source licensing and redistribution notices are reviewed. The reader and
local index search can be tested using locally generated assets, but no public
asset URL or trusted release-manifest digest exists today. There is no tested
MCP launch configuration in this pilot.

See [`docs/contracts.md`](docs/contracts.md) for record, evidence and storage
contracts. CI uses locked dependencies and full-SHA action pins; trusted
producer work is separate from pull-request checks.
