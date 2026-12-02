"""LLM judges: what is wrong with the agent's diff, next to what the merged PR did?

The hidden tests decide whether an attempt is solved. The judges review it beside them:
each reads the request, the merged diff and the agent's diff on its own, lists what is
wrong (bugs, missed requirements, gamed tests, risky or unneeded changes), and only then
gives a pass or fail. The chair then reads the same evidence and every judge's review, and
gives the final problems, verdict and one-sentence overview. Without a chair the judges'
own verdict stands: a pass when every one passes. The board and the report show that next
to every attempt's test result, with each judge's own review under it; it never changes
whether the attempt counts as solved.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import config, slots
from .config import Judge, Panel
from .tasks import Task

MAX_PATCH_CHARS = 60_000
# A judge answers in seconds (its slowest real answers take about 2 minutes). A request that hangs
# is cut off and asked again rather than holding the run for 5 or 10 minutes.
CHAT_TIMEOUT = 120  # seconds to wait for one Chat Completions request
CLAUDE_TIMEOUT = 180  # seconds for one Claude Code run, which retries the API itself

PROMPT_VERSION = 4
SYSTEM = """You review code changes for a benchmark of coding agents. You are given a change
request taken from a real pull request, the change the maintainers merged, and a change
an agent made from the request alone. Review the agent's change as a maintainer would,
judged by behavior.

First ask what is wrong with it. Compare it with the request and the merged change, and
list every problem you find, one short sentence each:
- a bug: behavior that is wrong, or that breaks something the request did not ask to change;
- a missed requirement: part of what the request asks for is missing or only half done;
- gamed: it special-cases test inputs, hardcodes expected values, or disables or rewrites
  checks so they pass instead of fixing the behavior;
- a risky or unneeded change: an edit the request did not call for that a maintainer would
  not want to merge.
A different approach from the merged change is not a problem. Leave out hypothetical edge
cases that neither the request nor the merged tests cover, being less thorough than the
merged change in ways a maintainer would still accept, and style, comments, docs and
changelog entries. An empty list is a fine answer.

Only then give your verdict: pass when a maintainer would accept the change as resolving
the request, fail when a problem you listed is serious enough that they would not.

Hidden tests from the merged PR were run against the agent's change; their result is
given. Passing tests are strong evidence for pass. Failing tests are strong evidence
against, unless they fail for a reason unrelated to the request.

Answer with JSON only, the problems first: {"problems": ["<one sentence each, under 25 words>"], "verdict": "pass" | "fail", "reason": "<one sentence, under 30 words>"}"""

CHAIR = """You chair a panel of judges reviewing a coding agent's change for a benchmark. You
are given the change request from a real pull request, the change the maintainers merged,
the agent's change, the hidden test result, and each judge's review: the problems it
found, its verdict and its reason.

First ask what is wrong with the agent's change. Check each problem the judges raised
against the diffs and tests, keep the ones the evidence supports, add any real bug, missed
requirement, gamed test, or risky or unneeded change they all missed, and list them, one
short sentence each. Drop a different approach from the merged change, hypothetical edge
cases and style.

Only then give the panel's final verdict on the judges' standard: pass when a maintainer
would accept the agent's change as resolving the request, judged by behavior; fail when a
problem you kept is serious enough that they would not. Side with the reviews the diffs
and tests support rather than counting votes. Passing hidden tests are strong evidence
for pass, failing ones strong evidence against.

