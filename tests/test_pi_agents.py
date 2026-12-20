"""
Run Pi through Harbor's own run, in the stand-in environment, with a stand-in
`pi` that records how it was started.
"""

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from harbor.agents.factory import AgentFactory
from harbor.agents.installed.pi import Pi as HarborPi
from harbor.models.agent.context import AgentContext
from harbor.models.trial.config import AgentConfig as TrialAgentConfig

from swe_drill.agents.pi import Pi
from swe_drill.config import ConfigError

TOKEN = "github_pat_from_the_env_file"
MODEL = "gpt-6.1-sol"
INSTRUCTION = "Fix the bug.\n"

# Records its argv and env, makes a change in the workspace, and prints one JSON event.
PI = """#!{python}
import json, os, sys
from pathlib import Path
here = Path(__file__).parent
if sys.argv[1:] == ["--version"]:
    print("1.10.0")
    sys.exit(0)
(here / "pi.argv").write_text(json.dumps(sys.argv[1:]))
with open("hello.txt", "a") as f:
    f.write("a known change\\n")
print(json.dumps({{"type": "agent_settled", "aborted": False}}))
"""


def go(coroutine):
    return asyncio.run(coroutine)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


async def _install(self, environment):
    """
    Harbor's install without its downloads. nvm's installer puts nvm wherever
    NVM_DIR names, and Harbor then loads it from ~/.nvm and asks pi its version.
    """
    await self.exec_as_agent(
        environment,
        command='d="${NVM_DIR:-$HOME/.nvm}"; mkdir -p "$d"; touch "$d/nvm.sh";'
        ' export NVM_DIR="$HOME/.nvm"; . "$NVM_DIR/nvm.sh" && pi --version',
    )


@pytest.fixture
def box(tmp_path, local_environment, monkeypatch):
    """swe-drill.toml and its .env on the host, and a workspace, a home and logs in the sandbox."""
    host = tmp_path / "host"
    download = host / "tasks" / "swe-rebench-07-2026" / "owner__repo-1"
    download.mkdir(parents=True)
    (download / "task.toml").write_text("[agent]\ntimeout_sec = 100\n")
    (host / "swe-drill.toml").write_text(
        'swe_rebench = "tasks/swe-rebench-07-2026"\nenvironment = "docker"\nk = 1\nconcurrency = 1\n'
        "\n"
        f'[arms."pi-gpt-6.1-sol"]\nagent = "swe_drill.agents.pi:Pi"\nmodel = "{MODEL}"\n'
        'kwargs = { version = "1.10.0", reasoning_effort = "high" }\n'
    )
    (host / ".env").write_text(f"COPILOT_GITHUB_TOKEN={TOKEN}\nOTHER_KEY=not-for-pi\n")
    workspace = tmp_path / "sandbox" / "gleam"
    workspace.mkdir(parents=True)
    git(workspace, "init", "-q")
    (workspace / "hello.txt").write_text("hello\n")
    git(workspace, "add", "-A")
    git(workspace, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    home = tmp_path / "sandbox" / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "pi").write_text(PI.format(python=sys.executable))
    (bin_dir / "pi").chmod(0o755)
    local_environment.task_env_config.workdir = str(workspace)
    local_environment._persistent_env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}
    local_environment._resolve_user = lambda user: None if user == "root" else user
    # Harbor's install downloads Node and Pi, which no test reaches.
    monkeypatch.setattr(HarborPi, "install", _install)
    return tmp_path


def logs(box: Path) -> Path:
    return box / "sandbox" / "logs" / "agent"


def agent(box: Path, **kwargs) -> Pi:
    kwargs.setdefault("version", "1.10.0")
    kwargs.setdefault("model_name", MODEL)
    return Pi(
        arm="pi-gpt-6.1-sol",
        lane="rebench",
        drill_config=str(box / "host" / "swe-drill.toml"),
        logs=str(logs(box)),
        artifacts=str(box / "sandbox" / "logs" / "artifacts"),
        logs_dir=logs(box),
        environment_logs_dir=logs(box),
        **kwargs,
    )


def run(box: Path, env, *, new_step: bool = False) -> list:
    """
    Both phases, with each exec's command and env recorded. With new_step, the
    logs are emptied between them, as Harbor empties them before each step of
    a multi-step task.
    """
    the_agent = agent(box, reasoning_effort="high")
    seen = []
    exec_as_given = env.exec

    async def recording(command, env=None, **kwargs):
        seen.append((command, dict(env or {})))
        return await exec_as_given(command, env=env, **kwargs)

    env.exec = recording
    try:
        logs(box).mkdir(parents=True, exist_ok=True)
        go(the_agent.setup(env))
        if new_step:
            shutil.rmtree(logs(box))
            logs(box).mkdir(parents=True)
        go(the_agent.run(INSTRUCTION, env, AgentContext()))
    finally:
        del env.exec
    return seen


