"""Deploy the eval page to a Baseten sandbox behind "Sign in with Blaxel".

    .venv/bin/python hosted/deploy.py                  create or update: a release ships only once a real attempt
                                                       passes on it, before and after it serves people
    .venv/bin/python hosted/deploy.py --seed jobs/x    also copy finished runs' reports to the hosted page
    .venv/bin/python hosted/deploy.py --delete         remove the sandbox (add --volume to drop its data too)
    .venv/bin/python hosted/deploy.py --name pr-eval-staging    a copy beside the live page, to try a release on first
    .venv/bin/python hosted/deploy.py --site knowledge  the knowledge-work page, a site of its own: sandbox
                                                       pr-eval-knowledge, its own volume, link, sign-in and admins
    .venv/bin/python hosted/deploy.py --renew          recreate the sandbox when Baseten's 7-day limit is near
    .venv/bin/python hosted/deploy.py --host blaxel    the page's own sandbox in Blaxel workspace BL_WORKSPACE
                                                       (tools-baseten) with BL_API_KEY; --app/--domain give it a
                                                       fixed address, --ttl and --no-smoke make a preview copy

CI deploys it (hosted/README.md, "How it deploys"): basetenlabs/internal-sites runs this script with --host blaxel
on a release, a push to main or a pull request here.

Where it runs: Baseten Sandboxes, in the team of the sandbox key below, and so do its trials: the page's
runs create their sandboxes in the same team, with the same key.

    Image    pr-eval-host-<hash of hosted/Dockerfile>, built on Baseten when missing
    Sandbox  pr-eval-host. Baseten deletes every sandbox 7 days after it was created, whatever its lifecycle
             says, so `--renew` (daily) recreates it once it is 5 days old and no run is going; the data stays
             on the volume. A recreated sandbox can get new preview URLs: the deploy prints them.
    Preview  public HTTPS at a random Baseten host; hosted/server.mjs (@blaxel/sign-in) signs people in and
             is the only public door for people. A second public preview, "meter", is the key meter
             (eval_sandbox/meter.py): attempts reach the models only through it, and it answers only
             an attempt's ticket
    Volume   pr-eval-host-data at /data: the app (/data/app with its jobs/, tasks/, data/, each release in
             releases/<time>-<commit> and current -> the live one) and the sign-in state (/data/sign-in)
    Release  each deploy's code in a folder of its own. It serves people only once a real attempt passes on it
             (the smoke test, below), and again once it does, else the deploy rolls back. A run going keeps
             the release it started on: a deploy restarts the page, never a run. A deploy killed once its
             release is live but before the second smoke test leaves /data/app/unverified.json; the next
             deploy or renew runs that smoke test first and rolls back on a failure
    Secrets  read on the deploying machine (macOS Keychain or environment) and handed to the page's
             process environment only; never written to the volume, the image or this repository

The deploy manages the sandbox with BASETEN_SANDBOX_API_KEY (else the Keychain item in SANDBOX_KEY): a
personal key or a team creator service account key, since other Baseten keys can't mint sandbox tokens.
The page gets the same key, to create and delete its runs' trial sandboxes. It can manage every sandbox in
its team, so give the page a team of its own (BASETEN_TEAM_ID) where others share the account.

Keys come from the Keychain items in SECRETS below, else from the environment. <NAME>_KEYCHAIN_ITEM names
another Keychain item for a key, e.g. OPENAI_API_KEY_KEYCHAIN_ITEM=my-openai-key:
    BASETEN_API_KEY         open models and the Kimi K3.1 Pro judge
    ANTHROPIC_API_KEY       Claude models and the Opus judge
    OPENAI_API_KEY          the GPT-6.1 Sol judge
    PR_EVAL_MAIL_API_KEY    optional: a send-only Resend key (Keychain pr-eval-host-mail-api-key). With it the
                            refused sign-in page offers "Request access", which emails the admins; it reaches
                            the sign-in process only. PR_EVAL_MAIL_FROM sets the sender on its verified domain.
    PR_EVAL_SLACK_WEBHOOK   optional: a Slack workflow webhook URL (Keychain pr-eval-host-slack-webhook). Each
                            access request, from the refused page or the Access page, is posted to it; the
                            workflow decides who gets it. It reaches the sign-in process only.
    PR_EVAL_ADMINS          optional: comma-separated emails of the first admins, used only when the volume
                            has no access list yet (the first deploy).
    PR_EVAL_ACCESS_OWNER    optional: existing admin emails (comma-separated) allowed to grant outside access directly.
    PR_EVAL_AUTH_CLIENT_ID, PR_EVAL_AUTH_CLIENT_SECRET
                            optional: the site's OAuth client in Baseten's login, created by its admin for
                            PR_EVAL_PUBLIC_ORIGIN's callback only. Used only once the site serves on that
                            address; elsewhere, or without them, the sign-in registers its own client, and
                            people see an "unverified application" screen the first time they sign in.
    PR_EVAL_GITHUB_TOKEN    a fine-grained GitHub token with "Public repositories" read-only access and nothing
                            else (Keychain pr-eval-host-github-token). With it the page reads and runs public
                            repositories for everyone; without it, the page runs the quick sample only.

The page runs public repositories only: nobody signs in with GitHub, and it never reads a private repository.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eval_sandbox import app, baseten, pipeline, tasks, trace  # noqa: E402
from eval_sandbox.config import keychain  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blaxel_host  # noqa: E402
REGION = "us-pdx-1"
SANDBOX = "pr-eval-host"
VOLUME = "pr-eval-host-data"
VOLUME_SIZE = "30Gi"
IMAGE = "pr-eval-host"
MEMORY = 8192
SANDBOX_KEY = ("BASETEN_SANDBOX_API_KEY", "pr-eval-host-baseten-sandbox-key")
# Where the page's own sandbox lives (--host): Baseten Sandboxes, or a Blaxel workspace, whose applications give
# the page a fixed custom domain. Its runs' trial sandboxes are on Baseten either way, with SANDBOX_KEY.
HOST = os.environ.get("PR_EVAL_HOST", "baseten")
BLAXEL_KEY = ("BL_API_KEY", "model-eval-blaxel-api-key")
BLAXEL_WORKSPACE = os.environ.get("BL_WORKSPACE", "tools-baseten")
RENEW_AFTER_DAYS = 5  # Baseten deletes a sandbox 7 days after creation
PORT = 3000
PAGE_PORT = 8765
METER_PORT = 8766  # the key meter, in the page's process
# A release's own page and meter, beside the live ones while the smoke test tries it before anyone gets it.
NEXT_PAGE_PORT = 8767
NEXT_METER_PORT = 8768
APP = "/data/app"  # what runs share across releases: jobs/, tasks/, data/; and current -> releases/<id>
RELEASES = f"{APP}/releases"
CURRENT = f"{APP}/current"
# Written once a release goes live, removed once the smoke test on the live page passes (or the deploy rolled
# back): {"release", "previous", "task"}. A deploy killed between the two (its session ended, T-859) leaves it,
# and the next deploy or renew finishes that smoke test first, rolling back on a failure.
UNVERIFIED = f"{APP}/unverified.json"
SHARED = ["jobs", "tasks", "data"]  # linked into each release, where its code looks for them
KEEP_RELEASES = 3  # besides the live one and any a process still runs from
KEEP_SMOKE_RUNS = 6  # the smoke runs of the last three deploys stay on the volume, with their logs
# The smoke test: one real attempt end to end, on the quick sample's smallest task with the cheapest default
# model, scored on its hidden tests and reviewed by the judges as the page's runs are (both by default),
# in one try: a failed try isn't run again.
# A release must pass it before people get it and again once they have.
SMOKE_MODEL = "deepseek-v4.1-flash"
# The agent stops after this many seconds, as at any time limit: its change so far gets the hidden tests.
# Left to finish, it ran PostHog's tests and type checks for 21 minutes.
SMOKE_AGENT_SECONDS = 360
SMOKE_TIMEOUT = 1800  # seconds for the whole attempt: sandboxes, install, agent, hidden tests
SMOKE_OWNER = "deploy-smoke"
SITE = "coding"
TTL = ""  # --ttl: a lifetime for a preview copy, after which the platform deletes its sandbox
KNOWLEDGE_SANDBOX = "pr-eval-knowledge"
LABELS = {"app": "pr-eval-host"}
# One team's sandboxes and one set of keys serve everyone: runs going at once, in all and per person, and what runs
# spent on models in the last 24 hours, in all and per person (a quick sample is about $12). However many runs go,
# they share the page's places (eval_sandbox/slots.py): 40 attempts at once, about 80 sandboxes at most, as two
# quick samples took before, and 4 Claude Code judges, about 400 MB of this sandbox's memory each.
LIMITS = {name: os.environ.get(name, default) for name, default in {
    "PR_EVAL_MAX_RUNS": "20", "PR_EVAL_RUNS_PER_PERSON": "3",
    "PR_EVAL_ATTEMPTS_AT_ONCE": "40", "PR_EVAL_JUDGES_AT_ONCE": "4",
    "PR_EVAL_SPEND_TOTAL": "1000", "PR_EVAL_SPEND_PER_PERSON": "500"}.items()}
RETENTION = {name: os.environ[name] for name in ["PR_EVAL_ZDR_PROVIDERS"] if os.environ.get(name)}
# The release: everything the page and its runs read from the repository.
# The sign-in server (hosted/public.mjs) serves the app's own stylesheet, textures and arrow icon before sign-in.
RELEASE = ["eval_sandbox", "configs", "docker", "hosted", "pyproject.toml",
           "web/src/styles/baseten.css", "web/src/styles/texture.png", "web/src/styles/texture-dark.png",
           "web/src/styles/icons/external-link.svg"]
SEED_FILES = ["run.json", "report.json", "report.html"]
# The sign-in server's package ships inside the release as installed here (`npm ci` in hosted/), so the
# sandbox never needs a GitHub Packages token.
SIGN_IN = ROOT / "hosted" / "node_modules" / "@blaxel" / "sign-in"
AUTH = "/data/sign-in"
# Who may sign in, on the volume beside the runs. The sign-in server gets this path, not the release's own
# data/ link to it: @blaxel/sign-in keys its sessions to the access file's path, so a path that changed with
# each release would sign everyone out on every deploy.
ACCESS = f"{APP}/data/access.json"
SECRETS = {
    "BASETEN_API_KEY": "pr-eval-host-baseten-api-key",
    "ANTHROPIC_API_KEY": "pr-eval-host-anthropic-api-key",
    "OPENAI_API_KEY": "pr-eval-host-openai-api-key",
}
# Optional, and for the sign-in process only: without it the refused page has no "Request access".
ACCESS_TOKEN = ("PR_EVAL_ACCESS_TOKEN", "pr-eval-host-access-token")
MAIL_KEY = ("PR_EVAL_MAIL_API_KEY", "pr-eval-host-mail-api-key")
SLACK_WEBHOOK = ("PR_EVAL_SLACK_WEBHOOK", "pr-eval-host-slack-webhook")
# Optional: the page's own public-only GitHub token. Without it, the page runs the quick sample only.
GITHUB_TOKEN = ("PR_EVAL_GITHUB_TOKEN", "pr-eval-host-github-token")
MAIL_FROM = os.environ.get("PR_EVAL_MAIL_FROM", "Eval Sandbox <eval-sandbox@notifications.blaxel.ai>")
LEAK = trace.SECRET


def step(message: str) -> None:
    print(f"\n▸ {message}", flush=True)


def item(name: str, default: str) -> str:
    """The Keychain item that holds a key: its default name, or the one <NAME>_KEYCHAIN_ITEM sets."""
    return os.environ.get(f"{name}_KEYCHAIN_ITEM") or default


def secrets() -> dict[str, str]:
    # The page's own Keychain items come first, so a key exported in the shell for local runs never reaches it.
    found = {name: keychain(item(name, service)) or os.environ.get(name) for name, service in SECRETS.items()}
    if missing := [name for name, value in found.items() if not value]:
        raise SystemExit(f"missing {', '.join(missing)}: see the top of hosted/deploy.py")
    return found


CLIENT: baseten.Client | None = None
TRIALS: baseten.Client | None = None


def baseten_client() -> baseten.Client:
    name, service = SANDBOX_KEY
    key = os.environ.get(name) or keychain(item(name, service))
    if not key:
        raise SystemExit(f"missing {name} (Keychain {item(name, service)}): a Baseten personal key or team creator "
                         "service account key, which can mint sandbox tokens")
    return baseten.Client(key, os.environ.get("BASETEN_TEAM_ID") or None)


def client() -> baseten.Client:
    """The client of the page's own sandbox: Baseten Sandboxes, or the Blaxel workspace (--host blaxel)."""
    global CLIENT
    if CLIENT is None:
        if HOST == "blaxel":
            name, service = BLAXEL_KEY
            key = os.environ.get(name) or keychain(item(name, service))
            if not key:
                raise SystemExit(f"missing {name} (Keychain {item(name, service)}): a service account key of Blaxel "
                                 f"workspace {BLAXEL_WORKSPACE}")
            CLIENT = blaxel_host.Client(key, BLAXEL_WORKSPACE)
        else:
            CLIENT = baseten_client()
    return CLIENT


