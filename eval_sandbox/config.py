"""Model catalog and pricing, read from configs/models.toml."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODELS = ROOT / "configs" / "models.toml"
BASETEN_URL = "https://inference.baseten.co/v1"
KEYCHAIN_SERVICE = "pr-eval-claude-code-oauth-token"


@dataclass
class Model:
    key: str
    label: str
    kind: str          # "closed" or "open"
    provider: str      # "anthropic", "baseten" or "openai"
    model: str         # the id the provider serves
    effort: str
    prices: dict[str, dict[str, float]] = field(default_factory=dict)
    max_concurrent: int | None = None  # cap for providers that rate-limit a key
    # Models whose past runs estimate this one's cost and time until it has its own: the first with a run counts.
    estimate_from: list[str] = field(default_factory=list)
    maker: str | None = None  # a closed model's maker, for the report's "Anthropic's Claude Opus 5.5"
    # For a model Pi's catalog doesn't list yet: {context_window, max_tokens}, what Pi needs to run it.
    pi: dict | None = None

    def price(self, usage: dict[str, dict]) -> float | None:
        """USD for Claude Code's per-model usage, priced from our own table.

        `usage` is Claude Code's `modelUsage`: {model id: {inputTokens, outputTokens,
        cacheReadInputTokens, cacheCreationInputTokens}}, optionally with
        cacheCreation1hInputTokens, the part of the cache writes kept for an hour.
        Returns None if a model in the usage has no price, so a missing rate never reads
        as a cheap run.
        """
        total = 0.0
        for model_id, counts in usage.items():
            rates = self.rate_for(model_id)
            if rates is None:
                return None
            write = rates.get("cache_write", rates["input"])
            write_1h = counts.get("cacheCreation1hInputTokens", 0)
            total += (counts.get("inputTokens", 0) * rates["input"]
                      + counts.get("cacheReadInputTokens", 0) * rates.get("cached_input", rates["input"])
                      + (counts.get("cacheCreationInputTokens", 0) - write_1h) * write
                      + write_1h * rates.get("cache_write_1h", write)
                      + counts.get("outputTokens", 0) * rates["output"]) / 1e6
        return total

    def price_call(self, model_id: str, counts: dict) -> float | None:
        """One call can cross OpenAI's 272K input threshold even in a short run."""
        prompt = sum(counts.get(k, 0) for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))
        if self.provider == "openai" and prompt > 272_000:
            counts = {k: v * (1.5 if k == "outputTokens" else 2) for k, v in counts.items()}
        return self.price({model_id: counts})

    def rate_for(self, model_id: str) -> dict | None:
        if model_id in self.prices:
            return self.prices[model_id]
        # Claude Code reports dated or suffixed ids (e.g. "claude-haiku-4-5-20251001").
        for known, rates in self.prices.items():
            if model_id.startswith(known):
                return rates
        return None

    def as_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, spec: dict) -> Model:
        """The inverse of as_dict; fields it doesn't name keep their defaults."""
        return cls(**{f.name: spec[f.name] for f in fields(cls) if f.name in spec})


