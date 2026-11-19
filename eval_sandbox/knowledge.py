"""Knowledge-work evals: the everyday requests people bring to a chat model at work, graded by the judges.

A task is a request a colleague might send (reply to a customer, check an expense report, summarize an
outage), the documents it needs and a checklist of what a good answer gets right. Each model answers
once through its own API, with no tools and no sandbox, and the judge panel grades the answer against
the checklist and the documents. Answers land in the same trials/<task>__<model>__<n>/result.json a
coding attempt writes, so the page, the board and the report read them the way they read code: an
answer the judges pass counts as solved, and its cost is what the answer cost.

The sample, configs/knowledge_tasks.toml, is about a made-up company. To evaluate your own work, write
tasks in the same shape and pass --knowledge-tasks.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import config, judge
from .config import ROOT
from .rundir import forget, now, write_json

DEFAULT_TASKS = ROOT / "configs" / "knowledge_tasks.toml"
ANSWER_TIMEOUT = 300  # seconds for one answer: a reasoning model at high effort can think for minutes
TRIES = 5
PROMPT_VERSION = 2  # 2: the judges read the company and date the model was given

SYSTEM = """You are an assistant at {company}. A colleague brings you a work request with the documents it
needs. Today is {today}.

Answer from the documents. Where they don't say something, say so rather than guess. Write the answer
itself, ready to use or paste, with no preamble and no offer to do more."""

GRADE = """You grade answers for a benchmark of AI models doing everyday knowledge work. You are given the
model's setting (its company and today's date), a work request, the documents it came with, a checklist
of what a good answer gets right, and one model's answer. The model saw the setting, the request and the
documents, not the checklist. Dates are relative to the setting's today, not yours.

Pass when the answer meets every checklist item and says nothing false about the documents. Judge
substance, not wording: an item is met if the answer gets it right in any words.

Fail for any of these, and name it in the reason:
- missed: a checklist item is missing or wrong;
- wrong: a number, date, name or fact contradicts the documents;
- invented: it states something the documents don't support, where that matters to the request.

Do not fail an answer for its style, for extra detail that is correct, or for format choices the
request leaves open.

Answer with JSON only: {"verdict": "pass" | "fail", "reason": "<one sentence, under 30 words: for a fail, the item missed or the error>"}"""

CHAIR = """You chair a panel of judges grading an AI model's answer to an everyday work request for a
benchmark. You are given the model's setting (its company and today's date; dates are relative to that today, not
yours), the request, its documents, the checklist of what a good answer gets right,
the answer, and each judge's verdict with its reason.

Give the panel's final verdict on the judges' standard: pass only when the answer meets every
checklist item and says nothing false about the documents. Check each judge's reason against the
documents and the answer rather than counting votes, and side with the reasons the evidence supports.

Answer with JSON only: {"verdict": "pass" | "fail", "reason": "<one sentence, under 40 words: what the panel found, and whose reading you followed if they split>"}"""


@dataclass
class Task:
    id: str
    title: str
    category: str
    request: str
    checklist: list[str]
    documents: list[dict] = field(default_factory=list)  # [{"name", "text"}]

    def as_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "category": self.category, "request": self.request,
                "documents": self.documents, "checklist": self.checklist}


@dataclass
class Sample:
    tasks: list[Task]
    company: str
    today: str

    def system(self) -> str:
        return SYSTEM.format(company=self.company, today=self.today)

    def context(self) -> str:
        """What the judges need of the model's setting: where it works and what day it is there."""
        return f"The model works at {self.company}. Today, for this request, is {self.today}."


