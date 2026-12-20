# SWE-drill Specification: Measuring and Comparing Coding Harnesses

**Version:** 0.1 (draft)

## 1. Purpose

**SWE-drill measures and compares how well coding harnesses do specific kinds of
coding work.** A harness is anything that takes a task's instruction and changes
a repository. Each kind of work is a lane: a set of benchmark tasks and the way
they are graded. SWE-drill runs the same tasks under several arms, grades every
result the same way, and ranks the arms on each lane.

This document states what SWE-drill does that a user, or a program reading its
results, can observe: its commands and their output, `swe-drill.toml`, what each
agent is given and may reach, how a trial is graded, and what it records.

Ranking plain Claude Code against two harnesses that review its change, each
run three times, prints output like this:

```
$ swe-drill leaderboard --lane rebench
arm          runs  resolved rate  pass@k
peer-review     3         66% ±7  78% @3
self-review     3         62% ±7  74% @3
claude-code     3         58% ±8  70% @3
```

## 2. Dependencies

| Dependency | Version | Needed for |
|---|---|---|
| Harbor | 0.26.0, exactly | Runs each task in a sandbox, runs each arm's agent in it, and grades the result with the task's own verifier. SWE-drill's agents and verifiers subclass Harbor's classes, so upgrading Harbor is a change of its own, and it is taken only when `uv run pytest`, a `rebench` check and an `atlas-rf` check, both on Modal, pass on the new version, and each check gives the reward it gave on the old one. |
| Docker | Docker Desktop 4.86.0 or later on macOS. On Linux and Windows, a Docker engine whose kernel has `CONFIG_NFT_FIB_INET`. | The sandboxes, with `environment = "docker"` in `swe-drill.toml`. Without `CONFIG_NFT_FIB_INET`, Harbor refuses every task, because the agent phase has no network. |
| Modal | 1.6.0 or later, which Harbor's own `modal` extra requires at the Harbor version above, and the account Harbor's `modal` environment uses. `uv sync --extra modal` installs its client into SWE-drill's environment, through that extra. A plain `uv sync` leaves it out. | The sandboxes, when `environment` is `modal`. |
| SWE-rebench | `ibragim-badertdinov/swe-rebench-07-2026` from Harbor Hub, as `harbor download` writes it | The `rebench` lane's tasks. |
| SWE Atlas | `scale-ai/swe-atlas-rf` from Harbor Hub, as `harbor download` writes it | The `atlas-rf` lane's tasks. |
| SlopCodeBench | `gabeorlanski/slopcodebench` from Harbor Hub at revision 4, as `harbor download gabeorlanski/slopcodebench@4` writes it | The `slopcodebench` lane's tasks. |
| Python | 3.12 | SWE-drill itself, whose agents and verifier Harbor imports. |
| `uv` | any | Installs SWE-drill and Harbor. |
| Azure CLI | any, signed in with `az login` | `scripts/azure-run.sh`, which runs one `swe-drill run` on an Azure VM's Docker and deletes the VM once its results are kept. |
| Azure Blob Storage | a container named by `SWE_DRILL_RUNS_URL`, in the environment or `.env`, that the signed-in user may write to | Keeping runs off any one machine. A VM uploads its `results/` and `checks/` there, at their paths under the checkout, and `scripts/results.sh down <mirror>` downloads what `swe-drill leaderboard` reads, which then runs in `<mirror>`. |
| `azcopy` | 10 | `scripts/results.sh`, and the VMs' uploads. |

A Docker engine's kernel has the option when this prints `CONFIG_NFT_FIB_INET=y`
or `CONFIG_NFT_FIB_INET=m`:

```bash
docker run --rm alpine:3.19 sh -c 'zcat /proc/config.gz | grep NFT_FIB_INET'
```

## 3. A trial

### Terminology

| Term | Meaning |
|---|---|
| **Task** | One benchmark task: a repository in a sandbox image, an instruction, and hidden tests. |
| **Lane** | A set of tasks that SWE-drill runs and reports as one, such as `rebench`. |
| **Harness** | What is being measured: a coding agent, with whatever plugins and settings it runs with. |
| **Agent** | The Harbor agent class an arm runs on: one of Harbor's own, with SWE-drill's mixin applied. |
| **Arm** | An agent and what it runs with: a model, and kwargs such as a version and a reasoning effort. |
| **Trial** | Harbor's unit of work: one attempt at one task by one arm, in a fresh sandbox. |
| **Base** | The commit the workspace's `HEAD` names when the trial starts. |
| **Starting tree** | What the workspace holds when the trial starts: the base, with every change the image left uncommitted, staged or not, and every untracked file git does not ignore. |

### What a trial does

Every arm runs on a Harbor agent class with `swe_drill.agents.Adapter`
applied before it, such as `swe_drill.agents.copilot_cli:CopilotCli`. Harbor
runs it once per trial, in two phases. The setup phase has network access. The agent phase reaches only
the hosts the agent class lists in `ALLOWED_HOSTS`, and those its task lists in
`[agent] allowed_hosts`.

In the setup phase, SWE-drill:

1. **finds the workspace, and records the base and the starting tree.** The
   workspace is the directory the sandbox starts in, which is the image's
   `WORKDIR`, such as `/gleam`. It must be the top level of a git repository,
   or the trial fails naming it. An empty workspace becomes a repository at an
   empty first commit, which is the base. Recording leaves the index, `HEAD`,
   the refs and `git status` as the image left them.
2. **lets the agent install itself**, as its Harbor class does.

In the agent phase, SWE-drill:

3. **runs the agent** on the task's instruction, as its Harbor class does. Every
   command the agent runs carries `SWE_DRILL_START_TOKEN`, set to a new token;
4. **stops every process carrying that token**, however the run ended;
5. **captures the patch**, the whole change from the starting tree;
6. **writes the trial record**, `suss.json`.

A task of several steps runs the agent phase once per step, in the same
sandbox, and each step's record and patch are in the trial's
`steps/<step>/agent/`. Each step after the first starts by committing what the
workspace holds. Its `model.patch` is still the whole change from the trial's
starting tree, and its `step.patch` is that step's own change, from that
commit.

On `rebench` and `atlas-rf`, the trial's result comes from Harbor's separate
verifier, a fresh sandbox Harbor starts in the same agent job once the agent's
sandbox has stopped. On `slopcodebench`, each step is graded in the agent's
sandbox once its agent phase ends.

### Capturing the patch