def trials() -> baseten.Client:
    """The Baseten team the page's runs create their trial sandboxes in: the page's own on Baseten."""
    global TRIALS
    if HOST != "blaxel":
        return client()
    if TRIALS is None:
        TRIALS = baseten_client()
    return TRIALS


def run(sandbox: dict, command: str, timeout: int = 300) -> str:
    code, out, err = client().exec(sandbox, f"sh -c {shlex.quote('set -eu' + chr(10) + command)}", timeout=timeout)
    if code:
        raise SystemExit(f"sandbox command failed ({code}): {(err or out or '')[-2000:]}")
    return out


def image() -> str:
    """The page's image, named by a hash of hosted/Dockerfile, built where the page runs when it isn't yet."""
    dockerfile = (ROOT / "hosted" / "Dockerfile").read_bytes()
    name = f"{IMAGE}-{hashlib.sha256(dockerfile).hexdigest()[:10]}"
    if HOST == "blaxel":
        if ref := client().image_ref(name):
            return ref
    elif client().image_status(name) == "BUILT":
        return f"sandbox/{name}:latest"
    step(f"Building image {name} on {HOST.capitalize()} (a few minutes, once)")
    return client().build_image(name, {"Dockerfile": dockerfile}, memory=MEMORY)


def host(renew: bool = False):
    client().volume(VOLUME, VOLUME_SIZE, REGION)
    sandbox = client().get(SANDBOX)
    created = False
    if sandbox and sandbox.get("status") in ("FAILED", "TERMINATED"):
        # A create that failed (e.g. a 500) leaves a record with no workload behind it; nothing can serve from it.
        step(f"Sandbox {SANDBOX} is {sandbox['status']}; recreating it")
        delete(volume=False)
        sandbox = None
    if sandbox and renew and client().max_age_days:  # a Blaxel sandbox has no age limit: nothing to renew
        age = (time.time() - datetime.fromisoformat(sandbox["created_at"].replace("Z", "+00:00")).timestamp()) / 86400
        if age < RENEW_AFTER_DAYS:
            print(f"sandbox {SANDBOX} is {age:.1f} days old; renewing after {RENEW_AFTER_DAYS}")
        elif busy(sandbox):
            print(f"sandbox {SANDBOX} is {age:.1f} days old but a run is going; renewing on the next try")
        else:
            step(f"Recreating sandbox {SANDBOX} ({age:.1f} days old; Baseten deletes it at 7)")
            delete(volume=False)
            sandbox = None
    if not sandbox:
        step(f"Creating sandbox {SANDBOX} with volume {VOLUME} at /data")
        sandbox = client().create({
            "name": SANDBOX, "image": image(), "memory": MEMORY, "region": REGION, "labels": LABELS,
            "ports": [{"name": "web", "protocol": "HTTP", "target": PORT},
                      {"name": "meter", "protocol": "HTTP", "target": METER_PORT}],
            "volumes": [{"name": VOLUME, "mount_path": "/data", "read_only": False}],
            "lifecycle": {"expiration_policies": [{"type": "TTL_IDLE", "value": "30d", "action": "DELETE"},
                                                  {"type": "TTL_MAX_AGE", "value": "52w", "action": "DELETE"}]},
            **({"ttl": TTL} if TTL else {}),
        })
        ready(sandbox)
        created = True
    # The sign-in server owns sign-in, so the preview itself is public.
    origin = client().preview(SANDBOX, "web", PORT)
    # The meter checks every call's ticket itself; the sign-in has no part in it.
    meter = client().preview(SANDBOX, "meter", METER_PORT)
    return sandbox, origin, meter, created


