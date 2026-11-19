# Self-Serve Model Eval Sandbox

Can an open model do your team's real coding work? `pr-eval` takes pull requests your team already merged and asks Claude Code to solve each one with the models you select. It grades their changes and reports how many tasks each model solves and what each solved task costs.

The command-line tool and the local page are both called `pr-eval`. Status: v0. Claude Code is the only harness. MIT licensed.

Trials run in [Baseten Sandboxes](https://docs.baseten.co/sandboxes/overview): each attempt works in a machine of its own, where the agent has no network and can reach only the model provider.

Setting it up with a coding agent? Give it this repository's link and [SETUP.md](SETUP.md), a step-by-step guide with a check after each step.

## What you need

- Python 3.12 or later.
- The GitHub CLI, signed in: `gh auth login`.
- Three provider keys, as environment variables:

| Variable | For |
| --- | --- |
| `BASETEN_API_KEY` | the sandboxes attempts run in, open models on Baseten Model APIs, and the Kimi K3 judge |
| `ANTHROPIC_API_KEY`, or `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token` | Claude models, and the Claude Opus 5.5 judge (install `claude` too) |
| `OPENAI_API_KEY` | GPT models and the GPT-6.1 Sol judge |

The Baseten key has to be one that can create sandboxes: a personal key, or a team creator service account key. To keep a model-only key in `BASETEN_API_KEY`, put the other in `BASETEN_SANDBOX_API_KEY`. `BASETEN_TEAM_ID` pins the team the sandboxes go in: with it set, a key that can't reach that team is refused instead of running somewhere else. There is no other account to make, no CLI to install and no local Docker.

An attempt uses two sandboxes at once, one for the agent and one for grading, and the quick sample runs 20 attempts together. Baseten runs [10 sandboxes at once](https://docs.baseten.co/sandboxes/manage) for an organization until you ask for more. When the count is full, a new sandbox waits for one to finish, so set `--concurrency` to a quarter of your limit until it is raised.

Model calls and sandbox compute cost money. The quick sample costs about $12.

## Quickstart

Install and start the page:

```bash
git clone https://github.com/basetenlabs/self-serve-eval-sandbox.git && cd self-serve-eval-sandbox
python3.13 -m venv .venv && source .venv/bin/activate && pip install -e .
pr-eval serve
```

It opens http://127.0.0.1:8765, with a checklist of anything still missing. Then:

1. Pick the **Quick sample** (10 merged PRs from PostHog's Python codebase, about 35 minutes) or **Your pull requests**: paste links, or type a repository and pick from its merges.
2. Choose the models to compare (Claude Opus 5.5, DeepSeek V4.1 Flash 1017 and GLM-5.3 to start).
3. Press **Start run**. When it finishes, **Open report** shows solve rate, cost per solved task and time per task, with every attempt's diff, trace, test output and the judges' verdicts.

The first run builds the trial image on Baseten, which takes a few minutes once. Private repositories work through your `gh` login.

Go and Python repositories have default install and test commands. For anything else, open **Install and test commands** and say how, for example `npm ci` and `npx vitest run {test_files}`. The trial image has Go, Node and Python; add other toolchains in `docker/Dockerfile`.

## From a terminal

The page runs this same command:

```bash
pr-eval run your-org/your-repo --limit 10 --models claude-opus,deepseek-v4.1-flash,glm-5.3
pr-eval run                                         # the sample tasks
pr-eval run your-org/your-repo --pr 123 --pr 456    # exactly these PRs
pr-eval run https://github.com/o/a/pull/12 x/b#9    # or links, from any number of repositories
```

Stop with Ctrl-C and continue with `pr-eval run --resume jobs/<run>`. On a finished run, add `--attempts 3` for more attempts or `--models kimi-k3` to add a model. `pr-eval <command> --help` lists the options.

| Command | Does |
| --- | --- |
| `pr-eval serve` | the page: start runs, watch them, open their reports |
| `pr-eval run [owner/repo]` | find PRs, check them, run each model, grade and report |
| `pr-eval collect [owner/repo]` | only turn merged PRs into task folders in `tasks/` |
| `pr-eval report jobs/<run>` | rebuild a run's report |
| `pr-eval validate` | check task folders in the trial image without running a model |
| `pr-eval rejudge jobs/<run>` | grade a finished run again with the current judges |
| `pr-eval cleanup` | remove sandboxes a killed run on this machine left behind |
| `pr-eval build-image` | rebuild the trial image on Baseten |

## Knowledge work

The same tool also compares models on everyday written requests: a support reply, a sales follow-up, a meeting recap, a policy question, a contract deadline. `configs/knowledge_tasks.toml` holds ten such tasks for a fictional company, each with the documents it needs and a checklist. Each model answers every request once through its API, with no tools, and the judges check each answer against its checklist and the documents.

```bash
pr-eval serve --site knowledge                      # its own page: pick models, start, compare
pr-eval run --knowledge --models claude-opus,glm-5.3,deepseek-v4.1-flash
pr-eval run --knowledge --knowledge-tasks my_tasks.toml   # your own requests, in the same format
```

It needs only the model keys and the judges: no sandboxes, trial image or GitHub. Each site lists and starts only its own runs.

## Where your code goes

- The repository clone stays on your machine, in `data/repos/`, and each pull request's task (its code, merged diff and tests) in `tasks/`. A private repository's clone and tasks are deleted when its last run ends, or, if that run's process died, when `pr-eval serve` or `pr-eval run` next starts. The run's report and results stay; resuming collects the tasks again.
- Each attempt runs in a fresh sandbox on Baseten, in your key's team, starting from the repository as it was before the merge. Inside it, the agent and everything it starts run in a jail with no network: no GitHub, no package registries, no web tools. Its one way out is a relay beside it in the sandbox, which sends its calls to the model provider and nowhere else.
- The agent never holds a model key. It signs in with a placeholder, and the relay, a process it can't see or read, puts the key on each call. The relay ends, and the key with it, when the agent stops.
- When the agent stops, its sandbox is deleted. Only then do its diff and the PR's hidden tests go to a separate sandbox for grading. The agent never sees the answer.
- Code the agent reads goes to the model being tested (Baseten, Anthropic or OpenAI). Diffs go to the judges (Anthropic, OpenAI and Baseten). [Zero data retention](#zero-data-retention) says what each keeps.
- Reports are saved locally in `jobs/`; transcripts are deleted once an attempt is graded. Treat reports as sensitive: they hold each attempt's diff, its test output and the judges' reasons.
- Sandboxes are deleted after use, and delete themselves six hours after they were made whatever became of the run. If the process is killed, `pr-eval cleanup` removes what this machine's runs left. A team's sandboxes are shared, so pr-eval only ever deletes ones it labelled for a run on this machine.
- Setup commands are trusted: they run with network access, before the agent starts.
- Keys come only from the environment (or, for the Claude token, the macOS Keychain; see [SETUP.md](SETUP.md)), never from files.

## Zero data retention

pr-eval keeps nothing it doesn't need for the report, on your machine and on Baseten's hosted page alike.

- **Nothing sent is logged.** pr-eval logs no prompts, code, documents or answers. The model relay's log keeps status codes, timings and token counts.
- **No transcripts.** An attempt's prompt, the agent's log and its trace are deleted as soon as the attempt is graded. A run keeps its report: each attempt's diff or answer, test output, the judges' verdicts and reasons, tokens, cost and time. The hosted page gets reports only, never a transcript.
- **Nothing stored at OpenAI.** Every call to OpenAI sends `store: false`.
- **Baseten keeps nothing.** Open models, and the Kimi K3 judge, run on Baseten Model APIs, which keep no inputs or outputs.
- **Anthropic and OpenAI keep what your agreement with them says.** Their zero data retention is an agreement on your organization, and pr-eval can't see it from a key. With your own keys, Claude and GPT calls keep nothing only if your organization has zero data retention with that provider; pr-eval can't enforce it. The Claude Opus 5.5 and GPT-6.1 Sol judges read every answer, so this applies to a run of open models alone too.

Once your keys have zero data retention, name those providers in `PR_EVAL_ZDR_PROVIDERS` (`anthropic,openai`, or one of them) and the page says every provider keeps nothing; until then it names the ones that may keep data. To keep transcripts on your machine while debugging, run with `PR_EVAL_KEEP_TRANSCRIPTS=1`; the page says so while it's set. Runs from an earlier version keep their transcripts until you delete them (`jobs/<run>/trials/*/`, everything but `result.json`, `agent.patch`, `verifier.log` and `proxy.log`).

## How it works

1. **Collect.** Each merged PR becomes a task. The PR's text, or the issue it closes, is the request. The merged diff and the PR's tests are kept aside as the answer. Before any model runs, the PR's tests must fail without the change and pass with it, and the chair judge checks that the request says enough to pass them (the text is often written before the PR's final code); PRs that fail either check are left out. If the judge can't be reached, the task goes ahead on its tests alone. A test that can't import a name the request never gives makes the attempt not scored, not a model failure.
2. **Run.** Claude Code works on the request with the model under test. Its calls go through a small relay in the sandbox; for open models on Baseten, the relay also sets the same reasoning effort on every request.
3. **Grade.** The PR's hidden tests run against the agent's code. Then three LLM judges (Claude Opus 5.5, GPT-6.1 Sol and Kimi K3) each compare its diff with the merged one, and Kimi K3 writes the final verdict. Solved means the tests pass and the final verdict is a pass. If the chair can't answer, a unanimous panel decides.
4. **Report.** One HTML page per run, plus `report.json`.

## What the numbers mean

- **Solve rate**: solved attempts / valid attempts, with a 95% range. With a few dozen tasks, a few points' difference is noise.
- **Cost per solved task**: model spend / solved attempts, so a model that fails often pays for its failures. Judges and sandbox compute aren't included.
- **Invalid attempts**: setup, provider, test or judge errors. Reported, never counted as failures.
- A merge date after a model's training cutoff makes memorization less likely, not impossible.

## Models

`configs/models.toml` lists the models and their prices: `claude-opus`, `gpt-6.2-sol`, `gpt-6.2-astra`, `claude-sonnet`, `claude-haiku`, `glm-5.3`, `kimi-k3`, `kimi-k3.1-pro`, `muse-spark`, `deepseek-v4.1-flash` (DeepSeek V4.1 Flash 1017), `nemotron-3.5-super`. Claude models use the Anthropic API. GPT models use OpenAI Responses for tool calls through the same Claude Code harness. To add a model, copy an entry for its provider and set its model id and prices; `estimate_from` lists models whose past runs estimate a new one's cost and time until it has its own. The Fast variants (`glm-5.3-fast`, `deepseek-v4.1-flash-1017-fast`) are no longer offered: past runs with them keep their reports, and Run again picks the standard model.

## Development

```bash
python3 -m unittest discover -s tests     # no cloud, network or keys needed
cd web && npm run check                   # the page's type check and unit tests
```

The page and the report are a React app in `web/`, built into `eval_sandbox/app.html` and `eval_sandbox/report_template.html`, so running `pr-eval` needs no Node. To change them (Node 20.19, or 22.12 and later):

```bash
cd web
npm ci
npm run dev        # live reload at http://localhost:5173, against `pr-eval serve` on port 8765
npm run build      # rebuilds the two HTML files; commit them with the source change
```

`hosted/` deploys Baseten's hosted copy of the page. It depends on Blaxel's sign-in package, which isn't public, and you don't need it to run pr-eval.
