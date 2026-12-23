from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from ci_mutation_af import mutate as mu

DEMO = Path(__file__).resolve().parents[1] / "examples" / "demo"
GUARD = 'if [ "$1" = ok ]; then exit 0; fi\nexit 1\n'
STRONG = "bash guard.sh ok && ! bash guard.sh bad\n"
WEAK = "bash guard.sh ok\n"
BOTH_WAYS = [{"id": "off", "find": 'if [ "$1" = ok ]', "replace": "if true"},
             {"id": "always", "find": 'if [ "$1" = ok ]', "replace": "if false"}]


@pytest.fixture(autouse=True)
def no_step_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Example Person",
                    "-c", "user.email=person@example.com", "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True)


def table(mutations: list[dict] = BOTH_WAYS, **extra) -> dict:
    return {"targets": [{"name": "guard", "kind": "hand", "path": "guard.sh",
                         "watch": ["guard.sh"], "copy": ["guard.sh", "test.sh"],
                         "test": "bash test.sh", "mutations": mutations}], **extra}


def make_repo(tmp_path: Path, test: str = STRONG, config: dict | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "guard.sh").write_text(GUARD)
    (repo / "test.sh").write_text(test)
    (repo / mu.CONFIG_NAME).write_text(yaml.safe_dump(config or table()))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "start")
    return repo


def run(repo: Path, tmp_path: Path) -> tuple[int, dict]:
    out = tmp_path / "results.json"
    rc = mu.main(["--repo", str(repo), "run", "guard", "--results", str(out)])
    return rc, json.loads(out.read_text())