# Prints yes when a process's argv is `python -m eval_sandbox run ...` (what the page starts), the way
# hosted/server.mjs checks; matching command-line text would also match the check itself.
BUSY = """import os
def argv(pid):
    try:
        return open(f"/proc/{pid}/cmdline", "rb").read().split(b"\\0")[1:4]
    except OSError:
        return []
print("yes" if any(argv(p) == [b"-m", b"eval_sandbox", b"run"] for p in os.listdir("/proc") if p.isdigit()) else "no")
"""


def busy(sandbox: dict) -> bool:
    """Whether a `pr-eval run` is going in the sandbox."""
    try:
        return "yes" in run(sandbox, f"/opt/venv/bin/python -c {shlex.quote(BUSY)}", timeout=60)
    except SystemExit:
        return False


def ready(sandbox: dict) -> None:
    """A new sandbox can refuse commands for a while after it is created."""
    for wait in (1, 2, 4, 8, 15, 30, 30):
        try:
            if client().exec(sandbox, "true", timeout=30)[0] == 0:
                return
        except baseten.SandboxError:
            pass
        time.sleep(wait)
    raise SystemExit(f"sandbox {SANDBOX} didn't start")


def upload(sandbox: dict, files: dict[str, bytes], remote: str) -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(content), 0o644, int(time.time())
            tar.addfile(info, io.BytesIO(content))
    # The sandbox's own filesystem is held in memory: stage on the volume.
    target = f"/data/.upload-{os.getpid()}-{int(time.time())}.tgz"
    client().write(sandbox, target, archive.getvalue())
    run(sandbox, f"mkdir -p {shlex.quote(remote)} && tar -xzf {target} -C {shlex.quote(remote)} && rm {target}")


def sign_in_package() -> list[Path]:
    """The installed @blaxel/sign-in, checked against the lockfile's version."""
    locked = json.loads((ROOT / "hosted" / "package-lock.json").read_text())["packages"]["node_modules/@blaxel/sign-in"]
    installed = SIGN_IN / "package.json"
    if not installed.is_file() or json.loads(installed.read_text()).get("version") != locked["version"]:
        raise SystemExit(f'@blaxel/sign-in {locked["version"]} is not installed: cd hosted && NODE_AUTH_TOKEN="$(gh auth token)" npm ci')
    return sorted(f for f in SIGN_IN.rglob("*") if f.is_file())


def release_files() -> dict[str, bytes]:
    out = {}
    for entry in RELEASE:
        path = ROOT / entry
        for file in [path] if path.is_file() else sorted(path.rglob("*")):
            if file.is_file() and not {"__pycache__", "node_modules"} & set(file.parts) and not file.name.startswith("."):
                out[str(file.relative_to(ROOT))] = file.read_bytes()
    for file in sign_in_package():
        out[str(file.relative_to(ROOT))] = file.read_bytes()
    return out


