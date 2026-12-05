import os
import re
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

import pytest
from harbor.environments.docker import COMPOSE_PREBUILT_PATH
from harbor.models.task.config import NetworkMode, TaskConfig, VerifierEnvironmentMode
from harbor.models.task.verifier_mode import resolve_task_verifier_mode
from harbor.models.trial.config import AgentConfig as TrialAgentConfig
from harbor.models.trial.config import EnvironmentConfig as TrialEnvironmentConfig
from harbor.models.trial.config import VerifierConfig as TrialVerifierConfig
from harbor.trial.network_policy import resolve_trial_network_plan

from conftest import require_docker
from swe_drill import config, lanes
from swe_drill.lanes import LaneError

SPEC = Path(__file__).resolve().parent.parent / "docs" / "specs" / "swe-drill-spec.md"

def test_the_lanes_are_the_specs():
    section = re.split(r"\n## (?:\d+\. )?Lanes\n", SPEC.read_text(), maxsplit=1)[1].split("\n## ", 1)[0]
    named = re.findall(r"^### `([^`]+)`$", section, re.MULTILINE)

    assert named == list(lanes.LANES)


@pytest.mark.parametrize("lane", ["pro-go", "pro-hard51", "rebench-check", "Rebench", "senior"])
def test_a_lane_swe_drill_does_not_have_is_an_error_naming_its_lanes(lane: str):
    with pytest.raises(LaneError) as error:
        lanes.check_lane(lane)

    assert str(error.value) == f"SWE-drill has no lane named {lane}; its lanes are rebench, atlas-rf, slopcodebench"


@pytest.mark.parametrize("lane", ["rebench", "atlas-rf"])
def test_rebench_and_atlas_rf_are_lanes(lane: str):
    lanes.check_lane(lane)


# A task.toml as SWE-rebench's July 2026 snapshot ships it, with a comment added
# so that a rewrite through a TOML library shows.
REBENCH_TOML = """\
schema_version = "1.3"
artifacts = []

[task]
name = "ibragim-badertdinov/{name}"
description = "SWE-rebench leaderboard — July 2026 task"
keywords = [ "swe-rebench",]
[[task.authors]]
name = "Ibragim Badertdinov"
email = "badertdinov.ibragim@gmail.com"

[verifier]
timeout_sec = 3000.0
collect = []

[verifier.env]
_JAVA_OPTIONS = "-Dfile.encoding=UTF-8"

# The agent's own limits.
[agent]
timeout_sec = 3000.0

[environment]
network_mode = "public"
build_timeout_sec = 1800.0
cpus = 1
memory_mb = 4096
mcp_servers = []

[environment.env]

[solution.env]
"""

NO_NETWORK = 'network_mode = "no-network"'

# The end of a test.sh as the snapshot ships it, where it chooses what runs its parser.
REBENCH_TEST_SH = b"""\
#!/bin/bash
set -euo pipefail
cd /tests
set +e
if command -v python3 >/dev/null 2>&1; then
  python3 parser.py | tee -a "$LOG_FILE"
elif command -v uv >/dev/null 2>&1; then
  uv run parser.py | tee -a "$LOG_FILE"
fi
"""
PARSER_LINE = b"if command -v python3 >/dev/null 2>&1; then\n"


def make_rebench(root: Path, names: list[str], toml: str = REBENCH_TOML) -> Path:
    """A download holding `names`, made in the order given, each laid out as the snapshot's are."""
    for name in names:
        task = root / name
        (task / "environment").mkdir(parents=True)
        (task / "tests").mkdir()
        (task / "solution").mkdir()
        (task / "task.toml").write_text(toml.replace("{name}", name))
        (task / "instruction.md").write_text(f"Fix {name}.\n")
        (task / "environment" / "Dockerfile").write_text("FROM scratch\n")
        (task / "tests" / "config.json").write_bytes(b'{"name": "\xc3\xa9"}\r\n')
        (task / "tests" / "test.sh").write_bytes(REBENCH_TEST_SH)
        (task / "solution" / "solve.sh").write_text("#!/bin/bash\nexit 0\n")
    return root


def every_file(task: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(task)): path.read_bytes()
        for path in sorted(task.rglob("*"))
        if path.is_file()
    }


def toml_of(task: Path) -> dict:
    with (task / "task.toml").open("rb") as file:
        return tomllib.load(file)


def files_of(task: Path) -> dict[str, bytes]:
    """Every file under `task` but the two a rebench copy rewrites, by path relative to it."""
    return {
        str(path.relative_to(task)): path.read_bytes()
        for path in sorted(task.rglob("*"))
        if path.is_file() and str(path.relative_to(task)) not in ("task.toml", "tests/test.sh")
    }


SEPARATE = 'environment_mode = "separate"'
# What a rebench task.toml with no [verifier] table gains at its end.
SEPARATE_TABLE = f"\n[verifier]\n{SEPARATE}\n"


def test_the_rebench_lane_holds_a_copy_of_each_task_and_nothing_else(tmp_path: Path):
    names = ["apache__pulsar-25793", "ArcadeData__arcadedb-4281", "HKUDS__nanobot-4048"]
    source = make_rebench(tmp_path / "swe-rebench-07-2026", names)
    (source / "README.md").write_text("# SWE-rebench-07-2026\n")
    (source / "notes").mkdir()
    (source / "notes" / "todo.md").write_text("not a task\n")

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert built == tmp_path / "lanes" / "rebench"
    assert sorted(entry.name for entry in built.iterdir()) == sorted(names)
    for name in names:
        assert not (built / name).is_symlink(), f"{name} is a link, not a copy"
        assert (built / name).is_dir()


