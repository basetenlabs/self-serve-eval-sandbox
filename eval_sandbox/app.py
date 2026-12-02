"""The local page: pick pull requests and models, start a run, watch it, open its report.

`pr-eval serve` starts it on 127.0.0.1. A run started here is an ordinary `pr-eval run`
in a process of its own, logging to jobs/<run>/log.txt, so the page and the terminal do
the same thing and a run keeps going if the page is closed.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import causes, commands, config, knowledge, meter, pipeline, report, runner, runtime, slots, tasks, trace
from .pipeline import alive, borrowed, expected_tries, repo_of
from .rundir import ACCESS, OVER_LIMIT, SPEND_LEDGER, read_json

PAGE = Path(__file__).with_name("app.html")
SITES = {"coding": "Self-Serve Model Eval Sandbox", "knowledge": "Knowledge Work Model Eval"}
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
RUN_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")  # never "." or ".."
# The only files under jobs/ the page serves: each run's report. Transcripts, logs and
# diffs stay on disk; an attempt's trace goes out condensed and redacted, by /api/trace.
REPORT_FILE = re.compile(r"/([A-Za-z0-9_-][A-Za-z0-9_.-]*)/report\.(html|json)")
# Baseten's licensed face, Beausite Classic. hosted/deploy.py fetches it into hosted/fonts (never committed) and the page
# gets it only through the hosted sign-in: a request that names a signed-in person. Everyone else, and every page
# opened from disk, sets in Geist, which the page ships.
FONTS = Path(__file__).resolve().parent.parent / "hosted" / "fonts"
BEAUSITE = {w: f"BeausiteClassic-{w}.woff2" for w in ("350", "400", "500")}
FONT_FILE = re.compile(r"/fonts/(BeausiteClassic-(?:350|400|500)\.woff2)")
MAX_LIMIT = 50
PICK_COUNT, MAX_PICK_COUNT = 30, 90  # latest merges the picker lists at first, and at most
QUICK_CONCURRENCY = 20  # quick-sample attempts at once; with three models, the rest start as the first end
KNOWLEDGE_CONCURRENCY = 12
# The sign-in server in front of the hosted page (@blaxel/sign-in) names who is asking in USER_HEADER, after
# dropping any value the browser sent itself; locally there is no sign-in and no header, and the `gh` login
# reads everything. Hosted (see hosted()), the page runs public repositories only and nobody signs in with
# GitHub: it reads them with its own token, a fine-grained token that can read public repositories and nothing
# else. Without that token, the hosted page runs the quick sample only.
PAGE_GITHUB_TOKEN = os.environ.get("PR_EVAL_GITHUB_TOKEN")
NO_PAGE_TOKEN = "This page runs the quick sample only: it has no GitHub token for public repositories yet."
USER_HEADER = "x-forwarded-email"
# Hosted: the public origin. The sign-in server has checked a write's Origin against it before passing it on.
APP_ORIGIN = os.environ.get("APP_ORIGIN")
MAX_FAVORITES = 200
# Hosted, everyone shares one Baseten team's sandboxes and one set of model keys: how many runs may go at once,
# in all and for one person, and how much may be spent on models in the last day (every agent attempt,
# invalid and stopped ones too, and every judge, from each run's ledger), in all and for one person.
# Locally: one run at a time and no spending limit.
MAX_RUNS = int(os.environ.get("PR_EVAL_MAX_RUNS") or 1)
RUNS_PER_PERSON = int(os.environ.get("PR_EVAL_RUNS_PER_PERSON") or 1)
SPEND_TOTAL = float(os.environ.get("PR_EVAL_SPEND_TOTAL") or 0) or None
SPEND_PER_PERSON = float(os.environ.get("PR_EVAL_SPEND_PER_PERSON") or 0) or None
SPEND_WINDOW = timedelta(days=1)
# What a run's try with a model no earlier run priced counts toward those limits: this, or the dearest
# try any model has cost so far if that's more. Guessing low would let an unpriced model run past them.
UNKNOWN_ATTEMPT_COST = 5.0
UNKNOWN_ANSWER_COST = 0.25
# What one judge's answer with no price counts: well over any measured so far (about $0.05 to $0.15).
UNKNOWN_JUDGE_COST = 0.25
SPEND_CHECK_SECONDS = 30  # how often the hosted page stops runs going once their owner or the page is over
# Sandboxes an attempt holds at each stage: its own and the verifier being readied
# beside it, then the verifier alone once the agent's sandbox is deleted. One set up while
# its task is still checked holds only its own: the verifier comes once the check passes.
SANDBOXES = {"sandboxes": 2, "setup": 2, "agent": 2, "tests": 1}
CHECK_STAGES = ("sandboxes", "setup", "base", "reference")


def parse_repo(text: str) -> str | None:
    """owner/repo from what people paste: owner/repo, a GitHub URL, or a clone URL."""
    text = text.strip()
    if match := re.match(r"(?:https?://|git@)?(?:www\.)?github\.com[/:]([^/\s]+/[^/\s#?]+)", text):
        text = match[1]
    text = text.removesuffix(".git").strip("/")
    return text if REPO.fullmatch(text) else None


def quick_scope() -> str:
    """The quick sample's repositories as an estimate's scope: lower case, sorted, comma-joined."""
    return ",".join(sorted(r.lower() for r in tasks.sample(True)))


def hosted() -> bool:
    """Whether this is the hosted page (`hosted/deploy.py` sets PR_EVAL_PUBLIC_REPOS_ONLY): public repositories only."""
    return bool(os.environ.get("PR_EVAL_PUBLIC_REPOS_ONLY"))


def internal(email: str | None) -> bool:
    if not isinstance(email, str):
        return False
    local, _, domain = email.partition("@")
    return bool(local) and domain.lower() in {"baseten.co", "blaxel.ai"}


def run_permission(access: dict, user: str | None, admin: bool) -> str | None:
    """Teammates may read an internal run. Only its starter and admins may stop or resume it."""
    if not user:  # Local mode has no accounts and may manage public runs.
        return None if access.get("private") else "manage"
    owner = access.get("owner")
    if admin or owner == user:
        return "manage"
    if internal(user) and internal(owner):
        return "view"
    return None


class App:
    def __init__(self, jobs_dir: Path, models_config: Path = config.DEFAULT_MODELS, site: str = "coding"):
        if site not in SITES:
            raise ValueError(f"site is one of {', '.join(SITES)}, not {site!r}")
        self.jobs_dir = jobs_dir
        self.site = site
        self.models_config = models_config
        self.children: dict[str, subprocess.Popen] = {}  # runs started here, so finished ones are reaped
        self.kinds: dict[str, str] = {}
        self.lock = threading.RLock()  # one start or resume at a time, so two tabs can't start two runs
        self.checked: tuple[float, dict] = (0.0, {})
        self.checking = threading.Lock()  # one refresh of the remote checks at a time
        self.task_info: dict[Path, dict] = {}
        self.browsed: dict[str, tuple[float, dict]] = {}  # PR listings, kept a few minutes
        self.repos: dict[str, tuple[float, dict]] = {}  # GitHub's answer about each repository, kept a minute
        self.claims: dict[str, set[str] | None] = {}  # repositories of each run started here, before its run.json
        self.halted: dict[str, int] = {}  # runs stopped for spending, and the process each was told to stop
        self.favorites_file = jobs_dir.parent / "data" / "favorites.json"
        # Hosted: who may sign in, which the sign-in server (hosted/access.mjs) keeps and its admins edit.
        self.access_file = jobs_dir.parent / "data" / "access.json"

    # ---------- what the page shows ----------

    def state(self, viewing: str = "", user: str | None = None) -> dict:
        for child in list(self.children.values()):
            child.poll()
        catalog, panel = config.load(self.models_config)
        everyone = self.everyone()
        admin = self.admin(user)
        runs = []
        for d, run in everyone:
            access = read_json(d / ACCESS)
            permission = run_permission(access, user, admin)
            if not permission:
                continue
            run["private"] = bool(access.get("private"))
            run["read_only"] = permission == "view"
            if admin or internal(user):
                run["owner"] = access.get("owner")
            runs.append(run)
        runs.sort(key=lambda r: r["active_at"], reverse=True)
        shared = slots.usage("attempts")  # hosted: the places every run's attempts share, and how many wait
        for i, run in enumerate(runs):  # the board: every run going, the latest one and the one on screen
            if i == 0 or run["phase"] in pipeline.ACTIVE or run["id"] == viewing:
                run["board"] = {**self.board(run), "shared": shared}
        found, judging = self.measured(runs)
        estimates = borrowed(found, catalog)
        models = [{"key": m.key, "label": m.label, "kind": m.kind, "provider": m.provider, "maker": m.maker, "model": m.model,
                   "missing": config.missing_credential(m), "default": m.key in pipeline.DEFAULT_MODELS,
                   **estimates.get(m.key, {})} for m in catalog.values()]
        return {"site": self.site, "checks": self.checks(), "models": models, "runs": runs,
                "quick": quick_sample(), "tries": pipeline.DEFAULT_TRIES,
                "knowledge": {**knowledge.summary(), "estimates": self.knowledge_estimates(runs)}
                if self.site == "knowledge" else None,
                # The LLM judges switch: who would review a run started now, as `pr-eval run` would pick them.
                "judges": pipeline.judges_offer(panel, hosted=hosted(), measured=judging),
                "max_limit": MAX_LIMIT,
                # Which PRs can be tasks, for the page's guidance: a repository's list keeps PRs up to `lines`,
                # a PR named by its link may go up to `pasted_lines`.
                "pr_size": {"lines": tasks.DEFAULT_MAX_LINES, "pasted_lines": tasks.MAX_LINES, "files": tasks.MAX_FILES},
                "busy": any(r["phase"] in pipeline.ACTIVE for _, r in everyone),
                **self.limits(everyone, runs, user),
                "github": {"hosted": hosted(), "public": bool(PAGE_GITHUB_TOKEN)},
                # Hosted, where people open the page; one opened at another address (its old preview) goes there.
                "origin": APP_ORIGIN if hosted() else None,
                "favorites": self.favorites(user), "admin": admin,
                "retention": self.retention(catalog, panel)}

    @staticmethod
    def retention(catalog: dict, judge: config.Panel | None) -> dict:
        judges = {j.name: config.company(j.provider, j.base_url)
                  for j in ([*judge.judges, *([judge.chair] if judge.chair else [])] if judge else [])}
        called = {config.company(m.provider) for m in catalog.values()} | set(judges.values())
        return {"providers": sorted(called), "zdr": sorted(called & config.ZDR_PROVIDERS),
                "judges_outside": [name for name, company in judges.items() if company not in config.ZDR_PROVIDERS],
                "transcripts": config.KEEP_TRANSCRIPTS}

    def everyone(self) -> list[tuple[Path, dict]]:
        """Every run, whoever may see it, but the deploy's smoke tests (hosted/deploy.py): no one's to see or limit."""
        return [(d, r) for d in self.jobs_dir.iterdir() if d.is_dir() and not read_json(d / ACCESS).get("smoke")
                and (r := self.describe(d)) and self.ours(r)] if self.jobs_dir.is_dir() else []

    def ours(self, run: dict) -> bool:
        return (run.get("kind") == "knowledge") == (self.site == "knowledge")

    def limits(self, everyone: list[tuple[Path, dict]], runs: list[dict], user: str | None) -> dict:
        """`blocked`: why this person can't start a run now, if they can't. `spend`: what their runs
        started in the last day cost, and their limit, when there is one."""
        going = mine = 0
        reserved = reserved_mine = 0.0
        unpriced = self.unpriced(everyone)
        for d, run in everyone:
            if run["phase"] in pipeline.ACTIVE:
                owner = read_json(d / ACCESS).get("owner")
                going, mine = going + 1, mine + (bool(user) and owner == user)
                left = still_to_spend(d, unpriced)
                reserved, reserved_mine = reserved + left, reserved_mine + (left if user and owner == user else 0.0)
        spent, by_owner = spending(everyone, unpriced)
        my_spent = by_owner.get(user, 0.0) if user else 0.0
        mine_cap = SPEND_PER_PERSON if user else None
        if user and mine >= RUNS_PER_PERSON:
            blocked = "Your run is still going. Start another when it finishes, or stop it." if RUNS_PER_PERSON == 1 \
                else f"You have {mine} runs going, the most for one person. Start another when one finishes."
        elif going >= MAX_RUNS:
            blocked = f"{going} runs are going, the most at once. Start yours when one finishes." if MAX_RUNS > 1 \
                else "A run is already going. Let it finish, or stop it, before starting another." \
                if any(r["phase"] in pipeline.ACTIVE and not r.get("read_only") for r in runs) else "Someone else's run is going. Start yours when it finishes."
        elif mine_cap and my_spent >= mine_cap:
            blocked = (f"You've reached your {usd(mine_cap)} limit: your runs spent {usd(my_spent)} in the last 24 hours. "
                       "Each attempt stops counting a day after it ran.")
        elif SPEND_TOTAL and spent >= SPEND_TOTAL:
            blocked = (f"This page has reached its {usd(SPEND_TOTAL)} limit: runs spent {usd(spent)} in the last 24 hours. "
                       "Each attempt stops counting a day after it ran.")
        else:
            blocked = None
        return {"blocked": blocked, "spend": {"spent": my_spent, "cap": mine_cap, "reserved": reserved_mine} if mine_cap else None,
                "spent_total": spent, "reserved_total": reserved}

    def enforce_spending(self) -> list[str]:
        """Stop every going run whose owner, or the whole page, has reached its spending limit: a run
        started under the limit keeps spending until its attempts finish. Returns the runs told to stop."""
        if not (SPEND_TOTAL or SPEND_PER_PERSON):
            return []
        everyone = self.everyone()
        spent, by_owner = spending(everyone, self.unpriced(everyone))
        stopped = []
        for d, run in everyone:
            if run["phase"] not in pipeline.ACTIVE:
                continue
            owner = read_json(d / ACCESS).get("owner")
            if SPEND_TOTAL and spent >= SPEND_TOTAL:
                why = (f"Stopped: this page reached its {usd(SPEND_TOTAL)} limit, as runs spent {usd(spent)} in the "
                       "last 24 hours. Resume once older attempts stop counting, a day after each ran.")
            elif SPEND_PER_PERSON and owner and by_owner.get(owner, 0.0) >= SPEND_PER_PERSON:
                why = (f"Stopped: its owner reached their {usd(SPEND_PER_PERSON)} limit, as their runs spent "
                       f"{usd(by_owner[owner])} in the last 24 hours. Resume once older attempts stop counting, a day after each ran.")
            else:
                continue
            pid = self.pid(run["id"])
            if not alive(pid) or self.halted.get(run["id"]) == pid:  # told once: a second Ctrl-C would cut its cleanup short
                continue
            (d / OVER_LIMIT).write_text(why)
            self.halted[run["id"]] = pid
            os.kill(pid, signal.SIGINT)  # the run removes its sandboxes and marks itself stopped
            print(f"stopped run {run['id']}: {why}", flush=True)
            stopped.append(run["id"])
        return stopped

    def unpriced(self, everyone: list[tuple[Path, dict]]) -> dict[str, float]:
        """What an agent try that ran but has no price counts, by model: its latest cost per try, else
        UNKNOWN_ATTEMPT_COST or the dearest try seen, whichever is more. Key "" is that fallback."""
        found = self.estimates(sorted((r for _, r in everyone), key=lambda r: r["active_at"], reverse=True))
        each = {key: e["cost_per_try"] for key, e in found.items()}
        dearest = [c for e in found.values() for c in [e["cost_per_try"], *(s["cost_per_try"] for s in e["by_scope"].values())]]
        return {**each, "": max([UNKNOWN_ATTEMPT_COST, *dearest])}

    def pid(self, run_id: str) -> int | None:
        """The process of a run going: one started or resumed from here, maybe before its status says so."""
        child = self.children.get(run_id)
        if child and child.poll() is None:
            return child.pid
        return (read_json(self.jobs_dir / run_id / "run.json").get("status") or {}).get("pid")

    def checks(self) -> dict:
        """Baseten Sandboxes, the trial image and GitHub. The remote checks take seconds, so only the
        first waits for them: after that the page gets the last answer, and one older than 15 seconds
        is checked again in the background."""
        when, cached = self.checked
        if not cached:
            with self.checking:
                cached = self.checked[1] or self.check()
        elif time.monotonic() - when > 15 and self.checking.acquire(blocking=False):
            def refresh():
                try:
                    self.check()
                finally:
                    self.checking.release()
            threading.Thread(target=refresh, daemon=True).start()
        return {**cached}

    def check(self) -> dict:
        coding = self.site == "coding"
        problem = None
        image = False
        try:
            if coding:
                runtime.check_connection()
                image = runtime.image_exists(runner.DEFAULT_IMAGE)
        except RuntimeError as exc:
            problem = str(exc)
        gh = coding and not hosted() and bool(shutil.which("gh")) \
            and subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0
        try:
            gh_login = tasks.gh("user").get("login") if gh else None
        except (RuntimeError, SystemExit, subprocess.SubprocessError):
            gh_login = None
        checked = {"sandboxes": coding and problem is None, "sandboxes_problem": problem,
                   "gh": gh, "gh_login": gh_login, "image": image}
        self.checked = (time.monotonic(), checked)
        return checked

    def describe(self, job_dir: Path) -> dict | None:
        log = job_dir / "log.txt"
        if not (job_dir / "run.json").is_file():  # started from the page a moment ago
            child = self.children.get(job_dir.name)
            if not child:
                return None
            starting = child.poll() is None
            return {"id": job_dir.name, "title": job_dir.name, "models": [], "started": None, "tasks": 0,
                    "kind": self.kinds.get(job_dir.name),
                    "active_at": pipeline.now(), "phase": "collecting" if starting else "failed",
                    "detail": "Starting" if starting else "The run stopped before it began; see its log.",
                    "note": None, "progress": {"done": 0, "total": 0}, "checking": {"done": 0, "total": 0},
                    "left_out": [], "summary": {}, "report": None, "lost": 0, "resumable": False, "cost": 0.0,
                    "log": None if starting else report.tail(log, 15)}
        meta = read_json(job_dir / "run.json")
        if not meta:
            return None
        status = meta.get("status") or {}
        phase, detail = status.get("phase"), status.get("detail") or ""
        models = meta.get("models") or []
        attempts = meta.get("attempts", 1)
        run_tasks = meta.get("tasks") or []
        done = len(list((job_dir / "trials").glob("*/result.json"))) if (job_dir / "trials").is_dir() else 0
        last = [meta.get("created_at") or "", status.get("updated_at") or ""]
        total = len(run_tasks) * len(models) * attempts
        ladder = (meta.get("escalation") or {}).get("ladder")
        if ladder:  # an escalation run: a task's models above the one that solves it never run
            left, lost_rungs = climbed(job_dir, run_tasks, ladder, meta.get("tries", 1))
            total = done + left
        child = self.children.get(job_dir.name)
        if child and child.poll() is None and phase not in pipeline.ACTIVE:
            phase, detail = "collecting", "Starting"  # resumed a moment ago; its status comes next
        elif phase is None:  # runs from before status was recorded
            phase = "done" if total and done >= total else "stopped"
        elif phase in pipeline.ACTIVE and not alive(status.get("pid")):
            phase, detail = "stopped", "The run's process ended before it finished. Resume to carry on."
        if phase == "stopped" and (job_dir / OVER_LIMIT).is_file():
            detail = (job_dir / OVER_LIMIT).read_text()
        request = meta.get("request") or {}
        repos = sorted({repo_of(t) for t in run_tasks})
        sample = {f"{r.replace('/', '__')}-{n}" for r, prs in tasks.sample().items() for n in prs}
        if request.get("knowledge"):
            title = "Knowledge work"
        elif named := list(dict.fromkeys([*(request.get("repos") or []), *(request.get("pulls") or {})])):
            title = ", ".join(named)
        elif request.get("quick"):
            title = "Quick sample"
        elif (run_tasks and set(run_tasks) <= sample) or (request and not request.get("task_ids")):
            title = "Sample tasks"
        else:
            title = repos[0] if len(repos) == 1 else f"{len(run_tasks)} tasks from {len(repos)} repositories"
        summary = {}
        report_json = job_dir / "report.json"
        if data := read_json(report_json):
            last += [t.get("finished_at") or "" for t in data["trials"]]
            summary = {m["key"]: {k: data["summary"][m["key"]].get(k) for k in
                                  ("pass_at_1", "solved", "tasks_solved", "valid", "cost_per_solved", "invalid")}
                       for m in data["models"] if m["key"] in data["summary"]}
        # Resume runs these again; on an escalation run, only a lost attempt no model above it can make up for.
        lost_to = knowledge.lost if meta.get("kind") == "knowledge" else runner.lost
        lost = lost_rungs if ladder else sum(map(lost_to, data.get("trials") or []))
        candidates = meta.get("candidates") or []
        tasks_dir = Path(meta.get("tasks_dir") or tasks.DEFAULT_TASKS)
        hints = meta.get("left_out_hints") or {}
        return {
            "id": job_dir.name, "title": title, "started": meta.get("created_at"), "tasks": len(run_tasks),
            "active_at": max(last),  # ISO times in UTC sort as text
            "models": [{"key": m["key"], "label": m["label"], "kind": m.get("kind"), "model": m.get("model")} for m in models],
            "phase": phase, "detail": detail, "note": meta.get("note"), "judged": bool(meta.get("judge")),
            "kind": meta.get("kind"),
            "step": status.get("step") if phase == "collecting" else None, "commands": meta.get("commands") or {},
            "progress": {"done": done, "total": total},
            "checking": {"done": sum((tasks_dir / c / "validation" / "result.json").is_file() for c in candidates),
                         "total": len(candidates)},
            "left_out": [{"id": t, "pr": t.rsplit("-", 1)[-1], "why": pipeline.left_out_why(s, hints.get(t))}
                         for t, s in (meta.get("left_out") or {}).items()],
            "setup": meta.get("setup") or {},
            "summary": summary, "report": f"{job_dir.name}/report.html" if (job_dir / "report.html").is_file() else None,
            "cost": sum(s.get("cost_usd") or 0 for s in (data.get("summary") or {}).values()),  # so far, while it goes
            "log": report.tail(log, 15) if phase in ("failed", "stopped") else None, "lost": lost,
            "resumable": (phase in ("stopped", "failed") or (phase == "done" and lost > 0)) and meta.get("backend") in ("baseten", "api")
                         and bool(meta.get("request") or run_tasks),
            "again": again(meta),
            **({"ladder": ladder} if ladder else {}),
        }

    def board(self, run: dict) -> dict:
        """Every PR in the run and what each model's attempt on it is doing now, for the live view."""
        job_dir = self.jobs_dir / run["id"]
        meta = read_json(job_dir / "run.json")
        tasks_dir = Path(meta.get("tasks_dir") or tasks.DEFAULT_TASKS)
        active = run["phase"] in pipeline.ACTIVE
        kept, left, hints = set(meta.get("tasks") or []), meta.get("left_out") or {}, meta.get("left_out_hints") or {}
        setting_up = active and run.get("step") == "commands"
        # Sandboxes working out a repository's install and test commands: a try's, and the model's scratch one.
        setup_sandboxes = sum(r.get("sandboxes") or 0 for r in (meta.get("setup") or {}).values()
                              if r.get("state") == "working") if setting_up else 0
        models, attempts = [m["key"] for m in meta.get("models") or []], meta.get("attempts", 1)
        ladder, tries = (meta.get("escalation") or {}).get("ladder"), meta.get("tries", 1)
        rows, sandboxes = [], 0
        reported = None
        written = report.knowledge_tasks(meta) if meta.get("kind") == "knowledge" else {}
        for task_id in meta.get("candidates") or meta.get("tasks") or []:
            if w := written.get(task_id):
                info = {"repo": "", "pr": "", "title": w["title"], "language": w["category"]}
            else:
                info = self.task(tasks_dir / task_id)
            if not info["title"]:  # a private repository's task folder goes when its run ends; its report keeps it
                if reported is None:
                    reported = {t["id"]: t for t in report.earlier_tasks(job_dir / "report.json")}
                if t := reported.get(task_id):
                    info = {**info, **{k: t.get(v) for k, v in (("title", "title"), ("language", "language"),
                                                               ("url", "url"), ("lines", "lines_changed"), ("size", "size"))}}
            if task_id in kept:
                check = {"stage": "passed"}
            elif task_id in left:
                check = {"stage": "left-out", "why": pipeline.left_out_why(left[task_id], hints.get(task_id))}
            elif setting_up:  # no PR is checked until the repository's commands are worked out
                check = {"stage": "setup-wait"}
            else:
                live = read_json(tasks_dir / task_id / "validation" / "stage.json")
                check = live if active and live.get("run_id") == run["id"] else {"stage": "queued" if active else "stopped"}
                sandboxes += check["stage"] in CHECK_STAGES
            cells = []
            # An escalation run: the model this task goes to next, and whether one below it has solved it already.
            rungs = runner.rung_results(task_id, ladder, job_dir) if ladder else {}
            up = runner.escalation_step(ladder, rungs, tries) if ladder else None
            solved = any(r.get("outcome") == "solved" for r in rungs.values())
            for key in models:
                for attempt in range(1, attempts + 1):
                    trial = job_dir / "trials" / f"{task_id}__{key}__{attempt}"
                    if done := read_json(trial / "result.json"):
                        cells.append(cell(key, attempt, done))
                    elif task_id in left:
                        cells.append({"model": key, "attempt": attempt, "stage": "left-out"})
                    elif (live := read_json(trial / "stage.json")) and active:
                        if not written:
                            sandboxes += SANDBOXES.get(live["stage"], 0) if task_id in kept else 1
                        cells.append({"model": key, "attempt": attempt, **live})
                    elif solved:  # a cheaper model solved it: this one never runs
                        cells.append({"model": key, "attempt": attempt, "stage": "not-needed"})
                    elif ladder and key in ladder and (up is None or ladder.index(key) > ladder.index(up)):
                        # Above where its climb ended (not scored), or above the model it waits on: a cheaper one
                        # runs first, unless that attempt was lost and waits for a resume.
                        waits = active and up is not None and not runner.lost(rungs[up])
                        cells.append({"model": key, "attempt": attempt, "stage": "cheaper" if waits else "not-run"})
                    else:
                        cells.append({"model": key, "attempt": attempt,
                                      "stage": ("queued" if task_id in kept else "setup-wait" if setting_up else "waiting")
                                      if active else "not-run"})
            rows.append({"id": task_id, **info, "check": check, "cells": cells})
        return {"rows": rows, "sandboxes": sandboxes + setup_sandboxes, "setup_sandboxes": setup_sandboxes,
                "concurrency": meta.get("concurrency")}

    def task(self, path: Path) -> dict:
        """A task's repository, PR and title; cached, since a task folder doesn't change."""
        if path not in self.task_info:
            try:
                meta = tomllib.loads((path / "task.toml").read_text())["task"]
            except (OSError, tomllib.TOMLDecodeError, KeyError):
                return {"repo": repo_of(path.name), "pr": path.name.rsplit("-", 1)[-1], "title": "", "language": ""}
            self.task_info[path] = {"repo": meta["repo"], "pr": meta["pr_number"], "title": meta.get("title", ""),
                                    "language": meta.get("language", ""), "url": meta.get("url"),
                                    "lines": meta.get("lines_changed"), "size": meta.get("size_bucket")}
        return self.task_info[path]

    def estimates(self, runs: list[dict]) -> dict[str, dict]:
        """Cost and time per attempt for each model, from the most recent run that has them, and from the
        most recent over each set of repositories (`by_scope`): a large repository costs far more per attempt.
        Measured per try, then counted for an attempt of up to DEFAULT_TRIES tries (see expected_tries)."""
        return self.measured(runs)[0]

    def measured(self, runs: list[dict]) -> tuple[dict[str, dict], dict[str, float]]:
        """estimates(), and what one answer of each judge model cost in the most recent run it answered in,
        from one read of each report."""
        return pipeline.measured([self.jobs_dir / run["id"] for run in runs])  # newest first

    def knowledge_estimates(self, runs: list[dict]) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for run in runs:
            if run.get("kind") != "knowledge":
                continue
            for key, s in (read_json(self.jobs_dir / run["id"] / "report.json").get("summary") or {}).items():
                if s.get("valid") and s.get("cost_per_attempt") is not None:
                    found.setdefault(key, {"cost_per_attempt": s["cost_per_attempt"], "seconds_per_attempt": s["median_seconds"]})
        return found

    def repo_info(self, text: str, user: str | None = None) -> dict:
        repo = parse_repo(text)
        if not repo:
            return {"error": "Use owner/repo or a GitHub link."}
        if hosted() and not PAGE_GITHUB_TOKEN:
            return {"repo": repo, "error": NO_PAGE_TOKEN}
        # The page asks about a repository several times as it's picked (its pull requests, the saved
        # ones, a search, the start), so GitHub's answer is kept a minute. A failure isn't kept.
        key = repo.lower()
        when, data = self.repos.get(key, (0.0, None))
        if not data or time.monotonic() - when > 60:
            try:
                data = tasks.gh(f"repos/{repo}", PAGE_GITHUB_TOKEN)
            except (RuntimeError, SystemExit) as exc:
                if PAGE_GITHUB_TOKEN:  # it reads public repositories only: a private one reads as missing
                    return {"repo": repo, "error": f"Can't read {repo}. This page runs public repositories only."}
                return {"repo": repo, "error": f"Can't read {repo} with your GitHub login ({str(exc)[-80:]})."}
            self.repos[key] = (time.monotonic(), data)
        # A page that runs public repositories only never reads private code, even if its token could.
        if data.get("private") and (hosted() or PAGE_GITHUB_TOKEN):
            return {"repo": repo, "error": "This hosted page runs public repositories only."}
        language = data.get("language") or "unknown"
        try:
            tasks.recipe(repo, language, [])
            defaults = True
        except tasks.Skip:
            defaults = False
        # Commands an earlier run worked out for it: the form fills them in; left empty, the run uses them anyway.
        kept = None if commands.curated(repo) else commands.saved(repo)
        return {"repo": repo, "language": language, "private": data.get("private"), "defaults": defaults,
                "commands": {k: kept[k] for k in ("setup", "test", "at")} if kept else None}

    def pulls(self, text: str, numbers: str = "", count: str = "", words: str = "", user: str | None = None) -> dict:
        """Pull requests in a repository and which can be tasks: these numbers, the merged ones GitHub
        finds for these words, or the latest `count` merged."""
        repo, wanted = parse_repo(text), [int(n) for n in re.findall(r"\d+", numbers)][:MAX_LIMIT]
        latest = min(max(int(count) if count.isdigit() else PICK_COUNT, 1), MAX_PICK_COUNT)
        token = PAGE_GITHUB_TOKEN
        key = f"{repo}#{','.join(map(str, wanted))}@{latest}?{words.strip().lower()}"
        when, found = self.browsed.get(key, (0.0, None))
        if found and time.monotonic() - when < 300:  # a listing found a moment ago: GitHub isn't asked at all
            return found
        info = self.repo_info(text, user)
        if info.get("error"):
            return info
        try:
            if words.strip() and not wanted:
                wanted = tasks.search(repo, words, token)
                if not wanted:
                    return {**info, "prs": []}
            found = {**info, "prs": tasks.browse(repo, wanted, latest, token)}
        except (RuntimeError, SystemExit) as exc:
            return {"repo": repo, "error": f"Can't list {repo}'s pull requests ({str(exc)[-80:]})."}
        self.browsed[key] = (time.monotonic(), found)
        return found

    def trace(self, run_id: str, trial: str, user: str | None = None) -> dict:
        """One attempt's trace, condensed and redacted."""
        path = self.jobs_dir / run_id / "trials" / trial
        if not (RUN_ID.fullmatch(run_id) and RUN_ID.fullmatch(trial) and path.is_dir()
                and self.permission(self.jobs_dir / run_id, user)):
            return {"error": "No such attempt."}
        if not config.KEEP_TRANSCRIPTS and (path / "result.json").is_file():
            return {"error": "No trace: this page keeps no transcripts once an attempt is graded (zero data retention)."}
        return trace.load(path) or {"error": "This attempt has no trace: its agent hasn't finished, or never ran."}

    # ---------- what the page does ----------

    def start(self, form: dict, user: str | None = None) -> dict:
        with self.lock:
            return self._start(form, user)

    def _start(self, form: dict, user: str | None = None) -> dict:
        state = self.state(user=user)
        if state.get("blocked"):
            return {"error": state["blocked"]}
        if bool(form.get("knowledge")) != (self.site == "knowledge"):
            return {"error": "This page runs knowledge-work tasks only." if self.site == "knowledge"
                    else "Knowledge-work runs start on the knowledge-work page."}
        if form.get("knowledge"):
            return self._start_knowledge(form, user, state)
        checks = state["checks"]
        if not checks["sandboxes"]:
            return {"error": checks["sandboxes_problem"]}
        quick = bool(form.get("quick"))
        pulls = {} if quick else self.chosen_pulls(form.get("pulls"))
        if isinstance(pulls, str):
            return {"error": pulls}
        repo = None if quick or pulls else parse_repo(str(form.get("repo") or ""))
        if not (quick or pulls or repo):
            return {"error": "Enter a GitHub repository as owner/repo, or paste pull request links."}
        # The quick sample's tasks, once collected, are only read: a run of them needs nothing from GitHub. Hosted,
        # public repositories are read with the page's own token; the checks below refuse a private one.
        if hosted() and not PAGE_GITHUB_TOKEN and not (quick and quick_collected()):
            return {"error": NO_PAGE_TOKEN}
        if not hosted() and not checks["gh"]:
            return {"error": "Sign in to GitHub first: run `gh auth login` in a terminal."}
        keys = list(dict.fromkeys(k for k in form.get("models") or [] if isinstance(k, str)))  # each once
        if not keys:
            return {"error": "Choose at least one model."}
        try:  # the models' keys; the run itself picks the judges that can run here (pipeline.judges_here)
            pipeline.preflight(keys, "none", self.models_config)
        except SystemExit as exc:
            return {"error": str(exc.code)}
        # Cheapest model first: each PR goes to the next model up only when the ones below didn't solve it.
        escalate = form.get("escalate") is True
        if escalate and len(keys) < 2:
            return {"error": pipeline.ESCALATE_NEEDS}
        # The LLM judges switch, on unless turned off: off, the hidden tests alone and no judge is paid for.
        judged = form.get("judges") is not False and (state.get("judges") or {}).get("on", True)
        try:
            limit = int(form.get("limit") or pipeline.DEFAULT_LIMIT)
        except ValueError:
            return {"error": "The number of pull requests has to be a number."}
        if not 1 <= limit <= MAX_LIMIT:
            return {"error": f"Choose between 1 and {MAX_LIMIT} pull requests."}
        setup, test = (str(form.get(k) or "").strip()[:500] or None for k in ("setup", "test"))
        repos = list(pulls) or ([repo] if repo else [])
        if setup and test and len(repos) > 1:
            return {"error": "Install and test commands are for one repository: paste pull requests from one at a time."}
        private = False
        for name in repos if os.environ.get("PR_EVAL_PUBLIC_REPOS_ONLY") or not (setup and test) else []:
            info = self.repo_info(name, user)
            if info.get("error"):
                return info
            private = private or bool(info.get("private"))
        claim = None if quick else {name.lower() for name in repos}
        count = state["quick"]["tasks"] if quick else sum(map(len, pulls.values())) or limit
        scope = quick_scope() if quick else ",".join(sorted(claim))
        if problem := self.taken(claim) or self.over_budget(state, keys, count, scope, user, judged=judged):
            return {"error": problem}
        run_id = self.fresh_id(repos[0].split('/')[-1] if repos else 'quick')
        argv = [f"{name}#{n}" for name, numbers in pulls.items() for n in numbers] or ([repo] if repo else [])
        argv += ["--quick", "--concurrency", str(QUICK_CONCURRENCY)] if quick else [] if pulls else ["--limit", str(limit)]
        argv += ["--models", ",".join(keys), "--name", run_id]
        argv += ["--setup", setup] if setup else []
        argv += ["--test", test] if test else []
        argv += [] if judged else ["--judge", "none"]
        argv += ["--escalate"] if escalate else []
        if user:  # whose run it is: only they see it, and it counts toward their limits, as does what it should cost
            (self.jobs_dir / run_id).mkdir(parents=True, exist_ok=True)
            limited = SPEND_TOTAL or SPEND_PER_PERSON
            (self.jobs_dir / run_id / ACCESS).write_text(json.dumps(
                {"owner": user, "private": private, **({"estimate": round(self.cost_of(state, keys, count, scope, judged=judged), 2)}
                                                       if limited else {})}))
        self.claims[run_id] = claim
        self.spawn(run_id, argv)
        return {"id": run_id}

    def _start_knowledge(self, form: dict, user: str | None, state: dict) -> dict:
        keys = list(dict.fromkeys(k for k in form.get("models") or [] if isinstance(k, str)))
        if not keys:
            return {"error": "Choose at least one model."}
        try:
            pipeline.preflight(keys, "none", self.models_config)
        except SystemExit as exc:
            return {"error": str(exc.code)}
        judges = state.get("judges") or {}
        if not judges.get("on"):
            return {"error": " ".join(["The judges grade every knowledge-work answer, and none can run here.",
                                       *([judges["note"]] if judges.get("note") else [])])}
        if not (count := state["knowledge"]["tasks"]):
            return {"error": "The knowledge-work tasks file has no tasks."}
        if problem := self.over_budget(state, keys, count, "knowledge", user, judged=True):
            return {"error": problem}
        run_id = self.fresh_id("knowledge")
        if user:
            (self.jobs_dir / run_id).mkdir(parents=True, exist_ok=True)
            limited = SPEND_TOTAL or SPEND_PER_PERSON
            (self.jobs_dir / run_id / ACCESS).write_text(json.dumps(
                {"owner": user, "private": False,
                 **({"estimate": round(self.cost_of(state, keys, count, "knowledge", judged=True), 2)} if limited else {})}))
        self.claims[run_id] = set()
        self.kinds[run_id] = "knowledge"
        self.spawn(run_id, ["--knowledge", "--models", ",".join(keys), "--name", run_id,
                            "--concurrency", str(KNOWLEDGE_CONCURRENCY)])
        return {"id": run_id}

    def fresh_id(self, named: str) -> str:
        run_id = named = f"{named}-{datetime.now():%Y%m%d-%H%M%S}"
        for n in range(2, 100):  # two people may start the same kind of run in the same second
            if not (self.jobs_dir / run_id).exists():
                break
            run_id = f"{named}-{n}"
        return run_id

    def taken(self, claim: set[str] | None, resuming: str | None = None) -> str | None:
        """Why a run on these repositories (None: the quick sample) can't start beside the runs going:
        two runs on one repository would clone it, collect its pull requests and check them at once.
        The quick sample's tasks are collected and checked once, so its runs only read them."""
        sample = {name.lower() for name in tasks.sample(True)}
        for d, run in self.everyone() if MAX_RUNS > 1 else []:
            if run["phase"] not in pipeline.ACTIVE or run["id"] == resuming:
                continue
            theirs = self.repos_of(d)
            if claim is None and theirs is None:
                continue
            if shared := sorted((sample if claim is None else claim) & (sample if theirs is None else theirs)):
                return f"Another run is using {shared[0]} right now. Start yours when it finishes."
        return None

    def repos_of(self, job_dir: Path) -> set[str] | None:
        """The repositories a run reads, lower case; None for the quick sample."""
        meta = read_json(job_dir / "run.json")
        if not meta:
            return self.claims.get(job_dir.name, set())
        request = meta.get("request") or {}
        if request.get("knowledge"):
            return set()
        if request.get("quick"):
            return None
        named = [*(request.get("repos") or []), *(request.get("pulls") or {})]
        return {name.lower() for name in [*named, *map(repo_of, meta.get("candidates") or meta.get("tasks") or [])]}

    @staticmethod
    def over_budget(state: dict, keys: list[str], count: int, scope: str, user: str | None,
                    tries: int = pipeline.DEFAULT_TRIES, judged: bool = False) -> str | None:
        """Why a run of `count` pull requests with these models, up to `tries` tries each, would go over a
        spending limit, from each model's cost per try and how often it needed another, as the page
        estimates them. A model with no earlier run counts as UNKNOWN_ATTEMPT_COST or the dearest try seen,
        whichever is more, for every try. `judged`: with the judges' review of each attempt."""
        if not (SPEND_TOTAL or (SPEND_PER_PERSON and user)):
            return None
        cost = App.cost_of(state, keys, count, scope, tries, judged)
        fewer = "models" if scope == "knowledge" else "pull requests or models"
        mine = state.get("spend")
        # Runs going are expected to spend more yet: what each was estimated to cost when it started, less what it
        # has spent since. Several runs at once must not add up past a limit before any of them has paid.
        if mine and cost > (left := mine["cap"] - mine["spent"] - mine.get("reserved", 0.0)):
            going = ", counting what your runs going are expected to spend" if mine.get("reserved") else ""
            return (f"This run would cost about {usd(cost)}, and you have {usd(max(0, left))} "
                    f"left of your {usd(mine['cap'])} for the last 24 hours{going}. Choose fewer {fewer}.")
        if SPEND_TOTAL and cost > (left := SPEND_TOTAL - state["spent_total"] - state.get("reserved_total", 0.0)):
            going = ", counting what the runs going are expected to spend" if state.get("reserved_total") else ""
            return (f"This run would cost about {usd(cost)}, and this page has {usd(max(0, left))} "
                    f"left of its {usd(SPEND_TOTAL)} for the last 24 hours{going}. Choose fewer {fewer}.")
        return None

    @staticmethod
    def cost_of(state: dict, keys: list[str], count: int, scope: str, tries: int = pipeline.DEFAULT_TRIES,
                judged: bool = False) -> float:
        """What a run of `count` pull requests with these models is expected to cost, as over_budget counts it,
        with the judges' review of each attempt when `judged`."""
        if scope == "knowledge":
            prices = (state.get("knowledge") or {}).get("estimates") or {}
            unknown = max([UNKNOWN_ANSWER_COST, *(p["cost_per_attempt"] for p in prices.values())])
            found = [prices.get(key) or {} for key in dict.fromkeys(keys)]
            estimate = [each.get("cost_per_attempt") for each in found]
        else:
            known = {m["key"]: m for m in state["models"]}
            seen = [each["cost_per_try"] for m in state["models"]
                    for each in [m, *(m.get("by_scope") or {}).values()] if each.get("cost_per_try") is not None]
            unknown = max([UNKNOWN_ATTEMPT_COST, *seen]) * tries
            found = [(known.get(key, {}).get("by_scope") or {}).get(scope) or known.get(key, {}) for key in dict.fromkeys(keys)]
            estimate = [None if each.get("cost_per_try") is None else
                        each["cost_per_try"] * expected_tries(each.get("solve_rate"), tries) for each in found]
        cost = sum(unknown if each is None else each for each in estimate) * count
        if judged:  # the judges' review of each attempt
            cost += (state.get("judges") or {}).get("cost_per_attempt", 0) * count * len(found)
        return cost

    @staticmethod
    def chosen_pulls(value) -> dict[str, list[int]] | str:
        """{owner/repo: [numbers]} from the page, or what's wrong with it."""
        pulls: dict[str, list[int]] = {}
        for name, numbers in (value or {}).items() if isinstance(value, dict) else []:
            repo = parse_repo(str(name))
            if not repo or not isinstance(numbers, list) or not all(isinstance(n, int) and n > 0 for n in numbers):
                return "Pull requests are owner/repo and their numbers."
            pulls[repo] = sorted(set(pulls.get(repo, []) + numbers))
        if sum(map(len, pulls.values())) > MAX_LIMIT:
            return f"Choose at most {MAX_LIMIT} pull requests."
        return {repo: numbers for repo, numbers in pulls.items() if numbers}

    def stop(self, run_id: str, user: str | None = None) -> dict:
        run = self.manageable_run(run_id, user)
        if not run or run["phase"] not in pipeline.ACTIVE:
            return {"error": "That run isn't going."}
        pid = self.pid(run_id)
        if not alive(pid):
            return {"error": "That run's process has already ended."}
        os.kill(pid, signal.SIGINT)  # the run removes its sandboxes and marks itself stopped
        return {"ok": True}

    def resume(self, run_id: str, user: str | None = None) -> dict:
        with self.lock:
            return self._resume(run_id, user)

    def _resume(self, run_id: str, user: str | None = None) -> dict:
        run = self.manageable_run(run_id, user)
        if not run or not run["resumable"]:
            return {"error": "That run can't be resumed."}
        if gone := [m["label"] for m in run["models"] if m["key"] in pipeline.RETIRED]:
            return {"error": f"{' and '.join(gone)} {'is' if len(gone) == 1 else 'are'} no longer offered, so this run "
                             "can't be resumed. Run again starts it over with the models that replaced them."}
        state = self.state(user=user)
        if blocked := state["blocked"] or self.taken(self.repos_of(self.jobs_dir / run_id), run_id):
            return {"error": blocked}
        knowledge_run = run.get("kind") == "knowledge"
        quick = self.repos_of(self.jobs_dir / run_id) is None
        # What it has left to run must fit what's left of the limits, as a new run's would.
        keys = [m["key"] for m in run["models"]]
        tries = read_json(self.jobs_dir / run_id / "run.json").get("tries", 1)  # the run's own, as it resumes with them
        # Attempts stopped between tries count too: they run again from their next try.
        again = sum(runner.tries_left(read_json(p), tries) for p in (self.jobs_dir / run_id / "trials").glob("*/result.json"))
        left = run["progress"]["total"] - run["progress"]["done"] + run["lost"] + again
        scope = "knowledge" if knowledge_run else quick_scope() if quick else ",".join(sorted(self.repos_of(self.jobs_dir / run_id)))
        judged = bool(read_json(self.jobs_dir / run_id / "run.json").get("judge"))  # it resumes with its own
        if keys and left > 0 and (problem := self.over_budget(state, keys, -(-left // len(keys)), scope, user, tries,
                                                              judged)):
            return {"error": problem}
        access = read_json(self.jobs_dir / run_id / ACCESS)
        if access.get("owner") and keys and (SPEND_TOTAL or SPEND_PER_PERSON):  # what it should cost from here, on top of what it has spent
            paid = ledger_cost(self.jobs_dir / run_id / SPEND_LEDGER, "", self.unpriced(self.everyone()))
            access["estimate"] = round(paid + self.cost_of(state, keys, -(-max(left, 0) // len(keys)), scope, tries, judged), 2)
            (self.jobs_dir / run_id / ACCESS).write_text(json.dumps(access))
        if not knowledge_run and hosted() and not PAGE_GITHUB_TOKEN and not (quick and quick_collected()):
            return {"error": NO_PAGE_TOKEN}
        if hosted() and read_json(self.jobs_dir / run_id / ACCESS).get("private"):
            return {"error": "This run is on a private repository, and this page runs public repositories only now."}
        (self.jobs_dir / run_id / OVER_LIMIT).unlink(missing_ok=True)
        self.spawn(run_id, ["--resume", str(self.jobs_dir / run_id)])
        return {"id": run_id}

    def manageable_run(self, run_id: str, user: str | None = None) -> dict | None:
        path = self.jobs_dir / run_id
        if RUN_ID.fullmatch(run_id) and path.is_dir() and self.permission(path, user) == "manage":
            run = self.describe(path)
            return run if run and self.ours(run) else None
        return None

    def permission(self, job_dir: Path, user: str | None) -> str | None:
        return run_permission(read_json(job_dir / ACCESS), user, self.admin(user))

    def admin(self, user: str | None) -> bool:
        """Whether this signed-in person is an admin in the hosted access list right now. The sign-in
        server alone writes that list and checks each admin's change again; here it only widens what
        an admin sees. Locally there is no list and no admin."""
        admins = read_json(self.access_file).get("admins") if user else None
        return isinstance(admins, list) and user.strip().lower() in {str(a).strip().lower() for a in admins}

    def spawn(self, run_id: str, argv: list[str]) -> None:
        """`pr-eval run` in a process of its own, so it outlives the page and the server.

        With the page's own GitHub token, the run reads and clones with it instead of the local `gh` login.
        """
        with self.lock:
            job_dir = self.jobs_dir / run_id
            job_dir.mkdir(parents=True, exist_ok=True)
            with open(job_dir / "log.txt", "ab") as log:
                self.children[run_id] = subprocess.Popen(
                    [sys.executable, "-m", "eval_sandbox", "run", *argv, "--jobs", str(self.jobs_dir)], cwd=pipeline.ROOT,
                    env={**os.environ, "GH_TOKEN": PAGE_GITHUB_TOKEN} if PAGE_GITHUB_TOKEN else None,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    # ---------- favorite pull requests ----------

    def favorites(self, user: str | None) -> list[dict]:
        """This person's saved pull requests, newest first."""
        return read_json(self.favorites_file).get(user or "local", [])

    def favorite(self, form: dict, user: str | None = None) -> dict:
        """Save a pull request for later, or forget it: {repo, number, title, saved}."""
        repo, number = parse_repo(str(form.get("repo") or "")), form.get("number")
        if not repo or not isinstance(number, int) or number < 1:
            return {"error": "A favorite is a repository and a pull request number."}
        with self.lock:
            everyone = read_json(self.favorites_file)
            same = (repo.lower(), number)  # GitHub names ignore case
            mine = [f for f in everyone.get(user or "local", []) if (f["repo"].lower(), f["number"]) != same]
            if form.get("saved"):
                mine.insert(0, {"repo": repo, "number": number, "title": str(form.get("title") or "")[:300],
                                "saved_at": pipeline.now()})
            everyone[user or "local"] = mine[:MAX_FAVORITES]
            self.favorites_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.favorites_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(everyone, indent=1))
            tmp.replace(self.favorites_file)
        return {"favorites": everyone[user or "local"]}


def quick_sample() -> dict:
    """The quick sample as the page counts it: only the PRs a run keeps, so its card and estimate match the run."""
    sample = tasks.sample(True)
    left_out = quick_left_out()
    return {"tasks": sum(len(prs) for prs in sample.values()) - len(left_out), "repos": len(sample),
            "names": list(sample), "ready": quick_collected(), "at_once": QUICK_CONCURRENCY,
            "sizes": quick_sizes(left_out)}


def quick_sizes(left_out: set[str]) -> dict[str, int]:
    """How many of the quick sample's kept PRs are small, medium and large, by changed lines (tasks.py's
    size buckets), so the page can say what mix a run gets. Only the tasks collected here count."""
    sizes: dict[str, int] = {}
    for repo, prs in tasks.sample(True).items():
        for n in prs:
            task_id = f"{repo.replace('/', '__')}-{n}"
            if task_id in left_out:
                continue
            try:
                size = tomllib.loads((tasks.DEFAULT_TASKS / task_id / "task.toml").read_text())["task"]["size_bucket"]
            except (OSError, tomllib.TOMLDecodeError, KeyError):
                continue
            sizes[size] = sizes.get(size, 0) + 1
    return {size: sizes[size] for size in ("small", "medium", "large") if size in sizes}


def quick_left_out() -> set[str]:
    """The quick sample's tasks whose last check left them out for the task's own fault (its tests need what its
    request never says, or they don't fail before the change and pass after it). A check that failed for a passing
    reason runs again, so those still count."""
    out = set()
    for repo, prs in tasks.sample(True).items():
        for n in prs:
            task_id = f"{repo.replace('/', '__')}-{n}"
            status = read_json(tasks.DEFAULT_TASKS / task_id / "validation" / "result.json").get("status")
            if status and status != "valid" and not status.startswith(runner.PASSING_CHECK_FAILURES):
                out.add(task_id)
    return out


def quick_collected() -> bool:
    """Whether the quick sample's task folders are on disk, so a run of it reads nothing from GitHub."""
    return all((tasks.DEFAULT_TASKS / f"{repo.replace('/', '__')}-{n}" / "task.toml").is_file()
               for repo, prs in tasks.sample(True).items() for n in prs)


def spending(everyone: list[tuple[Path, dict]], unpriced: dict[str, float] | None = None) -> tuple[float, dict[str, float]]:
    """What was spent on models in the last day, in all and by owner: each run's ledger entries from then, by
    when they were spent, so a run resumed days later counts too. A run with no owner counts toward the
    page's total only."""
    since = (datetime.now(timezone.utc) - SPEND_WINDOW).isoformat(timespec="seconds")
    unpriced = unpriced or {"": UNKNOWN_ATTEMPT_COST}
    total, by_owner = 0.0, {}
    for d, _ in everyone:
        cost = ledger_cost(d / SPEND_LEDGER, since, unpriced)  # nothing without a ledger: it has paid for no call yet
        total += cost
        if cost and (owner := read_json(d / ACCESS).get("owner")):
            by_owner[owner] = by_owner.get(owner, 0.0) + cost
    return total, by_owner


def still_to_spend(job_dir: Path, unpriced: dict[str, float]) -> float:
    """What a run going is still expected to spend: the estimate it started (or resumed) with, less what its
    ledger shows it has spent. A run with no estimate (started locally, or before estimates were kept) holds none."""
    estimate = read_json(job_dir / ACCESS).get("estimate")
    if not isinstance(estimate, (int, float)) or estimate <= 0:
        return 0.0
    return max(0.0, estimate - ledger_cost(job_dir / SPEND_LEDGER, "", unpriced))


def ledger_cost(ledger: Path, since: str, unpriced: dict[str, float]) -> float:
    """A run's charges since `since`. One with no price counts as `unpriced` says for an agent try of its
    model, or UNKNOWN_JUDGE_COST for a judge's answer: a missing price never reads as free."""
    cost = 0.0
    try:
        with ledger.open(errors="replace") as lines:  # a line per model call: read as it goes, never whole
            for line in lines:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:  # a line still being written
                    continue
                if not isinstance(entry, dict) or str(entry.get("at") or "") < since:
                    continue
                usd_spent = entry.get("usd")
                if not isinstance(usd_spent, (int, float)):
                    usd_spent = UNKNOWN_JUDGE_COST if entry.get("kind") == "judge" \
                        else unpriced.get(entry.get("model") or "", unpriced[""])
                cost += usd_spent
    except OSError:
        return 0.0
    return cost


def climbed(job_dir: Path, task_ids: list[str], ladder: list[str], tries: int) -> tuple[int, int]:
    """An escalation run's attempts that may still run, and how many of its finished ones a resume runs again
    (lost to infrastructure: the task waits there). A task's models above where its climb ended count for neither."""
    left = lost = 0
    for task_id in task_ids:
        results = runner.rung_results(task_id, ladder, job_dir)
        if (up := runner.escalation_step(ladder, results, tries)) is None:
            continue
        if runner.lost(results[up]):  # it waits there for a resume, and climbs only after that
            lost += 1
            continue
        left += len(ladder) - ladder.index(up) - bool(results[up])
    return left, lost


def again(meta: dict) -> dict | None:
    """What Run again puts back in the form: the run's pull requests (the ones its check kept, so a
    repository's latest merges stay the same PRs), its models and its commands."""
    request = meta.get("request") or {}
    # A model no longer offered comes back as the one that replaced it, which the form shows before Start.
    models = list(dict.fromkeys(pipeline.RETIRED.get(m["key"], m["key"]) for m in meta.get("models") or []))
    judges = bool(meta.get("judge"))  # the LLM judges switch as the run had it
    escalate = {"escalate": True} if meta.get("escalation") else {}  # and the cheapest model first, if it went so
    if request.get("knowledge"):
        return {"knowledge": True, "models": models}
    if request.get("quick"):
        return {"quick": True, "models": models, "judges": judges, **escalate}
    pulls: dict[str, list[int]] = {}
    for task_id in meta.get("tasks") or meta.get("candidates") or []:
        number = task_id.rsplit("-", 1)[-1]
        if number.isdigit():
            pulls.setdefault(repo_of(task_id), []).append(int(number))
    if not pulls or sum(map(len, pulls.values())) > MAX_LIMIT:
        return None
    return {"pulls": pulls, "setup": request.get("setup"), "test": request.get("test"), "models": models,
            "judges": judges, **escalate}


def cell(model: str, attempt: int, result: dict) -> dict:
    """A finished attempt on the board: its outcome, time, cost (every try's), what the tests said, and the
    judges' review beside them: "pass", "fail" or "error" with its reason (none when they weren't asked)."""
    spans = [(x.get("started_at"), x.get("finished_at")) for x in report.tries_of(result)]
    seconds = round(sum((datetime.fromisoformat(f) - datetime.fromisoformat(s)).total_seconds() for s, f in spans)) \
        if all(s and f for s, f in spans) else None
    costs = [(x.get("agent") or {}).get("cost_usd") for x in report.tries_of(result)]
    # Not scored: the step it failed at in a few words, for the cell and the live activity; the attempt's
    # sheet has the whole sentence and its log.
    return {"model": model, "attempt": attempt, "stage": result.get("outcome") or "invalid",
            "reason": causes.short(result), "seconds": seconds,
            "cost": None if None in costs else sum(costs), "diff": result.get("diff"),
            "tests_passed": (result.get("tests") or {}).get("passed"),
            **review(result.get("judge")),
            **({"try": result["try"]} if (result.get("try") or 1) > 1 else {})}


def review(verdict: dict | None) -> dict:
    """The judges' review of an attempt as its cell shows it; nothing when they weren't asked."""
    if not verdict or verdict.get("skipped"):  # no change to review: the tests already say it failed
        return {}
    if verdict.get("error"):
        return {"judge": "error", "judge_reason": "The judges didn't answer."}
    return {"judge": verdict.get("verdict"), "judge_reason": verdict.get("reason")}


def usd(x: float) -> str:
    return f"${x:,.0f}" if x >= 100 else f"${x:.2f}"


class Handler(http.server.SimpleHTTPRequestHandler):
    """The page and its small JSON API; anything else is a file under jobs/ (the reports)."""

    app: App

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(self.app.jobs_dir), **kwargs)

    def do_GET(self):
        url = urlsplit(self.path)
        if not self.same_origin():
            return self.send_error(403)
        if url.path in ("/", "/index.html"):
            return self.send_body(self.with_fonts(self.with_site(PAGE.read_bytes())), "text/html; charset=utf-8")
        if (font := FONT_FILE.fullmatch(url.path)) and self.user() and (FONTS / font[1]).is_file():
            return self.send_body((FONTS / font[1]).read_bytes(), "font/woff2")
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        user = self.user()
        if url.path == "/api/state":
            return self.send_json(self.app.state(query.get("run", ""), user))
        if url.path == "/api/repo":
            return self.send_json(self.app.repo_info(query.get("name", ""), user))
        if url.path == "/api/prs":
            return self.send_json(self.app.pulls(query.get("repo", ""), query.get("numbers", ""), query.get("count", ""),
                                                 query.get("q", ""), user))
        if url.path == "/api/trace":
            return self.send_json(self.app.trace(query.get("run", ""), query.get("trial", ""), user))
        if (asked := REPORT_FILE.fullmatch(url.path)) and self.app.permission(self.app.jobs_dir / asked[1], user):
            if asked[2] == "html" and (file := self.app.jobs_dir / asked[1] / "report.html").is_file():
                page = report.current_html(file.parent) or file.read_bytes()
                return self.send_body(self.with_fonts(page), "text/html; charset=utf-8")
            return super().do_GET()
        return self.send_error(404)

    def do_HEAD(self):
        # SimpleHTTPRequestHandler's own HEAD answers for any file under jobs/, past the checks above:
        # whether another person's run, log or transcript exists, its size and when it changed.
        return self.send_error(405)

    def do_POST(self):
        # Only this page may start or stop runs: they spend money. A JSON body from another
        # site needs a CORS preflight this server never answers, and the origin must be ours.
        if not self.same_origin() or self.headers.get("content-type", "").split(";")[0] != "application/json":
            return self.send_error(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        except json.JSONDecodeError:
            return self.send_error(400)
        path, user = urlsplit(self.path).path, self.user()
        if user:  # hosted: runs spend money, so the log says who started, stopped or resumed one
            print(f"[eval] {user} POST {path}", flush=True)
        if path == "/api/runs":
            return self.send_json(self.app.start(body, user))
        if match := re.fullmatch(r"/api/runs/([^/]+)/(stop|resume)", path):
            run_id, action = match.groups()
            return self.send_json(self.app.stop(run_id, user) if action == "stop" else self.app.resume(run_id, user))
        if path == "/api/favorites":
            return self.send_json(self.app.favorite(body, user))
        return self.send_error(404)

    def with_site(self, html: bytes) -> bytes:
        if self.app.site == "coding":
            return html
        title = f"<title>{SITES[self.app.site]} · Baseten</title>".encode()
        html = re.sub(rb"<title>[^<]*</title>", title, html, count=1)
        return re.sub(rb"<html\b", f'<html data-site="{self.app.site}"'.encode(), html, count=1)

    def with_fonts(self, html: bytes) -> bytes:
        """The page with Beausite's faces declared, for a signed-in person on the hosted page when the files are there."""
        if not self.user() or not all((FONTS / name).is_file() for name in BEAUSITE.values()):
            return html
        faces = "".join(f'@font-face{{font-family:"Beausite Classic";src:url("/fonts/{name}") format("woff2");'
                        f"font-weight:{weight};font-style:normal;font-display:swap}}" for weight, name in BEAUSITE.items())
        return html.replace(b"</head>", f"<style>{faces}</style></head>".encode(), 1)

    def user(self) -> str | None:
        """Who is asking, as the hosted sign-in names them; locally, no one in particular."""
        return self.headers.get(USER_HEADER) or None

    def same_origin(self) -> bool:
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("origin")
        return self.headers.get("host") in allowed and (
            origin is None or urlsplit(origin).netloc in allowed or bool(APP_ORIGIN) and origin == APP_ORIGIN)

    def send_json(self, data: dict) -> None:
        self.send_body(json.dumps(data).encode(), "application/json", 400 if "error" in data else 200)

    def send_body(self, body: bytes, kind: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("content-type", kind)
        self.send_header("cache-control", "no-store")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # the page polls; keep the terminal quiet
        pass


def sweep_hourly(jobs_dir: Path) -> None:
    while True:
        pipeline.sweep_private(jobs_dir)
        time.sleep(3600)


def watch_spending(page: App) -> None:
    """Hosted: stop runs going once their owner or the page passes its spending limit."""
    while SPEND_TOTAL or SPEND_PER_PERSON:
        try:
            page.enforce_spending()
        except Exception as exc:  # noqa: BLE001 - one bad read must not end the watch
            print(f"(spending not checked: {exc})", flush=True)
        time.sleep(SPEND_CHECK_SECONDS)


def serve(jobs_dir: Path, port: int, open_browser: bool = True, site: str = "coding") -> None:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    page = App(jobs_dir, site=site)
    # Check the sandboxes and GitHub while the server starts, so the first visit doesn't wait.
    threading.Thread(target=page.checks, daemon=True).start()
    # Delete the private clones and task folders left by runs whose process died, such as when the page last
    # restarted, and private runs' transcripts once they're past keeping; again every hour while the page runs.
    threading.Thread(target=sweep_hourly, args=(jobs_dir,), daemon=True).start()
    threading.Thread(target=watch_spending, args=(page,), daemon=True).start()
    if meter_port := os.environ.get("PR_EVAL_METER_PORT"):  # hosted: the key meter attempts call through
        meter.serve(jobs_dir, int(meter_port))
    handler = type("BoundHandler", (Handler,), {"app": page})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"pr-eval at {url}: the {site} page (Ctrl-C to stop the page; runs keep going)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