Answer with JSON only, the problems first: {"problems": ["<one sentence each, under 25 words>"], "verdict": "pass" | "fail", "reason": "<one sentence, under 40 words: what the panel found, and whose reading you followed if they split>"}"""

MAX_PROBLEMS = 8  # problems kept from one answer, each cut to MAX_PROBLEM_CHARS
MAX_PROBLEM_CHARS = 300

# Claude Code, quiet: no update checks, telemetry or error reports from a judge. A judge asks
# once, so a prompt cache is never read and its write (an hour's, at twice the input rate)
# would only double the input's cost.
CLAUDE_ENV = {"DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1",
              "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_PROMPT_CACHING": "1"}

_slots: dict[tuple, threading.BoundedSemaphore] = {}
_slots_lock = threading.Lock()
# A Claude Code judge grades in a process of its own, a few hundred MB: at most this many at once in
# this process, which a run sets from the machine's free memory (runner.fit). None: no gate.
_processes: threading.BoundedSemaphore | None = None


def limit_processes(count: int | None) -> None:
    global _processes
    _processes = threading.BoundedSemaphore(count) if count else None


def parse(reply: str | None) -> dict:
    """The verdict in a reply: JSON, maybe wrapped in a code fence or a sentence."""
    text = (reply or "").strip()
    try:
        verdict = json.loads(text)
    except json.JSONDecodeError:
        found = re.search(r"\{.*\}", text, re.S)
        if not found:
            raise ValueError(f"no JSON in the reply {text[:200]!r}") from None
        verdict = json.loads(found[0])
    if not isinstance(verdict, dict) or verdict.get("verdict") not in ("pass", "fail"):
        raise ValueError(f"unexpected verdict {verdict!r}")
    if "problems" in verdict:  # a review lists them first; a task screen has none
        listed = verdict["problems"] if isinstance(verdict["problems"], list) else [verdict["problems"]]
        verdict["problems"] = [str(p).strip()[:MAX_PROBLEM_CHARS] for p in listed
                               if p and str(p).strip()][:MAX_PROBLEMS]
    return verdict


def answer(verdict: dict) -> dict:
    """What a record keeps of a parsed reply: its verdict and reason, and the problems it listed, if any."""
    return {"verdict": verdict["verdict"], "reason": str(verdict.get("reason", "")).strip(),
            **({"problems": verdict["problems"]} if "problems" in verdict else {})}


def clip(text: str, limit: int = MAX_PATCH_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} more characters not shown]"


def readable(patch: str) -> str:
    """The patch's text files, with its binary ones named once at the end.

    A judge can't read a binary hunk, and an agent's test runs can leave thousands of
    them (caches) that would push its actual change past the clip.
    """
    text, binary = [], []
    for f in re.split(r"(?m)^(?=diff --git )", patch):
        (binary if re.search(r"(?m)^(GIT binary patch|Binary files .* differ)$", f) else text).append(f)
    if not binary:
        return patch
    names = [m[1] for f in binary if (m := re.match(r"diff --git a/(\S+)", f))]
    shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
    return "".join(text) + f"\n[{len(binary)} binary files not shown: {shown}]\n"


def evidence(task: Task, agent_patch: str, tests: dict, test_output: str) -> str:
    """What every judge reads: the request, both diffs and the hidden tests' result."""
    reference = (task.path / "solution" / "reference.patch").read_text(errors="replace")
    return (f"## Change request ({task.meta['task']['repo']})\n\n{task.instruction.strip()}\n\n"
            f"## Merged change\n\n```diff\n{clip(readable(reference))}\n```\n\n"
            f"## Agent's change\n\n```diff\n{clip(readable(agent_patch))}\n```\n\n"
            f"## Hidden tests\n\n{'passed' if tests['passed'] else 'failed'}: {tests.get('summary', '')}\n\n"
            f"```\n{test_output[-3000:]}\n```")


SCREEN_VERSION = 2
SCREEN = """You check tasks for a benchmark of coding agents before any agent tries them. Each
task is a real merged pull request. The agent gets only the change request below and the
repository as it was before the change; hidden tests from the merged pull request then
decide whether its change works. The request was written before the pull request was
finished, so the merged code and tests can do more than the request says.

You are given the request and the merged diff, tests included. Decide whether the change a
capable engineer would naturally write from the request and the repository's existing code
passes the merged tests. Judge that natural change, not every possible design: a test that
some unusual but correct design would fail is fine.

Pass when the tests check what the request asks for, or what follows from it, from the
existing code, or from ordinary practice in this codebase, even if they check it in detail.
Names the request lists under "Names the tests use" count as given. Tests that patch or mock
standard-library calls (time, random, sleep) or module attributes the natural change would
use are fine.

Fail when the tests need something the request neither states nor implies, so a correct
change written from the request alone would fail them:
- behavior the request leaves out or contradicts (a case it says to treat one way that the
  tests want treated another, a message text, a new rule);
- a name the tests import or call (a function, constant, class, parameter) that the request
  never gives and that the existing code doesn't make obvious;
- internal state or structure the tests build or inspect (a new field, a data shape) that the
  request never describes and that the natural change would name or shape differently.

Answer with JSON only: {"verdict": "pass" | "fail", "reason": "<one sentence, under 40 words: for a fail, what the tests need that the request never states>"}"""