The patch is a binary git diff from the starting tree to every file in the
workspace that git does not ignore, written to `/logs/agent/model.patch` and copied to
`/logs/artifacts/model.patch`. It holds the whole change the agent made,
whether it committed it or not, and none of the changes the image already had,
and it applies in the verifier's sandbox, which starts from the same image. A
file of the starting tree that the agent made git ignore, but
left in place, stays out of the patch. The copy in `/logs/artifacts/` is the one
Harbor carries to a verifier in a sandbox of its own, and SWE-drill writes it however
the run ends.

### Grading

On `rebench` and `atlas-rf`, Harbor grades each trial in its separate
verifier: a fresh sandbox built from the task's own `Dockerfile`, which it
starts in the same agent job once the agent's sandbox has stopped. That sandbox
holds nothing of the agent's but `/logs/artifacts/`. SWE-drill's verifier applies the `model.patch` there
in the workspace, found as the trial found it, puts every test file back as the
image held it, and runs the task's own `test.sh` there, unchanged. That reward
is the trial's result. On `rebench` the agent job passes
`--verifier swe_drill.replay:ReplayVerifier`. On `atlas-rf` it passes
`--verifier swe_drill.judge:JudgedVerifier`, which grades the same way and then
runs the task's rubric judge on the host, as its lane describes. On
`slopcodebench` it passes no verifier, and each step's own `test.sh` grades the
step in the agent's sandbox, as its lane describes.

Applying the patch changes the working tree alone, so `test.sh` finds the
change uncommitted, with `HEAD` at the base. All of the patch applies or none
of it does.

On `rebench` and `atlas-rf`, a harness cannot change its result by changing the
sandbox it worked in, because the grading happens in another.

The verifier reads the sandbox's starting tree before applying the patch. After
applying it, it restores from that tree each test file the patch edited,
deleted or renamed, and removes each test file the patch added. So `test.sh`
grades every test file as the image held it, whatever the harness did to it.

A path is a test file when one of its words is `test`, `tests`, `testdata` or
`mdtest`, or its file name ends in `.spec.` followed by `js`, `jsx`, `ts`, `tsx`,
`mjs`, `cjs`, `mts` or `cts`. A path's words are its runs of letters, each split
before a capital that starts a lowercase word, compared ignoring case:

| Path | Test file |
|---|---|
| `core/src/test/java/io/kestra/core/utils/LogsTest.java` | yes, by `test` |
| `pkg/lines_test.go` | yes, by `test` |
| `packages/api/src/agents/tools.spec.ts` | yes, by its name |
| `internal/spec/spec.go` | no |
| `server/handler/GetTimeSeriesLatestHandler.java` | no: `Latest` is one word |

The rule reads the path alone, so a test inside a source file, such as a Rust
`mod tests`, is graded as the patch left it.

The verifier writes `replay.json` in the trial's `verifier/`. It runs no test,
and fails the trial with `ReplayError`, when the sandbox holds no
`/logs/artifacts/model.patch`, or one whose bytes differ from the agent trial's
`agent/model.patch`, and writes:

```json
{ "patch": null }
```

An empty patch it grades as the agent's unchanged workspace, and writes the
same. It fails the trial with no test run when git cannot read the starting
tree, list what changed from it, or put a test file back.

Otherwise it writes the patch's path, its size and sha256, as `patch_bytes`
and `sha256`, the exit code of applying it, as `apply_rc`, what applying it
printed, as `apply_out`, and the test files it put back, as `tests_reset`.
Both lists are empty when the patch changed no test file:

```json
"tests_reset": {
  "restored": ["tests/features/migrations/Migrator.sqlite.test.ts"],
  "removed": []
}
```

A task can have Harbor fill a variable from Harbor's own environment, in its
`[verifier.env]` or `[environment.env]`. No lane's copies do:

```toml
[verifier.env]
GRADER_KEY = "${GRADER_KEY}"
```

SWE-drill runs the agent job's Harbor with each variable the lane's tasks name this
way in `[verifier.env]` alone that the `.env` beside `swe-drill.toml` sets, with its
value there. It never passes one as an argument. No job's
Harbor takes these variables from swe_drill's own environment. So a variable `.env`
leaves out or leaves empty takes the task's default, and the agent phase gets one only when the arm's agent class gives it to its commands.
`harbor run` loads a `.env.local` in the directory it runs in, so `swe-drill run`
refuses a run when one is beside `swe-drill.toml`.

### The trial record

SWE-drill writes these files to `/logs/agent/` in the sandbox. Harbor keeps that
directory as `agent/` in the trial's directory under `results/`, and the copy of
`model.patch` in `/logs/artifacts/` as `artifacts/logs/artifacts/model.patch`.
The agent's own files go there too, such as Copilot CLI's stream,
`copilot-cli.jsonl`, and Harbor's `trajectory.json`.

| File | Holds |
|---|---|
| `suss.json` | the trial record, below |
| `model.patch` | the patch, the whole change from the starting tree |
| `step.patch` | on each step of a task after the first, that step's own change |

```json
{
  "arm": "copilot-gpt",
  "agent": { "class": "swe_drill.agents.copilot_cli:CopilotCli", "name": "copilot-cli", "version": "1.0.105" },
  "model": "gpt-6.1-sol",
  "kwargs": { "version": "1.0.105", "reasoning_effort": "high" },
  "grader": { "dataset": "swe-rebench-07-2026" },
  "base": "5568b2e0a686cc4d838bddc095b831379143e61b",
  "status": "ok",
  "run_seconds": 1290.4,
  "patch_bytes": 4182,
  "usage": { "ai_credits": 18.4395, "reported_models": ["gpt-6.1-sol"], "reported_efforts": ["high"] }
}
```

- `agent` names the arm's agent class, Harbor's name for it, and the version
  the installed agent reports, which `kwargs` may ask for and not get. `model`
  and `kwargs` are what the arm passed Harbor.
- `grader` names the dataset the trial's task came from. SWE-drill fails a trial on
  a lane with no dataset before its sandbox starts.
- On `atlas-rf`, `grader` also holds the model its rubric judge calls, from
  `[lanes.atlas-rf.judge]`:

    ```json
  { "grader": { "dataset": "swe-atlas-rf", "judge_model": "gemini-4-argon" } }
  ```
- On `slopcodebench`, `grader` also holds the digest of the dataset revision the
  lane is built from, and the version of `scb-check` its scores come from:

  ```json
  { "grader": { "dataset": "slopcodebench", "digest": "sha256:aec29354c19d3e762640ab6d7d3c63ba8fcf4895e98a5756aecb9157b5bb4ae0", "scb_check": "0.1.3" } }
  ```