# Prints "<folder> <lines changed> <1 if it has its source archive>" for each task folder named after the first argument.
TASK_SIZES = """import os, sys, tomllib
root = sys.argv[1]
for name in sys.argv[2:]:
    meta = tomllib.load(open(os.path.join(root, name, "task.toml"), "rb"))
    print(name, meta["task"]["lines_changed"], int(os.path.isfile(os.path.join(root, name, "environment", "source.tar.gz"))))
"""


def smallest_task(sizes: str) -> str:
    """The task with the fewest changed lines among TASK_SIZES' lines, of those with a source archive."""
    found = [(int(lines), name) for name, lines, source in (row.split() for row in sizes.splitlines() if row.strip())
             if source == "1"]
    if not found:
        raise SystemExit("the quick sample has no task with a source archive to smoke-test")
    return min(found)[1]


def copy_quick_tasks(sandbox) -> str:
    """The quick sample's task folders, collected here first where missing (with the local `gh` login). On the
    page they let the quick sample run without reading GitHub: its runs only read them.
    Each holds its repository's source (about 200 MB for a large one), so only folders the page lacks go,
    one at a time. Returns the task with the fewest changed lines, which the smoke test runs."""
    have = set(run(sandbox, f"mkdir -p {APP}/tasks && cd {APP}/tasks && ls -d */task.toml 2>/dev/null | cut -d/ -f1 || true").split())
    wanted = [f"{repo.replace('/', '__')}-{number}" for repo, prs in tasks.sample(True).items() for number in prs]
    if wanted and set(wanted) <= have:
        # Every task is there already: read their sizes on the volume rather than collecting them again here,
        # which clones each repository (CI starts from nothing on every deploy).
        return smallest_task(run(sandbox, f"/opt/venv/bin/python -c {shlex.quote(TASK_SIZES)} {APP}/tasks " + " ".join(wanted)))
    smallest, size = "", None
    for repo, prs in tasks.sample(True).items():
        for folder in tasks.collect(repo, prs=prs):
            lines = tasks.load(folder).meta["task"]["lines_changed"]
            if (folder / "environment" / "source.tar.gz").is_file() and (size is None or lines < size):
                smallest, size = folder.name, lines
            if folder.name in have:
                continue
            print(f"  {folder.name}", flush=True)
            upload(sandbox, {str(file.relative_to(tasks.DEFAULT_TASKS.parent)): file.read_bytes()
                             for file in sorted(f for f in folder.rglob("*") if f.is_file())}, APP)
    if not smallest:
        raise SystemExit("the quick sample has no task with a source archive to smoke-test")
    return smallest


def seed_files(jobs: list[Path], keys: dict[str, str]) -> dict[str, bytes]:
    out = {}
    for job in jobs:
        for name in SEED_FILES:
            file = job / name
            if not file.is_file():
                continue
            text = file.read_text(errors="replace")
            if LEAK.search(text) or any(value in text for value in keys.values()):
                raise SystemExit(f"{file} looks like it holds a credential; not uploading it")
            out[f"jobs/{job.name}/{name}"] = file.read_bytes()
        trials = job / "trials"
        for result in sorted(trials.glob("*/result.json")) if trials.is_dir() else []:
            text = result.read_text(errors="replace")
            if LEAK.search(text) or any(value in text for value in keys.values()):
                raise SystemExit(f"{result} looks like it holds a credential; not uploading it")
            out[f"jobs/{job.name}/trials/{result.parent.name}/result.json"] = result.read_bytes()
    return out


def mail_key() -> str | None:
    name, service = MAIL_KEY
    return keychain(item(name, service)) or os.environ.get(name)


def auth_client_env(origin: str, env=os.environ) -> dict[str, str]:
    """The sign-in's OAuth client from Baseten's login, when its admin created one: both values or neither.
    The client knows only the public address's callback, so a site on any other address (staging, the
    knowledge site, a deploy still on its preview URL) registers its own client instead.
    AUTH_CLIENT_PROVIDER says the client is Baseten's, so the sign-in never sends it anywhere else."""
    client_id, secret = (env.get(name, "").strip() for name in ("PR_EVAL_AUTH_CLIENT_ID", "PR_EVAL_AUTH_CLIENT_SECRET"))
    if bool(client_id) != bool(secret):
        raise SystemExit("Set both PR_EVAL_AUTH_CLIENT_ID and PR_EVAL_AUTH_CLIENT_SECRET, or neither")
    if not client_id:
        return {}
    public = (env.get(PUBLIC_ORIGIN) or "").strip().rstrip("/")
    if not public or origin.rstrip("/") != public:
        print(f"The Baseten OAuth client is only for {public or 'the public address'}; {origin} registers its own "
              "(people see an \"unverified application\" screen there).", file=sys.stderr)
        return {}
    return {"AUTH_CLIENT_ID": client_id, "AUTH_CLIENT_SECRET": secret, "AUTH_CLIENT_PROVIDER": "baseten"}


def page_env(keys: dict[str, str], origin: str, meter: str, meter_port: int | None) -> dict[str, str]:
    """The page's process environment, which its runs inherit. With `meter_port`, it also serves the key meter."""
    # The key the page's runs create their trial sandboxes with, on Baseten wherever the page itself runs.
    sandboxes = {"BASETEN_SANDBOX_API_KEY": trials().key, **({"BASETEN_TEAM_ID": trials().team} if trials().team else {})}
    env = {**keys, **sandboxes,
           "PR_EVAL_PUBLIC_REPOS_ONLY": "1", "APP_ORIGIN": origin, **LIMITS, **RETENTION,
           "PR_EVAL_METER_URL": meter, "HOME": "/data/home", "PYTHONUNBUFFERED": "1", "PR_EVAL_SITE": SITE}
    if meter_port:
        env["PR_EVAL_METER_PORT"] = str(meter_port)
    name, service = GITHUB_TOKEN
    if token := keychain(item(name, service)) or os.environ.get(name):
        env[name] = token
    return env


def serving(sandbox, port: int, also: str = "") -> None:
    """Waits until the page on `port` answers in the sandbox (and `also`, a check that must pass first)."""
    run(sandbox, f"for i in $(seq 1 60); do {also}curl -s -o /dev/null http://127.0.0.1:{port}/api/state "
                 f"-H 'host: 127.0.0.1:{port}' && exit 0; sleep 1; done; echo 'the page did not start' >&2; exit 1", timeout=90)


