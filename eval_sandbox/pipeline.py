"""One run, from a request to a report: find the PRs, check them, run the models, report.

`pr-eval run` and the local page both start runs through here. A run writes what it is
doing to `status` in its run.json, so the page can show it while it goes:

    collecting -> checking -> running -> done
                                      -> stopped (Ctrl-C or Stop; resume finishes it)
                                      -> failed  (with the reason)

Each PR's attempts start as soon as its own check passes, so a run is already running
attempts while it says "checking"; "running" means every check is done.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import commands, config, judge, knowledge, report, runner, runtime, tasks
from .config import ROOT
from .rundir import ACCESS, now, read_json, write_json

DEFAULT_JOBS = ROOT / "jobs"
DEFAULT_MODELS = ["claude-opus", "deepseek-v4.1-flash", "glm-5.4"]
# Models no longer offered, and the one that replaced each. A past run keeps the models it ran with (run.json
# holds them, labels and prices included), so its report reads as before; a new run, or a resumed one, can't
# name them, and Run again puts the replacement in the form.
RETIRED = {"glm-5.3-fast": "glm-5.3", "deepseek-v4.1-flash-1017-fast": "deepseek-v4.1-flash", "kimi-k3": "kimi-k3.1-pro"}
DEFAULT_LIMIT = 10
# Tries per attempt: a try the model fails is run again from scratch, up to this many in all, and the attempt is
# solved if any try solves it. Every model gets the same. Runs from before tries were recorded had one.
DEFAULT_TRIES = 3
ACTIVE = ("collecting", "checking", "running")
# An escalation run (--escalate, "Cheapest model first" on the page) climbs from its cheapest model up.
ESCALATE_NEEDS = "Cheapest model first needs at least two different models: pick another one."
# An attempt's transcript: the agent's log, its condensed trace, the model proxy's log and the prompt.
# A run on a private repository loses these PR_EVAL_PRIVATE_RETENTION_DAYS after it ends (unset: kept);
# its report and each attempt's result stay.
TRANSCRIPTS = ("agent.jsonl", "agent.stderr", "trace.json", "proxy.log", "prompt.md")

# Why a task was left out, in words: the check runs before any model, so none of these is a model's fault.
LEFT_OUT = {
    "non-discriminating": "its tests already pass without the change",
    "reference-fails": "its tests fail even with the merged change",
    "reference-apply-error": "the merged change doesn't apply",
    "setup-error": "installing dependencies failed",
    "setup-timeout": "installing dependencies timed out",
    "timeout": "its tests timed out",
    "workspace-error": "the code couldn't be unpacked",
    "request-misses-tests": "its tests need what its request never says",
}


@dataclass
class Request:
    """What a run covers: recent merged PRs from `repos`, exact ones from `pulls`, or the sample tasks."""
    repos: list[str] = field(default_factory=list)
    prs: list[int] | None = None  # these PRs of the one repository in `repos`
    pulls: dict[str, list[int]] = field(default_factory=dict)  # exactly these PRs, by repository
    limit: int | None = DEFAULT_LIMIT
    since: str | None = None
    setup: str | None = None
    test: str | None = None
    language: str | None = None
    max_lines: int = tasks.DEFAULT_MAX_LINES
    task_ids: list[str] | None = None  # exactly these task folders instead
    quick: bool = False  # the quick sample: every PR in configs/quick_tasks.toml
    knowledge: bool = False
    knowledge_tasks: str | None = None

    def describe(self) -> str:
        if self.knowledge:
            return "the knowledge-work tasks"
        if self.task_ids:
            return f"{len(self.task_ids)} chosen tasks"
        if self.repos or self.pulls:
            return ", ".join(self.named())
        return "the quick sample" if self.quick else "the sample tasks"

    def named(self) -> list[str]:
        return list(dict.fromkeys([*self.repos, *self.pulls]))


class Job:
    """A run's folder under jobs/, and its run.json."""

    def __init__(self, path: Path):
        self.path = path
        self.meta = json.loads((path / "run.json").read_text())

    @property
    def id(self) -> str:
        return self.meta["run_id"]

    def save(self) -> None:
        write_json(self.path / "run.json", self.meta)

    def status(self, phase: str, detail: str = "", step: str | None = None) -> None:
        if phase not in ACTIVE:  # while this run still reads as going, so no new run starts on files being deleted
            release_private(self)
        # `step` names a part of the phase the page tells apart: "commands", working out how to install and test
        self.meta["status"] = {"phase": phase, "detail": detail, "pid": os.getpid(), "updated_at": now(),
                               **({"step": step} if step else {})}
        self.save()
        if detail:
            print(detail, flush=True)


def alive(pid: int | None) -> bool:
    """Whether a run's process is still going (and is still a pr-eval process)."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
    return "eval_sandbox" in command or "pr-eval" in command


def repo_of(task_id: str) -> str:
    return task_id.rsplit("-", 1)[0].replace("__", "/")


def run_repos(meta: dict) -> list[str]:
    """The repositories a run names or has tasks from."""
    request = meta.get("request") or {}
    if request.get("knowledge"):
        return []
    named = [*(request.get("repos") or []), *(request.get("pulls") or {})]
    ids = [*(meta.get("candidates") or []), *(meta.get("tasks") or []), *(request.get("task_ids") or [])]
    return list(dict.fromkeys([*named, *map(repo_of, ids)]))


def release_private(job: Job) -> None:
    """Delete what a finished, failed or stopped run kept of its private repositories: their bare
    clones and their task folders (source, merged diff, hidden tests). The run's report and results stay."""
    try:
        tasks_dir = Path(job.meta.get("tasks_dir") or tasks.DEFAULT_TASKS)
        delete_private({repo: [clone_path(repo), *task_folders(repo, tasks_dir)] for repo in run_repos(job.meta)},
                       job.path.parent, job.path)
    except Exception as exc:  # noqa: BLE001 - a cleanup hiccup must not hide how the run ended
        print(f"(private repositories not cleaned up: {exc})", flush=True)