- `base` is the commit. `model.patch` applies to the starting tree, which is
  the base only when the image left no change in the workspace.
- `step`, on each step of a task after the first, holds the commit the step
  started from, as `base`, and the size of `step.patch`, as `patch_bytes`.
- `status` is `ok`, `harness-failed` or `timed-out`, or for
  `CopilotCliSquiz` also `review-stopped` or `review-timed-out`. A trial runs
  until its task's agent timeout, and is `timed-out` when Harbor stops it
  there. It is `harness-failed` when the agent raises, as Harbor's agents do
  when their coding agent exits non-zero. A `CopilotCliSquiz` trial is
  `review-timed-out` when Harbor stops it there after Copilot CLI's first run
  has exited, while squiz's review or a fix is still running, and
  `review-stopped` when squiz's review fails. Whatever the status, SWE-drill stops the
  agent's processes, then captures the patch and writes the record, and the
  verifier grades it.
- `squiz`, in a `CopilotCliSquiz` trial alone, says which squiz ran, whether
  Copilot CLI ran with `--experimental`, whether squiz loaded, and the exit
  status of each `squiz review` in order, the last of which says how its
  episode ended:

  ```json
  {
    "squiz": {
      "version": "0.3.3",
      "copilot_experimental": true,
      "loaded": true,
      "review_exits": [2, 0]
    }
  }
  ```

  `loaded` is whether squiz recorded a base for its review.
- A trial whose patch cannot be written fails with the capture's error, and is
  not graded, whatever the agent did.
- `usage` is what the agent reports it spent, or `null` for an agent whose
  reports SWE-drill does not read.

## 4. Agents

An arm names its agent class in `swe-drill.toml` as `module:Class`. SWE-drill
runs only a class that applies `swe_drill.agents.Adapter` before a Harbor agent
class, since only such a class leaves the patch its trial is graded by. Harbor's
own agent then does everything else: it installs the coding agent, runs it,
parses its output into `trajectory.json`, and records its tokens in
`result.json`.

### The mixin

`Adapter` adds to a Harbor agent class what a trial needs:

- The patch is taken against the repository as it was before the agent
  installed.
- When the run ends, every process in the sandbox whose environment carries
  the agent phase's `SWE_DRILL_START_TOKEN` is killed, whatever session or
  process group it moved to.
- No patch holds the workspace paths that hold the agent's own state. At the
  end of every run, once the agent has kept what it needs of them in its logs,
  they are removed, so no graded snapshot or later step of the task holds them
  either. A run whose agent cannot keep them leaves them in place, and is
  `harness-failed`. A run that finds one of them already
  there is `harness-failed`, with the agent never started, and leaves it as it
  was.
- The patch is captured and `suss.json` written however the run ends.
- It takes `arm`, `lane` and `drill_config` as `--ak`, and reads the arm's
  settings and the `.env` from that `swe-drill.toml` when Harbor constructs it,
  so a bad config fails before a sandbox starts.
- It gives the agent nothing from Harbor's own environment, so no variable of
  the machine running SWE-drill sets one of the agent's flags.

A class names, as class attributes, the hosts its agent phase reaches in
`ALLOWED_HOSTS`, the arm kwargs it takes in `KWARGS`, those it needs in
`REQUIRED_KWARGS`, whether it needs a model in `REQUIRES_MODEL`, and the
workspace paths that hold its own state in `OWNED_PATHS`.

### Agents in this repository

| Agent | Model and kwargs | Hosts | Credential |
|---|---|---|---|
| `swe_drill.agents.copilot_cli:CopilotCli` | a Copilot model, by the name Copilot CLI's `--model` takes, required; `version`, an exact version, required; `reasoning_effort`; `fusion_tier`, one of `standard`, `high` and `max`, with model `fusion` only | `api.github.com`, `api.enterprise.githubcopilot.com` | `COPILOT_GITHUB_TOKEN` |
| `swe_drill.agents.hve:CopilotCliHve` | as `CopilotCli`, and `hve_core_commit`, a full 40-digit commit, required | as `CopilotCli` | as `CopilotCli` |
| `swe_drill.agents.squiz:CopilotCliSquiz` | as `CopilotCli`, and `squiz_version`, an exact version no earlier than `0.3.3`, required; `reviewer_model`, a Copilot model; `reviewer_effort`, one of `off`, `minimal`, `low`, `medium`, `high`, `xhigh` and `max` | as `CopilotCli` | as `CopilotCli` |
| `swe_drill.agents.claude_code:ClaudeCode` | an Anthropic model, by the name Claude Code's `--model` takes, such as `claude-sonnet-5-5`, required; `version`, required; `reasoning_effort` | `api.anthropic.com` | `CLAUDE_CODE_OAUTH_TOKEN`, the token `claude setup-token` makes, on the owner's Claude subscription |
| `swe_drill.agents.pi:Pi` | a Copilot model, by the name Copilot's API takes, such as `gpt-6.1-sol`, required; `version`, an exact version, required; `reasoning_effort` | `api.enterprise.githubcopilot.com` | `COPILOT_GITHUB_TOKEN`, on the owner's Copilot license |

An agent's commands in the agent phase get its credential from the `.env`
beside `swe-drill.toml`, and no other: none from Harbor's environment, never
`GH_TOKEN` or `GITHUB_TOKEN` for a Copilot CLI or Pi agent, and never
`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_BASE_URL` for Claude
Code. An arm fails before a sandbox starts when `.env` does not set its
credential, or when its model names a provider, as `anthropic/<model>` does.

Each agent runs the task's instruction as one prompt, on the arm's model and
effort, with every permission granted and without its web tools, since the
agent phase's network is an allowlist. Copilot CLI also runs without its
built-in MCP servers, never asks the user, updates itself or sends telemetry,
and removes its token from the environment of every shell and MCP server it
starts, so the agent's commands never have it. Pi removes its token from
the shells it starts in the same way. With model `fusion`, Copilot
picks the model and effort for each task, `fusion_tier` sets its tier, and
Copilot CLI refuses `reasoning_effort`.

### `CopilotCliHve`

`CopilotCli` as Microsoft's hve-core RPI Agent, from hve-core at
`hve_core_commit`.

- Its install fails when that commit has no plugin, or its RPI Agent has no
  "Full Auto" handoff prompt.
- The agent's prompt is the Full Auto prompt, a blank line, then the
  instruction. `model` and `reasoning_effort` apply to the RPI Agent, and its
  subagents' own files name theirs.
- RPI keeps its state in the workspace's `.copilot-tracking/`, which is kept in
  the trial's logs as `/logs/agent/copilot-tracking/` as it is written, and is
  never in the patch. Each step of a task keeps its own, and starts without the
  step before's.
