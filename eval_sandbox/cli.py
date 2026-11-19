"""pr-eval: replay merged PRs through Claude Code, closed model vs open model.

    pr-eval serve                       the local page: pick a repository and models, start, watch
    pr-eval serve --site knowledge      the knowledge-work page: everyday written requests instead of PRs
    pr-eval run owner/repo              the same from the terminal: PRs -> check -> models -> report
    pr-eval run <PR link> <PR link>     exactly these pull requests (or owner/repo#123)
    pr-eval run                         the sample tasks instead of a repository
    pr-eval run --quick                 the quick sample: ten PostHog PRs, about 35 minutes
    pr-eval run --knowledge             the knowledge-work tasks, answered once by each model through its API

(Not `eval`: that is a shell builtin, so a command by that name can never be called.)
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path

from . import app, config, knowledge, pipeline, report, runner, runtime, tasks


def csv(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def wanted(args) -> tuple[list[str], dict[str, list[int]]]:
    """The repositories to scan and the exact pull requests among the arguments."""
    repos, pulls = [], {}
    for text in args.repos:
        if pull := tasks.parse_pull(text):
            pulls.setdefault(pull[0], []).append(pull[1])
        else:
            repos.append(text)
    if args.pr and len(repos) != 1:
        sys.exit("--pr needs exactly one repository")
    return repos, pulls


def cmd_run(args) -> int:
    if args.resume:
        # A resumed run keeps its own tasks. --attempts may grow it and --models may add
        # models, so a new model is compared on the same tasks without rerunning the others.
        job = pipeline.Job(args.resume)
        if job.meta.get("kind") != "knowledge":  # a knowledge-work run has no sandboxes to restore
            pipeline.restore_execution(job.meta, runner.Settings())
        keys, added = pipeline.resumed_models(job.meta, args.models)
        try:
            models, judge = pipeline.preflight(keys, pipeline.resumed_judge(job.meta, args.judge), args.models_config)
        except SystemExit as exc:
            job.status("failed", str(exc.code))  # so the page shows why Resume didn't start
            raise
        job.meta["models"] += [m.as_dict() for m in models if m.key in added]
        job.meta["attempts"] = max(args.attempts or 0, job.meta.get("attempts", 1))
        job.save()
    else:
        repos, pulls = wanted(args)
        models, judge = pipeline.preflight(args.models or pipeline.DEFAULT_MODELS, args.judge, args.models_config,
                                           judges_checked=args.judges_checked)
        if args.quick and (args.repos or args.task):
            sys.exit("--quick is the quick sample; it doesn't take repositories or --task")
        if args.knowledge and (args.repos or args.quick):
            sys.exit("--knowledge runs the knowledge-work tasks; it doesn't take repositories or --quick")
        if args.knowledge and not judge:
            sys.exit("--knowledge needs the judges: they are what grades each answer against its checklist")
        if args.knowledge:
            knowledge.only(knowledge.load(args.knowledge_tasks), args.task)  # a broken file or id fails here, before the run exists
        request = pipeline.Request(repos=repos, prs=args.pr, pulls=pulls, limit=args.limit, since=args.since, setup=args.setup,
                                   test=args.test, language=args.language, max_lines=args.max_lines, task_ids=args.task,
                                   quick=args.quick, knowledge=args.knowledge,
                                   knowledge_tasks=str(args.knowledge_tasks.resolve()) if args.knowledge else None)
        job = pipeline.new_job(request, models, judge, attempts=args.attempts or 1, name=args.name,
                               jobs_dir=args.jobs, image=args.image, tasks_dir=args.tasks, region=args.region)
    print(f"run {job.id} -> {job.path}")
    settings = runner.Settings(image=args.image, concurrency=args.concurrency, memory=args.memory,
                               region=args.region, agent_timeout=args.agent_timeout,
                               judge=judge, keep_sandboxes=args.keep_sandboxes)
    job.status("collecting", "Starting")  # going before the sweep, so no sweep takes the clones and tasks it needs
    pipeline.sweep_private(job.path.parent)
    return pipeline.execute(job, models, settings)


def cmd_serve(args) -> int:
    app.serve(args.jobs, args.port, open_browser=not args.no_open, site=args.site)
    return 0


def cmd_collect(args) -> int:
    repos, pulls = wanted(args)
    written = []
    for repo, prs in (({repo: args.pr for repo in repos} | pulls) or tasks.sample(args.quick)).items():
        written += tasks.collect(repo, args.out, prs=prs, limit=args.limit, since=args.since, setup=args.setup,
                                 test=args.test, language=args.language, force=args.force, max_lines=args.max_lines)
    print(f"{len(written)} tasks in {args.out}")
    return 0 if written else 1


def cmd_validate(args) -> int:
    pipeline.ensure_image(args.image)
    selected = tasks.discover(args.tasks, args.task)
    # The panel's chair also checks that each request says enough to pass its tests.
    settings = runner.Settings(image=runtime.resolve_image(args.image), concurrency=args.concurrency,
                               judge=config.load()[1])
    counts: dict[str, int] = {}

    def checked(record, done, total):
        counts[record["status"]] = counts.get(record["status"], 0) + 1
        print(f"[{done}/{total}] {record['task_id']}: {record['status']}", flush=True)

    # A name of its own, so stopping this check removes its sandboxes and no other check's.
    run_id = f"validate-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    runner.in_parallel(selected, lambda t: runner.validate_task(t, settings, run_id), args.concurrency, run_id, checked)
    print(", ".join(f"{n} {status}" for status, n in sorted(counts.items())))
    return 0


def cmd_rejudge(args) -> int:
    _, judge = config.load(args.models_config)
    if args.judge:
        judge = judge.only(args.judge)
    if problem := judge.problem():
        sys.exit(problem)
    meta = json.loads((args.job / "run.json").read_text())
    tasks_dir = Path(meta.get("tasks_dir") or tasks.DEFAULT_TASKS)
    changed = runner.rejudge(args.job, tasks_dir, judge, concurrency=args.concurrency, force=args.force)
    flips = [c for c in changed if c["before"] != c["after"]]
    for c in flips:
        print(f"{c['trial']}: {c['before']} -> {c['after']} ({c['reason']})")
    print(f"regraded {len(changed)} attempt(s) with {judge.label}; {len(flips)} changed outcome")
    print(report.build(args.job))
    return 0


def cmd_report(args) -> int:
    for job in args.jobs:
        print(report.build(job))
    return 0


def cmd_build_image(args) -> int:
    try:
        runtime.check_connection()
        print(f"Building the trial image {args.image} on Baseten (a few minutes when it is new)", flush=True)
        code = runtime.build_image(args.image, args.claude_code_version)
        print(f"Built {runtime.resolve_image(args.image)}")
        return code
    except runtime.RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


def cmd_cleanup(args) -> int:
    if args.run_id:
        removed, kept = runner.cleanup(args.run_id), {}
    else:
        removed, kept = pipeline.leftover_sandboxes(args.jobs)
    print(f"removed {len(removed)} sandbox(es)")
    for run_id, count in kept.items():
        print(f"left {count} of {run_id}: it is going, or isn't a run in {args.jobs}. "
              f"`pr-eval cleanup --run-id {run_id}` removes them.")
    return 0


def add_task_options(p: argparse.ArgumentParser, limit_help: str) -> None:
    """Options that say which pull requests become tasks, shared by `run` and `collect`."""
    p.add_argument("repos", nargs="*", metavar="owner/repo",
                   help="GitHub repositories, public or private, or pull request links (none: the sample tasks)")
    p.add_argument("--limit", type=int, default=pipeline.DEFAULT_LIMIT, help=limit_help)
    p.add_argument("--pr", type=int, action="append", help="this PR number; repeatable (one repository)")
    p.add_argument("--since", help="only PRs merged on or after this date (YYYY-MM-DD)")
    p.add_argument("--setup", help="command that installs dependencies (Go and Python have a default)")
    p.add_argument("--test", help="command that runs the tests; {test_files} becomes the PR's changed test files")
    p.add_argument("--language", help="override the repository's language as GitHub reports it")
    p.add_argument("--quick", action="store_true", help="the quick sample: ten PostHog pull requests (configs/quick_tasks.toml)")
    p.add_argument("--max-lines", type=int, default=tasks.DEFAULT_MAX_LINES,
                   help=f"when picking recent PRs, skip ones that change more lines than this (default {tasks.DEFAULT_MAX_LINES}; --pr allows up to {tasks.MAX_LINES})")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pr-eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="the local page: start runs and read their reports")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-open", action="store_true", help="don't open the page in a browser")
    s.add_argument("--jobs", type=Path, default=pipeline.DEFAULT_JOBS)
    s.add_argument("--site", choices=list(app.SITES), default=os.environ.get("PR_EVAL_SITE") or "coding",
                   help="which page: coding (merged pull requests, the default) or knowledge (everyday written "
                        "requests); hosted, PR_EVAL_SITE")
    s.set_defaults(func=cmd_serve)

    r = sub.add_parser("run", help="turn merged PRs into tasks, run each model on them, grade, report")
    add_task_options(r, f"how many merged PRs, per repository (default {pipeline.DEFAULT_LIMIT})")
    r.add_argument("--models", type=csv, help=f"comma-separated keys from configs/models.toml (default "
                   f"{','.join(pipeline.DEFAULT_MODELS)}; with --resume, models to add to the run)")
    r.add_argument("--attempts", type=int, help="attempts per task and model (default 1; on --resume, raises the run's count)")
    r.add_argument("--resume", type=Path, help="finish a stopped run in this job directory")
    r.add_argument("--name", help="run id (default: the repository's name and the time)")
    r.add_argument("--task", action="append", help="run exactly this task folder's id (with --knowledge, a task id from "
                   "the tasks file); repeatable")
    r.add_argument("--knowledge", action="store_true",
                   help="knowledge-work tasks instead of pull requests: each model answers each request once through its API, "
                        "and the judges grade the answer against the task's checklist")
    r.add_argument("--knowledge-tasks", type=Path, default=knowledge.DEFAULT_TASKS,
                   help="the knowledge tasks file for --knowledge (default configs/knowledge_tasks.toml)")
    r.add_argument("--judge", default="default", help="'none' to score on tests only, or one judge's model id to grade with it alone")
    # The page passes it: it checked the judges just before, and asking again held up each start by 1.6-3.5 s.
    r.add_argument("--judges-checked", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--concurrency", type=int, default=runner.DEFAULT_CONCURRENCY,
                   help=f"attempts and checks at once (default {runner.DEFAULT_CONCURRENCY})")
    r.add_argument("--memory", type=int, default=4096, help="memory per sandbox in MiB (default 4096; on --resume, raises the run's size)")
    r.add_argument("--region", default="us-pdx-1", help="Baseten Sandboxes region (default us-pdx-1)")
    r.add_argument("--agent-timeout", type=int, help="seconds per attempt (default 1800)")
    r.add_argument("--keep-sandboxes", action="store_true", help="keep verifier sandboxes for debugging (agent sandboxes are always deleted)")
    r.add_argument("--models-config", type=Path, default=config.DEFAULT_MODELS)
    r.add_argument("--image", default=runner.DEFAULT_IMAGE)
    r.add_argument("--jobs", type=Path, default=pipeline.DEFAULT_JOBS)
    r.add_argument("--tasks", type=Path, default=tasks.DEFAULT_TASKS)
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("collect", help="only turn merged PRs into task folders, without running anything")
    add_task_options(c, f"most recent merged PRs to keep per repository (default {pipeline.DEFAULT_LIMIT})")
    c.add_argument("--out", type=Path, default=tasks.DEFAULT_TASKS)
    c.add_argument("--force", action="store_true", help="rewrite task folders that already exist")
    c.set_defaults(func=cmd_collect)

    rep = sub.add_parser("report", help="rebuild report.html and report.json for runs")
    rep.add_argument("jobs", nargs="+", type=Path)
    rep.set_defaults(func=cmd_report)

    v = sub.add_parser("validate", help="check task folders in the trial image without running a model")
    v.add_argument("--tasks", type=Path, default=tasks.DEFAULT_TASKS)
    v.add_argument("--task", action="append")
    v.add_argument("--concurrency", type=int, default=runner.DEFAULT_CONCURRENCY)
    v.add_argument("--image", default=runner.DEFAULT_IMAGE)
    v.set_defaults(func=cmd_validate)

    j = sub.add_parser("rejudge", help="grade a finished run again (new judge model or prompt) without re-running agents")
    j.add_argument("job", type=Path)
    j.add_argument("--judge", help="grade with this one judge from the panel (default: the whole panel)")
    j.add_argument("--force", action="store_true", help="also regrade attempts this judge already graded")
    j.add_argument("--concurrency", type=int, default=runner.DEFAULT_CONCURRENCY)
    j.add_argument("--models-config", type=Path, default=config.DEFAULT_MODELS)
    j.set_defaults(func=cmd_rejudge)

    k = sub.add_parser("cleanup", help="remove trial sandboxes a killed run on this machine left behind")
    k.add_argument("--run-id", help="this run's only, going or not (default: every run in --jobs that isn't going)")
    k.add_argument("--jobs", type=Path, default=pipeline.DEFAULT_JOBS)
    k.set_defaults(func=cmd_cleanup)

    b = sub.add_parser("build-image", help="rebuild the trial image on Baseten")
    b.add_argument("--image", default=runner.DEFAULT_IMAGE)
    b.add_argument("--claude-code-version", help="default: the version pinned in docker/Dockerfile")
    b.set_defaults(func=cmd_build_image)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    raise SystemExit(main())