def sweep_private(jobs_dir: Path) -> None:
    """Delete every private clone and task folder no going run uses, such as ones left by a run whose
    process died (a crash, the page restarting) before it could clean up. `pr-eval serve` and `pr-eval run`
    sweep as they start; a starting run marks itself going first, so what it's about to use stays."""
    try:
        found: dict[str, list[Path]] = {}
        for path in tasks.DEFAULT_REPOS.glob("*__*.git"):
            found.setdefault(path.name.removesuffix(".git").replace("__", "/", 1).lower(), []).append(path)
        for path in tasks.DEFAULT_TASKS.glob("*__*-*"):
            if path.is_dir() and path.name.rsplit("-", 1)[-1].isdigit():
                found.setdefault(repo_of(path.name).lower(), []).append(path)
        delete_private(found, jobs_dir)
    except Exception as exc:  # noqa: BLE001 - a cleanup hiccup must not stop a run or the page
        print(f"(private repositories not cleaned up: {exc})", flush=True)
    try:
        expire_transcripts(jobs_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"(transcripts not cleaned up: {exc})", flush=True)


def expire_transcripts(jobs_dir: Path) -> None:
    """Delete the transcripts of runs on private repositories that ended PR_EVAL_PRIVATE_RETENTION_DAYS
    ago or more. Unset keeps them. A repository GitHub won't confirm is public counts as private."""
    days = os.environ.get("PR_EVAL_PRIVATE_RETENTION_DAYS", "").strip()
    if not days:
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=float(days))).isoformat(timespec="seconds")
    answers: dict[str, bool] = {}
    for path in jobs_dir.glob("*/run.json"):
        try:
            meta = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        status = meta.get("status") or {}
        if status.get("phase") in ACTIVE and alive(status.get("pid")):
            continue
        if (status.get("updated_at") or meta.get("created_at") or "") > cutoff:  # ISO times in UTC sort as text
            continue
        found = [f for name in TRANSCRIPTS for pattern in (f"trials/*/{name}", f"trials/*/{runner.TRIES}/*/{name}")
                 for f in path.parent.glob(pattern)]
        repos = run_repos(meta)
        if not found or not any(answers.setdefault(r.lower(), private(r)) for r in repos):
            continue
        for f in found:
            f.unlink(missing_ok=True)
        print(f"deleted {len(found)} transcript files of run {path.parent.name} on a private repository", flush=True)


def clone_path(repo: str) -> Path:
    return tasks.DEFAULT_REPOS / f"{repo.replace('/', '__')}.git"


def task_folders(repo: str, tasks_dir: Path) -> list[Path]:
    """The task folders collected from this repository, one per pull request."""
    prefix = repo.replace("/", "__")
    return [path for path in tasks_dir.glob(f"{prefix}-*") if path.is_dir()
            and path.name.rsplit("-", 1)[-1].isdigit() and repo_of(path.name).lower() == repo.lower()]


def going(jobs_dir: Path):
    """The folder and run.json of every run in jobs_dir whose process is still going."""
    for path in jobs_dir.glob("*/run.json"):
        try:
            meta = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        status = meta.get("status") or {}
        if status.get("phase") in ACTIVE and alive(status.get("pid")):
            yield path.parent, meta


def busy_repos(jobs_dir: Path, skip: Path | None = None) -> set[str]:
    """The repositories, lowercased, of every run in jobs_dir that's still going, except `skip`'s."""
    return {repo.lower() for folder, meta in going(jobs_dir) if not (skip and folder.resolve() == skip.resolve())
            for repo in run_repos(meta)}


def leftover_sandboxes(jobs_dir: Path) -> tuple[list[str], dict[str, int]]:
    """Delete the trial sandboxes of this folder's runs that aren't going, such as ones a killed run left.
    Returns the names removed, and how many sandboxes were left alone for each run that is going or isn't
    in this folder: another checkout's run may be using them."""
    busy = {folder.name for folder, _ in going(jobs_dir)}
    removed, kept = [], {}
    for run_id, names in runtime.trial_sandboxes().items():
        if run_id in busy or not (jobs_dir / run_id / "run.json").is_file():
            kept[run_id] = len(names)
        else:
            removed += runtime.cleanup(run_id)
    return removed, kept


def delete_private(found: dict[str, list[Path]], jobs_dir: Path, skip: Path | None = None) -> None:
    """Delete these clones and task folders of private repositories, unless a going run uses the repository.

    Every run on this machine shares data/repos/ and tasks/, whoever started it, so a repository's
    files stay while any run on it is going. A repository GitHub won't confirm is public now counts
    as private: deleting a public one's files only costs collecting them again.
    """
    busy = busy_repos(jobs_dir, skip)
    found = {repo: paths for repo, paths in found.items()
             if any(path.is_dir() for path in paths) and repo.lower() not in busy and private(repo)}
    if found:  # look again: a run may have started while GitHub answered
        busy = busy_repos(jobs_dir, skip)
    for repo, paths in found.items():
        if repo.lower() not in busy:
            for path in paths:
                shutil.rmtree(path, ignore_errors=True)
            print(f"deleted the clone and task folders of private repository {repo}", flush=True)