- The trial is `harness-failed`, with Copilot CLI never started, when the
  workspace already has `.copilot-tracking`, or its own ignore rules would put
  it in the patch.

### `CopilotCliSquiz`

`CopilotCli` with squiz reviewing its change in squiz's local venue, Copilot CLI
as the reviewer, and the agent's own session answering each review. The
reviewer runs on `reviewer_model` and `reviewer_effort` where the arm names
them, and otherwise on Copilot's default model and squiz's default effort.
Squiz's install leaves the task's own `node` unchanged, and fails when the
installed squiz names another version.

A trial runs like this:

1. The trial is `harness-failed`, with Copilot CLI never started, when the
   workspace already has `.squiz.json` or `.squiz/`, or its own ignore rules
   would put either in the patch. Neither is ever in the patch.
2. The agent runs. The trial is `harness-failed` when squiz recorded no base
   for its review.
3. Squiz reviews the change. When the review closes, the trial is `ok`. When
   threads are open, the agent's session is resumed with the review, and squiz
   reviews again. A review that runs out of time while its round goes on runs
   again. A review that fails makes the trial `review-stopped`, and a fix that
   fails, or any other outcome, `harness-failed`.
4. Squiz's round cap ends the loop, and Harbor's agent timeout bounds it.

Each review's output is kept as `/logs/agent/squiz-loop/<n>.review.txt`, what
it printed to stderr as `<n>.review.err`, and each fix's stream as
`<n>.fixer.jsonl`. Once the loop ends, squiz's own state,
less its objects, is kept under `/logs/agent/squiz/`, and its settings as
`/logs/agent/squiz.json`. Each step of a task reviews that step's change, in an
episode of its own. The reviewer signs in
with the arm's `COPILOT_GITHUB_TOKEN` alone, from a file only the agent's user
can read, which is removed before the patch is captured.

### Usage

The Copilot CLI agents record Copilot CLI's usage from its stream: in `suss.json`'s
`usage`, and in Harbor's `agent_result.metadata` for the trial. `ai_credits`
is the AI credits Copilot CLI reported for the session. `reported_models` are
the models it called, and `reported_efforts` the efforts it reported, so a run
on a model or effort other than the one asked for shows there. Where Copilot
CLI wrote `/logs/agent/copilot-usage.json`, Harbor takes `agent_result`'s token counts and
`cost_usd` from it, and adds it to `metadata` as `copilot_usage`. Where neither
that file nor Harbor's parse of the stream gave token counts, `agent_result`
takes the last usage checkpoint's input, cache-read and output tokens.

`CopilotCliSquiz`'s `ai_credits` are the whole run's: the agent's, each
reviewer session's, and the fixes'. Where any part reported no credits, as a
run stopped before its first checkpoint does, that part's `ai_credits` and the
trial's are `null`. `usage.squiz` breaks them out, with `turns` the number of
fixes, and `reported_models` stays the coding agent's:

```json
{
  "usage": {
    "ai_credits": 25.9395,
    "reported_models": ["gpt-6.1-sol"],
    "reported_efforts": ["high"],
    "squiz": {
      "reviewer": { "ai_credits": 4.5, "reported_models": ["gpt-6-astra"], "sessions": 2 },
      "fixer": { "ai_credits": 3.0, "reported_models": ["gpt-6.1-sol"], "turns": 1 }
    }
  }
}
```

## 5. Lanes

SWE-drill has three lanes, `rebench`, `atlas-rf` and `slopcodebench`. A lane
is a set of benchmark tasks, how each trial of them is graded, and how
`swe-drill leaderboard` ranks the arms on it. Each lane is measured on its own,
and nothing compares one lane with another.

A `rebench` or `atlas-rf` task gives the agent a repository at the commit
before a real change, and an instruction about that change. The task's verifier
grades it, a trial resolves when its reward is 1, and the leaderboard ranks the
arms by the share of trials that resolve.

Each lane is a directory of copies of its tasks, built from the download that
its key in `swe-drill.toml` names. Each task's image is built from the `Dockerfile`
in its `environment/`, and the build downloads from the network. The agent
works in the image's `WORKDIR`. Each `rebench` and `atlas-rf` copy's
`task.toml` adds `[verifier] environment_mode = "separate"`, and every trial is
graded in a sandbox of its own.

### `rebench`

108 of the 111 tasks of SWE-rebench's July 2026 snapshot, from 64 repositories
in Go (21), Java (18), Python (20), Rust (25) and TypeScript (24). It leaves out
`langchain4j__langchain4j-5315`, `langchain4j__langchain4j-5367` and
`openrewrite__rewrite-7784`, whose builds need Maven or Gradle artifacts that no
longer exist, so no fix can pass their tests. A download that lacks any of the
three still builds the lane. The tasks are made from pull requests merged
between 15 May and 15 June 2026. Each instruction is the issue the pull request
closed, and an `Interface` section naming any interface it adds.

The verifier runs the task's hidden tests. A trial resolves when the tests the
real change made pass now pass, and the tests that passed before still pass.
On an image with no `python3`, a copy's `tests/test.sh` installs one through
apt before it parses the test log. Only where apt fails does it run the task's
own parser through `uv`, which downloads a Python from GitHub.

Harbor's `oracle` agent leaves no patch for the separate verifier to apply, so
an oracle check of the lane runs on the download, whose verifier shares the
agent's sandbox:

```bash
harbor run -p swe-rebench-07-2026 -e modal -a oracle
```

A task whose `[verifier]` sets another `environment_mode` or an `environment` of
its own, whose `test.sh` the lane cannot change as above, or whose `tests`
directory is a link, is refused.

### `atlas-rf`

All 70 tasks of SWE Atlas's Refactoring set, `scale-ai/swe-atlas-rf`. Each
instruction asks for a refactoring of a real repository, names the interfaces it
must leave behind, and says the test files are already changed. Every task names
16 CPUs and 16384 MiB, an agent timeout of 3600 seconds and a verifier timeout
of 7200.

A trial's reward is 1 when the regression tests the refactoring must keep
passing pass, and an LLM judge passes every must-have item of the task's rubric
that it gives a verdict on. `verifier/reward.json` holds it with its parts:

```json
{ "reward": 0.0, "tests_reward": 1.0, "must_have_pass": false, "rubrics_agg_score": 0.6, "overall_pass": false }
```

The tests and the judge run in different places:

1. **The tests, in the verifier's sandbox.** The copy's `tests/test.sh` is the
   task's, less the line that runs the judge. It captures the change into
   `verifier/agent.patch`, runs the tests, and writes
   `verifier/tests_reward.txt`.
2. **The judge, on the host.** The agent job grades with
   `--verifier swe_drill.judge:JudgedVerifier`, which grades as
   `ReplayVerifier` does, then runs the copy's `tests/evaluate_rubrics.py` in a
   process of its own, on the agent's `model.patch`, or on
   `verifier/agent.patch` where the agent left none. It runs in a directory of
   the trial's that no sandbox mounts. A patch or `tests_reward.txt` that is a
   link counts as missing. The process's environment is `PATH` and these, and
   nothing else:

   | Variable | Value |
   |---|---|
   | `EVAL_API_KEY` | `COPILOT_GITHUB_TOKEN` from the `.env` beside `swe-drill.toml` |
   | `EVAL_BASE_URL` | `https://api.enterprise.githubcopilot.com` |
   | `EVAL_MODEL` | `model` in `[lanes.atlas-rf.judge]` |

   `JudgedVerifier` then writes `reward.json` and `reward.txt` from
   `tests_reward.txt` and `rubrics_results.json`, as the task's `test.sh` does,
   and returns that reward to Harbor. A file that is missing or unreadable, or
   a value that is not a finite number, counts as a failure. `verifier/` then
   holds this grade's files and none from an earlier one. The judge's output is
   in `verifier/judge.log`, and Harbor's verifier timeout covers it.

The judge's verdicts are in `verifier/rubrics_results.json`. An item the judge
gave no verdict on, as when every call to its model failed, is
`"evaluable": false` there and counts neither way, so a judge that reaches no
model leaves `must_have_pass` false and the reward 0.

Each copy's `[verifier.env]` leaves out the task's judge key, endpoint and
model, so the verifier's sandbox takes nothing from Harbor's environment. Its
`tests/evaluate_rubrics.py` sends the `Copilot-Integration-Id` header that
Copilot's API requires, and is otherwise the task's.

Harbor's Docker environment starts a task's image with its own command and
keeps the image's entrypoint. Where the entrypoint is `/bin/bash`, which would
read that command as a script and exit before the agent starts, the copy adds an
`environment/docker-compose.yaml` that clears it. On Modal, a task with that
file runs under Docker in Docker.

A task whose `[verifier]` sets another `environment_mode` or an `environment` of
its own, whose `task.toml`, `test.sh` or `evaluate_rubrics.py` the lane cannot
change as above, or whose `tests` directory is a link, is refused. So is a task
whose entrypoint the lane clears, where its `environment` directory is missing
or a link, or already holds a `docker-compose.yaml`.

### `slopcodebench`

All 36 problems of SlopCodeBench, `gabeorlanski/slopcodebench` at revision 4.
Each problem is a task of 3 to 8 steps, its checkpoints, 196 in all. Each
step's instruction adds requirements to the code the agent wrote in the steps
before, in `/app`, which starts empty. Every task names 1 CPU and 2048 MiB, an
agent timeout of 7200 seconds and a verifier timeout of 3600 for each step. A
step whose verifier gives no `core_pass_rate` or `strict_pass_rate` ends the
task.

Each step is graded in the agent's sandbox once the step's agent has finished,
with whatever the agent installed there. The step's own `test.sh` runs that
step's tests and every earlier step's, then measures the code with the
`scb-check` the image installs.
`verifier/reward.json` holds the step's scores:

```json
{ "core_pass_rate": 1.0, "isolated_pass_rate": 0.92, "strict_pass_rate": 0.75, "verbosity": 0.12, "erosion": 0.31, "verbosity_increased": 0.0, "erosion_increased": 0.0, "step_has_prior": 0.0 }
```

`verbosity_increased` and `erosion_increased` are 1 where the score rose from
the step before, and `step_has_prior` is 1 in every step after the first.

A task revision 4 does not have, or whose checkpoints are not that revision's,
is refused. So is one whose `[verifier]` or any step's sets a verifier mode or
environment, or whose image installs `scb-check` other than once, at 0.1.3.

### Network


In the agent phase, a trial reaches the hosts in its agent class's
`ALLOWED_HOSTS` and the hosts in its own task's `[agent] allowed_hosts`, and no
other host. A
`rebench` task names no hosts of its own, so its trials reach the agent's
alone.

SWE-drill passes each host in the agent class's `ALLOWED_HOSTS` to Harbor as
`--allow-agent-host`, and nothing else. Harbor adds them, trial by trial, to the
hosts of that trial's own task. A host that one task names stays closed to
every other task's trials in the same job, and a host the agent and the task
both name is opened once. A task allowing `pypi.org`
and `clickhouse.com`, under an agent allowing `api.anthropic.com` and
`pypi.org`, has an agent phase that reaches `pypi.org`, `clickhouse.com` and
`api.anthropic.com`.

Harbor ignores `--allow-agent-host` when the agent's network is public, which
it is when a task's `[agent]` sets no `network_mode` and the task gives the
network to the whole trial, with `[environment] network_mode = "public"` or with
`allow_internet = true`. Every task of every lane does. So the copy's
`task.toml` adds `[agent] network_mode = "no-network"` where `[agent]` sets no
`network_mode`. A `slopcodebench` copy adds `network_mode = "allowlist"` with
`allowed_hosts` of `pypi.org` and `files.pythonhosted.org` instead, and one whose
`[agent]` sets its network itself is refused. A `task.toml` whose `[agent]` sets `no-network` or `allowlist`
is copied unchanged. One whose `[agent]` sets any
other `network_mode`, or sets `allowed_hosts` with no `network_mode`, is
refused. The verifier keeps the task's own network, which a `rebench` copy uses
to install Python through apt on an image that has none. An `atlas-rf` task's
verifier has a public network, through which its `test.sh` installs `openai`
from PyPI on an image that lacks it.

## 6. Commands

### `swe-drill run`

```bash
swe-drill run <arm> <lane>... [--check] [-- <harbor args>]
swe-drill run copilot-gpt rebench
```

A run this specification refuses exits with an error naming what it refuses,
before it builds any lane or runs any job, under `DRY_RUN=1` and `--check` as
in a normal run.

It reads the arm from `swe-drill.toml` in the current directory. For each lane, it
builds `lanes/<lane>/`, a directory of copies of the lane's task directories
from the directory its key names: `swe_rebench` for `rebench`,
`swe_atlas_rf` for `atlas-rf`, and `swe_slopcodebench` for `slopcodebench`. Each copy has
the changes its lane describes. A build removes what an
earlier build of the lane left. Harbor builds each task's image from its
`Dockerfile` when its trial starts.