def test_each_task_toml_parses_to_the_downloads_plus_the_agents_network_and_verifiers_mode(
    tmp_path: Path,
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    expected = toml_of(source / "owner__repo-1")
    expected["agent"]["network_mode"] = "no-network"
    expected["verifier"]["environment_mode"] = "separate"
    assert toml_of(built / "owner__repo-1") == expected


def test_the_task_toml_keeps_its_text_and_gains_one_line_in_its_agent_table(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    original = (source / "owner__repo-1" / "task.toml").read_text().splitlines()
    copied = (built / "owner__repo-1" / "task.toml").read_text().splitlines()
    assert copied.count("[agent]") == 1, "a second [agent] header makes the file invalid TOML"
    assert [line for line in copied if line not in (NO_NETWORK, SEPARATE)] == original
    assert copied[copied.index("[agent]") + 1] == NO_NETWORK


@pytest.mark.parametrize(
    ("original", "copied"),
    [
        (
            "[agent]\ntimeout_sec = 3000.0",
            '[agent]\nnetwork_mode = "no-network"\ntimeout_sec = 3000.0',
        ),
        ("x = 1\n[agent]", 'x = 1\n[agent]\nnetwork_mode = "no-network"\n'),
        ("x = 1", 'x = 1\n\n[agent]\nnetwork_mode = "no-network"\n'),
    ],
)
def test_a_task_toml_with_no_final_newline_changes_only_where_the_line_goes(
    tmp_path: Path, original: str, copied: str
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], original)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    # The verifier's table comes after, from the text the agent's line went into.
    with_verifier = copied + ("" if copied.endswith("\n") else "\n") + SEPARATE_TABLE
    assert (built / "owner__repo-1" / "task.toml").read_bytes() == with_verifier.encode()


def test_a_task_with_no_agent_table_gains_one(tmp_path: Path):
    toml = REBENCH_TOML.replace("[agent]\ntimeout_sec = 3000.0\n", "")
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    expected = toml_of(source / "owner__repo-1")
    expected["agent"] = {"network_mode": "no-network"}
    expected["verifier"]["environment_mode"] = "separate"
    assert toml_of(built / "owner__repo-1") == expected


@pytest.mark.parametrize("header", ["[ agent ]", "[agent]  # the agent", "[agent]\r"])
def test_an_agent_header_spelled_otherwise_gains_the_key_inside_it(tmp_path: Path, header: str):
    toml = REBENCH_TOML.replace("[agent]\n", f"{header}\n")
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    expected = toml_of(source / "owner__repo-1")
    expected["agent"]["network_mode"] = "no-network"
    expected["verifier"]["environment_mode"] = "separate"
    assert toml_of(built / "owner__repo-1") == expected


@pytest.mark.parametrize(
    "agent",
    [
        # A table made by dotted keys cannot take an [agent] header after them.
        "agent.timeout_sec = 3000.0\n",
        "agent = { timeout_sec = 3000.0 }\n",
        "agent = 3000\n",
    ],
)
def test_a_task_toml_the_key_cannot_be_added_to_is_an_error_naming_it(tmp_path: Path, agent: str):
    toml = 'schema_version = "1.3"\n' + agent + "\n[environment]\ncpus = 1\n"
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    with pytest.raises(LaneError, match=re.escape(str(source / "owner__repo-1" / "task.toml"))):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")


def test_a_task_that_opens_the_agents_network_is_an_error_naming_it(tmp_path: Path):
    toml = REBENCH_TOML.replace("[agent]\n", '[agent]\nnetwork_mode = "public"\n')
    source = make_rebench(tmp_path / "source", ["owner__repo-1", "owner__repo-2"])
    (source / "owner__repo-2" / "task.toml").write_text(toml)

    with pytest.raises(LaneError, match=re.escape(str(source / "owner__repo-2" / "task.toml"))):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    assert (source / "owner__repo-2" / "task.toml").read_text() == toml


# An [agent] table that opens the agent's network to the hosts it lists alone.
ALLOWLIST_AGENT = """\
[agent]
timeout_sec = 3000.0
network_mode = "allowlist"
allowed_hosts = [
    "api.portkey.ai",
    "pypi.org",
    "*.pythonhosted.org",
    "clickhouse.com",
    "*.clickhouse.com",
]
"""


@pytest.mark.parametrize(
    "agent",
    [ALLOWLIST_AGENT, '[agent]\ntimeout_sec = 3000.0\nnetwork_mode = "no-network"\n'],
    ids=["allowlist", "no-network"],
)
def test_a_task_whose_agent_already_has_a_closed_network_keeps_its_agent_table(
    tmp_path: Path, agent: str
):
    toml = REBENCH_TOML.replace("[agent]\ntimeout_sec = 3000.0\n", agent)
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    original = (source / "owner__repo-1" / "task.toml").read_text().splitlines()
    copied = (built / "owner__repo-1" / "task.toml").read_text().splitlines()
    assert [line for line in copied if line != SEPARATE] == original


def test_a_task_with_agent_hosts_and_no_allowlist_is_an_error_naming_it(tmp_path: Path):
    # Harbor refuses allowed_hosts without network_mode = "allowlist" when it loads the task.
    toml = REBENCH_TOML.replace("[agent]\n", '[agent]\nallowed_hosts = ["pypi.org"]\n')
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    with pytest.raises(LaneError, match=re.escape(str(source / "owner__repo-1" / "task.toml"))):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")


def test_a_failed_build_leaves_the_earlier_lane_as_it_was(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    before = toml_of(built / "owner__repo-1")
    make_rebench(source, ["owner__repo-2"])
    toml = REBENCH_TOML.replace("[agent]\n", '[agent]\nnetwork_mode = "public"\n')
    (source / "owner__repo-2" / "task.toml").write_text(toml)

    with pytest.raises(LaneError):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert sorted(entry.name for entry in built.iterdir()) == ["owner__repo-1"]
    assert toml_of(built / "owner__repo-1") == before


def test_every_other_file_is_copied_byte_for_byte(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert files_of(built / "owner__repo-1") == files_of(source / "owner__repo-1")


def test_file_modes_are_kept_so_executable_scripts_stay_executable(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    task = source / "owner__repo-1"
    (task / "tests" / "test.sh").chmod(0o755)
    (task / "solution" / "solve.sh").chmod(0o750)
    (task / "instruction.md").chmod(0o600)
    # Read-only, so a build that copies it and then writes into the copy fails.
    (task / "task.toml").chmod(0o444)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes") / "owner__repo-1"

    for path in ("tests/test.sh", "solution/solve.sh", "instruction.md", "task.toml"):
        assert oct((built / path).stat().st_mode) == oct((task / path).stat().st_mode), path


def test_read_only_task_directories_are_copied_with_their_modes_and_rebuilt_over(
    tmp_path: Path,
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    task = source / "owner__repo-1"
    (task / "tests").chmod(0o555)
    task.chmod(0o555)
    try:
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
        built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes") / "owner__repo-1"

        for path in ("", "tests"):
            assert oct((built / path).stat().st_mode) == oct((task / path).stat().st_mode), path
        assert toml_of(built)["agent"]["network_mode"] == "no-network"
    finally:
        # Left read-only, they would stop pytest removing tmp_path.
        for directory in tmp_path.rglob("*"):
            if directory.is_dir():
                directory.chmod(0o755)


def test_a_rebuild_leaves_only_the_tasks_of_the_latest_download(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1", "owner__repo-2"])
    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    (built / "owner__repo-1" / "left-by-a-trial.txt").write_text("stale\n")
    shutil.rmtree(source / "owner__repo-2")
    (source / "owner__repo-1" / "tests" / "config.json").write_text("{}\n")

    lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert [entry.name for entry in built.iterdir()] == ["owner__repo-1"]
    assert files_of(built / "owner__repo-1") == files_of(source / "owner__repo-1")


def test_the_rebench_check_lane_holds_only_the_first_task_by_name(tmp_path: Path):
    # By code point, ArcadeData comes first. Ignoring case, apache would, and
    # by number, owner__repo-9 would come before owner__repo-10.
    names = ["owner__repo-9", "owner__repo-10", "apache__pulsar-1", "ArcadeData__arcadedb-2"]
    source = make_rebench(tmp_path / "source", names)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes", check=True)

    assert built == tmp_path / "lanes" / "rebench-check"
    assert [entry.name for entry in built.iterdir()] == ["ArcadeData__arcadedb-2"]
    assert not (tmp_path / "lanes" / "rebench").exists()


def test_building_the_rebench_check_lane_leaves_the_full_lane_as_it_was(tmp_path: Path):
    names = ["owner__repo-1", "owner__repo-2"]
    source = make_rebench(tmp_path / "source", names)
    full = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    lanes.build(lanes.REBENCH, source, tmp_path / "lanes", check=True)

    assert sorted(entry.name for entry in full.iterdir()) == names


# The tasks no fix can pass, as the snapshot names them.
UNGRADEABLE = ["langchain4j__langchain4j-5315", "langchain4j__langchain4j-5367", "openrewrite__rewrite-7784"]


def test_the_tasks_the_lane_leaves_out_are_the_specs():
    sentences = re.findall(r"It leaves out ([^.]*?), whose", SPEC.read_text().replace("\n", " "))

    assert len(sentences) == 1, f"expected one sentence naming the tasks left out in {SPEC}"
    assert sorted(re.findall(r"`([^`]+)`", sentences[0])) == sorted(lanes.rebench.UNGRADEABLE)


def test_the_rebench_lane_leaves_out_the_tasks_no_fix_can_pass(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1", *UNGRADEABLE, "zzz__repo-2"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert sorted(entry.name for entry in built.iterdir()) == ["owner__repo-1", "zzz__repo-2"]


def test_the_check_lane_takes_the_first_task_the_lane_does_not_leave_out(tmp_path: Path):
    # Every name left out sorts before owner__repo-1.
    source = make_rebench(tmp_path / "source", ["owner__repo-1", *UNGRADEABLE])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes", check=True)

    assert [entry.name for entry in built.iterdir()] == ["owner__repo-1"]


def test_a_download_lacking_some_tasks_the_lane_leaves_out_builds_and_names_none(
    tmp_path: Path, capfd
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1", UNGRADEABLE[2]])

    lanes.check_buildable(lanes.REBENCH, source, tmp_path / "lanes")
    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert [entry.name for entry in built.iterdir()] == ["owner__repo-1"]
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize("check", [False, True], ids=["full", "check"])
def test_a_rebuild_removes_tasks_left_out_that_an_earlier_lane_holds(tmp_path: Path, check: bool):
    source = make_rebench(tmp_path / "source", [*UNGRADEABLE, "owner__repo-1"])
    lane = tmp_path / "lanes" / ("rebench-check" if check else "rebench")
    # A lane built before any task was left out, holding copies of them all.
    shutil.copytree(source, lane)

    lanes.build(lanes.REBENCH, source, tmp_path / "lanes", check)

    assert [entry.name for entry in lane.iterdir()] == ["owner__repo-1"]


def test_a_download_holding_only_tasks_the_lane_leaves_out_is_an_error_naming_it(tmp_path: Path):
    source = make_rebench(tmp_path / "source", UNGRADEABLE)

    with pytest.raises(LaneError, match=re.escape(f"{source}: every task in it is one")):
        lanes.check_buildable(lanes.REBENCH, source, tmp_path / "lanes")
    assert not (tmp_path / "lanes").exists()


def test_a_download_with_no_tasks_is_an_error_naming_it(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_text("# empty\n")

    with pytest.raises(LaneError, match=re.escape(str(source))):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")


def test_a_download_that_is_not_a_directory_is_an_error_naming_it(tmp_path: Path):
    with pytest.raises(LaneError, match=re.escape(str(tmp_path / "missing"))):
        lanes.build(lanes.REBENCH, tmp_path / "missing", tmp_path / "lanes")


def test_a_rebench_lane_path_that_is_not_a_directory_is_an_error_and_left_alone(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    (tmp_path / "lanes").mkdir()
    (tmp_path / "lanes" / "rebench").write_text("mine\n")

    with pytest.raises(LaneError, match=re.escape(str(tmp_path / "lanes" / "rebench"))):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    assert (tmp_path / "lanes" / "rebench").read_text() == "mine\n"


def test_a_rebench_lane_path_that_is_a_link_is_an_error_and_its_target_left_alone(
    tmp_path: Path,
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "mine.txt").write_text("mine\n")
    (tmp_path / "lanes").mkdir()
    (tmp_path / "lanes" / "rebench").symlink_to(target)

    with pytest.raises(LaneError, match=re.escape(str(tmp_path / "lanes" / "rebench"))):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    assert [entry.name for entry in target.iterdir()] == ["mine.txt"]


def test_harbor_reads_the_copy_as_a_task_whose_agent_has_no_network(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    task = TaskConfig.model_validate_toml((built / "owner__repo-1" / "task.toml").read_text())
    assert task.agent.network_mode == NetworkMode.NO_NETWORK
    assert task.environment.network_mode == NetworkMode.PUBLIC


def test_the_lane_checks_are_made_on_the_rebench_lane(tmp_path: Path):
    toml = REBENCH_TOML.replace("cpus = 1", "cpus = 2")
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    make_rebench(source, ["owner__repo-2"], toml)
    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    read = lanes.read_tasks(sorted(built.iterdir()))

    assert lanes.needs(read) == (2, 4096)


@pytest.mark.parametrize("check", [False, True], ids=["full", "check"])
@pytest.mark.parametrize("blocker", ["a-file", "a-link", "lanes-a-file", "network-set"])
def test_check_buildable_refuses_what_a_build_would_and_changes_nothing(
    tmp_path: Path, blocker: str, check: bool
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1", "owner__repo-2"])
    lane = tmp_path / "lanes" / ("rebench-check" if check else "rebench")
    if blocker == "lanes-a-file":
        (tmp_path / "lanes").write_text("mine\n")
        named = tmp_path / "lanes"
    elif blocker == "network-set":
        toml = source / "owner__repo-1" / "task.toml"
        toml.write_text(toml.read_text().replace("[agent]\n", '[agent]\nnetwork_mode = "public"\n'))
        named = toml
    else:
        lane.parent.mkdir()
        if blocker == "a-file":
            lane.write_text("mine\n")
        else:
            (tmp_path / "elsewhere").mkdir()
            lane.symlink_to(tmp_path / "elsewhere")
        named = lane
    before = sorted(str(path) for path in tmp_path.rglob("*"))

    with pytest.raises(LaneError, match=re.escape(str(named))):
        lanes.check_buildable(lanes.REBENCH, source, tmp_path / "lanes", check)
    with pytest.raises(LaneError, match=re.escape(str(named))):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes", check)
    assert sorted(str(path) for path in tmp_path.rglob("*")) == before


def test_check_buildable_passes_a_lane_a_build_would_replace(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    (tmp_path / "lanes" / "rebench" / "stray.txt").write_text("left by hand\n")

    lanes.check_buildable(lanes.REBENCH, source, tmp_path / "lanes")

    assert (tmp_path / "lanes" / "rebench" / "stray.txt").exists()


INSTALL_LINES = [line + b"\n" for line in lanes.rebench.INSTALL_PYTHON]


def test_a_rebench_copy_differs_from_its_task_in_the_python_install_above_its_parser_alone(
    tmp_path: Path,
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes") / "owner__repo-1"

    before = REBENCH_TEST_SH.splitlines(keepends=True)
    at = before.index(PARSER_LINE)
    assert (built / "tests" / "test.sh").read_bytes().splitlines(keepends=True) == (
        before[:at] + INSTALL_LINES + before[at:]
    )


def test_a_rebench_test_sh_with_crlf_lines_gains_crlf_lines(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    test_sh = source / "owner__repo-1" / "tests" / "test.sh"
    test_sh.write_bytes(REBENCH_TEST_SH.replace(b"\n", b"\r\n"))

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes") / "owner__repo-1"

    added = b"".join(line.replace(b"\n", b"\r\n") for line in INSTALL_LINES)
    assert (built / "tests" / "test.sh").read_bytes() == test_sh.read_bytes().replace(
        PARSER_LINE.replace(b"\n", b"\r\n"), added + PARSER_LINE.replace(b"\n", b"\r\n")
    )


@pytest.mark.parametrize(
    "rewrite",
    [
        lambda text: text.replace(PARSER_LINE, b""),
        lambda text: text.replace(PARSER_LINE, b"  " + PARSER_LINE),
        lambda text: text.replace(PARSER_LINE, PARSER_LINE * 2),
        None,
    ],
    ids=["no-line", "indented", "twice", "no-test-sh"],
)
def test_a_rebench_test_sh_without_the_one_parser_line_is_refused_naming_it_and_changes_nothing(
    tmp_path: Path, rewrite
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1", "owner__repo-2"])
    earlier = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")
    test_sh = source / "owner__repo-2" / "tests" / "test.sh"
    if rewrite is None:
        test_sh.unlink()
    else:
        test_sh.write_bytes(rewrite(test_sh.read_bytes()))
    before = every_file(earlier)

    with pytest.raises(LaneError) as error:
        lanes.check_buildable(lanes.REBENCH, source, tmp_path / "lanes")
    with pytest.raises(LaneError):
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert str(error.value).startswith(f"{test_sh}: ")
    assert "install Python" in str(error.value)
    assert every_file(earlier) == before


def test_a_rebench_tests_directory_that_is_a_link_is_refused_and_the_download_left_alone(
    tmp_path: Path,
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    tests = source / "owner__repo-1" / "tests"
    shutil.move(tests, source / "owner__repo-1" / "real-tests")
    tests.symlink_to("real-tests")
    downloaded = every_file(source)

    with pytest.raises(LaneError) as error:
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert str(error.value).startswith(f"{tests}: ")
    assert every_file(source) == downloaded


# A PATH holding only these stand-ins, so the host's own python3 and apt-get are never found.
FAKE_APT_GET = """\
#!/bin/sh
echo "apt-get $*" >> "$CALLS"
if [ "$1" = install ]; then
  [ "$APT" = works ] || exit 100
  printf '#!/bin/sh\\necho "python3 $*"\\n' > "${0%/*}/python3"
  /bin/chmod +x "${0%/*}/python3"
fi
"""


@pytest.mark.parametrize(
    "has_python, apt, calls, output",
    [
        (False, "works", ["apt-get update -qq", "apt-get install -y -qq --no-install-recommends python3"], "python3 parser.py"),
        (False, "fails", ["apt-get update -qq", "apt-get install -y -qq --no-install-recommends python3"], "uv run parser.py"),
        (True, "works", [], "python3 parser.py"),
    ],
    ids=["installs-python", "apt-fails-so-uv-runs-it", "python-already-there"],
)
def test_the_copys_test_sh_runs_its_parser_on_pythons_from_apt_and_falls_back_to_uv(
    tmp_path: Path, has_python: bool, apt: str, calls: list[str], output: str
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])
    (source / "owner__repo-1" / "tests" / "test.sh").write_bytes(
        b"set +e\n" + PARSER_LINE + b"  python3 parser.py\nelse\n  echo uv run parser.py\nfi\n"
    )
    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes") / "owner__repo-1"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "apt-get").write_text(FAKE_APT_GET)
    (bin_dir / "apt-get").chmod(0o755)
    if has_python:
        (bin_dir / "python3").write_text('#!/bin/sh\necho "python3 $*"\n')
        (bin_dir / "python3").chmod(0o755)
    calls_file = tmp_path / "calls"

    ran = subprocess.run(
        ["/bin/bash", str(built / "tests" / "test.sh")],
        env={"PATH": str(bin_dir), "CALLS": str(calls_file), "APT": apt},
        capture_output=True,
        text=True,
    )

    assert ran.stdout.splitlines()[-1] == output, ran.stdout + ran.stderr
    assert (calls_file.read_text().splitlines() if calls_file.exists() else []) == calls


def test_harbor_grades_a_rebench_copy_in_a_separate_verifier_and_the_download_in_shared_mode(
    tmp_path: Path,
):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    copied = TaskConfig.model_validate_toml((built / "owner__repo-1" / "task.toml").read_text())
    downloaded = TaskConfig.model_validate_toml((source / "owner__repo-1" / "task.toml").read_text())
    assert resolve_task_verifier_mode(copied) == VerifierEnvironmentMode.SEPARATE
    # Harbor's oracle leaves no patch for a separate verifier, so a check of it takes the download.
    assert resolve_task_verifier_mode(downloaded) == VerifierEnvironmentMode.SHARED


def test_a_rebench_task_toml_gains_one_line_in_its_verifier_table(tmp_path: Path):
    source = make_rebench(tmp_path / "source", ["owner__repo-1"])

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    original = (source / "owner__repo-1" / "task.toml").read_text().splitlines()
    copied = (built / "owner__repo-1" / "task.toml").read_text().splitlines()
    assert [line for line in copied if line not in (NO_NETWORK, SEPARATE)] == original
    assert copied[copied.index("[verifier]") + 1] == SEPARATE


def test_a_rebench_task_with_no_verifier_table_gains_one(tmp_path: Path):
    toml = REBENCH_TOML.replace("[verifier]\ntimeout_sec = 3000.0\ncollect = []\n", "")
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    expected = toml_of(source / "owner__repo-1")
    expected["agent"]["network_mode"] = "no-network"
    expected["verifier"] = {**expected["verifier"], "environment_mode": "separate"}
    assert toml_of(built / "owner__repo-1") == expected


def test_a_rebench_task_already_graded_in_a_separate_verifier_is_left_as_it_is(tmp_path: Path):
    toml = REBENCH_TOML.replace("[verifier]\n", f"[verifier]\n{SEPARATE}\n")
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    built = lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    copied = (built / "owner__repo-1" / "task.toml").read_text().splitlines()
    assert copied.count(SEPARATE) == 1


@pytest.mark.parametrize(
    "verifier",
    ['environment_mode = "shared"', "environment = { cpus = 2 }"],
    ids=["shared", "its-own-environment"],
)
def test_a_rebench_task_whose_verifier_sets_its_own_sandbox_is_refused_naming_it(
    tmp_path: Path, verifier: str
):
    toml = REBENCH_TOML.replace("[verifier]\n", f"[verifier]\n{verifier}\n")
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    with pytest.raises(LaneError) as error:
        lanes.build(lanes.REBENCH, source, tmp_path / "lanes")

    assert str(error.value).startswith(f"{source / 'owner__repo-1' / 'task.toml'}: ")


def test_the_lane_checks_read_a_tasks_memory_as_harbor_does(tmp_path: Path):
    toml = REBENCH_TOML.replace("cpus = 1\nmemory_mb = 4096\n", 'cpus = 4\nmemory = "8G"\n')
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)

    assert lanes.needs(lanes.read_tasks([source / "owner__repo-1"])) == (4, 8192)


@pytest.mark.parametrize("memory", ['"8 gigabytes"', "8"])
def test_a_memory_harbor_cannot_read_is_an_error_naming_the_task(tmp_path: Path, memory: str):
    toml = REBENCH_TOML.replace("memory_mb = 4096\n", f"memory = {memory}\n")
    source = make_rebench(tmp_path / "source", ["owner__repo-1"], toml)
    toml = source / "owner__repo-1" / "task.toml"

    with pytest.raises(LaneError) as error:
        lanes.needs(lanes.read_tasks([source / "owner__repo-1"]))

    assert str(error.value).startswith(f"{toml}: [environment] memory is ")


# atlas-rf

ATLAS_TASKS = Path(__file__).resolve().parent / "atlas_tasks"
ATLAS_TASK = "task-69391d8d1ce51c407be1e531"
EVALUATE = "tests/evaluate_rubrics.py"
OPENAI_CALL = b"OpenAI(api_key=api_key, base_url=base_url)"
COPILOT_CALL = (
    b'OpenAI(api_key=api_key, base_url=base_url, default_headers={"Copilot-Integration-Id":'
    b' "copilot-developer-cli"})'
)


def make_atlas(root: Path) -> Path:
    """A download holding one SWE Atlas task as `harbor download` writes it, less the files the lane never reads."""
    shutil.copytree(ATLAS_TASKS, root)
    return root


def test_the_atlas_rf_lane_holds_a_copy_of_each_task_and_nothing_else(tmp_path: Path):
    source = make_atlas(tmp_path / "swe-atlas-rf")

    built = lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert built == tmp_path / "lanes" / "atlas-rf"
    assert [entry.name for entry in built.iterdir()] == [ATLAS_TASK]


def test_an_atlas_rf_copy_differs_from_its_task_in_its_task_toml_the_judges_client_and_its_judge_line_alone(
    tmp_path: Path,
):
    source = make_atlas(tmp_path / "source")

    built = lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes") / ATLAS_TASK

    original, copied = every_file(source / ATLAS_TASK), every_file(built)
    assert copied.keys() == original.keys()
    assert [path for path in original if copied[path] != original[path]] == [
        "task.toml", EVALUATE, "tests/test.sh"
    ]
    # Copilot's API refuses every call that does not send the header, with a 400.
    assert copied[EVALUATE].count(COPILOT_CALL) == 1
    assert copied[EVALUATE].replace(COPILOT_CALL, OPENAI_CALL) == original[EVALUATE]
    before = original["tests/test.sh"].splitlines(keepends=True)
    after = copied["tests/test.sh"].splitlines(keepends=True)
    assert len(after) == len(before)
    assert [(old, new) for old, new in zip(before, after) if old != new] == [(JUDGE_LINE, NO_JUDGE_LINE)]


JUDGE_LINE = b'python3 /tests/evaluate_rubrics.py || echo "evaluate_rubrics.py exited non-zero"\n'
NO_JUDGE_LINE = b'echo "The rubric judge runs on the host, after this script"\n'


def test_an_atlas_rf_test_sh_without_exactly_one_judge_line_is_refused_naming_it(tmp_path: Path):
    source = make_atlas(tmp_path / "source")
    test_sh = source / ATLAS_TASK / "tests" / "test.sh"
    test_sh.write_bytes(test_sh.read_bytes().replace(JUDGE_LINE, b""))

    with pytest.raises(LaneError) as error:
        lanes.check_buildable(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert str(error.value) == (
        f"{test_sh}: has 0 lines that are {JUDGE_LINE.decode().strip()}, so the lane cannot run its"
        " rubric judge on the host; it takes a test.sh with exactly one"
    )


def test_an_atlas_rf_task_toml_drops_the_judges_settings_and_changes_the_agents_network_and_verifiers_mode_alone(
    tmp_path: Path,
):
    source = make_atlas(tmp_path / "source")

    built = lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes")

    expected = toml_of(source / ATLAS_TASK)
    expected["agent"]["network_mode"] = "no-network"
    expected["verifier"] = {**expected["verifier"], "environment_mode": "separate", "env": {}}
    assert toml_of(built / ATLAS_TASK) == expected


def test_harbor_reads_an_atlas_rf_copy_with_a_closed_agent_and_a_public_separate_verifier(tmp_path: Path):
    source = make_atlas(tmp_path / "source")

    built = lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes")

    task = TaskConfig.model_validate_toml((built / ATLAS_TASK / "task.toml").read_text())
    mode = resolve_task_verifier_mode(task)
    plan = resolve_trial_network_plan(
        task, TrialAgentConfig(), TrialEnvironmentConfig(), TrialVerifierConfig(), None,
        verifier_mode=mode,
    )
    assert mode == VerifierEnvironmentMode.SEPARATE
    assert plan.agent_phase.network_mode == NetworkMode.NO_NETWORK
    # test.sh installs openai from PyPI where the image lacks it, as the task does.
    assert plan.verifier_phase.network_mode == NetworkMode.PUBLIC


def test_an_atlas_rf_copy_reads_nothing_from_harbors_environment(tmp_path: Path):
    source = make_atlas(tmp_path / "source")

    built = lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert config.host_variables(lanes.read_tasks([built / ATLAS_TASK])) == ()


def test_the_lane_checks_read_an_atlas_rf_tasks_cpus_and_memory(tmp_path: Path):
    source = make_atlas(tmp_path / "source")

    assert lanes.needs(lanes.read_tasks(lanes.lane_tasks(lanes.ATLAS_RF, source))) == (16, 16384)


@pytest.mark.parametrize(
    "calls, change",
    [
        (0, lambda text: text.replace(OPENAI_CALL, b"OpenAI(api_key=api_key)")),
        (2, lambda text: text + b"# " + OPENAI_CALL + b"\n"),
    ],
    ids=["none", "two"],
)
def test_an_evaluate_rubrics_without_exactly_one_openai_call_is_refused_naming_it(
    tmp_path: Path, calls: int, change
):
    source = make_atlas(tmp_path / "source")
    evaluate = source / ATLAS_TASK / EVALUATE
    evaluate.write_bytes(change(evaluate.read_bytes()))
    built = lanes.build(lanes.ATLAS_RF, make_atlas(tmp_path / "earlier"), tmp_path / "lanes")
    before = every_file(built / ATLAS_TASK)

    with pytest.raises(LaneError) as error:
        lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert str(error.value) == (
        f"{evaluate}: calls OpenAI(api_key=api_key, base_url=base_url) {calls} times, so the lane"
        " cannot send Copilot's integration header from it; it takes a file that calls it once"
    )
    assert every_file(built / ATLAS_TASK) == before


@pytest.mark.parametrize(
    "line",
    [
        'EVAL_API_KEY = "${OPENAI_API_KEY}"',
        'EVAL_BASE_URL = "${OPENAI_API_BASE}"',
        'EVAL_MODEL = "${EVAL_MODEL:-anthropic/claude-opus-4-5-20251101}"',
    ],
)
def test_an_atlas_rf_task_toml_without_one_of_the_judges_settings_is_refused_naming_it(
    tmp_path: Path, line: str
):
    source = make_atlas(tmp_path / "source")
    toml = source / ATLAS_TASK / "task.toml"
    toml.write_text(toml.read_text().replace(line + "\n", ""))

    with pytest.raises(LaneError) as error:
        lanes.check_buildable(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert str(error.value) == (
        f"{toml}: has 0 lines that are {line}, so the lane cannot run its rubric judge on the"
        " host; it takes a task.toml with exactly one"
    )


def test_an_atlas_rf_task_toml_whose_judges_settings_are_outside_verifier_env_is_refused_naming_it(
    tmp_path: Path,
):
    source = make_atlas(tmp_path / "source")
    toml = source / ATLAS_TASK / "task.toml"
    moved = 'EVAL_MODEL = "${EVAL_MODEL:-anthropic/claude-opus-4-5-20251101}"\n'
    text = toml.read_text().replace(moved, "")
    toml.write_text(text.replace("[environment.env]\n", f"[environment.env]\n{moved}"))

    with pytest.raises(LaneError) as error:
        lanes.check_buildable(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert str(error.value) == (
        f"{toml}: its rubric judge's settings cannot be removed without changing anything else,"
        " so they must be removed by hand"
    )


def test_an_atlas_rf_tests_directory_that_is_a_link_is_refused_and_the_download_left_alone(
    tmp_path: Path,
):
    source = make_atlas(tmp_path / "source")
    tests = source / ATLAS_TASK / "tests"
    shutil.move(tests, tmp_path / "shared-tests")
    tests.symlink_to(tmp_path / "shared-tests")
    before = (tmp_path / "shared-tests" / "evaluate_rubrics.py").read_bytes()

    with pytest.raises(LaneError) as error:
        lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert str(error.value) == f"{tests}: a link, so the lane cannot write into a copy of it"
    assert (tmp_path / "shared-tests" / "evaluate_rubrics.py").read_bytes() == before


def test_the_atlas_rf_check_lane_holds_only_the_first_task_by_name(tmp_path: Path):
    source = make_atlas(tmp_path / "source")
    shutil.copytree(source / ATLAS_TASK, source / "task-00000000000000000000000a")

    built = lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes", check=True)

    assert built == tmp_path / "lanes" / "atlas-rf-check"
    assert [entry.name for entry in built.iterdir()] == ["task-00000000000000000000000a"]


BASH_TASK = lanes.atlas_rf.BASH_ENTRYPOINT[0]
COMPOSE = "environment/docker-compose.yaml"


def make_bash_atlas(root: Path) -> Path:
    """A download holding the fixture task under the name of a task whose image's entrypoint is /bin/bash."""
    root.mkdir()
    shutil.copytree(ATLAS_TASKS / ATLAS_TASK, root / BASH_TASK)
    return root


def test_an_atlas_rf_copy_of_a_task_whose_image_runs_bash_adds_a_compose_file_clearing_its_entrypoint(
    tmp_path: Path,
):
    plain = lanes.build(lanes.ATLAS_RF, make_atlas(tmp_path / "plain"), tmp_path / "plain-lanes")
    bash = lanes.build(lanes.ATLAS_RF, make_bash_atlas(tmp_path / "bash"), tmp_path / "bash-lanes")

    copied = every_file(bash / BASH_TASK)
    assert copied.pop(COMPOSE) == b"services:\n  main:\n    entrypoint: []\n"
    assert copied == every_file(plain / ATLAS_TASK)


def test_an_atlas_rf_task_whose_image_runs_bash_and_has_a_compose_file_is_refused_naming_it(
    tmp_path: Path,
):
    source = make_bash_atlas(tmp_path / "source")
    compose = source / BASH_TASK / COMPOSE
    compose.write_text("services:\n  db:\n    image: mariadb\n")

    with pytest.raises(LaneError) as error:
        lanes.check_buildable(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert str(error.value) == (
        f"{compose}: the lane would replace it to clear the image's entrypoint, so it must be"
        " changed by hand"
    )


def test_an_atlas_rf_environment_directory_that_is_a_link_is_refused_and_the_download_left_alone(
    tmp_path: Path,
):
    source = make_bash_atlas(tmp_path / "source")
    environment = source / BASH_TASK / "environment"
    shutil.move(environment, tmp_path / "shared-environment")
    environment.symlink_to(tmp_path / "shared-environment")

    with pytest.raises(LaneError) as error:
        lanes.build(lanes.ATLAS_RF, source, tmp_path / "lanes")

    assert str(error.value) == f"{environment}: a link, so the lane cannot write into a copy of it"
    assert [entry.name for entry in (tmp_path / "shared-environment").iterdir()] == ["Dockerfile"]


@pytest.mark.parametrize("cleared, running", [(False, False), (True, True)], ids=["task", "copy"])
def test_harbors_docker_compose_keeps_a_bash_image_running_only_with_the_copys_compose_file(
    tmp_path: Path, cleared: bool, running: bool
):
    require_docker()
    image = "swe-drill-test/entrypoint:bash"
    built = subprocess.run(
        ["docker", "build", "-q", "-t", image, "-"],
        input='FROM ubuntu:24.04\nENTRYPOINT ["/bin/bash"]\n',
        capture_output=True,
        text=True,
    )
    assert built.returncode == 0, f"cannot build {image}: {built.stderr}"
    files = ["-f", str(COMPOSE_PREBUILT_PATH)]
    if cleared:
        copy = lanes.build(lanes.ATLAS_RF, make_bash_atlas(tmp_path / "source"), tmp_path / "lanes")
        files += ["-f", str(copy / BASH_TASK / COMPOSE)]
    project = ["docker", "compose", "-p", f"swe-drill-entrypoint-{tmp_path.name.lower()}", *files]
    env = {**os.environ, "PREBUILT_IMAGE_NAME": image}
    try:
        subprocess.run([*project, "up", "-d"], env=env, capture_output=True, check=True)
        # A container whose command bash cannot run has exited by now.
        time.sleep(2)
        state = subprocess.run(
            [*project, "ps", "-a", "--format", "{{.State}}"], env=env, capture_output=True, text=True, check=True
        )
        assert (state.stdout.strip() == "running") is running, state.stdout
    finally:
        subprocess.run([*project, "down", "-t", "0"], env=env, capture_output=True)


# A SlopCodeBench task as revision 4 lays one out, with as many steps as the task has there.
SCB_HEAD = """schema_version = "1.1"

[task]
name = "gabeorlanski/{name}"

[environment]
cpus = 1
memory_mb = 2048
allow_internet = true
workdir = "/app"

[agent]
timeout_sec = 7200.0

[verifier]
timeout_sec = 3600.0
"""
SCB_STEP = """
[[steps]]
name = "checkpoint_{n}"
min_reward = { core_pass_rate = 0.0, strict_pass_rate = 0.0 }

[steps.verifier]
timeout_sec = 3600.0
"""
SCB_TOML = SCB_HEAD + "{steps}"
SCB_DOCKERFILE = (
    "FROM ghcr.io/astral-sh/uv:python3.12-trixie-slim\n"
    'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"\n'
    "WORKDIR /app\n"
)


def make_slopcodebench(
    root: Path, names: list[str], toml: str = SCB_TOML, dockerfile: str = SCB_DOCKERFILE, steps: int | None = None
) -> Path:
    for name in names:
        count = steps if steps is not None else lanes.slopcodebench.CHECKPOINTS[name]
        task = root / name
        (task / "environment").mkdir(parents=True)
        written = toml.replace("{steps}", "".join(SCB_STEP.replace("{n}", str(n)) for n in range(1, count + 1)))
        (task / "task.toml").write_text(written.replace("{name}", name))
        (task / "environment" / "Dockerfile").write_text(dockerfile)
        for step in (f"checkpoint_{n}" for n in range(1, count + 1)):
            (task / "steps" / step / "tests").mkdir(parents=True)
            (task / "steps" / step / "instruction.md").write_text(f"Build {name}, {step}.\n")
            (task / "steps" / step / "tests" / "test.sh").write_text("#!/bin/bash\nexit 0\n")
    (root / "metric.py").write_text("# the dataset's own metric\n")
    return root


def test_a_slopcodebench_copy_reaches_pypi_and_grades_every_step_in_the_agents_sandbox(tmp_path: Path):
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"])

    built = lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    copied = toml_of(built / "cfgpipe")
    original = toml_of(source / "cfgpipe")
    assert copied["agent"] == {
        "timeout_sec": 7200.0,
        "network_mode": "allowlist",
        "allowed_hosts": ["pypi.org", "files.pythonhosted.org"],
    }
    assert copied["verifier"] == {"timeout_sec": 3600.0}, "Harbor grades a step with no verifier mode in the agent's sandbox"
    assert copied["steps"] == original["steps"], "a step's own settings changed"
    assert {key: value for key, value in copied.items() if key not in ("agent", "verifier")} == {
        key: value for key, value in original.items() if key not in ("agent", "verifier")
    }
    everything_else = every_file(source / "cfgpipe")
    everything_else.pop("task.toml")
    copied_files = every_file(built / "cfgpipe")
    copied_files.pop("task.toml")
    assert copied_files == everything_else
    assert sorted(entry.name for entry in built.iterdir()) == ["cfgpipe"]


def test_a_slopcodebench_image_whose_other_instructions_nest_quotes_is_built(tmp_path: Path):
    # As code_search's Node install, which no reading of quotes but the shell's own follows.
    dockerfile = SCB_DOCKERFILE.replace(
        "WORKDIR /app", 'RUN NODE_BIN_DIR="$(dirname "$NODE_PATH")" && ln -sf "$NODE_BIN_DIR/node" /usr/local/bin/node\nWORKDIR /app'
    )
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"], dockerfile=dockerfile)

    built = lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert (built / "cfgpipe" / "environment" / "Dockerfile").read_text() == dockerfile


def test_a_slopcodebench_image_that_installs_scb_check_across_continued_lines_is_built(tmp_path: Path):
    dockerfile = SCB_DOCKERFILE.replace(
        'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
        'RUN UV_TOOL_DIR=/opt/uv-tools \\\n    uv tool install --no-cache "scb-check==0.1.3"',
    )
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"], dockerfile=dockerfile)

    built = lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert (built / "cfgpipe" / "environment" / "Dockerfile").read_text() == dockerfile


@pytest.mark.parametrize(
    "step_line",
    ['environment_mode = "shared"', 'environment_mode = "separate"'],
)
def test_a_slopcodebench_step_that_sets_its_own_verifier_mode_is_refused_naming_it(tmp_path: Path, step_line):
    toml = SCB_HEAD + SCB_STEP.replace("{n}", "1").replace(
        "[steps.verifier]\ntimeout_sec = 3600.0\n", f"[steps.verifier]\ntimeout_sec = 3600.0\n{step_line}\n"
    ) + "".join(SCB_STEP.replace("{n}", str(n)) for n in range(2, 7))
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"], toml=toml)

    with pytest.raises(LaneError) as raised:
        lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert "cfgpipe" in str(raised.value) and "checkpoint_1" in str(raised.value)


@pytest.mark.parametrize(
    "verifier_line",
    ['environment_mode = "shared"', 'environment_mode = "separate"', "environment = { cpus = 2 }"],
)
def test_a_slopcodebench_task_that_sets_its_own_verifier_mode_or_environment_is_refused_naming_it(
    tmp_path: Path, verifier_line
):
    toml = SCB_TOML.replace("[verifier]\ntimeout_sec = 3600.0\n", f"[verifier]\ntimeout_sec = 3600.0\n{verifier_line}\n")
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"], toml=toml)

    with pytest.raises(LaneError) as raised:
        lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert "cfgpipe" in str(raised.value) and "verifier" in str(raised.value)


@pytest.mark.parametrize("steps", [5, 7])
def test_a_slopcodebench_task_whose_checkpoints_are_not_revision_4s_is_refused_naming_it(tmp_path: Path, steps):
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"], steps=steps)

    with pytest.raises(LaneError) as raised:
        lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert "cfgpipe" in str(raised.value) and "revision 4" in str(raised.value)


def test_a_slopcodebench_task_revision_4_does_not_have_is_refused_naming_it(tmp_path: Path):
    source = make_slopcodebench(tmp_path / "slopcodebench", ["newcomer"], steps=3)

    with pytest.raises(LaneError) as raised:
        lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert "newcomer" in str(raised.value) and "revision 4" in str(raised.value)


def test_a_slopcodebench_task_that_sets_its_agents_network_is_refused_naming_it(tmp_path: Path):
    toml = SCB_TOML.replace(
        "[agent]\ntimeout_sec = 7200.0\n",
        '[agent]\ntimeout_sec = 7200.0\nnetwork_mode = "allowlist"\nallowed_hosts = ["example.com"]\n',
    )
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"], toml=toml)

    with pytest.raises(LaneError) as raised:
        lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert "cfgpipe" in str(raised.value)


@pytest.mark.parametrize(
    "dockerfile",
    [
        SCB_DOCKERFILE.replace("scb-check==0.1.3", "scb-check==0.1.4"),
        SCB_DOCKERFILE.replace('"scb-check==0.1.3"', "scb-check"),
        SCB_DOCKERFILE + 'RUN uv tool install "scb-check==0.1.3"\n',
        SCB_DOCKERFILE.replace("RUN UV_TOOL_DIR", "# RUN UV_TOOL_DIR"),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            'LABEL scorer="scb-check==0.1.3"',
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            'RUN true # uv tool install "scb-check==0.1.3"',
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            'RUN echo "scb-check==0.1.3"',
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            "RUN echo 'example; uv tool install scb-check==0.1.3'",
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            'RUN uv tool install "scb-check==0.1.3',
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            "RUN echo ';' uv tool install scb-check==0.1.3",
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            "RUN echo \\; uv tool install scb-check==0.1.3",
        ),
        SCB_DOCKERFILE + "RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --force 'scb-check>=0.1.3'\n",
        SCB_DOCKERFILE + "RUN pip install SCB_Check\n",
        SCB_DOCKERFILE + "RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --force 'scb__check>=0.1.3'\n",
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            "RUN true || uv tool install scb-check==0.1.3",
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            "RUN mkdir -p /opt && uv tool install scb-check==0.1.3",
        ),
        SCB_DOCKERFILE.replace(
            'RUN UV_TOOL_DIR=/opt/uv-tools uv tool install --no-cache "scb-check==0.1.3"',
            "RUN pip install --dry-run scb-check==0.1.3",
        ),
        SCB_DOCKERFILE + "RUN\tUV_TOOL_DIR=/opt/uv-tools uv tool install --force 'scb-check>=0.1.3'\n",
    ],
    ids=[
        "another-version", "unpinned", "twice", "commented-out", "outside-run", "inline-comment", "echoed",
        "quoted-command", "unclosed-quote", "quoted-operator", "escaped-operator",
        "then-a-range", "then-another-spelling", "then-a-separator-run", "short-circuited", "in-a-chain",
        "dry-run", "tab-separated",
    ],
)
def test_a_slopcodebench_image_that_installs_another_scb_check_is_refused_naming_it(tmp_path: Path, dockerfile):
    source = make_slopcodebench(tmp_path / "slopcodebench", ["cfgpipe"], dockerfile=dockerfile)

    with pytest.raises(LaneError) as raised:
        lanes.build(lanes.SLOPCODEBENCH, source, tmp_path / "lanes")

    assert "cfgpipe" in str(raised.value) and "scb-check" in str(raised.value)