def test_a_strong_test_kills_the_guard_both_ways(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    rc, data = run(repo, tmp_path)
    assert (rc, data["scores"][0]["killed"], data["scores"][0]["percent"]) == (0, 2, 100.0)
    assert (repo / "guard.sh").read_text() == GUARD


def test_a_weak_test_lets_the_removed_guard_survive(tmp_path: Path) -> None:
    rc, data = run(make_repo(tmp_path, WEAK), tmp_path)
    assert (rc, data["scores"][0]["survivors"]) == (1, ["off"])


def test_a_listed_survivor_passes(tmp_path: Path) -> None:
    entry = {"target": "guard", "mutant": "off", "reason": "made up for this test"}
    rc, data = run(make_repo(tmp_path, WEAK, table(equivalent=[entry])), tmp_path)
    assert (rc, data["scores"][0]["equivalent"], data["stale"]) == (0, ["off"], [])


def test_an_entry_for_a_killed_mutant_is_stale(tmp_path: Path) -> None:
    entry = {"target": "guard", "mutant": "off", "reason": "made up for this test"}
    rc, data = run(make_repo(tmp_path, STRONG, table(equivalent=[entry])), tmp_path)
    assert rc == 1 and len(data["stale"]) == 1


@pytest.mark.parametrize("find", ["no such text", "exit"])  # 0 hits, 2 hits
def test_a_stale_find_string_is_unknown(tmp_path: Path, find: str) -> None:
    config = table([{"id": "m", "find": find, "replace": "x"}])
    rc, data = run(make_repo(tmp_path, STRONG, config), tmp_path)
    assert rc == 3 and "occurs" in data["unknown"][0]


def test_a_red_baseline_is_unknown(tmp_path: Path) -> None:
    rc, data = run(make_repo(tmp_path, "exit 1\n"), tmp_path)
    assert rc == 3 and "UNMUTATED" in data["unknown"][0]


def test_a_symlinked_target_is_not_written_through(tmp_path: Path) -> None:
    outside = tmp_path / "outside.sh"
    outside.write_text(GUARD)
    repo = make_repo(tmp_path)
    (repo / "guard.sh").unlink()
    (repo / "guard.sh").symlink_to(outside)
    git(repo, "add", ".")
    rc, data = run(repo, tmp_path)
    assert rc == 3 and "symlink" in data["unknown"][0]
    assert outside.read_text() == GUARD


def test_the_step_summary_is_appended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    run(make_repo(tmp_path), tmp_path)
    assert "## Mutation testing" in summary.read_text()


# ----- configuration


@pytest.mark.parametrize("config, message", [
    ({"targets": []}, "non-empty"),
    (table([]), "needs copy, test, mutations"),
    (table(equivalent=[{"target": "nope", "mutant": "m", "reason": "r"}]), "names no target"),
    (table(equivalent=[{"target": "guard", "mutant": "m", "reason": " "}]), "one-line reason"),
    (table(colour="blue"), "colour"),
    ({"targets": [{**table()["targets"][0], "path": "../guard.sh"}]}, "relative path"),
    ({"targets": [{**table()["targets"][0], "also_copy": ["../x"]}]}, "relative path"),
    ({"targets": [{**table()["targets"][0], "path": 5}]}, "path must be a string"),
    ({"targets": 5}, "must be a list"),
    (table(base=5), "base must be a string"),
    (table(timeout_floor_s="soon"), "timeout_floor_s must be a number"),
])
def test_a_bad_configuration_is_refused(tmp_path: Path, config: dict, message: str) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(mu.ConfigError, match=message):
        mu.load_config(path)


def test_a_missing_configuration_exits_2(tmp_path: Path, capsys) -> None:
    assert mu.main(["--repo", str(tmp_path), "list"]) == 2
    assert "no configuration file" in capsys.readouterr().err


def test_targets_resolve_by_name_and_by_path() -> None:
    targets = mu.load_config(DEMO / mu.CONFIG_NAME).targets
    assert mu.resolve(targets, "booking-guards", DEMO).path == "book.sh"
    assert mu.resolve(targets, str(DEMO / "seats" / "rows.py"), DEMO).name == "row-gates"
    with pytest.raises(mu.ConfigError):
        mu.resolve(targets, "no-such-target", DEMO)


# ----- changed


def commit_change(repo: Path, name: str) -> None:
    git(repo, "checkout", "-q", "-b", "work")
    with open(repo / name, "a") as f:
        f.write("# edit\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "edit")


@pytest.mark.parametrize("name, base, expected", [
    ("guard.sh", "main", "1 target(s) touched"),
    ("README.md", "main", "0 target(s) touched"),
    (mu.CONFIG_NAME, "main", "1 target(s) because the configuration changed"),
    ("README.md", "no-such-ref", "1 target(s) because the diff is unreadable"),
])
def test_changed_picks_targets_from_the_diff(tmp_path: Path, capsys, name, base, expected) -> None:
    repo = make_repo(tmp_path)
    commit_change(repo, name)
    assert mu.main(["--repo", str(repo), "changed", "--base", base]) == 0
    assert expected in capsys.readouterr().out


# ----- mutmut

MUTMUT_OUT = """\
    rows.x_gate_row__mutmut_1: killed
    rows.x_gate_row__mutmut_2: survived
    rows.x_gate_seat__mutmut_1: no tests
    rows.x_parse__mutmut_1: not checked
"""


def test_mutmut_results_are_filtered_by_the_select_glob() -> None:
    score = mu.score_mutmut("a", mu.parse_mutmut_results(MUTMUT_OUT, "rows.x_gate_*"), 1.0)
    assert (score.killed, score.survived, score.not_covered, score.percent) == (1, 1, 1, 33.3)


@pytest.mark.parametrize("select, message", [("nothing.x_*", "no mutant"), ("*", "not checked")])
def test_mutmut_without_a_full_score_is_unknown(select: str, message: str) -> None:
    with pytest.raises(mu.Unknown, match=message):
        mu.score_mutmut("a", mu.parse_mutmut_results(MUTMUT_OUT, select), 1.0)


# ----- the shipped example, end to end (the mutmut half needs uv and, first time, the network)


@pytest.mark.parametrize("target", ["booking-guards", "row-gates"])
def test_the_example_kills_every_mutant(tmp_path: Path, target: str) -> None:
    repo = tmp_path / "demo"
    shutil.copytree(DEMO, repo, ignore=shutil.ignore_patterns("__pycache__"))
    git(repo, "init", "-q")
    git(repo, "add", ".")
    out = tmp_path / "results.json"
    rc = mu.main(["--repo", str(repo), "run", target, "--results", str(out)])
    data = json.loads(out.read_text())
    assert rc == 0, data
    assert data["scores"][0]["killed"] == data["scores"][0]["total"] > 0