Then, K times, it runs an agent job, which grades its own trials:

```bash
<env>/bin/harbor run -p lanes/rebench -e docker -n 16 -k 1 \
  -a swe_drill.agents.copilot_cli:CopilotCli -m gpt-6.1-sol \
  --ak version=1.0.105 --ak reasoning_effort=high \
  --ak arm=copilot-gpt --ak drill_config=swe-drill.toml --ak lane=rebench \
  --allow-agent-host api.github.com --allow-agent-host api.enterprise.githubcopilot.com \
  --verifier swe_drill.replay:ReplayVerifier \
  --jobs-dir results/rebench/copilot-gpt --job-name <stamp>-1
```

On `atlas-rf` it grades with the judged verifier, which reads the arm's
settings as the agent does:

```bash
<env>/bin/harbor run -p lanes/atlas-rf -e docker -n 16 -k 1 \
  -a swe_drill.agents.copilot_cli:CopilotCli -m gpt-6.1-sol \
  --ak version=1.0.105 --ak reasoning_effort=high \
  --ak arm=copilot-gpt --ak drill_config=swe-drill.toml --ak lane=atlas-rf \
  --allow-agent-host api.github.com --allow-agent-host api.enterprise.githubcopilot.com \
  --verifier swe_drill.judge:JudgedVerifier --verifier-kwarg drill_config=swe-drill.toml \
  --verifier-kwarg arm=copilot-gpt --verifier-kwarg lane=atlas-rf \
  --jobs-dir results/atlas-rf/copilot-gpt --job-name <stamp>-1
```

On `slopcodebench` it names no verifier:

```bash
<env>/bin/harbor run -p lanes/slopcodebench -e docker -n 16 -k 1 \
  -a swe_drill.agents.copilot_cli:CopilotCli -m gpt-6.1-sol \
  --ak version=1.0.105 --ak reasoning_effort=high \
  --ak arm=copilot-gpt --ak drill_config=swe-drill.toml --ak lane=slopcodebench \
  --allow-agent-host api.github.com --allow-agent-host api.enterprise.githubcopilot.com \
  --jobs-dir results/slopcodebench/copilot-gpt --job-name <stamp>-1
```

`<stamp>` is the time `swe-drill run` started, in UTC, as `20261031T142500Z`. Every
job of the run shares it, and `-1` to `-K` tell its agent jobs apart. `<env>`
is the Python environment SWE-drill is installed in, as an absolute path, and
never a `harbor` found elsewhere on `PATH`.

When a task in the lane has Harbor fill a variable from Harbor's environment,
every job of the lane takes `-y`, right after `run`, which lets its tasks load
those variables without asking. `-y` also agrees, without asking, to share an
uploaded job with an organization you are not a member of.

A run of `atlas-rf` is refused when `swe-drill.toml` sets no `model`
in `[lanes.atlas-rf.judge]`, or `.env` sets no `COPILOT_GITHUB_TOKEN`. A token
set to an empty value counts as missing:

```
$ swe-drill run copilot-gpt atlas-rf
error: /home/me/evals/swe-drill.toml: no model in [lanes.atlas-rf.judge], which
names the model atlas-rf's rubric judge calls through Copilot, such as
gemini-4-argon
```

Options after `--` go to every agent job. Passing any of these, under any name
or spelling Harbor accepts, is refused, and the error says why:

- An option SWE-drill sets on the agent job, even with SWE-drill's own value: `-p`,
  `-e`, `-n`, `-k`, `-a`, `--ak`, `--allow-agent-host`, `--verifier`,
  `--verifier-kwarg`, `--jobs-dir`, `--job-name` and `-y`. Also `-m`, which
  the arm's `model` sets, and `--disable-verification` and its opposite
  `--enable-verification`, since the agent job grades its own trials.
- `--env-file`, which would load the file into the agent job's environment,
  `--ae`, which would reach every command the agent runs, `--ve`, which would
  reach the code the agent wrote through the verifier's `test.sh`, and
  `--share` where the jobs take `-y`.
- An option that changes how the agent reaches its model, or what the verifier
  reaches: `--effort`, which the arm's `kwargs` set, `--base-url`,
  `--api-key-name`, `--api-format`, `--sm` and `--allow-verifier-host`.
- An option that changes the tasks or the agent the agent job runs, or keeps it
  from leaving a trial on this machine for its verifier: `-c`, `-d`, `-t`, `-i`,
  `-x`, `-l`, `--registry-url`, `--registry-path`, `--repo`, `--task-git-url`,
  `--task-git-commit`, `--agent-import-path`, `--verifier-import-path`,
  `--environment-import-path`,
  `--user-agent`, `--user-model`, `--uk`, `--user-persona-path`,
  `--user-prompt-template-path`, `--bridge`, `--bridge-prompt-path`, `--bk`,
  `--install-only`, `--launch`, `--server`, `--watch`, `--dry-run`, `--diff` and
  `--print-config`.
- A positional argument, which `harbor run` does not take.

```
$ swe-drill run copilot-gpt rebench -- -k 2
error: -k/--n-attempts can't be passed after --: SWE-drill runs one trial per agent
job, and k in swe-drill.toml sets how many jobs
```

`DRY_RUN=1` prints the `harbor run` commands instead of running them. Before an
agent job whose Harbor holds values from `.env`, it prints their names on a line
of their own, as `# from .env: GRADER_KEY`, and never a value. No lane's job
holds any:

```
/home/me/evals/.venv/bin/harbor run -p lanes/atlas-rf -e docker -n 16 -k 1 -a swe_drill.agents.copilot_cli:CopilotCli -m gpt-6.1-sol --ak version=1.0.105 --ak reasoning_effort=high --ak arm=copilot-gpt --ak drill_config=swe-drill.toml --ak lane=atlas-rf --allow-agent-host api.github.com --allow-agent-host api.enterprise.githubcopilot.com --verifier swe_drill.judge:JudgedVerifier --verifier-kwarg drill_config=swe-drill.toml --verifier-kwarg arm=copilot-gpt --verifier-kwarg lane=atlas-rf --jobs-dir results/atlas-rf/copilot-gpt --job-name 20261031T142500Z-1
```

Each agent job runs whatever the one before it did and whatever Harbor's exit
code was, and `swe-drill run` exits 0. The one exception is an agent job that leaves
no trial in its job directory, as when Harbor cannot start at all: `swe-drill run`
then prints the job's name and Harbor's exit code, runs nothing more, and exits
non-zero.