def private(repo: str) -> bool:
    # The sample's repositories are public, as configured. Asking GitHub could fail (the hosted page's
    # anonymous requests hit its rate limit) and delete the quick sample's tasks, which then need collecting again.
    if repo.lower() in {r.lower() for quick in (True, False) for r in tasks.sample(quick)}:
        return False
    try:
        return tasks.gh(f"repos/{repo}").get("private") is not False
    except (RuntimeError, SystemExit, ValueError):
        # The hosted page has no GitHub login: GitHub answers anyone for a public repository.
        return not public_to_anyone(repo)


def public_to_anyone(repo: str) -> bool:
    """Whether GitHub shows the repository to someone not signed in; any doubt reads as no."""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"https://api.github.com/repos/{repo}", headers={"Accept": "application/vnd.github+json"}),
                timeout=20) as answer:
            return json.loads(answer.read()).get("private") is False
    except (OSError, ValueError):
        return False


def preflight(model_keys: list[str], judge_choice: str = "default",
              models_config: Path = config.DEFAULT_MODELS) -> tuple[list[config.Model], config.Panel | None]:
    """The models and judges for a run, or SystemExit saying what is missing.

    `judge_choice` is "default" for the configured panel less the judges that can't run here
    (judges_here: none at all when no judge has a key), "none" for the hidden tests alone, or one
    judge's model id or label for that judge alone. The judges only review: the tests decide.
    """
    catalog, judge = config.load(models_config)
    if retired := [k for k in model_keys if k in RETIRED and k not in catalog]:
        raise SystemExit("; ".join(f"{k} is no longer offered: use {RETIRED[k]}" for k in retired))
    unknown = [k for k in model_keys if k not in catalog]
    if unknown:
        raise SystemExit(f"unknown model(s) {', '.join(unknown)}; {models_config.name} has: {', '.join(catalog)}")
    models = [catalog[k] for k in model_keys]
    for model in models:
        config.credential_env(model)  # fail now, not inside every container
    if judge_choice == "none":
        return models, None
    if judge_choice == "default":
        return models, judges_here(judge)
    judge = judge.only(judge_choice)  # asked for by name, so it must run
    if problem := judge.problem():
        raise SystemExit(problem)
    return models, judge


def judges_here(panel: config.Panel) -> config.Panel | None:
    """The panel less each judge that can't run here: no key for its provider (Judge.needs), or a key that
    can't use its model (Judge.problem). The chair goes with its key, and the judges left then decide
    together. Says whom it left out; None when no judge is left, so the run is scored on its tests alone."""
    here = panel.available()
    cannot = [j for j in here.judges if j.problem()] if here else []
    here = here.without(cannot) if here else None
    if gone := [j for j in panel.judges if not here or j not in here.judges]:
        print(f"Judges left out, as they can't run here: {', '.join(j.name for j in gone)}. "
              + (f"{here.label} {'review' if len(here.judges) > 1 else 'reviews'} each attempt." if here
                 else "The hidden tests alone score this run."), flush=True)
    return here


# What one judge's answer counts in an estimate before any run measured it: above the measured means
# (about $0.01 to $0.04 an answer), as a missing measure shouldn't read as cheap.
JUDGE_ANSWER_COST = 0.05


def judges_offer(panel: config.Panel, *, hosted: bool = False, measured: dict[str, float] | None = None) -> dict:
    """What the page's LLM judges switch shows, from the same panel and keys `pr-eval run` uses: whether
    judges can review a run started now, which, who has the final word, one short line saying so, and
    what their review of one attempt costs (`measured`: USD per answer by judge model, from earlier runs).
    Off when no judge has a key here. Asks nothing over the network. Hosted, it never names a variable."""
    lacking = {j.model: j.needs() for j in panel.judges}  # as Panel.available() reads it, each asked once
    gone = [j for j in panel.judges if lacking[j.model]]
    here = panel.without(gone)
    if not here:
        needs = list(dict.fromkeys(lacking[j.model] for j in gone))
        note = ("No judge is configured." if not needs else "No judge has a key here." if hosted
                else "No judge can run here without "
                + (needs[0] if len(needs) == 1 else f"{', '.join(needs[:-1])} or {needs[-1]}") + ".")
    else:
        note = (f"{here.label} {'review' if len(here.judges) > 1 else 'reviews'} each attempt beside its tests"
                + (f"; {here.chair.name} has the final word." if here.chair and len(here.judges) > 1 else "."))
        if gone:
            note += " Left out: " + ", ".join(j.name if hosted else f"{j.name} (no {lacking[j.model]})" for j in gone) + "."
    answers = [*here.judges, *([here.chair] if here.chair else [])] if here else []  # the chair answers twice
    cost = sum((measured or {}).get(j.model, JUDGE_ANSWER_COST) for j in answers)
    return {"on": here is not None, "judges": [j.name for j in here.judges] if here else [],
            "chair": here.chair.name if here and here.chair else None,
            "left_out": [j.name for j in gone], "note": note, "cost_per_attempt": round(cost, 4)}


