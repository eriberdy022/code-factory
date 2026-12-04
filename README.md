# Avalanche workspace

This project holds your [Avalanche](https://github.com/Trampoline-AI/avalanche)
workflows. Each folder under `src/` is one workflow. It holds `code_factory`, a state
machine that takes a GitHub issue to a pull request and waits for a person to merge it.

## Code factory

`code_factory` is a state machine, declared at the bottom of
`src/code_factory/flow.py`:

```python
@ava.machine(input=Ticket, key=("repo", "issue"))
def code_factory():
    plan = ava.state(plan_work, initial=True)
    build = ava.state(write_code)
    review = ava.state(ai_review)
    ready_to_merge = ava.state(on_entry=label_ready, on_exit=unlabel_ready)
    merged = ava.state(on_entry=report_merged, final=True)
    closed = ava.state(final=True)

    plan.on("planned") >> build
    build.on("pr_opened") >> review
    review.on("changes_requested") >> build
    review.on("approved") >> ready_to_merge

    ready_to_merge.every(timedelta(minutes=5), run=check_pull_request)
    ready_to_merge.on("pr_updated", run=check_pull_request)
    ready_to_merge.on("merged") >> merged
    ready_to_merge.on("closed") >> closed
    ready_to_merge.on("changes_requested") >> build
```

`plan`, `build` and `review` each run a small workflow once, when the machine enters
them. Its last step returns the event that picks the next state.

`ready_to_merge` waits for a person. `every(...)` runs `check_pull_request` every 5
minutes, and `on("pr_updated", run=...)` runs the same check when something sends
`pr_updated`. The check runs *in* the state: the machine does not leave or re-enter
it, so its entry hook does not run again. When the check returns an event, the
machine moves.

| State | What runs | Event that moves on |
| --- | --- | --- |
| `plan` | On entry: read the issue and download the base branch's files; an agent plans the change. | `planned` |
| `build` | On entry: an agent edits the code; a step pushes its edits to `factory/issue-<n>` as one commit and opens the pull request. | `pr_opened` |
| `review` | On entry: an agent reviews the diff; a step posts the verdict as a comment. | `approved` or `changes_requested` |
| `ready_to_merge` | On entry: label the pull request `factory: ready to merge`. Every 5 minutes, `check_pull_request` reads it. On exit, whichever way it leaves: remove the label. | `merged`, `closed`, or `changes_requested` when a person requests changes |
| `merged` | Final. Report who merged it and as which commit: the run's result. | none |
| `closed` | Final, no entry hook: the run ends with no result. | none |

The factory never merges: a person does, and `ready_to_merge` notices. A work order
(`WorkOrder` in `schema.py`) travels with every event and carries the issue, the
plan, the pull request, the reviews so far and what the next build must fix. All
states share one copy of the repository, the run's workspace.

### How it reaches GitHub

Only through the `github` connector (`github.py`), with a token the operator stores.
Nothing uses `gh` or a git login, so a run behaves the same on a laptop and on
Avalanche Cloud. The connector's client can call `api.github.com` only, so the code
moves through the Git Data API too:

- `plan` downloads the files of the base branch's head, blob by blob, into the
  workspace and commits them to a local git repository with no remote. That local
  repository only tracks what the build agent changes.
- `build` sends each changed file as a blob, then one tree and one commit, and moves
  the branch. It refuses to push when someone else pushed to the branch since the
  factory's last push, rather than overwrite their commit.
- A person's change request counts when it is their latest verdict and was given on
  the commit the factory last pushed. Its inline comments go to the next build.

A repository too large for one tree listing (about 100,000 files) is refused. Each
file is one API call to download, so a big repository uses much of the token's
hourly limit of 5,000 calls.

### Run it

The factory needs:

- A GitHub token, connected to the operator. Create a
  [fine-grained token](https://github.com/settings/personal-access-tokens/new) for
  the repositories the factory may work on, with read and write access to
  **Contents**, **Issues** and **Pull requests**. Then, with the operator running:

  ```bash
  uv run ava connect github    # paste the token at the prompt
  ```

- `claude` (or `CLAUDE_CODE_OAUTH_TOKEN`, or `ANTHROPIC_API_KEY`), for the agents.
- `git` on the operator's machine. It needs no login: it never talks to GitHub.

A run writes to GitHub for real: it pushes a branch, opens a pull request, comments
on it and labels it. It never merges. The build agent runs shell commands on the
operator's machine, in the run's workspace. Try it on a repository where that is safe.

```bash
uv run ava dev
```

Open the browser UI at the address the command prints, select `code_factory`, enter
the repository and issue, and click **Run**. Or start it from another terminal:

```bash
uv run ava run code_factory --input '{"repo": "acme/api", "issue": 42}'
uv run ava run list --flow code_factory
uv run ava run history RUN_ID                         # the transitions taken so far
uv run ava run result RUN_ID --entry N --reaction M   # one check in ready_to_merge
uv run ava result RUN_ID --wait                       # the merged pull request
```

To check now instead of at the next tick, send `pr_updated`. Nothing sends it
automatically yet; a GitHub webhook relay could:

```bash
uv run ava machine send code_factory pr_updated --key repo='"acme/api"' --key issue=42
```

`repo` and `issue` are the run's key: starting the same ticket again returns the
run that already exists. A run fails, and leaves the pull request open for a person,
when a build changes nothing, or when the AI review has sent the pull request back
more than `max_review_rounds` times (3 unless the input says otherwise). A
person's change requests in `ready_to_merge` always go back to `build` and do not
count toward that limit.

### Change the agents

The three agents are `draft_plan`, `implement_change` and `review_change` in
`flow.py`. Their instructions are the docstrings in `signature.py`. Each one runs on
Claude through `ava.runtimes.ClaudeAgent`; to use another model or runtime for one
of them, change its `runtime=` (see [Choose a runtime and model](#choose-a-runtime-and-model)).
The steps around them call the `github` connector's tools and run local `git`
commands, written out in each step. The only helper is `run` in `util.py`, which
starts a command.

### Test it

```bash
uv run pytest
```

The tests drive the whole machine in memory with `code_factory.test(...)`. The
agents are stubbed and the `github` connector is replaced by a fake that keeps a
small repository in memory, so they need no token and touch no network. Local
`git` runs for real in the run's workspace. A fake clock (`advance_time`) fires the ticks of `ready_to_merge`.

## Choose a runtime and model

An agent step runs on one of three runtimes. To change what one of the factory's
agents uses, edit its `runtime=` in `src/code_factory/flow.py` and set the credentials
that runtime needs.

To keep a key in a file, put it in `.env`, which Git ignores, and pass that file to
`uv run`. A plain `uv run ava dev` does not read `.env` for agent steps.

```bash
uv run --env-file .env ava dev
```

| Runtime | Install | Models | Credentials |
| --- | --- | --- | --- |
| `ava.runtimes.PredictRLM` | Included | Many providers, as `provider/model` | The provider's API key |
| `ava.runtimes.ClaudeAgent` | Included in this workspace | Claude only | A `claude` login, `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` |
| `ava.runtimes.OpenAIAgent` | `uv add 'avalanche-ai[openai]'` | OpenAI only | `OPENAI_API_KEY` |

### PredictRLM

The agent writes Python and runs it in a sandbox. Nothing extra needs installing.

```python
ava.runtimes.PredictRLM(lm="anthropic/claude-sonnet-5", sub_lm="anthropic/claude-haiku-4-5")
```

`lm` is the main model and `sub_lm` is a second, usually smaller model the agent can
ask for structured answers. Both take `provider/model` IDs, which follow the naming
in [LiteLLM's provider list](https://docs.litellm.ai/docs/providers). Look up model
IDs there, then check how the prefix is served.

These prefixes work as installed, because DSPy, the library PredictRLM calls models
with, talks to them directly:

| Prefix | Provider | Credential |
| --- | --- | --- |
| `openai/` | OpenAI | `OPENAI_API_KEY` |
| `anthropic/` | Anthropic | `ANTHROPIC_API_KEY` |
| `gemini/` | Google Gemini | `GEMINI_API_KEY` or `GOOGLE_API_KEY` |
| `moonshot/` | Moonshot AI (Kimi) | `MOONSHOT_API_KEY` |
| `xai/` | xAI | `XAI_API_KEY` |
| `groq/` | Groq | `GROQ_API_KEY` |
| `deepseek/` | DeepSeek | `DEEPSEEK_API_KEY` |
| `openrouter/` | OpenRouter | `OPENROUTER_API_KEY` |
| `ollama/` | Local Ollama server | None |

Every other prefix in LiteLLM's list, such as `bedrock/` or `vertex_ai/`, needs
LiteLLM itself, which this workspace leaves out on purpose. To use one, delete
`exclude-dependencies = ["litellm"]` from `pyproject.toml`, then run:

```bash
uv add 'dspy[litellm]'
```

### ClaudeAgent

Runs Claude through the Claude Agent SDK. `model` is a Claude model ID; leave it out
to let the Claude CLI choose. This workspace already installs it, through the
`claude` extra in `pyproject.toml`.

```python
ava.runtimes.ClaudeAgent(model="claude-haiku-5-5", builtin_tools=["Read", "Grep"])
```

The extra includes the Claude Code CLI. It signs in as it does in a terminal: with a
`claude` login, `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`, or
`ANTHROPIC_API_KEY`.

### OpenAIAgent

Runs OpenAI models through the OpenAI Agents SDK. `model` is an OpenAI model ID,
without a provider prefix; leave it out to use `OPENAI_DEFAULT_MODEL` or else the
SDK's default.

```bash
uv add 'avalanche-ai[openai]'
```

```python
ava.runtimes.OpenAIAgent(model="gpt-5.4-mini", max_turns=6)
```

It reads `OPENAI_API_KEY` from the environment, and `OPENAI_BASE_URL` when set.
