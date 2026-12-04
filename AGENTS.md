# Avalanche workflow workshop

## Purpose

This repository is one UV workspace for a collection of Avalanche workflows.
`code_factory` is a state machine (`@ava.machine`) that takes a GitHub issue through
plan, build and review to a pull request, then waits for a person to merge it.
Its working states run agent workflows and plain steps that reach GitHub only
through the `github` connector (`github.py`); `ready_to_merge`
polls GitHub with `state.every` and `state.on(..., run=...)`. It never merges. `README.md` explains what it
needs, how to run it and how to choose a runtime.

```text
src/
├── code_factory/           # issue-to-approved-PR state machine
├── research_assistant/     # future workflow
└── document_reviewer/      # future workflow
tests/                      # in-memory machine tests: uv run pytest
```

Each direct child of `src/` is one workflow. Do not add a wrapper package such
as `src/avalanche_workflows/`, and do not create a separate `pyproject.toml` or
virtual environment for each workflow.

`pyproject.toml` configures `src/` as the workspace flow target. The normal
command scans every flow beneath that dedicated directory:

```bash
uv run ava dev
```

To scan one flow instead of the configured workspace target:

```bash
uv run ava dev src/code_factory/flow.py
```

## Deploying to Delta Cloud

The `dev` dependency group installs the `delta` CLI into the workspace
environment; it is not part of the deployed workflow dependencies. Sign in once,
link the workspace to an organization and project, then deploy:

```bash
uv run delta login
uv run delta init --org <ORG_ID> --project proj_<name>   # writes delta.toml once
uv run delta deploy
uv run delta flows list
uv run delta runs start --flow <FLOW> --input '{}'
```

## Framework dependency

`pyproject.toml` resolves the published `avalanche-ai` package. Use
`uv lock --upgrade-package avalanche-ai` when you want to update it.