def start(sandbox, origin: str, meter: str, keys: dict[str, str], release: str) -> None:
    """Restarts the page and the sign-in server on `release`. A run going keeps going: each is a process of its
    own (`pr-eval run`, in a session of its own) that outlives the page, on the release it started from, which
    the deploy keeps. The new page finds it by the process id in its run.json, and its attempts' calls reach
    the new meter, which reads the same tickets from the volume."""
    for process in client().processes(sandbox):
        if (process.get("name") or "").startswith(("pr-eval-page", "pr-eval-sign-in")) and process.get("status") in ("running", "starting"):
            client().kill(sandbox, process["name"])
    stamp = time.strftime("%Y%m%d-%H%M%S")
    env = page_env(keys, origin, meter, METER_PORT)
    sign_in_env = {"PORT": str(PORT), "PR_EVAL_PORT": str(PAGE_PORT), "APP_ORIGIN": origin, "BLAXEL_ENV": "prod",
                   "AUTH_STATE_DIR": AUTH, "AUTH_ACCESS_FILE": ACCESS, "BL_SANDBOX_API": "http://localhost:8080", "NODE_ENV": "production",
                   "PR_EVAL_SITE": SITE}
    name, service = GITHUB_TOKEN
    print(f'Public repositories: {"on" if name in env else "off, quick sample only (no " + service + ")"}')
    if admins := os.environ.get("PR_EVAL_ADMINS"):  # the first admins, used only when there is no access list yet
        sign_in_env["PR_EVAL_ADMINS"] = admins
    if owner := os.environ.get("PR_EVAL_ACCESS_OWNER"):
        sign_in_env["PR_EVAL_ACCESS_OWNER"] = owner
    sign_in_env |= auth_client_env(origin)
    name, service = ACCESS_TOKEN
    if token := keychain(item(name, service)) or os.environ.get(name):
        sign_in_env[name] = token
    if key := mail_key():
        sign_in_env |= {MAIL_KEY[0]: key, "PR_EVAL_MAIL_FROM": MAIL_FROM}
    name, service = SLACK_WEBHOOK
    if hook := keychain(item(name, service)) or os.environ.get(name):
        sign_in_env[name] = hook
    print(f'"Request access": {"on" if key or hook else "off (no " + MAIL_KEY[1] + " or " + service + ")"}'
          f', Slack notices: {"on" if hook else "off"}')
    client().start(sandbox, f"pr-eval-page-{stamp}", cwd=release, env=env,
                   command=f"sh -c 'mkdir -p /data/home && exec /opt/venv/bin/python -m eval_sandbox serve --no-open --port {PAGE_PORT} --jobs {APP}/jobs'")
    client().start(sandbox, f"pr-eval-sign-in-{stamp}", cwd=f"{release}/hosted", env=sign_in_env,
                   command="node --disable-warning=ExperimentalWarning server.mjs")
    serving(sandbox, PAGE_PORT, also=f"curl -s -o /dev/null http://127.0.0.1:{PORT}/login && ")


# ---------- releases: each in a folder of its own, so a run going keeps the code it started with ----------

def new_release(sandbox, files: dict[str, bytes]) -> str:
    """Uploads the release to releases/<time>-<commit>, with the shared folders linked in; returns its path."""
    git = lambda *a: subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True).stdout.strip()  # noqa: E731
    commit = git("rev-parse", "--short", "HEAD") or "nogit"
    dirty = "-dirty" if git("status", "--porcelain", "--untracked-files=no") else ""
    release = f"{RELEASES}/{time.strftime('%Y%m%d-%H%M%S')}-{commit}{dirty}"
    run(sandbox, f"mkdir -p {AUTH} {RELEASES} " + " ".join(f"{APP}/{d}" for d in SHARED) + f" && chmod 700 {AUTH}")
    upload(sandbox, files, release)
    run(sandbox, " && ".join(f"ln -sfn {APP}/{d} {release}/{d}" for d in SHARED))
    return release


def live_release(sandbox) -> str | None:
    """The release the page runs now: where `current` points; the app folder itself, where deploys before
    releases put the code; or None on a new sandbox."""
    return run(sandbox, f"readlink {CURRENT} || {{ test -d {APP}/eval_sandbox && echo {APP}; }} || true").strip() or None


def switch(sandbox, release: str) -> None:
    if release == APP:  # back to the code deploys before releases left in the app folder
        run(sandbox, f"rm -f {CURRENT}")
    else:
        run(sandbox, f"ln -sfn {release} {CURRENT}.next && mv -T {CURRENT}.next {CURRENT}")


# Prints the release folders to remove: all but the newest few, the live one and any a process runs from (its
# working directory); then the code deploys before releases left in the app folder, once nothing runs from it.
UNUSED = """import os, sys
releases, current, app, keep, legacy = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5:]
used = set()
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        used.add(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        pass
inside = lambda path: any(u == path or u.startswith(path + "/") for u in used)
live = os.path.realpath(current)
for name in sorted(os.listdir(releases), reverse=True)[keep:]:
    path = os.path.join(releases, name)
    if path != live and not inside(path):
        print(path)
if os.path.islink(current) and app not in used and not inside(os.path.join(app, "hosted")):
    print(*(os.path.join(app, n) for n in legacy if os.path.exists(os.path.join(app, n))))
"""


# Prints the deploy's own smoke runs to remove: all but the newest few. Only folders their access.json marks as a
# smoke run, so a person's run on a repository named "smoke" is never one of them.
OLD_SMOKE = """import json, os, sys
jobs, keep = sys.argv[1], int(sys.argv[2])
def smoke(path):
    try:
        return json.load(open(os.path.join(path, "access.json"))).get("smoke") is True
    except (OSError, ValueError, AttributeError):
        return False
runs = [p for p in (os.path.join(jobs, n) for n in os.listdir(jobs) if n.startswith("smoke-")) if smoke(p)]
print(*sorted(runs, key=os.path.getmtime, reverse=True)[keep:])
"""


def prune(sandbox) -> None:
    """After a deploy that went live: remove the release folders nothing uses any more, and the smoke runs of
    older deploys. The page reads every run folder to list runs, and each deploy adds two."""
    unused = run(sandbox, f"/opt/venv/bin/python -c {shlex.quote(UNUSED)} {RELEASES} {CURRENT} {APP} {KEEP_RELEASES} "
                          + " ".join(RELEASE)).split()
    if unused:
        run(sandbox, "rm -rf " + " ".join(shlex.quote(p) for p in unused))
        print(f"removed {len(unused)} old release folder(s)")
    old = run(sandbox, f"/opt/venv/bin/python -c {shlex.quote(OLD_SMOKE)} {APP}/jobs {KEEP_SMOKE_RUNS}").split()
    if old:
        run(sandbox, "rm -rf " + " ".join(shlex.quote(p) for p in old))
        print(f"removed {len(old)} old smoke run(s)")