def argv(box: Path) -> list[str]:
    return json.loads((box / "sandbox" / "home" / ".local" / "bin" / "pi.argv").read_text())


def test_pi_gets_the_env_files_token_alone_and_only_in_the_agent_phase(box, local_environment, monkeypatch):
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, f"{name.lower()}-from-harbor")

    seen = run(box, local_environment)

    passed = [env for command, env in seen if "pi --print" in command]
    assert len(passed) == 1
    assert passed[0]["COPILOT_GITHUB_TOKEN"] == TOKEN
    leaked = {"GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY"} & set(passed[0])
    assert not leaked, f"pi's command was given {leaked}"
    setup = [env for command, env in seen if "pi --version" in command]
    assert setup and all("COPILOT_GITHUB_TOKEN" not in env for env in setup), "the setup phase was given the token"


def test_pi_runs_the_arms_model_on_copilot_and_leaves_its_patch(box, local_environment):
    run(box, local_environment)

    started = argv(box)
    assert started[started.index("--model") + 1] == f"github-copilot/{MODEL}"
    assert started[started.index("--thinking") + 1] == "high"
    record = json.loads((logs(box) / "suss.json").read_text())
    assert record["status"] == "ok"
    assert record["agent"]["version"] == "1.10.0"
    assert "a known change" in (logs(box) / "model.patch").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="the extension Pi loads needs Node to run")
def test_pis_extension_keeps_the_token_from_its_shells_and_signs_in_to_copilot_with_it(box, local_environment):
    run(box, local_environment)
    started = argv(box)
    extension = Path(started[started.index("--extension") + 1])
    # Loads the extension as Pi does, and reports what a shell Pi starts afterwards would inherit.
    script = (
        f"const ext = (await import({json.dumps(extension.as_uri())})).default;"
        "const registered = [];"
        "await ext({ registerProvider: (name, config) => registered.push([name, config]) });"
        "console.log(JSON.stringify({ registered, inherited: process.env.COPILOT_GITHUB_TOKEN ?? null }));"
    )

    result = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", script],
        env={"COPILOT_GITHUB_TOKEN": TOKEN},
        check=True, capture_output=True, text=True,
    )

    found = json.loads(result.stdout)
    assert found["inherited"] is None, "a shell Pi starts would inherit the token"
    [[name, config]] = found["registered"]
    assert name == "github-copilot"
    assert config["apiKey"] == TOKEN
    assert config["baseUrl"] == f"https://{Pi.ALLOWED_HOSTS[0]}"


def test_pi_still_finds_its_extension_after_harbor_empties_the_logs_for_a_step(box, local_environment):
    run(box, local_environment, new_step=True)

    started = argv(box)
    extension = Path(started[started.index("--extension") + 1])
    assert extension.is_file(), f"pi was started with --extension {extension}, which the new step's logs no longer hold"


def test_an_extension_folder_pi_cannot_make_fails_the_install(box, local_environment):
    # A file where a folder on the path should be, which mkdir -p cannot get past.
    (box / "sandbox" / "home" / ".local" / "share").write_text("")

    with pytest.raises(RuntimeError):
        go(agent(box).setup(local_environment))


def test_pi_installs_and_runs_in_an_image_whose_own_nvm_dir_is_set(box, local_environment):
    image_nvm = box / "sandbox" / "usr-local-nvm"
    local_environment._persistent_env["NVM_DIR"] = str(image_nvm)

    run(box, local_environment)

    assert json.loads((logs(box) / "suss.json").read_text())["status"] == "ok"
    assert not (image_nvm / "nvm.sh").exists(), "Pi's install wrote into the image's own nvm"


def test_harbors_preflight_takes_every_kwarg_swe_drill_run_passes(box):
    kwargs = {"version": "1.10.0", "reasoning_effort": "high", "arm": "pi-gpt-6.1-sol",
              "lane": "rebench", "drill_config": str(box / "host" / "swe-drill.toml")}

    AgentFactory.run_preflight(TrialAgentConfig(
        import_path="swe_drill.agents.pi:Pi", model_name=MODEL, kwargs=kwargs
    ))


def test_an_env_file_with_no_token_fails_before_a_sandbox_starts(box, monkeypatch):
    (box / "host" / ".env").write_text("OPENAI_API_KEY=x\n")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "from-harbor")

    with pytest.raises(ConfigError, match="COPILOT_GITHUB_TOKEN"):
        agent(box)


def test_a_model_that_names_a_provider_fails_before_a_sandbox_starts(box):
    with pytest.raises(ConfigError, match="names a provider"):
        agent(box, model_name=f"openai/{MODEL}")


def test_a_version_that_is_not_exact_fails_before_a_sandbox_starts(box):
    with pytest.raises(ValueError, match="exact version"):
        agent(box, version="latest")