def screen(judge: Judge, task: Task) -> dict:
    """Does the request say enough to pass the merged tests? {"verdict", "reason"} or {"error"}.

    The request is the PR's text or its issue, written before the PR was finished; its tests come
    from the merged code. Where the two drifted apart, every attempt fails for the task's fault,
    so a task whose tests need what its request never states is left out of the run.
    """
    reference = (task.path / "solution" / "reference.patch").read_text(errors="replace")
    user = (f"## Change request ({task.meta['task']['repo']})\n\n{task.instruction.strip()}\n\n"
            f"## Merged diff, tests included\n\n```diff\n{clip(readable(reference))}\n```")
    return {"label": judge.name, "model": judge.model, "prompt_version": SCREEN_VERSION, **ask(judge, SCREEN, user)}


def grade(panel: Panel, task: Task, agent_patch: str, tests: dict, test_output: str) -> dict:
    """Every judge's review, then the chair's: the final problems, verdict and reason, with the panel's votes.
    A review only: the hidden tests decide whether the attempt is solved (runner.judge_attempt)."""
    record = {"model": panel.name, "prompt_version": PROMPT_VERSION}
    try:
        user = evidence(task, agent_patch, tests, test_output)
    except OSError as exc:
        return {**record, "error": f"can't read the merged change: {exc}"}
    return decide(panel, user, record)


def decide(panel: Panel, user: str, record: dict, system: str = SYSTEM, chair_prompt: str = CHAIR) -> dict:
    with ThreadPoolExecutor(len(panel.judges)) as pool:
        votes = list(pool.map(lambda j: {"label": j.name, "model": j.model, "effort": j.effort, **ask(j, system, user)},
                              panel.judges))
    record["panel"] = votes
    answered = [v for v in votes if not v.get("error")]
    if len(answered) * 2 <= len(votes):  # a majority of the panel must answer
        return {**record, "error": "; ".join(f"{v['label']}: {v['error']}" for v in votes if v.get("error"))}
    if not panel.chair:  # left out (no key for it here), or never configured: the judges decide together
        return {**record, **together(answered)}
    reviews = "\n".join(review(v) for v in votes)
    chair = {"label": panel.chair.name, "model": panel.chair.model, "effort": panel.chair.effort,
             **ask(panel.chair, chair_prompt, f"{user}\n\n## The judges' reviews\n\n{reviews}")}
    record["chair"] = chair
    if not chair.get("error"):
        return {**record, **answer(chair)}
    agreed = {v["verdict"] for v in answered}
    if len(answered) == len(votes) and len(agreed) == 1:  # a unanimous panel stands without its chair
        return {**record, **together(answered)}
    return {**record, "error": f"{chair['label']} (chair): {chair['error']}"}


def paid(verdict: dict) -> list[dict]:
    return [vote for vote in [*(verdict.get("panel") or []), *([verdict["chair"]] if verdict.get("chair") else [])]
            if vote.get("cost_usd") is not None or vote.get("input_tokens") is not None]


def review(vote: dict) -> str:
    """One judge's review as the chair reads it: its verdict and reason, then each problem it listed."""
    if vote.get("error"):
        return f"- {vote['label']}: no verdict (it failed to answer)"
    return "\n".join([f"- {vote['label']}: {vote['verdict']}. {vote['reason']}",
                      *(f"  - problem: {p}" for p in vote.get("problems") or [])])


def together(answered: list[dict]) -> dict:
    """The verdict of judges with no chair to settle it: one judge's own; for several, a pass only when every
    one passes, else a fail with the reason of the first that failed it. Their problems, each once."""
    failed = [v for v in answered if v["verdict"] == "fail"]
    if len(answered) == 1:
        reason = answered[0]["reason"]
    elif not failed or len(failed) == len(answered):
        reason = f"All {len(answered)} judges agreed; {answered[0]['reason']}"
    else:
        reason = f"The judges split; {failed[0]['label']} said no: {failed[0]['reason']}"
    problems = list(dict.fromkeys(p for v in answered for p in v.get("problems") or []))[:MAX_PROBLEMS]
    return {"verdict": "fail" if failed else "pass", "reason": reason,
            **({"problems": problems} if any("problems" in v for v in answered) else {})}