def per_try(s: dict) -> dict:
    """A model's cost, time and solve rate per try from its summary in a report, and what an attempt of up to
    DEFAULT_TRIES tries comes to. A report from before tries were recorded has one try per attempt."""
    tries = s.get("tries") or s["valid"]
    cost = s.get("cost_per_try", s["cost_per_attempt"])
    seconds = s.get("median_seconds_per_try", s.get("median_seconds"))
    rate = (s.get("solved") or 0) / tries if tries else None
    expected = expected_tries(rate, DEFAULT_TRIES)
    return {"cost_per_attempt": cost * expected, "seconds_per_attempt": None if seconds is None else seconds * expected,
            "tries_per_attempt": expected, "cost_per_try": cost, "solve_rate": rate}


def expected_tries(solve_rate: float | None, tries: int) -> float:
    """How many tries an attempt of up to `tries` takes on average: each one after the first runs only when
    every try before it failed. Without a solve rate to go by, all of them."""
    if solve_rate is None:
        return float(tries)
    return sum((1 - solve_rate) ** n for n in range(tries))


def borrowed(found: dict[str, dict], catalog: dict[str, config.Model]) -> dict[str, dict]:
    """A model with no runs yet takes the cost and time per attempt of the first of its `estimate_from` models that
    has them, the cost scaled by the two models' output price."""
    for key, m in catalog.items():
        if key in found:
            continue
        for base in (catalog[k] for k in m.estimate_from if k in catalog and k in found):
            mine, theirs = m.rate_for(m.model), base.rate_for(base.model)
            if not mine or not theirs or not theirs.get("output"):
                continue
            ratio = mine["output"] / theirs["output"]
            scale = lambda e, r=ratio: {**e, "cost_per_attempt": e["cost_per_attempt"] * r,
                                        **({"cost_per_try": e["cost_per_try"] * r} if "cost_per_try" in e else {})}
            source = found[base.key]
            found[key] = {**scale(source), "by_scope": {k: scale(v) for k, v in source["by_scope"].items()}}
            break
    return found


def scope(repos) -> str:
    """A set of repositories as the estimates key their figures: a large repository costs far more per attempt."""
    return ",".join(sorted({r.lower() for r in repos}))


def request_scope(request: Request) -> str:
    """The repositories a run of `request` covers, as scope() keys them."""
    if request.task_ids:
        return scope(repo_of(t) for t in request.task_ids)
    return scope(request.named() or tasks.sample(request.quick))


def measured(job_dirs: list[Path]) -> tuple[dict[str, dict], dict[str, float]]:
    """Cost and time per attempt for each model, from the most recent of these runs (newest first) that has them,
    and from the most recent over each set of repositories (`by_scope`). Measured per try, then counted for an
    attempt of up to DEFAULT_TRIES tries (see expected_tries). Also what one answer of each judge model cost in
    the most recent run it answered in. One read of each report."""
    found: dict[str, dict] = {}
    judges: dict[str, float] = {}
    for job_dir in job_dirs:
        meta = read_json(job_dir / "run.json")
        data = read_json(job_dir / "report.json")
        # By repositories, the quick sample's too: its set of repositories changes over time.
        where = scope(repo_of(t) for t in meta.get("tasks") or [])
        # An escalation run's cheapest model ran every task, but the ones above it only those it failed, the
        # hard ones: their figures would overstate them. Only the first model's count.
        first = ((meta.get("escalation") or {}).get("ladder") or [None])[0]
        for key, s in (data.get("summary") or {}).items():
            if meta.get("kind") == "knowledge" or (meta.get("escalation") and key != first):
                continue
            if s.get("valid") and s.get("cost_per_attempt") is not None:
                each = per_try(s)
                found.setdefault(key, {**each, "by_scope": {}})["by_scope"].setdefault(where, each)
        for model, each in (data.get("judging") or {}).items():
            if each.get("answers"):
                judges.setdefault(model, each["cost_usd"] / each["answers"])
    return found, judges


def cost_estimates(jobs_dir: Path, catalog: dict[str, config.Model]) -> dict[str, dict]:
    """Each model's cost and time per attempt as the page shows them: measured in the runs under `jobs_dir`,
    newest first, else borrowed. A model with neither has no entry."""
    def latest(d: Path) -> str:  # ISO times in UTC sort as text
        meta = read_json(d / "run.json")
        return max(meta.get("created_at") or "", (meta.get("status") or {}).get("updated_at") or "")
    runs = [d for d in jobs_dir.iterdir() if (d / "run.json").is_file() and not read_json(d / ACCESS).get("smoke")] \
        if jobs_dir.is_dir() else []
    return borrowed(measured(sorted(runs, key=latest, reverse=True))[0], catalog)


def token_price(model: config.Model) -> tuple[float, float]:
    """A model's price per million output tokens, then input tokens; a model without a price sorts last."""
    rate = model.rate_for(model.model) or {}
    return rate.get("output", float("inf")), rate.get("input", float("inf"))


def ladder(models: list[config.Model], estimates: dict[str, dict],
           where: str = "") -> tuple[list[config.Model], dict[str, float | None]]:
    """An escalation run's models by what an attempt of each is expected to cost, cheapest first, and the cost per
    attempt the page shows for each (None where it shows none). The order goes by the figures for these
    repositories (`where`, a scope()) when every model has one, else by the figures over every run when every
    model has one, else by token price. Figures are never mixed with prices: they don't compare."""
    def figure(m: config.Model, scoped: bool) -> float | None:
        each = estimates.get(m.key) or {}
        return ((each.get("by_scope") or {}).get(where) or {}).get("cost_per_attempt") if scoped \
            else each.get("cost_per_attempt")
    shown = {m.key: figure(m, True) if figure(m, True) is not None else figure(m, False) for m in models}
    for scoped in ((True, False) if where else (False,)):
        costs = {m.key: figure(m, scoped) for m in models}
        if all(c is not None for c in costs.values()):
            return sorted(models, key=lambda m: (costs[m.key], token_price(m))), shown
    return sorted(models, key=token_price), shown