# ---------- the smoke test ----------

class SmokeFailed(Exception):
    pass


def remote_text(sandbox, path: str, limit: int = 1500) -> str:
    try:
        data = client().read(sandbox, path)
    except baseten.SandboxError:
        return ""
    return (data or b"").decode(errors="replace").strip()[-limit:]


def remote_json(sandbox, path: str) -> dict:
    try:
        return json.loads(remote_text(sandbox, path, limit=10**7) or "{}")
    except ValueError:
        return {}


def verdict(meta: dict, result: dict, error: str = "", log: str = "") -> str | None:
    """Why the smoke attempt failed, in plain words, or None when it went end to end: its sandboxes started,
    the task's source went up, the dependencies installed, the agent worked and changed code, the hidden
    tests ran on that change. Whether the model solved the task doesn't matter."""
    status = meta.get("status") or {}
    if not result:
        return (f"the run ended ({status.get('phase') or 'no status'}) without an attempt result: "
                f"{status.get('detail') or 'see its log'}" + (f"\n{log}" if log else ""))
    outcome, reason = result.get("outcome"), result.get("invalid_reason")
    if outcome == "invalid":
        return f"the attempt was not scored ({reason})" + (f": {error}" if error else "") + (
            f"\nsetup: {json.dumps(result['setup'])[:500]}" if result.get("setup") else "")
    if outcome not in ("solved", "failed"):
        return f"the attempt ended {outcome}"
    if not ((agent := result.get("agent") or {}).get("subtype") or agent.get("timed_out")):
        return "the agent's session ended without an answer"
    if not result.get("tests"):
        return "the hidden tests didn't run"
    if not (result.get("diff") or {}).get("files"):
        return "the agent changed no files"
    return None


def knowledge_verdict(meta: dict, result: dict, error: str = "", log: str = "") -> str | None:
    status = meta.get("status") or {}
    if not result:
        return (f"the run ended ({status.get('phase') or 'no status'}) without an answer: "
                f"{status.get('detail') or 'see its log'}" + (f"\n{log}" if log else ""))
    if result.get("outcome") == "invalid":
        return f"the answer was not scored ({result.get('invalid_reason')})" + (f": {error}" if error else "") + (
            f": {result['cause']}" if result.get("cause") and not error else "")
    if not ((result.get("agent") or {}).get("final_message") or "").strip():
        return "the model's answer was empty"
    judge = result.get("judge") or {}
    if judge.get("verdict") not in ("pass", "fail"):
        return f"the judges didn't answer: {judge.get('error') or json.dumps(judge)[:300]}"
    return None


def smoke_task() -> str:
    from eval_sandbox import knowledge
    return knowledge.load().tasks[0].id


def smoke(sandbox, release: str, keys: dict[str, str], origin: str, meter: str, task: str, label: str) -> None:
    """One real attempt with SMOKE_MODEL on `task`, run from `release` through the meter at `meter`, as a run
    the deploy owns and the page doesn't list. Raises SmokeFailed with the attempt's real cause."""
    if SMOKE_MODEL not in pipeline.DEFAULT_MODELS:
        raise SystemExit(f"SMOKE_MODEL {SMOKE_MODEL} is no longer a default model: make it the cheapest default")
    # Short: trial sandboxes are named after the run, and their names stay under 49 characters.
    run_id = f"smoke-{time.strftime('%m%d%H%M%S')}-{label}"
    job = f"{APP}/jobs/{run_id}"
    trial = f"{job}/trials/{task}__{SMOKE_MODEL}__1"
    # An owner, so the meter prices its calls; marked, so the page lists it nowhere and leaves it out of its limits.
    run(sandbox, f"mkdir -p {job} && printf %s {shlex.quote(json.dumps({'owner': SMOKE_OWNER, 'smoke': True}))} > {job}/access.json")
    command = (f"/opt/venv/bin/python -m eval_sandbox run --task {task} --models {SMOKE_MODEL} --name {run_id} "
               + ("--knowledge " if SITE == "knowledge" else f"--agent-timeout {SMOKE_AGENT_SECONDS} --tries 1 ")
               + f"--jobs {APP}/jobs >> {job}/log.txt 2>&1")
    name = f"pr-eval-{run_id}"
    began = time.time()
    client().runtime(sandbox, "POST", "/process", body={
        "name": name, "command": f"sh -c {shlex.quote(command)}", "waitForCompletion": False,
        # Awake until the run ends, whoever is watching: a sandbox nobody calls goes on standby, which pauses the
        # run while its attempt's sandboxes go on. On a new sandbox no sign-in server is there yet to hold it.
        "keepAlive": True,
        "timeout": SMOKE_TIMEOUT, "env": page_env(keys, origin, meter, None), "workingDir": release})
    print(f"{run_id}: {task} with {SMOKE_MODEL}", flush=True)
    said = ""
    while True:
        done = client().runtime(sandbox, "GET", f"/process/{name}").get("status") not in ("running", "starting")
        if done:
            break
        now = (remote_json(sandbox, f"{trial}/stage.json").get("stage")
               or (remote_json(sandbox, f"{job}/run.json").get("status") or {}).get("detail") or "starting")
        if now != said:
            print(f"  {int(time.time() - began):>4}s  {now}", flush=True)
            said = now
        if time.time() - began > SMOKE_TIMEOUT + 120:
            client().kill(sandbox, name)
            raise SmokeFailed(f"the attempt took over {SMOKE_TIMEOUT // 60} minutes (run {job} on the volume)")
        time.sleep(10)
    result = remote_json(sandbox, f"{trial}/result.json")
    why = (knowledge_verdict if SITE == "knowledge" else verdict)(
        remote_json(sandbox, f"{job}/run.json"), result, remote_text(sandbox, f"{trial}/error.log"), remote_text(sandbox, f"{job}/log.txt"))
    spent = sum(float(e.get("usd") or 0) for e in map(json.loads, filter(None, remote_text(
        sandbox, f"{job}/spend.jsonl", limit=10**7).splitlines())))
    took = f"{(time.time() - began) / 60:.1f} min, ${spent:.2f} on models"
    if why:
        raise SmokeFailed(f"{why}\n(run {job} on the volume; {took})")
    review = result.get("judge") or {}
    judges = f", judges {review.get('verdict') or 'gave no verdict'}" if review else ""
    tests = "" if SITE == "knowledge" else f", hidden tests {'passed' if result['tests'].get('passed') else 'failed'}"
    print(f"smoke ok: {result['outcome']}{tests}{judges}; {took}", flush=True)


