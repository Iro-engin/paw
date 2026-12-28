# PAW offline source preview

This offline preview includes PAW's Python package, SQL migrations, two worker
extensions, example configurations and focused tests. Use only the offline
commands below. Keep this preview separate from any working PAW installation.
It has no worker setup scripts, provider credentials or Pi runtime.

## Try it locally

Use Python 3.12 or later, uv and Bash. In a fresh directory, review the source,
project metadata and lockfile before installing. Dependency installation may
contact package indexes. With a populated cache, add `--offline` to the sync.
Do not supply accounts, tokens, real issues or an existing PAW home.

```sh
set -eu
uv sync --locked
trial="$(mktemp -d)"
cp ops/config.beginner.example.yaml "$trial/config.yaml"
uv run --locked --offline python -m paw.starter --home "$trial" --demo
uv run --locked --offline python -m pytest -q tests/test_paw_handoff_beginner.py tests/test_paw_handoff_unit_9_23.py
```

Expect "Offline starter check passed. No service started." The starter
checks the example settings and exits. The tests use fake events and
temporary storage to check label filtering, replay and approval boundaries.
No worker, real repository or model is required. No services need stopping.
Discard only the disposable directory and trial home when finished.

## Terms and reporting

Copyright (c) 2026 Iro-engin. PAW is source-available under
[MITNC-1.0](LICENSE). Read sections 1 and 2 for notice requirements,
excluded parties and downstream obligations. Independently installed
dependencies keep their own licenses. The [proxy-agent-negotiate notice](docs/notices/proxy-agent-negotiate.LICENSE)
is provided for reference for the optional Pi runtime. It does not change
PAW's terms. Follow the [security reporting instructions](SECURITY.md).

## Contributions and checks

This is a source-available trial. Use synthetic examples and preserve the
[redistribution terms](REDISTRIBUTION.md). Never add working credentials,
personal identifiers or output from a real worker. The issue tracker is
unsuitable for security reports. See [SECURITY.md](SECURITY.md).

For changes from a Git checkout, inspect the affected test files first.
Use the base commit of the change when checking committed work.

```sh
uv run --offline --locked python ops/ci_diff.py --base HEAD --list
uv run --offline --locked python ops/ci_diff.py --base HEAD
```

The PR workflow runs on Ubuntu and reports the required `mac-ci/test` check.
It has no deploy step. Only affected test files run. An unmapped change, an empty
selection or selection of the entire suite stops the check. If a change
has no coverage, add a focused test and verify the mapping. A successful
run covers only the selected behavior.