def escalation_plan(models: list[config.Model], request: Request, jobs_dir: Path = DEFAULT_JOBS,
                    models_config: Path = config.DEFAULT_MODELS) -> dict:
    """An escalation run's ladder for its run.json, so a resume keeps the order: its models' keys, cheapest first
    (see ladder), and the cost per attempt the page showed for each when it started, which its report uses for a
    model the run never reached."""
    catalog, _ = config.load(models_config)
    models = list({m.key: m for m in models}.values())  # a model named twice is one rung
    order, costs = ladder(models, cost_estimates(jobs_dir, {**catalog, **{m.key: m for m in models}}),
                          request_scope(request))
    return {"ladder": [m.key for m in order], "cost_per_attempt": costs}


def new_job(request: Request, models: list[config.Model], judge: config.Panel | None, *, attempts: int = 1,
            tries: int = DEFAULT_TRIES, name: str | None = None, jobs_dir: Path = DEFAULT_JOBS, image: str = runner.DEFAULT_IMAGE,
            tasks_dir: Path = tasks.DEFAULT_TASKS, region: str = "us-pdx-1", harness: str = runner.pi.NAME,
            escalation: dict | None = None) -> Job:
    """A new run's folder and run.json. `escalation` (escalation_plan) makes it an escalation run: its models
    in the ladder's order, cheapest first, and one attempt each."""
    run_id = name or default_name(request)
    path = jobs_dir / run_id
    if (path / "run.json").exists():
        raise SystemExit(f"{path} exists: pass --resume {path} to finish it, or choose another --name")
    if escalation:  # each model once, in the ladder's order
        models = sorted({m.key: m for m in models}.values(), key=lambda m: escalation["ladder"].index(m.key))
        attempts = 1
    path.mkdir(parents=True, exist_ok=True)  # the page makes it first, for the run's log
    where = ({"kind": "knowledge", "harness": "api", "harness_version": None, "backend": "api"} if request.knowledge else
             {"harness": harness, "harness_version": None, "backend": "baseten", "image": image, "region": region})
    panel = judge.as_dict() if judge else None
    if panel and request.knowledge:
        panel["review"] = False
    write_json(path / "run.json", {
        "run_id": run_id, "created_at": now(), "request": asdict(request), **where,
        "attempts": attempts, "tries": 1 if request.knowledge else tries, "models": [m.as_dict() for m in models],
        "judge": panel, **({"escalation": escalation} if escalation else {}),
        "tasks": [], "tasks_dir": str(tasks_dir.resolve()), "host": platform.platform()})
    return Job(path)


def default_name(request: Request) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    named = request.named()
    return f"{named[0].split('/')[-1] if named else 'knowledge' if request.knowledge else 'quick' if request.quick else 'sample'}-{stamp}"


def find_tasks(request: Request, tasks_dir: Path, on_progress=None) -> list[tasks.Task]:
    """Task folders for the request, collected from GitHub where they don't exist yet.
    `on_progress(text)` hears each step of collecting, with counts."""
    if request.task_ids:
        return tasks.discover(tasks_dir, request.task_ids)
    if request.repos or request.pulls:
        wanted = {repo: request.prs for repo in request.repos} | request.pulls
        paths = []
        for repo, prs in wanted.items():
            setup, test = request.setup, request.test
            if not (setup or test) and (kept := commands.saved(repo)) and not commands.curated(repo):
                setup, test = kept["setup"], kept["test"]  # what an earlier run worked out
            paths += tasks.collect(repo, tasks_dir, prs=prs, limit=request.limit or DEFAULT_LIMIT, since=request.since,
                                   setup=setup, test=test, language=request.language, max_lines=request.max_lines,
                                   on_progress=on_progress)
        return [tasks.load(p) for p in paths]
    paths = [path for repo, prs in tasks.sample(request.quick).items() for path in tasks.collect(repo, tasks_dir, prs=prs)]
    found = sorted((tasks.load(p) for p in paths), key=lambda t: t.meta["task"]["merged_at"])
    if request.quick or not request.limit:
        return found
    return tasks.spread(found, request.limit, repo=lambda t: t.meta["task"]["repo"])


def restore_tasks(ids: list[str], tasks_dir: Path, request: dict, used: dict | None = None) -> list[tasks.Task]:
    """A resumed run's tasks, collected again where they were deleted with their private repository, with
    the commands the run used (`used`, by repository: settle_commands)."""
    missing: dict[str, list[int]] = {}
    for task_id in ids:
        number = task_id.rsplit("-", 1)[-1]
        if "__" in task_id and number.isdigit() and not (tasks_dir / task_id / "task.toml").is_file():
            missing.setdefault(repo_of(task_id), []).append(int(number))
    for repo, prs in missing.items():
        known = next((c for r, c in (used or {}).items() if r.lower() == repo.lower()), {})
        tasks.collect(repo, tasks_dir, prs=prs, setup=known.get("setup") or request.get("setup"),
                      test=known.get("test") or request.get("test"), language=request.get("language"))
    return tasks.discover(tasks_dir, ids)