def roll_back(sandbox, origin: str, meter: str, keys: dict[str, str], previous: str) -> None:
    step(f"Rolling back to {previous}")
    switch(sandbox, previous)
    start(sandbox, origin, meter, keys, previous)
    verify(origin, meter)
    run(sandbox, f"rm -f {UNVERIFIED}")
    print(f"Rolled back: the page is on {previous} again.", file=sys.stderr)


def finish_unverified(sandbox, origin: str, meter: str, keys: dict[str, str]) -> bool:
    """A release a killed deploy left live without the smoke test on the live page gets it now; a failure rolls
    back to the release before it. False when the live page failed it."""
    left = remote_json(sandbox, UNVERIFIED)
    if not left:
        return True
    release, previous = left.get("release"), left.get("previous")
    if live_release(sandbox) != release:  # the deploy got as far as its rollback, or a later one replaced it
        run(sandbox, f"rm -f {UNVERIFIED}")
        return True
    step(f"Smoke test on the live page: the deploy of {release} stopped before it")
    try:
        verify(origin, meter)
        smoke(sandbox, release, keys, origin, meter, left["task"], "after")
    except (SmokeFailed, SystemExit, baseten.SandboxError) as exc:
        print(f"\nFAILED once live: {getattr(exc, 'code', None) or exc}", file=sys.stderr)
        if previous:
            roll_back(sandbox, origin, meter, keys, previous)
        return False
    run(sandbox, f"rm -f {UNVERIFIED}")
    return True


def try_release(sandbox, release: str, keys: dict[str, str], origin: str, task: str) -> None:
    """The smoke test on a release before anyone gets it, through its own page and meter beside the live ones."""
    meter = client().preview(SANDBOX, "meter-next", NEXT_METER_PORT)
    name = f"pr-eval-next-{time.strftime('%Y%m%d-%H%M%S')}"
    client().start(sandbox, name, cwd=release, env=page_env(keys, origin, meter, NEXT_METER_PORT), restarts=0,
                   command=f"sh -c 'mkdir -p /data/home && exec /opt/venv/bin/python -m eval_sandbox serve --no-open --port {NEXT_PAGE_PORT} --jobs {APP}/jobs'")
    try:
        try:
            serving(sandbox, NEXT_PAGE_PORT)
        except SystemExit:
            out = client().runtime(sandbox, "GET", f"/process/{name}")
            raise SmokeFailed(f"the new page didn't start: {((out.get('stderr') or '') + (out.get('stdout') or ''))[-1500:]}")
        smoke(sandbox, release, keys, origin, meter, task, "before")
    finally:
        client().kill(sandbox, name)


# The page's own address, set when deploying (say https://model-eval.baseten.co); unset, the page keeps its preview
# address. It moves there only once that address reaches this sandbox's sign-in, so setting it before the DNS
# record and certificate exist changes nothing; the deploy says what is missing, and the next one moves.
PUBLIC_ORIGIN = "PR_EVAL_PUBLIC_ORIGIN"


def site_origin(preview: str) -> str:
    """Where people open the page: PR_EVAL_PUBLIC_ORIGIN once it serves this sandbox's sign-in page, else the preview."""
    public = (os.environ.get(PUBLIC_ORIGIN) or "").strip().rstrip("/")
    if not public:
        return preview
    if not re.fullmatch(r"https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", public):
        raise SystemExit(f"{PUBLIC_ORIGIN} is an https origin and nothing else, like https://model-eval.baseten.co")
    if public == preview or reaches_sign_in(public):
        return public
    print(f"{public} doesn't serve this page's sign-in yet, so the page stays on {preview}. It needs a DNS record "
          f"and an HTTPS certificate for {public.removeprefix('https://')} that send it to {preview}; the next "
          "deploy moves the page once they do.", file=sys.stderr)
    return preview


def reaches_sign_in(origin: str) -> bool:
    """Whether `origin` answers with this site's sign-in page (hosted/login-page.mjs), following no redirect."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(urllib.request.Request(origin + "/login", headers={"accept": "text/html"}),
                                                           timeout=20) as reply:
            page = reply.read(200_000).decode(errors="replace")
            return (reply.status == 200 and "data-auth" in page and "Continue with Baseten" in page
                    and f"<title>{app.SITES[SITE]}</title>" in page)
    except (OSError, ValueError):  # HTTPError, a name that doesn't resolve, a certificate for another name
        return False


def verify(origin: str, meter: str) -> None:
    """The signed-out answers a healthy deploy gives, and the meter refusing a call with no ticket."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    opener = urllib.request.build_opener(NoRedirect)

    def status(path: str, accept: str = "*/*", base: str = origin) -> int:
        try:
            return opener.open(urllib.request.Request(base + path, headers={"accept": accept}), timeout=30).status
        except urllib.error.HTTPError as exc:
            return exc.code
    got = {"login": status("/login"), "page": status("/", "text/html"), "api": status("/api/state", "application/json"),
           "meter": status("/anthropic/v1/models", base=meter)}
    if got != {"login": 200, "page": 303, "api": 401, "meter": 401}:
        raise SystemExit(f"unexpected signed-out answers {got}; see the pr-eval-page-* and pr-eval-sign-in-* process logs")
    print(f"signed-out answers ok: {got}")


def delete(volume: bool) -> None:
    client().delete(SANDBOX)
    for _ in range(100):  # gone before a deploy can create it afresh
        left = client().get(SANDBOX)
        if not left:
            break
        if left.get("status") == "TERMINATED":
            client().delete(SANDBOX)
        time.sleep(3)
    else:
        raise SystemExit(f"sandbox {SANDBOX} is still there; try again in a minute")
    print(f"deleted sandbox {SANDBOX}")
    # The volume stays attached for a few seconds after the sandbox is gone; a create that mounts it before then
    # fails with a 500 and leaves a FAILED sandbox (Nov 11 renew).
    for _ in range(100):
        if not client().volume_attached(VOLUME):
            break
        time.sleep(3)
    else:
        raise SystemExit(f"volume {VOLUME} is still attached; try again in a minute")
    if volume:
        for _ in range(60):
            try:
                client().delete_volume(VOLUME)
                print(f"deleted volume {VOLUME}")
                return
            except baseten.SandboxError:  # still attached while the sandbox shuts down
                time.sleep(2)
        raise SystemExit(f"could not delete volume {VOLUME}; try again in a minute")