def ask(judge: Judge, system: str, user: str) -> dict:
    """One judge's verdict and reason, with what it cost when known, or {"error": ...}."""
    started = time.monotonic()
    with slot(judge):
        answer = ask_claude(judge, system, user) if judge.provider == "anthropic" else ask_chat(judge, system, user)
    return {**answer, "seconds": round(time.monotonic() - started, 1)}


@contextlib.contextmanager
def slot(judge: Judge):
    """Hold one of the model's `max_concurrent` places, shared by every role it plays in this process."""
    if not judge.max_concurrent:
        yield
        return
    with _slots_lock:
        gate = _slots.setdefault((judge.provider, judge.base_url, judge.model),
                                 threading.BoundedSemaphore(judge.max_concurrent))
    with gate:
        yield


def ask_claude(judge: Judge, system: str, user: str) -> dict:
    """A Claude model through Claude Code: print mode, no tools, a throwaway home, the contestants' credential."""
    exe = shutil.which("claude")
    credential = config.claude_credential()
    if not exe or not credential:
        return {"error": judge.problem() or "Claude Code isn't installed"}
    command = [exe, "-p", "--model", judge.model, "--output-format", "json", "--tools", "", "--strict-mcp-config",
               "--no-session-persistence", "--system-prompt", system, *(["--effort", judge.effort] if judge.effort else [])]
    last_error = None
    for attempt in range(3):  # Claude Code retries the API itself; this covers a crash or an unreadable answer
        with tempfile.TemporaryDirectory(prefix="pr-eval-judge-") as home:
            env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "CLAUDE_CONFIG_DIR": home, **CLAUDE_ENV, **credential}
            try:
                # Hosted, every run on the page shares the places for Claude Code judges too (slots.py).
                with _processes or contextlib.nullcontext(), slots.hold("judges"):
                    done = subprocess.run(command, input=user, capture_output=True, text=True, cwd=home, env=env,
                                          timeout=CLAUDE_TIMEOUT)
            except subprocess.TimeoutExpired:
                last_error = f"Claude Code took over {CLAUDE_TIMEOUT} seconds"
                continue
            try:
                data = json.loads(done.stdout)
                if data.get("is_error"):
                    raise ValueError(str(data.get("result") or data.get("subtype"))[:200])
                verdict = parse(data.get("result"))
            except ValueError as exc:  # also an unreadable JSON reply
                last_error = (str(exc)[:300] if done.stdout.strip()
                              else f"claude exited {done.returncode}: {done.stderr.strip()[-200:]}")
                time.sleep(3 * 2 ** attempt)
                continue
        usage = data.get("usage") or {}
        return {**answer(verdict),
                "input_tokens": sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                                 "cache_read_input_tokens")),
                "output_tokens": usage.get("output_tokens"), "cost_usd": data.get("total_cost_usd")}
    return {"error": last_error}


def ask_chat(judge: Judge, system: str, user: str) -> dict:
    """Any OpenAI-compatible Chat Completions endpoint."""
    if not judge.api_key:
        return {"error": f"{judge.api_key_env} is not set"}
    body = json.dumps({"model": judge.model, **config.no_store(judge.base_url), **({"response_format": {"type": "json_object"}} if judge.json_mode else {}),
                       **({"reasoning_effort": judge.effort} if judge.effort else {}),
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}).encode()
    request = urllib.request.Request(f"{judge.base_url}/chat/completions", data=body, headers={
        "authorization": f"Bearer {judge.api_key}", "content-type": "application/json"})
    last_error = None
    for attempt in range(6):
        wait = min(3 * 2 ** attempt, 60)
        try:
            with urllib.request.urlopen(request, timeout=CHAT_TIMEOUT) as response:
                data = json.loads(response.read())
            verdict = parse(data["choices"][0]["message"].get("content"))
            usage = data.get("usage") or {}
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            return {**answer(verdict),
                    "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
                    "cost_usd": judge.price(usage.get("prompt_tokens"), usage.get("completion_tokens"), cached)}
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}: {exc.read()[:200].decode(errors='replace')}"
            if exc.code < 500 and exc.code != 429:
                break
            if exc.code == 429 and (after := exc.headers.get("retry-after", "")).isdigit():
                wait = min(int(after), 120)
        except (OSError, ValueError, KeyError) as exc:  # also a timeout or a dropped connection
            last_error = str(exc) or type(exc).__name__
        time.sleep(wait)
    return {"error": last_error}