def execute(job: Job, models: list[config.Model], settings: runner.Settings) -> int:
    """Take a new or resumed run as far as it can go. Returns the exit code."""
    if job.meta.get("kind") == "knowledge":
        return execute_knowledge(job, models, settings)
    tasks_dir = Path(job.meta.get("tasks_dir") or tasks.DEFAULT_TASKS)
    attempts, tries = job.meta.get("attempts", 1), job.meta.get("tries", 1)
    ladder = rungs(job.meta, models)
    try:
        restore_execution(job.meta, settings)
        fit_memory(job, settings)
        resumed = bool(job.meta.get("tasks") and job.meta.get("checked", True))  # after the check: the same tasks
        if resumed:
            selected = restore_tasks(job.meta["tasks"], tasks_dir, job.meta.get("request") or {}, job.meta.get("commands"))
        elif job.meta.get("candidates"):  # resumed while checking: the same pull requests
            candidates = restore_tasks(job.meta["candidates"], tasks_dir, job.meta.get("request") or {},
                                       job.meta.get("commands"))
        else:
            request = Request(**job.meta.get("request") or {})
            job.status("collecting", f"Finding merged pull requests in {request.describe()}")
            candidates = find_tasks(request, tasks_dir, on_progress=collecting(job))
            if not candidates:
                raise SystemExit(f"No merged pull requests in {request.describe()} change both code and tests.")
            job.meta["candidates"] = [t.id for t in candidates]
        settings.image = prepare_image(job, settings.image)
        if resumed:
            if len(check(job, selected, settings)) != len(selected):
                raise SystemExit("The original task set no longer passes validation; start a new run.")
            start_running(job, models, settings)
            runner.run(selected, models, attempts, job.path, settings, job.id, on_result=progress_printer(job), tries=tries,
                       ladder=ladder)
        else:
            check_and_run(job, settle_commands(job, candidates, settings), models, settings)
        path = report.build(job.path)
        lost = runner.lost_rungs(job.meta["tasks"], ladder, job.path, tries) if ladder else runner.lost_trials(job.path)
        job.status("done", f"Finished. Report: {path}" + (
            f". {lost} attempt(s) were lost to sandbox, setup or provider problems, not the models; "
            f"run them again with: pr-eval run --resume {job.path}" if lost else ""))
        return 0
    except runner.Halted as exc:
        job.status("failed", str(exc))
        rebuild_quietly(job)  # after the status, so the report says why the run stopped
        return 1
    except KeyboardInterrupt:
        runner.cleanup(job.id)
        job.status("stopped", "Stopped. Resume to finish the attempts that hadn't finished: "
                              f"pr-eval run --resume {job.path}")
        rebuild_quietly(job)
        return 130
    except SystemExit as exc:
        job.status("failed", str(exc.code))
        raise
    except Exception as exc:
        job.status("failed", f"{type(exc).__name__}: {exc}")
        raise


def execute_knowledge(job: Job, models: list[config.Model], settings: runner.Settings) -> int:
    try:
        request = job.meta.get("request") or {}
        sample = knowledge.only(knowledge.load(Path(request.get("knowledge_tasks") or knowledge.DEFAULT_TASKS)),
                                request.get("task_ids"))
        job.meta.update(tasks=[t.id for t in sample.tasks], checked=True)
        start_running(job, models, settings)
        knowledge.run(sample, models, job.meta.get("attempts", 1), job.path, settings.judge, settings.concurrency,
                      on_result=progress_printer(job))
        path = report.build(job.path)
        lost = len(knowledge.pending(sample, models, job.meta.get("attempts", 1), job.path))
        job.status("done", f"Finished. Report: {path}" + (
            f". {lost} answer(s) weren't scored because a provider or the judges failed, not the models; "
            f"ask them again with: pr-eval run --resume {job.path}" if lost else ""))
        return 0
    except KeyboardInterrupt:
        job.status("stopped", f"Stopped. Resume to ask the questions that weren't answered: pr-eval run --resume {job.path}")
        rebuild_quietly(job)
        return 130
    except SystemExit as exc:
        job.status("failed", str(exc.code))
        raise
    except Exception as exc:
        job.status("failed", f"{type(exc).__name__}: {exc}")
        raise


def settle_commands(job: Job, candidates: list[tasks.Task], settings: runner.Settings) -> list[tasks.Task]:
    """Each named repository's install and test commands, before any of its PRs is checked: given, or worked
    out (commands.settle), and recorded in run.json. The samples' tasks carry their own."""
    request = job.meta.get("request") or {}
    done = job.meta.setdefault("commands", {})
    found = {t.id: t for t in candidates}
    for repo in dict.fromkeys([*(request.get("repos") or []), *(request.get("pulls") or {})]):
        mine = [t for t in candidates if t.meta["task"]["repo"].lower() == repo.lower()]
        if not mine or repo in done:  # resumed: worked out before it stopped
            continue
        done[repo], settled = commands.settle(
            job.path, repo, mine, settings, job.id, setup=request.get("setup"), test=request.get("test"),
            status=lambda text: job.status("collecting", text, step="commands"),
            progress=lambda record, repo=repo: shown_setup(job, repo, record))
        found |= {t.id: t for t in settled}
        job.save()
    return [found[t.id] for t in candidates]


def shown_setup(job: Job, repo: str, record: dict) -> None:
    """Keep how working out a repository's commands is going in run.json, where the page reads it."""
    job.meta.setdefault("setup", {})[repo] = record
    job.save()