It gives Harbor `results/<lane>/<arm>/` as its jobs directory, so each agent job
is written there. Results stay there across runs, so `swe-drill leaderboard` ranks
an arm run later beside arms graded earlier, without running them again.

`--check` tests that an arm works under SWE-drill, for the cost of one trial per
lane. It builds `lanes/<lane>-check/` with only the lane's first task by name,
and gives that to its jobs in place of `lanes/<lane>/`, which a full run of the
lane may be using. It runs one agent job, whatever `k` is, and writes them to `checks/<lane>/<arm>/` instead of `results/`:

```bash
swe-drill run copilot-gpt rebench --check
```

`swe-drill.toml` names where the tasks are, where the sandboxes run, and the arms:

```toml
swe_rebench = "../tasks/swe-rebench-07-2026"
swe_atlas_rf = "../tasks/swe-atlas-rf"
swe_slopcodebench = "../tasks/slopcodebench"
environment = "docker"
k = 1
concurrency = 16

[arms.copilot-sonnet]
agent = "swe_drill.agents.copilot_cli:CopilotCli"
model = "claude-sonnet-5.5"
kwargs = { version = "1.0.105", reasoning_effort = "high" }

[arms.copilot-gpt]
agent = "swe_drill.agents.copilot_cli:CopilotCli"
model = "gpt-6.1-sol"
kwargs = { version = "1.0.105", reasoning_effort = "high" }

[arms.hve-sol]
agent = "swe_drill.agents.hve:CopilotCliHve"
model = "gpt-6.1-sol"
kwargs = { version = "1.0.105", reasoning_effort = "high", hve_core_commit = "55352bb8e9f0622ff40f5c6afa80363adaf6b07f" }

[lanes.atlas-rf.judge]
model = "gemini-4-argon"
```

- `swe_rebench`, `swe_atlas_rf` and `swe_slopcodebench` name the directories of
  tasks that `harbor download` writes, relative to the directory holding
  `swe-drill.toml`. `swe_rebench` is `<dir>/swe-rebench-07-2026` after
  `harbor download ibragim-badertdinov/swe-rebench-07-2026 -o <dir>`,
  `swe_atlas_rf` is `<dir>/swe-atlas-rf` after
  `harbor download scale-ai/swe-atlas-rf -o <dir>`, and `swe_slopcodebench` is
  `<dir>/slopcodebench` after
  `harbor download gabeorlanski/slopcodebench@4 -o <dir>`. Each is required only
  by a run of its lane. A run of a lane
  whose key is missing is refused. A `senior_swe_bench` key is refused:

  ```
  $ swe-drill run copilot-gpt rebench
  error: /home/me/evals/swe-drill.toml: sets senior_swe_bench, which SWE-drill no
  longer reads, since it has no senior lane; remove it
  ```
- `agent` names the arm's agent class, as `module:Class`. `model` is passed as
  `-m`, and each of `kwargs` as `--ak`, of its own type. A class that is not
  built on `Adapter`, a kwarg it does not take, or a model or kwarg it needs
  and the arm leaves out, is refused. Harbor refuses such a kwarg only once the
  agent job has started, and takes any kwarg for an agent class that declares no
  options:

  ```
  $ swe-drill run copilot-gpt rebench
  error: /home/me/evals/swe-drill.toml: [arms.copilot-gpt] sets kwargs max_ai_credits,
  which swe_drill.agents.copilot_cli:CopilotCli does not take; it takes version,
  reasoning_effort, fusion_tier
  ```

  An arm that sets `harness` or `params` is refused, and the error says to use
  `agent`, `model` and `kwargs`.
- `environment` is passed to `harbor run` as `-e`: `docker` runs the sandboxes
  on this machine, and `modal` runs them on Modal. With `modal`, when Modal's
  client is not installed in SWE-drill's environment, the run is refused:

  ```
  $ swe-drill run copilot-gpt rebench
  error: environment is modal, but Modal's client is not installed: run uv sync
  --extra modal
  ```
- `concurrency` is passed to `harbor run` as `-n`: how many trials run at once.
  When `environment` is `docker`, `concurrency` times the largest
  `[environment] cpus` among the lane's tasks, and `concurrency` times their
  largest `memory_mb`, must fit in the CPUs and memory that Docker reports. An
  `--override-cpus` or `--override-memory-mb` passed after `--` counts in place
  of the tasks' own where it is larger. Memory is counted in MiB, as
  `memory_mb` is, and Docker's is rounded down. A task that gives `memory`
  counts as Harbor reads it: `"8G"` is 8192 MiB. When
  either does not fit, the run is refused. So is a task that names no `cpus`, or
  neither `memory_mb` nor a `memory` Harbor reads. A `--check` counts only its
  one task, and one trial at a time.

  ```
  $ swe-drill run copilot-gpt rebench
  error: concurrency = 16 needs 16 CPUs and 65536 MiB for the tasks in rebench,
  but Docker has 10 CPUs and 7934 MiB; set concurrency to 1 or less, or give
  Docker more
  ```

  When a single trial does not fit, the error says so and offers no
  `concurrency`.
- `[lanes.atlas-rf.judge]` gives `model`, the model an `atlas-rf` run's rubric
  judge calls through Copilot's API, by the name that API takes. A model that
  is not a non-empty string, or any other key, is refused.

  A `[lanes.<lane>]` table for a lane SWE-drill does not have, or one that sets
  anything but `judge` on `atlas-rf`, is refused:

  ```
  $ swe-drill run copilot-gpt rebench
  error: /home/me/evals/swe-drill.toml: sets [lanes.rebnech], but SWE-drill has no lane
  named rebnech; its lanes are rebench, atlas-rf, slopcodebench
  ```
- `max_cost_usd`, at the top or on the arm, is refused:

  ```
  $ swe-drill run copilot-gpt rebench
  error: /home/me/evals/swe-drill.toml: [arms.copilot-gpt] sets max_cost_usd, but SWE-drill
  does not read it
  ```
- `baseline`, on any arm, is refused by `swe-drill run` and by
  `swe-drill leaderboard`, and the error names the arm:

  ```
  $ swe-drill run copilot-gpt rebench
  error: /home/me/evals/swe-drill.toml: [arms.hve-sol] sets baseline, which SWE-drill no
  longer reads; swe-drill leaderboard ranks every arm on its lane
  ```

### `swe-drill leaderboard`

```bash
swe-drill leaderboard --lane rebench
```

