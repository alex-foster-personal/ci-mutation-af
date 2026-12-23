"""Mutation testing for the guards in a repository.

A guard nothing tests is a guard in name only, so each mutant is one guard broken on purpose, in a
temporary copy of the tracked files. The target's own tests must then fail (killed). A mutant they
pass has survived, and the run lists it.

Exit codes: 0 every mutant killed or listed equivalent, 1 a mutant survived or an equivalent entry
is stale, 2 usage or configuration error, 3 UNKNOWN (could not measure).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

CONFIG_NAME = "ci-mutation-af.yaml"
BASELINE_TIMEOUT_S = 1800
MUTMUT_TIMEOUT_S = 3600


class Unknown(RuntimeError):
    """The run could not measure: never a score."""


class ConfigError(Exception):
    """The configuration file is missing or wrong."""


@dataclass(frozen=True)
class Mutation:
    id: str
    find: str
    replace: str


@dataclass(frozen=True)
class Target:
    name: str
    kind: str
    path: str
    watch: list[str]
    copy: list[str] = field(default_factory=list)
    test: str = ""
    mutations: list[Mutation] = field(default_factory=list)
    workdir: str = ""
    tests: list[str] = field(default_factory=list)
    also_copy: list[str] = field(default_factory=list)
    select: str = ""


@dataclass(frozen=True)
class Equivalent:
    target: str
    mutant: str
    reason: str


@dataclass(frozen=True)
class Config:
    targets: list[Target]
    equivalents: list[Equivalent]
    base: str = "origin/main"
    mutmut: str = "mutmut==3.8.0"
    pytest: str = "pytest==9.1.1"
    timeout_factor: float = 10  # a mutant may take this many baselines before it counts as a hang
    timeout_floor_s: float = 60


@dataclass
class Score:
    target: str
    kind: str
    killed: int
    survived: int
    timeout: int
    not_covered: int
    seconds: float
    survivors: list[str]
    equivalent: list[str] = field(default_factory=list)  # survivors listed as equivalent

    @property
    def total(self) -> int:
        return self.killed + self.survived + self.timeout + self.not_covered

    @property
    def unexplained(self) -> list[str]:
        """Survivors (and mutants no test reached) with no equivalent entry: these fail the run."""
        return [s for s in self.survivors if s not in self.equivalent]

    @property
    def percent(self) -> float:
        """Killed (timeouts count as killed: the mutant did not pass) over every mutant made,
        less the ones recorded as equivalent (no test can kill those)."""
        made = self.total - len(self.equivalent)
        return round(100 * (self.killed + self.timeout) / made, 1) if made else 0.0


# ----- configuration


def _is_inside(rel: str) -> bool:
    return not os.path.isabs(rel) and ".." not in Path(rel).parts


def _target(raw: dict) -> Target:
    if not isinstance(raw, dict):
        raise ConfigError("each target must be a mapping")
    name = raw.get("name", "(unnamed)")
    try:
        mutations = [Mutation(**m) for m in raw.get("mutations") or []]
        target = Target(**{**raw, "mutations": mutations})
    except TypeError as exc:
        raise ConfigError(f"target {name}: {exc}") from exc
    for key in ("name", "path", "test", "workdir", "select"):
        if not isinstance(getattr(target, key), str):
            raise ConfigError(f"target {name}: {key} must be a string")
    if target.kind == "hand":
        if not (target.copy and target.test and mutations):
            raise ConfigError(f"target {name}: kind hand needs copy, test, mutations")
    elif target.kind == "mutmut":
        if not (target.workdir and target.tests and target.select):
            raise ConfigError(f"target {name}: kind mutmut needs workdir, tests, select")
    else:
        raise ConfigError(f"target {name}: unknown kind {target.kind!r}")
    for key in ("watch", "copy", "tests", "also_copy"):
        value = getattr(target, key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"target {name}: {key} must be a list of strings")
    for rel in [target.path, target.workdir, *target.copy, *target.also_copy]:
        if rel and not _is_inside(rel):
            raise ConfigError(f"target {name}: {rel!r} must be a relative path without '..'")
    ids = [m.id for m in mutations]
    if len(ids) != len(set(ids)):
        raise ConfigError(f"target {name}: mutation ids must be unique")
    for m in mutations:
        if not all(isinstance(v, str) for v in (m.id, m.find, m.replace)) or not m.find:
            raise ConfigError(f"target {name}: id, find and replace must be strings, find not empty")
        if m.find == m.replace:
            raise ConfigError(f"target {name}: mutation {m.id} changes nothing")
    return target


def load_config(path: Path) -> Config:
    if not path.is_file():
        raise ConfigError(f"no configuration file at {path}; create {CONFIG_NAME} in the "
                          f"repository root or pass --config")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict) or not raw.get("targets"):
        raise ConfigError(f"{path.name} needs a non-empty 'targets' list")
    if not isinstance(raw["targets"], list):
        raise ConfigError(f"{path.name}: 'targets' must be a list")
    targets = [_target(t) for t in raw.pop("targets")]
    names = [t.name for t in targets]
    if len(names) != len(set(names)):
        raise ConfigError("target names must be unique")
    try:
        equivalents = [Equivalent(**e) for e in raw.pop("equivalent", None) or []]
        config = Config(targets, equivalents, **raw)
    except TypeError as exc:
        raise ConfigError(f"{path.name}: {exc}") from exc
    for key in ("base", "mutmut", "pytest"):
        if not isinstance(getattr(config, key), str):
            raise ConfigError(f"{path.name}: {key} must be a string")
    for key in ("timeout_factor", "timeout_floor_s"):
        if not isinstance(getattr(config, key), (int, float)):
            raise ConfigError(f"{path.name}: {key} must be a number")
    for e in equivalents:
        if e.target not in names:
            raise ConfigError(f"equivalent entry {e.target}:{e.mutant} names no target")
        if not isinstance(e.reason, str) or not e.reason.strip() or "\n" in e.reason.strip():
            raise ConfigError(f"equivalent entry {e.target}:{e.mutant} needs a one-line reason")
    return config


def apply_equivalents(scores: list[Score], entries: list[Equivalent]) -> list[str]:
    """Mark listed survivors equivalent; return the STALE entries (scored target, not a survivor).

    An entry for a target this run did not score is left alone: it was not measured."""
    stale = []
    for s in scores:
        for e in (e for e in entries if e.target == s.target):
            if e.mutant in s.survivors:
                s.equivalent.append(e.mutant)
            else:
                stale.append(f"{e.target}:{e.mutant} is listed equivalent but was not a survivor "
                             f"this run (killed, or no longer made): re-triage it and remove the "
                             f"entry")
    return stale


def resolve(targets: list[Target], key: str, repo: Path) -> Target:
    """A target by name, mutated file, or (for mutmut) a path inside its workdir."""
    rel = key
    if Path(key).exists():
        rel = Path(os.path.relpath(Path(key).resolve(), repo.resolve())).as_posix()
    hits = [t for t in targets if key == t.name]
    if not hits:
        hits = [t for t in targets if rel == t.path
                or (t.workdir and (rel == t.workdir or rel.startswith(t.workdir + "/")))]
    if len(hits) != 1:
        names = ", ".join(t.name for t in targets)
        raise ConfigError(f"{key!r} names {len(hits)} targets; known: {names}")
    return hits[0]


# ----- git and subprocesses


def changed_paths(base: str, repo: Path) -> list[str]:
    """Committed paths changed between the merge base with `base` and HEAD, relative to `repo`.

    Raises CalledProcessError when git cannot answer (an unknown base, a shallow clone): the
    caller turns that into every target, never into an empty subset."""
    git = ["git", "-C", str(repo)]
    merge_base = subprocess.run([*git, "merge-base", base, "HEAD"], check=True,
                                capture_output=True, text=True).stdout.strip()
    out = subprocess.run([*git, "diff", "--name-only", "--no-renames", "--relative", "-z",
                          merge_base, "HEAD"], check=True, capture_output=True, text=True).stdout
    return sorted(p for p in out.split("\0") if p)


def copy_tracked(paths: list[str], dest: Path, repo: Path) -> None:
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--", *paths],
                         check=True, capture_output=True, text=True).stdout
    files = [f for f in out.split("\0") if f]
    if not files:
        raise Unknown(f"no tracked file under {paths}")
    for rel in files:
        src = repo / rel
        if not (src.is_file() or src.is_symlink()):
            continue  # a submodule, or a tracked file deleted from the working tree
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest / rel, follow_symlinks=False)


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}


def _run(cmd: str, cwd: Path, timeout_s: float) -> tuple[int | None, str, str]:
    """(rc, stdout, output tail); rc None on a timeout."""
    try:
        r = subprocess.run(["bash", "-c", cmd], cwd=cwd, env=_env(), capture_output=True,
                           text=True, errors="replace", timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return None, "", f"[TIMEOUT] after {timeout_s:.0f}s"
    return r.returncode, r.stdout, (r.stdout + r.stderr)[-600:]


# ----- hand mutations


def run_hand(target: Target, repo: Path, config: Config) -> Score:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="mutate-") as tmp:
        work = Path(tmp).resolve()
        copy_tracked(target.copy, work, repo)
        script = work / target.path
        if not script.is_file():
            raise Unknown(f"{target.name}: {target.path} is not among the tracked `copy` paths")
        if script.resolve() != script:
            raise Unknown(f"{target.name}: {target.path} goes through a symlink; name the real file")
        original = script.read_bytes().decode("utf-8")
        for m in target.mutations:
            n = original.count(m.find)
            if n != 1:
                raise Unknown(f"{target.name}: mutation {m.id} find string occurs {n} times in "
                              f"{target.path} (the table is stale; fix the configuration)")
        cmd = target.test.replace("{repo}", shlex.quote(str(repo)))
        t0 = time.monotonic()
        rc, _, tail = _run(cmd, work, BASELINE_TIMEOUT_S)
        if rc != 0:
            raise Unknown(f"{target.name}: the UNMUTATED copy fails its own test (rc {rc}), "
                          f"so no mutant can be scored:\n{tail}")
        budget = max(config.timeout_floor_s, config.timeout_factor * (time.monotonic() - t0))
        score = Score(target.name, "hand", 0, 0, 0, 0, 0.0, [])
        for m in target.mutations:
            script.write_bytes(original.replace(m.find, m.replace).encode("utf-8"))
            rc, _, _ = _run(cmd, work, budget)
            if rc is None:
                score.timeout += 1
                verdict = "TIMEOUT"
            elif rc == 0:
                score.survived += 1
                score.survivors.append(m.id)
                verdict = "SURVIVED"
            else:
                score.killed += 1
                verdict = "killed"
            print(f"  [{verdict}] {target.name} {m.id}", flush=True)
    score.seconds = round(time.monotonic() - started, 1)
    return score


# ----- mutmut (Python)

_RESULT_LINE = re.compile(r"^\s*(\S+): (.+?)\s*$")


def parse_mutmut_results(text: str, select: str) -> dict[str, str]:
    """`mutmut results --all true` lines `name: status`, kept when the name matches select."""
    return {m[1]: m[2] for line in text.splitlines()
            if (m := _RESULT_LINE.match(line)) and fnmatch.fnmatchcase(m[1], select)}


def score_mutmut(name: str, statuses: dict[str, str], seconds: float) -> Score:
    if not statuses:
        raise Unknown(f"{name}: mutmut made no mutant matching the select glob")
    known = {"killed", "survived", "timeout", "no tests", "suspicious"}
    unexpected = sorted(set(statuses.values()) - known)
    if unexpected:
        raise Unknown(f"{name}: mutants left unscored ({', '.join(unexpected)})")

    def count(*wanted: str) -> int:
        return sum(1 for s in statuses.values() if s in wanted)

    return Score(name, "mutmut", count("killed"), count("survived"),
                 count("timeout", "suspicious"), count("no tests"), round(seconds, 1),
                 sorted(n for n, s in statuses.items() if s in ("survived", "no tests")))


def run_mutmut(target: Target, repo: Path, config: Config) -> Score:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="mutate-") as tmp:
        tmp_root = Path(tmp).resolve()
        copy_tracked([target.workdir], tmp_root, repo)
        work = tmp_root / target.workdir
        if (work / "pyproject.toml").exists():
            raise Unknown(f"{target.name}: {target.workdir} has its own pyproject.toml, which "
                          f"this tool would overwrite; point workdir at a folder without one")
        source = Path(os.path.relpath(repo / target.path, repo / target.workdir)).as_posix()
        (work / "pyproject.toml").write_text(
            "[tool.mutmut]\n"
            f"source_paths = {json.dumps([source])}\n"
            f"pytest_add_cli_args_test_selection = {json.dumps(target.tests)}\n"
            'pytest_add_cli_args = ["-p", "no:cacheprovider"]\n'
            f"also_copy = {json.dumps(target.also_copy)}\n", encoding="utf-8")
        base = (f"uv run -q --no-project --with {shlex.quote(config.mutmut)} "
                f"--with {shlex.quote(config.pytest)} mutmut")
        rc, _, tail = _run(f"{base} run {shlex.quote(target.select)}", work, MUTMUT_TIMEOUT_S)
        if rc != 0:
            raise Unknown(f"{target.name}: mutmut run exited {rc}:\n{tail}")
        rc, out, tail = _run(f"{base} results --all true", work, MUTMUT_TIMEOUT_S)
        if rc != 0:
            raise Unknown(f"{target.name}: mutmut results exited {rc}:\n{tail}")
        statuses = parse_mutmut_results(out, target.select)
    return score_mutmut(target.name, statuses, time.monotonic() - started)


# ----- CLI


def run_target(target: Target, repo: Path, config: Config) -> Score:
    print(f"== {target.name} ({target.kind}) {target.path}", flush=True)
    runner = run_hand if target.kind == "hand" else run_mutmut
    return runner(target, repo, config)


def render(scores: list[Score]) -> str:
    rows = ["| target | kind | mutants | killed | survived | equivalent | timeout | no tests | "
            "score | secs |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    rows += [f"| {s.target} | {s.kind} | {s.total} | {s.killed} | {s.survived} | "
             f"{len(s.equivalent)} | {s.timeout} | {s.not_covered} | {s.percent}% | {s.seconds} |"
             for s in scores]
    for s in scores:
        if s.unexplained:
            shown = ", ".join(s.unexplained[:40]) + (" ..." if len(s.unexplained) > 40 else "")
            rows.append(f"\n{s.target} not killed ({len(s.unexplained)}): {shown}")
        if s.equivalent:
            rows.append(f"\n{s.target} equivalent: {', '.join(s.equivalent)}")
    return "\n".join(rows)


def finish(scores: list[Score], unknowns: list[str], results: str | None,
           stale: list[str] | None = None) -> int:
    stale = stale or []
    report = render(scores) if scores else "(no target scored)"
    for s in stale:
        report += f"\n[STALE] {s}"
    for u in unknowns:
        report += f"\n[UNKNOWN] {u}"
    print(report)
    if results:
        Path(results).write_text(json.dumps(
            {"scores": [{**asdict(s), "total": s.total, "percent": s.percent} for s in scores],
             "stale": stale, "unknown": unknowns}, indent=2), encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as sink:
            sink.write("## Mutation testing\n\n" + report + "\n")
    if unknowns:
        return 3
    return 1 if stale or any(s.unexplained for s in scores) else 0


def repo_root() -> Path:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], check=True,
                             capture_output=True, text=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise ConfigError("not inside a git checkout (run from one, or pass --repo)") from exc
    return Path(out)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci-mutation-af",
                                     description="Mutation testing for the guards in a repository.")
    parser.add_argument("--repo", type=Path, help="directory in a git checkout that config paths "
                        "are relative to (default: the checkout root)")
    parser.add_argument("--config", type=Path, help=f"default: <repo>/{CONFIG_NAME}")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list the configured targets")
    run = sub.add_parser("run", help="mutate one target")
    run.add_argument("target")
    run.add_argument("--results", help="write the scores to this JSON file")
    chg = sub.add_parser("changed", help="run the targets whose watch globs the diff touches")
    chg.add_argument("--base", help="git ref to diff against (default: config 'base')")
    chg.add_argument("--results", help="write the scores to this JSON file")
    return parser


def choose_changed(config: Config, config_path: Path, repo: Path, base: str) -> list[Target]:
    try:
        diff = changed_paths(base, repo)
    except subprocess.CalledProcessError as exc:
        print(f"[WARN] the diff vs {base} is unreadable ({(exc.stderr or str(exc)).strip()})")
        chosen, why = list(config.targets), "because the diff is unreadable: every target"
        diff = []
    else:
        own = Path(os.path.relpath(config_path.resolve(), repo.resolve())).as_posix()
        if own in diff:
            chosen, why = list(config.targets), "because the configuration changed: every target"
        else:
            chosen = [t for t in config.targets
                      if any(fnmatch.fnmatchcase(p, g) for p in diff for g in t.watch)]
            why = "touched"
    print(f"[OK] {len(chosen)} target(s) {why}, from {len(diff)} changed path(s) "
          f"vs {base}: {', '.join(t.name for t in chosen) or 'none'}")
    return chosen


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        repo = (args.repo or repo_root()).resolve()
        config_path = args.config or repo / CONFIG_NAME
        config = load_config(config_path)
        if args.cmd == "list":
            for t in config.targets:
                print(f"{t.name:24} {t.kind:7} {t.path}")
            return 0
        if args.cmd == "run":
            chosen = [resolve(config.targets, args.target, repo)]
        else:
            chosen = choose_changed(config, config_path, repo, args.base or config.base)
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    scores: list[Score] = []
    unknowns: list[str] = []
    for target in chosen:
        try:
            scores.append(run_target(target, repo, config))
        except (Unknown, OSError, UnicodeError, subprocess.CalledProcessError) as exc:
            detail = getattr(exc, "stderr", None)
            unknowns.append(f"{target.name}: {exc}" + (f"\n{detail.strip()}" if detail else "")
                            if not isinstance(exc, Unknown) else str(exc))
    return finish(scores, unknowns, args.results,
                  apply_equivalents(scores, config.equivalents))