def fit_memory(job: Job, settings: runner.Settings) -> None:
    """Run as many attempts at once as this machine's free memory holds (runner.fit), up to the number asked
    for, and as many Claude Code judges. The page shows the number; the log says when memory lowered it."""
    asked = settings.concurrency
    settings.concurrency, judges, free = runner.fit(asked)
    judge.limit_processes(judges if free is not None else None)
    job.meta.update(concurrency=settings.concurrency, free_memory_mb=free)
    if settings.concurrency < asked:
        print(f"Running {settings.concurrency} attempts at once, not {asked}: this machine has {free} MB free, "
              f"and each attempt can hold {runner.ATTEMPT_MB} MB here.", flush=True)


def collecting(job: Job):
    """Shows each step of collecting on the page as it goes ("Cloning o/r: receiving objects 45%").
    A new step is saved at once; updates within a step at most once a second."""
    last, lock = ("", 0.0), threading.Lock()

    def tell(text: str) -> None:
        nonlocal last
        step = text.split(":", 1)[0]
        with lock:
            if step == last[0] and time.monotonic() - last[1] < 1:
                return
            last = (step, time.monotonic())
            job.meta["status"] = {**job.meta["status"], "detail": text, "updated_at": now()}
            job.save()

    return tell


def start_running(job: Job, models: list[config.Model], settings: runner.Settings) -> None:
    job.status("running", f"Running {plan_line(job.meta, models)}")
    report.build(job.path)


def plan_line(meta: dict, models: list[config.Model]) -> str:
    """The tasks and models of a run for its status line: every task on every model, or on an escalation run
    the cheapest model first and then each one above it."""
    if ladder := rungs(meta, models):
        return (f"{len(meta['tasks'])} tasks on the cheapest model first ("
                + ", then ".join(m.label for m in ladder) + ")" + times(meta))
    return f"{len(meta['tasks'])} tasks x {len(models)} models" + times(meta)


def rungs(meta: dict, models: list[config.Model]) -> list[config.Model] | None:
    """An escalation run's models in its ladder's order, cheapest first; None for a run that sends every task to
    every model."""
    if not (plan := meta.get("escalation")):
        return None
    found = {m.key: m for m in models}
    return [found[key] for key in plan["ladder"] if key in found]


def times(meta: dict) -> str:
    """How many attempts each task and model gets, and tries each attempt, for the status line."""
    attempts, tries = meta.get("attempts", 1), meta.get("tries", 1)
    return (f" x {attempts} attempts" if attempts > 1 else "") + (f", up to {tries} tries each" if tries > 1 else "")


def check_and_run(job: Job, candidates: list[tasks.Task], models: list[config.Model],
                  settings: runner.Settings) -> None:
    """Check the pull requests, and run the models on each one as soon as it passes."""
    job.meta["checked"] = False
    job.meta.setdefault("tasks", [])
    job.status("checking", f"Checking {len(candidates)} pull requests: each PR's tests have to fail "
                           "before the change and pass after it. Attempts start on each one that passes.")
    report.build(job.path)
    statuses: dict[str, str] = {}

    def checked(task: tasks.Task, status: str, unchecked: int) -> None:
        statuses[task.id] = status
        print(f"  [{len(statuses)}/{len(candidates)}] {task.id}: {status}", flush=True)
        if status == "valid" and task.id not in job.meta["tasks"]:
            job.meta["tasks"].append(task.id)
        if unchecked:
            job.save()
            return
        job.meta["checked"] = True
        leave_out(job, statuses)
        if job.meta["tasks"]:
            job.status("running", f"All checked. Running {plan_line(job.meta, models)}")
        else:
            job.save()

    runner.check_and_run(candidates, models, job.meta.get("attempts", 1), job.path, settings, job.id,
                         on_checked=checked, on_result=progress_printer(job), tries=job.meta.get("tries", 1),
                         ladder=rungs(job.meta, models))
    if not job.meta["tasks"]:
        for repo, used in (job.meta.get("commands") or {}).items():
            if used.get("source") == "saved":  # they may have gone stale: the next run works them out afresh
                commands.keep(repo, None)
        raise SystemExit(none_passed(len(candidates), statuses, job.meta.get("left_out_hints"), given(job)))


def given(job: Job) -> bool:
    """Whether the run was started with install or test commands of its own."""
    request = job.meta.get("request") or {}
    return bool(request.get("setup") or request.get("test"))


def none_passed(count: int, statuses: dict[str, str | None], hints: dict[str, str] | None = None,
                given: bool = False) -> str:
    """Why a run has nothing to run: its most common reason, in words, and what to do about it."""
    hints = hints or {}
    left = [(s, hints.get(t)) for t, s in statuses.items() if s != "valid"]
    reasons = [s for s, _ in left]
    common = max(set(reasons), key=reasons.count) if reasons else None
    said = {h for s, h in left if s == common and h}  # what the sandbox lacked, when those PRs agree on it
    why = left_out_why(common, said.pop() if len(said) == 1 else None) if common else None
    advice = ("If installing failed, fix the install and test commands, or leave them empty so the run works "
              "them out." if given else "If installing failed, give the install and test commands (--setup, --test).")
    return (f"None of the {count} pull requests passed the check" + (f" ({reasons.count(common)} because: "
            f"{why.rstrip('.')})" if why else "") + ". " + advice)


def left_out_why(status: str | None, hint: str | None = None) -> str:
    """A check's status in words: why its task was left out, and what the sandbox lacked when its log said."""
    status = status or "not checked"
    why = LEFT_OUT.get(status) or status.removeprefix("sandbox-error: ")
    return f"{why}: {hint}" if hint else why