def publish(app: str, domain: str) -> None:
    """Puts the page behind Blaxel application `app` (bound to its sandbox), and `domain` on it: registered
    when missing, then served once its DNS records are in place and verified. Prints the records DNS needs
    until then; the page moves to the domain by itself on the next deploy that finds it serving (site_origin)."""
    bound = client().application(app, SANDBOX, PORT, REGION)
    if not domain:
        print(f"application {app} bound to {SANDBOX}: {json.dumps((bound.get('spec') or {}).get('urls') or [])}")
        return
    found = client().app_domain(app, domain, REGION)
    spec = found.get("spec") or {}
    if spec.get("status") == "verified":
        client().application(app, SANDBOX, PORT, REGION, domains=[domain])
        print(f"application {app} serves https://{domain}")
        return
    print(f"{domain} is {spec.get('status') or 'not verified'}: until DNS has these records, the page stays on its "
          "preview address", file=sys.stderr)
    for name, target in (spec.get("cnameRecords") or {}).items():
        print(f"  CNAME {name} -> {target}", file=sys.stderr)


def main() -> int:
    global SANDBOX, VOLUME, SITE, HOST, TTL
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=Path, nargs="*", default=[], help="finished runs to show on the hosted page")
    parser.add_argument("--delete", action="store_true", help="remove the hosted sandbox")
    parser.add_argument("--volume", action="store_true", help="with --delete, also remove its data")
    parser.add_argument("--renew", action="store_true", help="recreate the sandbox and deploy again only when it is "
                        f"{RENEW_AFTER_DAYS}+ days old and no run is going (Baseten deletes it at 7); else do nothing")
    parser.add_argument("--name", help="another copy, pr-eval-<something>: its own sandbox, "
                        "volume (<name>-data), sign-in and previews")
    parser.add_argument("--host", choices=["baseten", "blaxel"], default=HOST,
                        help=f"where the page's own sandbox runs (default {HOST}, or PR_EVAL_HOST): Baseten Sandboxes, "
                             f"or Blaxel workspace {BLAXEL_WORKSPACE} (BL_WORKSPACE). Runs' sandboxes stay on Baseten")
    parser.add_argument("--ttl", default="", help="Blaxel only: delete the sandbox this long after it is created, "
                        "e.g. 7d, for a pull request's preview copy")
    parser.add_argument("--no-smoke", action="store_true", help="release without the smoke test's real attempt (a "
                        "preview copy): the signed-out answers are still checked")
    parser.add_argument("--app", default="", help="Blaxel only: the application that gives the page a fixed address")
    parser.add_argument("--domain", default="", help="with --app: the custom domain the application serves")
    parser.add_argument("--site", choices=["coding", "knowledge"], default="coding",
                        help=f"which page: coding (merged pull requests) or knowledge (everyday written requests; "
                             f"sandbox {KNOWLEDGE_SANDBOX} unless --name says)")
    args = parser.parse_args()
    SITE, HOST, TTL = args.site, args.host, args.ttl
    if HOST != "blaxel" and (args.ttl or args.app):
        raise SystemExit("--ttl and --app are for --host blaxel")
    if args.domain and not args.app:
        raise SystemExit("--domain needs --app")
    own, other = (KNOWLEDGE_SANDBOX, SANDBOX) if SITE == "knowledge" else (SANDBOX, KNOWLEDGE_SANDBOX)
    args.name = args.name or own
    if args.name == other:
        theirs = "coding" if SITE == "knowledge" else "knowledge"
        raise SystemExit(f"{other} and its volume {other}-data are the {theirs} site's: deploy them with --site {theirs}")
    if args.name != SANDBOX:
        if not re.fullmatch(r"pr-eval-[a-z0-9]+(-[a-z0-9]+)*", args.name) or args.name.startswith("pr-eval-host"):
            raise SystemExit("--name is pr-eval-<something>, in lower-case letters, digits and dashes")
        SANDBOX, VOLUME = args.name, f"{args.name}-data"
        LABELS["app"] = args.name
    if args.delete:
        delete(args.volume)
        return 0
    keys = secrets()
    step(f"Sandbox and previews on {HOST.capitalize()} (trials run on Baseten)")
    sandbox, preview, meter, created = host(renew=args.renew)
    origin = site_origin(preview)
    print(preview, meter)  # the line the hosted-sites watcher reads the preview address from
    if origin != preview:
        print(f"The page's own address: {origin}")
    verified = created or finish_unverified(sandbox, origin, meter, keys)
    if args.renew and not created:
        return 0 if verified else 1
    step("Fetching Baseten's brand face for signed-in visitors")
    subprocess.run(["node", str(ROOT / "hosted" / "fonts.mjs")], check=False)  # best effort: without it, Geist
    step("Uploading the app as a new release")
    release = new_release(sandbox, release_files())
    print(release)
    if SITE == "knowledge":
        task = smoke_task()
    else:
        step("Copying the quick sample's tasks")
        task = copy_quick_tasks(sandbox)
    if args.seed:
        step(f"Copying {len(args.seed)} run summaries")
        upload(sandbox, seed_files(args.seed, keys), APP)
    previous = live_release(sandbox)
    step("Smoke test on the new release, before anyone gets it" if not args.no_smoke else "No smoke test (--no-smoke)")
    try:
        if not args.no_smoke:
            try_release(sandbox, release, keys, origin, task)
    except SmokeFailed as exc:
        print(f"\nSMOKE TEST FAILED, not released: {exc}\nThe page stays on {previous or 'nothing (a new sandbox)'}.",
              file=sys.stderr)
        return 1
    step("Starting the page and the sign-in server on the new release")
    marker = json.dumps({"release": release, "previous": previous, "task": task})
    run(sandbox, f"printf %s {shlex.quote(marker)} > {UNVERIFIED}")
    try:
        switch(sandbox, release)
        start(sandbox, origin, meter, keys, release)
        verify(origin, meter)
        if not args.no_smoke:
            step("Smoke test on the live page")
            smoke(sandbox, release, keys, origin, meter, task, "after")
    except (SmokeFailed, SystemExit, baseten.SandboxError) as exc:
        print(f"\nFAILED once live: {getattr(exc, 'code', None) or exc}", file=sys.stderr)
        if previous:
            roll_back(sandbox, origin, meter, keys, previous)
        return 1
    run(sandbox, f"rm -f {UNVERIFIED}")
    prune(sandbox)
    if args.app:
        step(f"Application {args.app}" + (f" and {args.domain}" if args.domain else ""))
        publish(args.app, args.domain)
    if out := os.environ.get("GITHUB_OUTPUT"):  # the deploy workflow reports the address on the pull request
        with open(out, "a") as file:
            file.write(f"url={origin}\n")
    print(f"\nOpen {origin}/ and sign in with a @baseten.co or @blaxel.ai Blaxel account.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