It ranks every arm under `results/<lane>/` in the current directory, the one
holding `swe-drill.toml`, for any lane. Each directory there is an arm, whether or not `swe-drill.toml`
defines it, and trials under `checks/` never count. It prints one table, best
resolved rate first, and arms with the same rate by name:

```
arm          runs  resolved rate  pass@k
claude-opus     2         68% ±7  78% @2
copilot-gpt     1         67% ±9  67% @1
```

- `runs` is how many of the arm's agent jobs hold a trial.
- `resolved rate` is resolved trials over valid trials, so a task with more
  valid trials weighs more. The ± is half the width of a 95% interval from a
  bootstrap of 10,000 resamples, each drawing the arm's tasks with replacement
  and taking every valid trial of each task drawn, so a task's runs stay
  together. The same results always print the same margin.
- `pass@k` is the share of the arm's tasks that at least one run resolved, and
  k, after the `@`, is the arm's runs.
- Each percent is whole, a half rounded up.

A trial's result is the reward its own verifier gave it, in the agent trial's
`result.json`. A valid trial whose verifier left no reward is unresolved, as
when it timed out or crashed, and `harness-failed` and `timed-out` trials count
as their verifier graded them.

A trial is invalid when its verifier wrote an empty `verifier/reward.txt`. An
invalid trial counts nowhere, as
if it had not run, so a task whose every trial in an arm is invalid is not one
of that arm's tasks.

After the table, it names each valid trial whose verifier recorded no test
result, then on `atlas-rf` each valid trial whose judge gave no verdict on some
rubric item, then each invalid trial, by arm in the table's order, then by job
and task.

- A `rebench` verifier records a test result when its `verifier/report.json`
  counts a test as `PASSED`, `FAILED`, `SKIPPED` or `ERROR` in `parsed_counts`,
  and an `atlas-rf` verifier when its `verifier/comparison_results.json` holds a
  number as `tests_reward`.
- An `atlas-rf` judge gave a verdict on every item when each entry of
  `rubric_scores` in `verifier/rubrics_results.json` is `"evaluable": true`. A
  file that is missing, or has no `rubric_scores`, gives none.

```
These trials' verifiers recorded no test result, so their grading may have broken:
  claude-opus  20261109T031500Z-2  marimo-team__marimo-9766

These trials' judges gave no verdict on some rubric item, so their grading may have broken:
  copilot-gpt  20261118T011500Z-1  task-69391d8d1ce51c407be1e531

These trials' verifiers judged them invalid, so the leaderboard counts none of them:
  copilot-gpt  20261108T011500Z-1  gleam-lang__gleam-4890
```

On `slopcodebench` it prints a table of its own, by strict pass rate, best
first, then by arm name:

```
arm          runs  strict pass rate  core pass rate  erosion  verbosity  erosion rose
squiz-gpt       3            94% ±2             99%     0.46       0.16           41%
copilot-gpt     3            92% ±3             98%     0.49       0.16           52%
```

- A trial's pass rates are the mean over every checkpoint its problem
  declares, a checkpoint never graded counting 0. Its `erosion` and `verbosity`
  are the mean over the checkpoints scb-check measured, which a checkpoint's
  `verifier/reward_details.json` shows by `scb_check_rc` 0.
- Each problem weighs the same: an arm's runs of it are averaged, then its
  problems. The ± is the bootstrap's, as for `resolved rate`, drawing problems.
- `erosion rose` is the share of steps from one measured checkpoint to the
  next where erosion went up.

After the table, it names each trial with a checkpoint never graded, with how
many of its checkpoints were, then each checkpoint scb-check measured nothing
of, by arm in the table's order, then by job and task:

```
These trials have checkpoints that were never graded, each counting 0:
  copilot-gpt  20261201T010000Z-2  dynamic_buffer  graded 2 of 4

scb-check measured nothing of these checkpoints, so erosion and verbosity leave them out:
  squiz-gpt  20261201T010000Z-1  dag_execution  checkpoint_2
```

A trial of a problem revision 4 does not have is an error naming it.

`--lane` is required, and must name one of SWE-drill's lanes:

```
$ swe-drill leaderboard --lane rebnech
error: SWE-drill has no lane named rebnech; its lanes are rebench, atlas-rf, slopcodebench
```

It exits with an error, and prints nothing else, when:

- `swe-drill.toml` is missing, or an arm in it sets `baseline`.
- `results/<lane>/` holds no arm, or an arm with no trials or only invalid
  ones:

  ```
  $ swe-drill leaderboard --lane rebench
  error: every trial of arm copilot-gpt under results/rebench/ is invalid: its
  verifier wrote an empty reward
  ```
- A trial whose `suss.json` has `patch_bytes` above 0 has a verifier that
  applied no patch: its `verifier/replay.json` has `"patch": null`, or it has
  no `replay.json` and its `result.json` records an exception.
- A trial's verifier could not apply its patch: its `replay.json` names a
  patch, and its `apply_rc` is not 0.
- Anything follows `--`.

## 7. The project

### Language

Python 3.12, managed with `uv`.

### Structure

```
src/swe_drill/
  agents/           the agent classes arms run on
    __init__.py     Adapter, the contract every agent class keeps
    copilot_cli.py  CopilotCli, its install from npm, and reading its sessions' usage
    claude_code.py  ClaudeCode
    pi.py           Pi
    hve.py          CopilotCliHve
    squiz.py        CopilotCliSquiz
  sandbox.py        commands in the sandbox, and stopping what they started
  workspace.py      finding the workspace, and capturing the patch
  lanes/            building a lane's directory from the downloaded tasks
    __init__.py     the lanes, the build, and what every lane changes in a copy
    edits.py        changing one line or key of a task's file, and nothing else
    rebench.py      what the rebench lane alone leaves out and changes
    atlas_rf.py     what the atlas-rf lane alone changes
  config.py         swe-drill.toml
  replay.py         ReplayVerifier, which grades a trial in Harbor's separate verifier
  judge.py          JudgedVerifier, which runs atlas-rf's rubric judge on the host
  leaderboard.py    swe-drill leaderboard
  cli.py            the swe-drill command
scripts/
  azure-run.sh      one swe-drill run on a fresh Azure VM, then the VM deleted
  results.sh        runs to and from Azure Blob Storage
site/               the leaderboard page, static, drawn from leaderboard.json
.github/workflows/
  pages.yml         publishes site/ to GitHub Pages whenever it changes on main
tests/
docs/specs/
```

Each module under `agents/` but `__init__.py` holds one agent class. It may
import any other module in `src/swe_drill/`, and no module outside those agent
modules imports one: the rest loads an arm's class only by the import path its
`agent` names in `swe-drill.toml`.