def check(job: Job, candidates: list[tasks.Task], settings: runner.Settings) -> list[tasks.Task]:
    """Keep the tasks whose PR tests fail without the change and pass with it, in this image."""
    job.status("checking", f"Checking {len(candidates)} pull requests: each PR's tests have to fail "
                           "before the change and pass after it")

    def checked(record, done, total):
        print(f"  [{done}/{total}] {record['task_id']}: {record['status']}", flush=True)

    runner.validate_all(candidates, settings, job.id, on_result=checked)
    statuses = {t.id: runner.validation_status(t, settings) for t in candidates}
    kept = [t for t in candidates if statuses[t.id] == "valid"]
    leave_out(job, statuses)
    if not kept:
        raise SystemExit(none_passed(len(candidates), statuses, job.meta.get("left_out_hints"), given(job)))
    return kept


def leave_out(job: Job, statuses: dict[str, str | None]) -> None:
    # A resumed run checks only the tasks it kept, so the ones left out before stay left out.
    earlier = {t: s for t, s in job.meta.get("left_out", {}).items() if t not in statuses}
    job.meta["left_out"] = earlier | {t: s for t, s in statuses.items() if s != "valid"}
    tasks_dir = Path(job.meta.get("tasks_dir") or tasks.DEFAULT_TASKS)
    hints = {t: h for t in job.meta["left_out"] if (h := runner.validation_hint(tasks_dir / t))}
    job.meta["left_out_hints"] = {**(job.meta.get("left_out_hints") or {}), **hints}
    if job.meta["left_out"]:
        print(f"leaving out {len(job.meta['left_out'])} task(s) that failed the check (a setup problem, "
              f"not a model's): {', '.join(job.meta['left_out'])}")


def progress_printer(job: Job):
    """One line per finished attempt, and the report rebuilt every half minute."""
    last_build = time.monotonic()

    def progress(result: dict, done: int, total: int) -> None:
        nonlocal last_build
        cost = (result.get("agent") or {}).get("cost_usd")
        reason = f" ({result['invalid_reason']})" if result.get("invalid_reason") else ""
        reason += f" on try {result['try']}" if (result.get("try") or 1) > 1 else ""
        print(f"[{done}/{total}] {result['trial']}: {result['outcome']}{reason}"
              + (f" ${cost:.3f}" if cost is not None else "")
              + (f": {result['cause']}" if result.get("cause") else ""), flush=True)
        agent = result.get("agent") or {}
        if not job.meta.get("harness_version") and (version := agent.get("harness_version") or agent.get("claude_code_version")):
            job.meta["harness_version"] = version  # the image's coding agent, as its first attempt reported it
            job.save()
        if time.monotonic() - last_build > 30:
            last_build = time.monotonic()
            rebuild_quietly(job)

    return progress


def rebuild_quietly(job: Job) -> None:
    try:
        report.build(job.path)
    except Exception as exc:  # noqa: BLE001 - a report hiccup must not stop the run
        print(f"(report not rebuilt: {exc})")


def restore_execution(meta: dict, settings: runner.Settings) -> None:
    """Keep resumed work on its original coding agent, image, region and sandbox size."""
    if meta.get("backend") != "baseten" or not meta.get("image"):
        raise SystemExit("This run's sandboxes ran somewhere pr-eval no longer uses (trials run on Baseten Sandboxes "
                         "now), so it can't be resumed: start a new run on the same pull requests instead.")
    # Every run records its harness; one from before Pi ran Claude Code.
    settings.harness = meta.get("harness") or runner.CLAUDE_CODE
    if settings.harness not in runner.HARNESSES:
        raise SystemExit(f"This run's coding agent ({settings.harness}) isn't one pr-eval runs any more.")
    settings.image = meta["image"]
    settings.region = meta.get("region", "us-pdx-1")
    # Disk grows with memory, so a resume never shrinks the run's sandboxes; a larger --memory raises them.
    settings.memory = meta["memory"] = max(settings.memory, meta.get("memory", 0))


def prepare_image(job: Job, image: str) -> str:
    ensure_image(image, job)
    resolved = runtime.resolve_image(image)
    job.meta.setdefault("image_source", image)
    job.meta["image"] = resolved
    job.save()
    return resolved


def ensure_image(image: str, job: Job | None = None) -> None:
    """Check that the key can make sandboxes on Baseten, and build the trial image there on first use."""
    try:
        runtime.check_connection()
        if not runtime.image_exists(image):
            detail = f"Building the trial image {image} on Baseten (first run only, a few minutes)"
            if job:
                job.status("checking", detail)
            else:
                print(detail, flush=True)
            if runtime.build_image(image):
                raise SystemExit("The trial image didn't build on Baseten; see the output above")
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


def resumed_models(meta: dict, requested: list[str] | None) -> tuple[list[str], list[str]]:
    """A resumed run's model keys plus any requested ones it doesn't have yet, and those new ones."""
    have = [m["key"] for m in meta["models"]]
    added = [k for k in requested or [] if k not in have]
    return have + added, added


def resumed_judge(meta: dict, choice: str | None) -> str:
    """The judge a resumed run started with, unless --judge was given, so a tests-only run stays tests only
    and a judged one keeps its judges."""
    if choice is not None:
        return choice
    if "judge" not in meta:  # a run from before judges were recorded: the panel graded it
        return "default"
    judge = meta["judge"]
    if not judge:
        return "none"
    if judge.get("choice"):  # how it asked: the available judges, or one by name
        return judge["choice"]
    if "panel" not in judge:  # a run from before judge panels: its single judge
        return judge["model"]
    return "default" if judge.get("chair") else judge["panel"][0]["model"]