@dataclass
class Judge:
    """One judge model: a Claude model through Claude Code, or any Chat Completions endpoint."""
    model: str
    base_url: str = ""  # an OpenAI-compatible endpoint; a Claude judge has none
    api_key_env: str = ""
    provider: str = "openai"  # "anthropic": Claude Code with the Claude models' credential
    effort: str | None = None  # reasoning_effort, or Claude Code's --effort
    label: str | None = None  # how the page names it
    json_mode: bool = True  # ask for a JSON reply with response_format; the prompt asks for JSON either way
    max_concurrent: int | None = None  # requests at once, for a provider that rate-limits the key
    # USD per million tokens (input, cached_input, output), for a Chat Completions judge: its answer
    # reports tokens, not dollars. A Claude judge takes Claude Code's own figure.
    prices: dict[str, float] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.label or self.model

    def price(self, input_tokens: int | None, output_tokens: int | None, cached_tokens: int | None = 0) -> float | None:
        """USD for one answer's tokens, or None without a price, so a missing rate never reads as free."""
        if not self.prices or input_tokens is None or output_tokens is None:
            return None
        cached = min(cached_tokens or 0, input_tokens)
        return ((input_tokens - cached) * self.prices["input"] + cached * self.prices.get("cached_input", self.prices["input"])
                + output_tokens * self.prices["output"]) / 1e6

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None

    def needs(self) -> str | None:
        """What this judge lacks here to run at all, in a word or two (its key, or Claude Code), else None.
        Asks nothing over the network, so the page can say it on every look."""
        if self.provider == "anthropic":
            if not claude_credential():
                return "ANTHROPIC_API_KEY"
            return None if shutil.which("claude") else "Claude Code"
        return None if self.api_key else self.api_key_env

    def summary(self) -> dict:
        return {"model": self.model, "label": self.name, "provider": self.provider, "effort": self.effort}

    def problem(self) -> str | None:
        """Why the judge can't run with this key (no key, or no access to the model), else None.

        Asks the provider's model list, which costs nothing. A network hiccup is not a
        problem worth stopping for; a missing model is, since every attempt would then
        come back invalid.
        """
        if self.provider == "anthropic":
            if not shutil.which("claude"):
                return (f"the {self.name} judge runs through Claude Code: install it "
                        "(npm install -g @anthropic-ai/claude-code), or pass --judge none to score on tests alone")
            if not claude_credential():
                return f"the {self.name} judge needs a Claude credential: {CLAUDE_CREDENTIAL_HELP}"
            return None
        if not self.api_key:
            return f"the {self.name} judge needs {self.api_key_env}; set it, or pass --judge none to score on tests alone"
        cannot = (f"the key in {self.api_key_env} can't use the judge model {self.model}"
                  "{}; use a key that can, or change its [[judge.panel]] entry in configs/models.toml")
        request = urllib.request.Request(f"{self.base_url}/models", headers={"authorization": f"Bearer {self.api_key}"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                listed = {m.get("id") for m in json.loads(response.read()).get("data") or []}
        except urllib.error.HTTPError as exc:
            return cannot.format(f" (HTTP {exc.code})") if exc.code in (401, 403) else None
        except (urllib.error.URLError, TimeoutError, ValueError, AttributeError):
            return None
        return cannot.format(f" (not in {self.base_url}/models)") if listed and self.model not in listed else None


@dataclass
class Panel:
    """The judges, each reviewing every attempt on its own, and the chair that turns their verdicts into one.
    Their review sits beside the hidden tests, which alone decide whether an attempt is solved."""
    judges: list[Judge]
    chair: Judge | None = None  # None: the judges' own verdict stands when they agree (judge.grade)
    # How the run asked for them, so a resume asks the same way: "default" (the configured panel, less any
    # judge with no key here), or one judge's model id. None for a panel made some other way.
    choice: str | None = None

    @property
    def name(self) -> str:
        """Who grades, as each verdict records it, so a rejudge can tell a new panel from the same one."""
        judges = "+".join(j.model for j in self.judges)
        return f"{judges}>{self.chair.model}" if self.chair else judges

    @property
    def label(self) -> str:
        names = [j.name for j in self.judges]
        return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"

    def problem(self) -> str | None:
        seen = set()
        for judge in [*self.judges, *([self.chair] if self.chair else [])]:
            if judge.model not in seen and (problem := judge.problem()):
                return problem
            seen.add(judge.model)
        return None

    def only(self, model: str) -> Panel:
        """A panel of just one of these judges, named by model id or label."""
        for judge in [*self.judges, *([self.chair] if self.chair else [])]:
            if model in (judge.model, judge.label):
                return Panel([judge], choice=judge.model)
        raise SystemExit(f"no judge {model!r}; the panel has {', '.join(j.model for j in self.judges)}")

    def without(self, gone: list[Judge]) -> Panel | None:
        """This panel less the judges in `gone`. The chair stays if it does and has others' reviews to weigh;
        without it the judges left decide together (judge.together). None when no judge is left."""
        judges = [j for j in self.judges if j not in gone]
        if not judges:
            return None
        return Panel(judges, self.chair if self.chair in judges and len(judges) > 1 else None, self.choice or "default")

    def available(self) -> Panel | None:
        """The judges whose provider has a key here (Judge.needs), asking nothing over the network: with only a
        Claude key, the Claude judge alone. None when no judge can run here."""
        return self.without([j for j in self.judges if j.needs()])

    def as_dict(self) -> dict:
        # "review": the judges' verdict is a review beside the hidden tests. A run recorded without it is from
        # before then, when solved also needed the judges' pass; its report still says so.
        return {"model": self.name, "label": self.label, "panel": [j.summary() for j in self.judges],
                "chair": self.chair.summary() if self.chair else None, "review": True,
                **({"choice": self.choice} if self.choice else {})}


def load(path: Path = DEFAULT_MODELS) -> tuple[dict[str, Model], Panel]:
    data = tomllib.loads(path.read_text())
    default_effort = data.get("defaults", {}).get("effort", "high")
    known = {f.name for f in fields(Model)}
    models = {}
    for key, spec in data["models"].items():
        if unknown := set(spec) - known:
            raise SystemExit(f"{path}: models.{key} has unknown setting(s) {', '.join(sorted(unknown))}")
        prices = {**data.get("provider_prices", {}).get(spec["provider"], {}), **spec.get("prices", {})}
        spec = {**spec, "prices": prices}
        models[key] = Model.from_dict({"label": key, "effort": default_effort, **spec, "key": key})
    return models, load_panel(data["judge"], data.get("defaults", {}).get("effort"), path)


def load_panel(spec: dict, default_effort: str | None, path: Path) -> Panel:
    """[judge] with its [[judge.panel]] entries, or, written before panels, one judge's own settings."""
    known = {f.name for f in fields(Judge)}
    entries = spec.get("panel") or [{k: v for k, v in spec.items() if k != "chair"}]
    judges = []
    for i, judge in enumerate(entries):
        if unknown := set(judge) - known:
            raise SystemExit(f"{path}: judge.panel[{i}] has unknown setting(s) {', '.join(sorted(unknown))}")
        judge = {"effort": spec.get("effort", default_effort), **judge}
        judges.append(Judge(**{**judge, "base_url": judge.get("base_url", "").rstrip("/")}))
    chair = next((j for j in judges if spec.get("chair") in (j.model, j.label)), None)
    if spec.get("chair") and not chair:
        raise SystemExit(f"{path}: judge.chair {spec['chair']!r} isn't one of the judge.panel models")
    return Panel(judges, chair)


def keychain(service: str) -> str | None:
    """A secret from the macOS Keychain, so a long-lived token never has to sit in a file."""
    if sys.platform != "darwin":
        return None
    p = subprocess.run(["security", "find-generic-password", "-s", service, "-w"], capture_output=True, text=True)
    return (p.stdout.strip() or None) if p.returncode == 0 else None


CLAUDE_CREDENTIAL_HELP = ("set ANTHROPIC_API_KEY, or CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token` (on a Mac you "
                          "can keep it in the Keychain instead: security add-generic-password -a $USER -s "
                          f"{KEYCHAIN_SERVICE} -w).")


FROM_KEYCHAIN: set[str] = set()


def claude_credential() -> dict[str, str]:
    """What Claude Code signs in with, for the Claude models and the Claude judge: {variable: value}, or {}."""
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        if os.environ.get(name):
            return {name: os.environ[name]}
    if token := keychain(KEYCHAIN_SERVICE):
        FROM_KEYCHAIN.add(token)  # not in the environment, so redact_known has to be told
        return {"CLAUDE_CODE_OAUTH_TOKEN": token}
    return {}


def credential_env(model: Model) -> dict[str, str]:
    """The provider credential a trial needs, from the environment. Raises SystemExit if unset."""
    name = API_KEYS.get(model.provider)
    if name and os.environ.get(name):
        return {name: os.environ[name]}
    if model.provider == "anthropic" and (credential := claude_credential()):
        return credential
    raise SystemExit(missing_credential(model))


# The agent never holds a model key. It signs in with a placeholder made for the attempt, and the
# model relay, a process in its sandbox that it can't see or reach but through one socket
# (docker/proxy.py, docker/jail.py), puts the real key on each request to the provider.
# Which header carries each credential, and how.
API_KEYS = {"baseten": "BASETEN_API_KEY", "openai": "OPENAI_API_KEY"}
KEY_HEADERS = {"OPENAI_API_KEY": ("Authorization", "Bearer {}"),
               "BASETEN_API_KEY": ("Authorization", "Bearer {}"),
               "ANTHROPIC_API_KEY": ("X-Api-Key", "{}"),
               "CLAUDE_CODE_OAUTH_TOKEN": ("Authorization", "Bearer {}")}
PROVIDER_URLS = {"anthropic": "https://api.anthropic.com", "baseten": BASETEN_URL,
                 "openai": "https://api.openai.com/v1"}
KEEP_TRANSCRIPTS = os.environ.get("PR_EVAL_KEEP_TRANSCRIPTS", "").strip() == "1"
ZDR_PROVIDERS = frozenset({"baseten"} | {name.strip().lower() for name in
                                         os.environ.get("PR_EVAL_ZDR_PROVIDERS", "").split(",") if name.strip()})


def company(provider: str, base_url: str = "") -> str:
    if provider == "anthropic" or not base_url:
        return provider
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    return next((name for name, url in PROVIDER_URLS.items() if urllib.parse.urlsplit(url).hostname == host), host)


def no_store(base_url: str) -> dict:
    return {"store": False} if company("openai", base_url) == "openai" else {}


def placeholder() -> str:
    return "pr-eval-placeholder-" + secrets.token_hex(16)


def sandbox_credential(real: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """For `real` ({variable: key}): the placeholder env the agent gets, and the headers the relay signs with."""
    if not real:
        return {}, {}
    (name, value), = real.items()
    header, form = KEY_HEADERS[name]
    return {name: placeholder()}, {header: form.format(value)}


SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.I)
MASK = "[redacted]"


def known_secrets() -> list[str]:
    """Every credential this process holds: secret-named variables, and a token read from the Keychain."""
    values = {v for k, v in os.environ.items() if SECRET_NAME.search(k)} | FROM_KEYCHAIN
    return sorted((v for v in values if len(v) >= 12), key=len, reverse=True)


def redact_known(text: str) -> str:
    """`text` with every credential this process holds masked, by value."""
    for value in known_secrets():
        if value in text:
            text = text.replace(value, MASK)
    return text


def redact_file(path: Path, piece: int = 1 << 20) -> None:
    """Rewrite an artifact in place if it holds a known credential, a megabyte at a time: an agent's log
    can be tens of MB. Each piece is searched with the end of the one before, so a value split between
    two pieces is found too."""
    if not path.is_file():
        return
    values = [v.encode() for v in known_secrets()]
    if not values:
        return
    overlap = max(map(len, values)) - 1
    found, carry, tmp = False, b"", path.with_name(path.name + ".redacting")
    with path.open("rb") as src, tmp.open("wb") as out:
        while chunk := src.read(piece):
            data = carry + chunk
            for value in values:
                if value in data:
                    found = True
                    data = data.replace(value, MASK.encode())
            # Keep back the tail that could start a value the next piece finishes.
            cut = max(len(data) - overlap, 0)
            out.write(data[:cut])
            carry = data[cut:]
        out.write(carry)
    if found:
        tmp.replace(path)
    else:
        tmp.unlink()


def missing_credential(model: Model) -> str | None:
    """What to set before `model` can run, or None if its key is there."""
    if model.provider == "openai":
        return None if os.environ.get("OPENAI_API_KEY") else f"{model.label} needs OPENAI_API_KEY."
    if model.provider == "baseten":
        return None if os.environ.get("BASETEN_API_KEY") else f"{model.label} runs on Baseten Model APIs: set BASETEN_API_KEY."
    if model.provider == "anthropic":
        return None if claude_credential() else f"{model.label} runs on the Anthropic API: {CLAUDE_CREDENTIAL_HELP}"
    return f"{model.key}: unknown provider {model.provider!r}"