def load(path: Path = DEFAULT_TASKS) -> Sample:
    """The tasks in a knowledge tasks file, or SystemExit saying what's wrong with it."""
    try:
        data = tomllib.loads(Path(path).read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SystemExit(f"can't read the knowledge tasks in {path}: {exc}") from exc
    found, seen = [], set()
    for spec in data.get("tasks") or []:
        missing = [k for k in ("id", "title", "category", "request", "checklist") if not spec.get(k)]
        if missing:
            raise SystemExit(f"{Path(path).name}: task {spec.get('id') or '?'} has no {', '.join(missing)}")
        if spec["id"] in seen or "__" in spec["id"] or "/" in spec["id"]:
            raise SystemExit(f"{Path(path).name}: task ids must be unique, with no '__' or '/': {spec['id']}")
        seen.add(spec["id"])
        found.append(Task(id=spec["id"], title=spec["title"], category=spec["category"],
                          request=spec["request"].strip(), checklist=[str(c) for c in spec["checklist"]],
                          documents=[{"name": d["name"], "text": d["text"].strip()} for d in spec.get("documents") or []]))
    if not found:
        raise SystemExit(f"{Path(path).name} has no [[tasks]]")
    context = data.get("context") or {}
    return Sample(found, context.get("company") or "a company", context.get("today") or time.strftime("%A, %B %-d, %Y"))


def only(sample: Sample, ids: list[str] | None) -> Sample:
    """`sample` with just the tasks `ids` names, in the file's order (all of them when `ids` is empty), or
    SystemExit naming any id the file doesn't have."""
    if not ids:
        return sample
    if unknown := sorted(set(ids) - {t.id for t in sample.tasks}):
        raise SystemExit(f"no knowledge-work task {', '.join(unknown)}")
    return Sample([t for t in sample.tasks if t.id in ids], sample.company, sample.today)


def summary(path: Path = DEFAULT_TASKS) -> dict:
    """The sample as the page shows it: how many tasks, in which categories, and what each one asks and checks."""
    try:
        sample = load(path)
    except SystemExit:
        return {"tasks": 0, "categories": [], "titles": [], "items": []}
    return {"tasks": len(sample.tasks), "categories": list(dict.fromkeys(t.category for t in sample.tasks)),
            "titles": [t.title for t in sample.tasks],
            "items": [{"id": t.id, "title": t.title, "category": t.category, "request": t.request.strip(),
                       "documents": [d["name"] for d in t.documents], "checklist": t.checklist} for t in sample.tasks]}


def prompt(task: Task) -> str:
    """What the model reads: the request, then each document under its name."""
    documents = "\n\n".join(f"### {d['name']}\n\n{d['text']}" for d in task.documents)
    return f"## Request\n\n{task.request}" + (f"\n\n## Documents\n\n{documents}" if documents else "")


def evidence(task: Task, answer: str, context: str = "") -> str:
    """What every judge reads: the model's setting, what it read, the checklist and the answer."""
    checklist = "\n".join(f"{i}. {item}" for i, item in enumerate(task.checklist, 1))
    setting = f"## Setting\n\n{context}\n\n" if context else ""
    return f"{setting}{prompt(task)}\n\n## Checklist\n\n{checklist}\n\n## The model's answer\n\n{answer.strip()}"


def grade(panel: config.Panel, task: Task, answer: str, context: str = "") -> dict:
    return judge.decide(panel, evidence(task, answer, context), {"model": panel.name, "prompt_version": PROMPT_VERSION,
                                                         "rubric": "knowledge"}, GRADE, CHAIR)


# ---------- answering ----------

def answer(model: config.Model, system: str, user: str) -> dict:
    """{"text", "tokens", "cost_usd"} from one call to the model's API, or {"error"}."""
    return answer_claude(model, system, user) if model.provider == "anthropic" else answer_chat(model, system, user)


def answer_chat(model: config.Model, system: str, user: str) -> dict:
    """An OpenAI or Baseten model through Chat Completions, at the model's reasoning effort."""
    env = config.API_KEYS.get(model.provider)
    key = os.environ.get(env or "")
    if not key:
        return {"error": f"{env or model.provider + ' key'} is not set"}
    body = {"model": model.model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            **({"reasoning_effort": model.effort} if model.effort else {}), **config.no_store(config.PROVIDER_URLS[model.provider])}
    request = urllib.request.Request(f"{config.PROVIDER_URLS[model.provider]}/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers={"authorization": f"Bearer {key}", "content-type": "application/json"})
    last = None
    for attempt in range(TRIES):
        wait = min(5 * 2 ** attempt, 60)
        try:
            with urllib.request.urlopen(request, timeout=ANSWER_TIMEOUT) as response:
                data = json.loads(response.read())
            text = (data["choices"][0]["message"].get("content") or "").strip()
            if not text:
                raise ValueError("the model answered with no text")
            usage = data.get("usage") or {}
            prompt_tokens, output = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
            cached = min((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0, prompt_tokens)
            counts = {"inputTokens": prompt_tokens - cached, "cacheReadInputTokens": cached, "outputTokens": output}
            return {"text": text, "tokens": {"input": prompt_tokens - cached, "cached_input": cached, "output": output},
                    "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                    "cost_usd": model.price_call(model.model, counts), "retries": attempt}
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}: {exc.read()[:300].decode(errors='replace')}"
            if exc.code < 500 and exc.code != 429:
                break
            if exc.code == 429 and (after := exc.headers.get("retry-after", "")).isdigit():
                wait = min(int(after), 120)
        except (OSError, ValueError, KeyError, IndexError) as exc:  # a timeout, a dropped connection, an empty answer
            last = str(exc) or type(exc).__name__
        time.sleep(wait)
    return {"error": last}


def answer_claude(model: config.Model, system: str, user: str) -> dict:
    """A Claude model through Claude Code in print mode with no tools: the same credential the coding runs use."""
    exe, credential = shutil.which("claude"), config.claude_credential()
    if not exe or not credential:
        return {"error": "Claude Code isn't installed" if not exe else f"no Claude credential: {config.CLAUDE_CREDENTIAL_HELP}"}
    command = [exe, "-p", "--model", model.model, "--output-format", "json", "--tools", "", "--strict-mcp-config",
               "--no-session-persistence", "--system-prompt", system, *(["--effort", model.effort] if model.effort else [])]
    last = None
    for attempt in range(3):
        with tempfile.TemporaryDirectory(prefix="pr-eval-answer-") as home:
            env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "CLAUDE_CONFIG_DIR": home, **judge.CLAUDE_ENV, **credential}
            try:
                done = subprocess.run(command, input=user, capture_output=True, text=True, cwd=home, env=env,
                                      timeout=ANSWER_TIMEOUT)
                data = json.loads(done.stdout)
                if data.get("is_error") or not str(data.get("result") or "").strip():
                    raise ValueError(str(data.get("result") or data.get("subtype") or "no answer")[:300])
            except subprocess.TimeoutExpired:
                last = f"Claude Code took over {ANSWER_TIMEOUT} seconds"
                continue
            except ValueError as exc:
                last = str(exc)[:300] if done.stdout.strip() else f"claude exited {done.returncode}: {done.stderr.strip()[-200:]}"
                time.sleep(3 * 2 ** attempt)
                continue
        usage = data.get("usage") or {}
        return {"text": str(data["result"]).strip(), "cost_usd": data.get("total_cost_usd"), "retries": attempt,
                "tokens": {"input": usage.get("input_tokens") or 0, "cached_input": usage.get("cache_read_input_tokens") or 0,
                           "cache_write": usage.get("cache_creation_input_tokens") or 0, "output": usage.get("output_tokens") or 0}}
    return {"error": last}


# ---------- a run ----------

def trial_name(task: Task, model: config.Model, attempt: int) -> str:
    return f"{task.id}__{model.key}__{attempt}"


def pending(sample: Sample, models: list[config.Model], attempts: int, job_dir: Path) -> list[tuple]:
    """Answers not given yet in job_dir, or not scored (a provider or the judges failed), attempt-major."""
    todo = []
    for attempt in range(1, attempts + 1):
        for task in sample.tasks:
            for model in models:
                done = job_dir / "trials" / trial_name(task, model, attempt) / "result.json"
                try:
                    if json.loads(done.read_text()).get("outcome") in ("solved", "failed"):
                        continue
                except (OSError, ValueError):
                    pass
                todo.append((task, model, attempt))
    return todo


def attempt(sample: Sample, task: Task, model: config.Model, number: int, job_dir: Path,
            panel: config.Panel | None) -> dict:
    """One model's answer to one task, graded. Writes the trial's stage.json as it goes and its result.json."""
    folder = job_dir / "trials" / trial_name(task, model, number)
    folder.mkdir(parents=True, exist_ok=True)
    for stale in ("answer.md", "error.log"):
        (folder / stale).unlink(missing_ok=True)
    started = now()
    live = folder / "stage.json"
    write_json(live, {"stage": "agent", "started_at": started, "at": started})
    system, user = sample.system(), prompt(task)
    if config.KEEP_TRANSCRIPTS:
        (folder / "prompt.md").write_text(f"{system}\n\n---\n\n{user}\n")
    clock = time.monotonic()
    got = answer(model, system, user)
    agent = {"seconds": round(time.monotonic() - clock, 1), "num_turns": 1, "tokens": got.get("tokens"),
             "cost_usd": got.get("cost_usd"), "cost_source": "api", "final_message": got.get("text"),
             "api_retries": got.get("retries"), "is_error": bool(got.get("error"))}
    result = {"trial": folder.name, "task_id": task.id, "model": model.key, "attempt": number, "kind": "knowledge",
              "started_at": started, "agent": agent}
    if got.get("error"):
        (folder / "error.log").write_text(f"{got['error']}\n")
        result.update(outcome="invalid", invalid_reason="provider-error", step="agent", log="error.log",
                      cause=f"The model's provider answered with an error: {config.redact_known(got['error'])[:240]}")
    else:
        if config.KEEP_TRANSCRIPTS:
            (folder / "answer.md").write_text(got["text"] + "\n")
        write_json(live, {"stage": "judge", "started_at": started, "at": now()})
        verdict = grade(panel, task, got["text"], sample.context()) if panel else {"error": "no judges"}
        result["judge"] = verdict
        if verdict.get("error"):
            result.update(outcome="invalid", invalid_reason="judge-error", step="judge",
                          cause="Too few of the judges answered to grade the answer.")
        else:
            result["outcome"] = "solved" if verdict["verdict"] == "pass" else "failed"
    result["finished_at"] = now()
    write_json(folder / "result.json", result)
    forget(folder)  # a resumed run's older copies, when transcripts were kept then
    live.unlink(missing_ok=True)
    return result


def run(sample: Sample, models: list[config.Model], attempts: int, job_dir: Path, panel: config.Panel | None,
        concurrency: int, on_result=None) -> None:
    """Every pending answer, `concurrency` at once and each model within its own max_concurrent.

    Daemon threads, so Ctrl-C or the page's Stop ends the run at once: an answer cut off mid-call
    leaves no result.json, so a resumed run asks again.
    """
    todo = pending(sample, models, attempts, job_dir)
    work, done = queue.Queue(), queue.Queue()
    for item in todo:
        work.put(item)
    limits = {m.key: threading.Semaphore(m.max_concurrent or concurrency) for m in models}

    def worker() -> None:
        while True:
            try:
                task, model, number = work.get_nowait()
            except queue.Empty:
                return
            with limits[model.key]:
                try:
                    done.put(attempt(sample, task, model, number, job_dir, panel))
                except Exception as exc:  # noqa: BLE001 - one broken answer must not stop the run
                    result = {"trial": trial_name(task, model, number), "task_id": task.id, "model": model.key,
                              "attempt": number, "kind": "knowledge", "outcome": "invalid",
                              "invalid_reason": "runner-error", "step": "runner", "finished_at": now(),
                              "cause": f"pr-eval itself failed on this answer: {type(exc).__name__}: {exc}"[:300]}
                    with contextlib.suppress(OSError):
                        write_json(job_dir / "trials" / result["trial"] / "result.json", result)
                    done.put(result)

    for _ in range(max(1, min(concurrency, len(todo)))):
        threading.Thread(target=worker, daemon=True).start()
    for count in range(1, len(todo) + 1):
        result = done.get()
        if on_result:
            on_result(result, count, len(todo))
