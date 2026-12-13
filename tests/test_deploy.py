"""hosted/deploy.py's smoke test: what counts as an attempt that went end to end, and the page never shows it."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eval_sandbox import app  # noqa: E402

spec = importlib.util.spec_from_file_location("deploy", ROOT / "hosted" / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

WENT = {"outcome": "failed", "invalid_reason": None, "setup": {"exit_code": 0}, "agent": {"subtype": "success"},
        "diff": {"files": 2}, "tests": {"passed": False}}



class FakeSandboxes:
    """The management API as host() sees it: one sandbox record and the volume it mounts."""

    def __init__(self, status, attached_polls):
        self.box = {"name": deploy.SANDBOX, "status": status, "created_at": "2026-11-11T06:15:17Z"}
        self.attached_polls, self.calls = attached_polls, []

    def volume(self, *args):
        return {}

    def get(self, name):
        return self.box

    def delete(self, name):
        self.calls.append("delete")
        self.box = None

    max_age_days = 7

    def volume_attached(self, name):
        self.attached_polls -= 1
        return deploy.SANDBOX if self.attached_polls >= 0 else None

    def create(self, body):
        self.calls.append(("create", self.attached_polls))
        self.box = {"name": deploy.SANDBOX, "status": "DEPLOYED"}
        return self.box

    def preview(self, sandbox, name, port):
        return f"https://{name}"


class HostRecovery(unittest.TestCase):
    def host(self, status, renew=False):
        fake = FakeSandboxes(status, attached_polls=2)
        with mock.patch.object(deploy, "CLIENT", fake), mock.patch.object(deploy, "image", lambda: "img"), \
                mock.patch.object(deploy, "ready", lambda box: None), mock.patch.object(deploy.time, "sleep"):
            _, _, _, created = deploy.host(renew=renew)
        return fake, created

    def test_a_failed_sandbox_is_deleted_and_created_once_its_volume_is_free(self):
        fake, created = self.host("FAILED")
        self.assertTrue(created)
        self.assertEqual(fake.calls, ["delete", ("create", -1)])

    def test_a_deployed_sandbox_is_kept(self):
        fake, created = self.host("DEPLOYED")
        self.assertFalse(created)
        self.assertEqual(fake.calls, [])

class SignInAcrossReleases(unittest.TestCase):
    def test_every_release_gives_the_sign_in_the_same_access_file_on_the_volume(self):
        # @blaxel/sign-in ends every session when the access file's path changes; a release's own data/ link
        # (releases/<id>/data/access.json) changed it on each deploy and signed everyone out.
        started = []
        fake = mock.Mock(processes=lambda sandbox: [], start=lambda sandbox, name, **kw: started.append((name, kw)))
        with mock.patch.dict(os.environ, {"PR_EVAL_ACCESS_OWNER": "owner@example.org"}), \
                mock.patch.object(deploy, "CLIENT", fake), mock.patch.object(deploy, "serving"), \
                mock.patch.object(deploy, "mail_key", return_value=None), mock.patch.object(deploy, "keychain", return_value=None):
            for release in [f"{deploy.RELEASES}/20261111-080000-aaaaaaa", f"{deploy.RELEASES}/20261111-081500-d131a6e"]:
                deploy.start("box", "https://eval.example", "https://meter.example", {}, release)
        files = [kw["env"]["AUTH_ACCESS_FILE"] for name, kw in started if name.startswith("pr-eval-sign-in")]
        self.assertEqual(files, ["/data/app/data/access.json"] * 2)
        for name, kw in started:
            owner = kw["env"].get("PR_EVAL_ACCESS_OWNER")
            self.assertEqual(owner, "owner@example.org" if name.startswith("pr-eval-sign-in") else None)

    def test_a_baseten_oauth_client_reaches_only_the_sign_in_and_says_it_is_baseten_s(self):
        started = []
        fake = mock.Mock(processes=lambda sandbox: [], start=lambda sandbox, name, **kw: started.append((name, kw)))
        client = {"PR_EVAL_AUTH_CLIENT_ID": "client_01", "PR_EVAL_AUTH_CLIENT_SECRET": "s" * 40,
                  "PR_EVAL_PUBLIC_ORIGIN": "https://eval.example"}
        with mock.patch.dict(os.environ, client), \
                mock.patch.object(deploy, "CLIENT", fake), mock.patch.object(deploy, "serving"), \
                mock.patch.object(deploy, "mail_key", return_value=None), mock.patch.object(deploy, "keychain", return_value=None):
            deploy.start("box", "https://eval.example", "https://meter.example", {}, f"{deploy.RELEASES}/20261210-200000-aaaaaaa")
        for name, kw in started:
            env = kw["env"]
            if name.startswith("pr-eval-sign-in"):
                self.assertEqual((env["AUTH_CLIENT_ID"], env["AUTH_CLIENT_SECRET"], env["AUTH_CLIENT_PROVIDER"]), ("client_01", "s" * 40, "baseten"))
            else:
                self.assertFalse({"AUTH_CLIENT_ID", "AUTH_CLIENT_SECRET"} & set(env), "the page never gets the sign-in's client")

    def test_no_baseten_client_lets_the_sign_in_register_its_own_and_half_a_client_stops_the_deploy(self):
        self.assertEqual(deploy.auth_client_env("https://eval.example", {}), {})
        with self.assertRaises(SystemExit):
            deploy.auth_client_env("https://eval.example", {"PR_EVAL_AUTH_CLIENT_ID": "client_01"})

    def test_the_baseten_client_serves_only_the_public_address_it_was_registered_for(self):
        # Baseten registered the client for https://model-eval.baseten.co/auth/callback only: staging, the
        # knowledge site and a deploy still on its preview URL would send people to a callback it refuses.
        client = {"PR_EVAL_AUTH_CLIENT_ID": "client_01", "PR_EVAL_AUTH_CLIENT_SECRET": "s" * 40}
        public = {**client, "PR_EVAL_PUBLIC_ORIGIN": "https://model-eval.baseten.co/"}
        with mock.patch("sys.stderr"):
            self.assertEqual(deploy.auth_client_env("https://model-eval.baseten.co", public)["AUTH_CLIENT_ID"], "client_01")
            self.assertEqual(deploy.auth_client_env("https://abc.preview.bl.run", public), {})
            self.assertEqual(deploy.auth_client_env("https://abc.preview.bl.run", client), {})


class SiteOrigin(unittest.TestCase):
    PREVIEW = "https://abc.preview.example"

    def origin(self, value: str | None, reaches: bool = False) -> tuple[str, list]:
        asked = []
        env = {k: v for k, v in os.environ.items() if k != deploy.PUBLIC_ORIGIN} | ({deploy.PUBLIC_ORIGIN: value} if value is not None else {})
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(deploy, "reaches_sign_in", side_effect=lambda o: asked.append(o) or reaches), \
                mock.patch("sys.stderr"):
            return deploy.site_origin(self.PREVIEW), asked

    def test_unset_keeps_the_preview_and_asks_nothing(self):
        self.assertEqual(self.origin(None), (self.PREVIEW, []))
        self.assertEqual(self.origin(""), (self.PREVIEW, []))

    def test_the_page_moves_once_its_address_serves_this_sign_in(self):
        self.assertEqual(self.origin("https://eval.example/", reaches=True), ("https://eval.example", ["https://eval.example"]))

    def test_until_then_it_stays_on_the_preview(self):
        self.assertEqual(self.origin("https://eval.example", reaches=False), (self.PREVIEW, ["https://eval.example"]))

    def test_only_a_bare_https_origin_is_taken(self):
        for bad in ("http://eval.example", "https://eval.example/path", "eval.example", "https://eval.example:8443",
                    "https://user@eval.example"):
            with self.subTest(bad), self.assertRaises(SystemExit):
                self.origin(bad)


class KnowledgeSite(unittest.TestCase):
    def test_a_name_that_is_the_other_sites_sandbox_is_refused(self):
        for argv in (["--name", "pr-eval-knowledge", "--renew"], ["--site", "knowledge", "--name", "pr-eval-host"]):
            with self.subTest(argv), mock.patch.object(sys, "argv", ["deploy.py", *argv]), \
                    mock.patch.object(deploy, "SITE", "coding"), mock.patch.object(deploy, "SANDBOX", "pr-eval-host"), \
                    mock.patch.object(deploy, "VOLUME", "pr-eval-host-data"), \
                    mock.patch.object(deploy, "secrets") as keys, mock.patch.object(deploy, "host") as host:
                with self.assertRaises(SystemExit):
                    deploy.main()
                self.assertEqual(deploy.SANDBOX, "pr-eval-host")
            keys.assert_not_called()
            host.assert_not_called()

    def test_an_address_is_this_sites_only_when_its_sign_in_page_names_it(self):
        config = (ROOT / "hosted" / "site.config.mjs").read_text()
        self.assertTrue(all(f"'{name}'" in config for name in app.SITES.values()))
        reply = mock.MagicMock(status=200)
        reply.__enter__.return_value = reply
        reply.read.return_value = (f"<title>{app.SITES['coding']}</title><div data-auth>"
                                   "<span>Continue with Baseten</span></div>").encode()
        with mock.patch.object(deploy.urllib.request, "build_opener", return_value=mock.Mock(open=lambda *a, **k: reply)):
            for site, reaches in (("coding", True), ("knowledge", False)):
                with self.subTest(site), mock.patch.object(deploy, "SITE", site):
                    self.assertEqual(deploy.reaches_sign_in("https://eval.example"), reaches)

    def test_the_page_and_its_sign_in_know_their_site(self):
        started = []
        fake = mock.Mock(processes=lambda sandbox: [], start=lambda sandbox, name, **kw: started.append((name, kw)), key="k", team=None)
        with mock.patch.object(deploy, "CLIENT", fake), mock.patch.object(deploy, "serving"), mock.patch.object(deploy, "SITE", "knowledge"), \
                mock.patch.object(deploy, "mail_key", return_value=None), mock.patch.object(deploy, "keychain", return_value=None):
            deploy.start("box", "https://eval.example", "https://meter.example", {}, f"{deploy.RELEASES}/20261119-080000-aaaaaaa")
        self.assertEqual({name.rsplit("-", 2)[0]: kw["env"]["PR_EVAL_SITE"] for name, kw in started},
                         {"pr-eval-page": "knowledge", "pr-eval-sign-in": "knowledge"})

    def test_the_smoke_task_is_a_knowledge_task(self):
        from eval_sandbox import knowledge
        self.assertIn(deploy.smoke_task(), {t.id for t in knowledge.load().tasks})

    def test_an_answer_the_judges_graded_passes_whether_or_not_it_was_right(self):
        answered = {"outcome": "failed", "agent": {"final_message": "Hi Dana, ..."}, "judge": {"verdict": "fail"}}
        self.assertIsNone(deploy.knowledge_verdict({}, answered))
        self.assertIsNone(deploy.knowledge_verdict({}, {**answered, "outcome": "solved", "judge": {"verdict": "pass"}}))

    def test_a_missing_answer_or_grade_fails(self):
        self.assertIn("without an answer", deploy.knowledge_verdict({"status": {"phase": "failed", "detail": "boom"}}, {}))
        self.assertIn("provider-error", deploy.knowledge_verdict({}, {"outcome": "invalid", "invalid_reason": "provider-error"},
                                                                  error="401 Unauthorized"))
        self.assertIn("empty", deploy.knowledge_verdict({}, {"outcome": "failed", "agent": {"final_message": " "}, "judge": {"verdict": "fail"}}))
        self.assertIn("judges", deploy.knowledge_verdict({}, {"outcome": "failed", "agent": {"final_message": "x"}, "judge": {"error": "429"}}))


class SmokeVerdict(unittest.TestCase):
    def test_an_attempt_that_went_end_to_end_passes_whether_or_not_it_solved(self):
        self.assertIsNone(deploy.verdict({}, WENT))
        self.assertIsNone(deploy.verdict({}, {**WENT, "outcome": "solved", "tests": {"passed": True}}))
        self.assertIsNone(deploy.verdict({}, {**WENT, "agent": {"timed_out": True}}))  # stopped at its time limit

    def test_a_not_scored_attempt_fails_with_its_cause(self):
        why = deploy.verdict({}, {"outcome": "invalid", "invalid_reason": "sandbox-error"},
                             error="Could not upload source.tar.gz (OSError)")
        self.assertIn("sandbox-error", why)
        self.assertIn("Could not upload source.tar.gz (OSError)", why)

    def test_no_attempt_result_fails_with_the_run_status_and_log(self):
        why = deploy.verdict({"status": {"phase": "failed", "detail": "MemoryError"}}, {}, log="Traceback ...")
        self.assertIn("MemoryError", why)
        self.assertIn("Traceback", why)

    def test_each_missing_step_fails(self):
        for change, words in [({"agent": {}}, "agent"), ({"tests": None}, "hidden tests"),
                              ({"diff": {"files": 0}}, "changed no files"),
                              ({"outcome": "interrupted"}, "interrupted")]:
            with self.subTest(change=change):
                self.assertIn(words, deploy.verdict({}, {**WENT, **change}))


class SmokeRunsHidden(unittest.TestCase):
    def test_the_page_lists_no_smoke_run_and_counts_none_toward_limits(self):
        with tempfile.TemporaryDirectory() as root:
            jobs = Path(root) / "jobs"
            for name, access in [("quick-1", {"owner": "a@example.com"}),
                                 ("deploy-smoke-1-before", {"owner": deploy.SMOKE_OWNER, "smoke": True})]:
                (jobs / name).mkdir(parents=True)
                (jobs / name / "access.json").write_text(json.dumps(access))
                (jobs / name / "run.json").write_text(json.dumps({"status": {"phase": "done"}, "tasks": [], "models": []}))
            with mock.patch.object(app.App, "checks", return_value={}):
                self.assertEqual([d.name for d, _ in app.App(jobs).everyone()], ["quick-1"])


class UnverifiedRelease(unittest.TestCase):
    """A deploy killed after its release went live, before the smoke test on the live page (T-859)."""

    def finish(self, left, live, smoke_fails=False):
        calls = []

        def smoke(*args):
            calls.append(("smoke", args[1], args[-1]))
            if smoke_fails:
                raise deploy.SmokeFailed("the hidden tests didn't run")

        with mock.patch.object(deploy, "remote_json", lambda box, path: left), \
                mock.patch.object(deploy, "live_release", lambda box: live), \
                mock.patch.object(deploy, "run", lambda box, cmd: calls.append(cmd)), \
                mock.patch.object(deploy, "verify", lambda *a: None), \
                mock.patch.object(deploy, "smoke", smoke), \
                mock.patch.object(deploy, "switch", lambda box, rel: calls.append(("switch", rel))), \
                mock.patch.object(deploy, "start", lambda *a: calls.append(("start", a[-1]))):
            return deploy.finish_unverified({}, "https://web", "https://meter", {}), calls

    def test_nothing_left_runs_nothing(self):
        self.assertEqual(self.finish({}, "/data/app/releases/a"), (True, []))

    def test_the_live_release_gets_its_smoke_test_then_the_marker_goes(self):
        ok, calls = self.finish({"release": "r/new", "previous": "r/old", "task": "t"}, "r/new")
        self.assertTrue(ok)
        self.assertEqual(calls, [("smoke", "r/new", "after"), f"rm -f {deploy.UNVERIFIED}"])

    def test_a_failed_smoke_test_rolls_back(self):
        ok, calls = self.finish({"release": "r/new", "previous": "r/old", "task": "t"}, "r/new", smoke_fails=True)
        self.assertFalse(ok)
        self.assertEqual(calls[1:], [("switch", "r/old"), ("start", "r/old"), f"rm -f {deploy.UNVERIFIED}"])

    def test_a_release_no_longer_live_only_drops_the_marker(self):
        ok, calls = self.finish({"release": "r/new", "previous": "r/old", "task": "t"}, "r/old")
        self.assertEqual((ok, calls), (True, [f"rm -f {deploy.UNVERIFIED}"]))


class SmokeRunsPruned(unittest.TestCase):
    def test_only_marked_smoke_runs_older_than_the_newest_few_are_listed_for_removal(self):
        with tempfile.TemporaryDirectory() as root:
            jobs = Path(root)
            runs = [("smoke-1-before", {"smoke": True}), ("smoke-1-after", {"smoke": True}),
                    ("smoke-2-before", {"smoke": True}), ("smoke-2-after", {"smoke": True}),
                    ("smoke-20261111-101500", {"owner": "a@example.com"}),  # a person's run on a repository named "smoke"
                    ("smoke-9-unmarked", None), ("quick-1", {"owner": "a@example.com", "smoke": True})]
            for age, (name, access) in enumerate(runs):
                (jobs / name).mkdir()
                if access is not None:
                    (jobs / name / "access.json").write_text(json.dumps(access))
                os.utime(jobs / name, (1_700_000_000 + age, 1_700_000_000 + age))  # listed oldest first
            listed = subprocess.run([sys.executable, "-c", deploy.OLD_SMOKE, str(jobs), "2"], capture_output=True,
                                    text=True, check=True).stdout.split()
            self.assertEqual(sorted(Path(p).name for p in listed), ["smoke-1-after", "smoke-1-before"])


class SmokeStaysAwake(unittest.TestCase):
    def test_the_smoke_run_keeps_its_sandbox_awake_whoever_is_watching(self):
        """A sandbox nobody calls goes on standby, which pauses a run inside it while its attempt's sandboxes go
        on: with the deploying machine stalled, a paused run found its agent ended and took it for a crash."""
        import inspect
        started = inspect.getsource(deploy.smoke)
        self.assertIn('"keepAlive": True', started)
        self.assertIn('"timeout": SMOKE_TIMEOUT', started)  # and bounded: awake no longer than the run may take

    def test_the_smoke_attempt_is_graded_like_the_pages_runs_in_one_try(self):
        import inspect
        started = inspect.getsource(deploy.smoke)
        self.assertIn("--tries 1", started)  # a failed try run again would only make the deploy slower
        self.assertNotIn("--judge", started)  # the page's runs have the judges a run picks by default, and so does this


class SmokeTask(unittest.TestCase):
    def test_the_smoke_runs_the_quick_task_with_the_fewest_changed_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            folders = []
            for name, lines, source in [("large", 770, True), ("smallest", 7, True), ("no-source", 3, False),
                                        ("small", 17, True)]:
                folder = Path(tmp) / name
                (folder / "environment").mkdir(parents=True)
                (folder / "task.toml").write_text(f'[task]\nid = "{name}"\nlines_changed = {lines}\n')
                (folder / "instruction.md").write_text(name)
                if source:
                    (folder / "environment" / "source.tar.gz").write_bytes(b"source")
                folders.append(folder)
            with mock.patch.object(deploy, "run", return_value=" ".join(f.name for f in folders)), \
                    mock.patch.object(deploy.tasks, "sample", return_value={"owner/repo": [1, 2, 3, 4]}), \
                    mock.patch.object(deploy.tasks, "collect", return_value=folders):
                self.assertEqual(deploy.copy_quick_tasks({}), "smallest")


class PageSandboxes(unittest.TestCase):
    def test_the_pages_runs_make_their_sandboxes_with_the_deploys_key_in_its_team(self):
        """Nobody connects a workspace of their own: every run's sandboxes are in the page's Baseten team."""
        from types import SimpleNamespace
        deployer = SimpleNamespace(key="can-make-sandboxes", team="team-one")
        with mock.patch.object(deploy, "client", return_value=deployer), mock.patch.object(deploy, "keychain", return_value=None):
            env = deploy.page_env({"BASETEN_API_KEY": "model-only"}, "https://page.example", "https://meter.example", 8766)
            deployer.team = None
            default_team = deploy.page_env({}, "https://page.example", "https://meter.example", None)
        self.assertEqual((env["BASETEN_SANDBOX_API_KEY"], env["BASETEN_TEAM_ID"], env["BASETEN_API_KEY"]),
                         ("can-make-sandboxes", "team-one", "model-only"))
        self.assertNotIn("BASETEN_TEAM_ID", default_team)  # the key's own team
        for settings in (env, deploy.SECRETS):
            self.assertFalse([name for name in settings if name.startswith("BL_") or "BLAXEL" in name])


class QuickTasksOnTheVolume(unittest.TestCase):
    def test_tasks_already_on_the_volume_are_not_collected_again(self):
        names = [f"{repo.replace('/', '__')}-{n}" for repo, prs in deploy.tasks.sample(True).items() for n in prs]
        sizes = "\n".join(f"{name} {100 + i} 1" for i, name in enumerate(names))
        answers = iter(["\n".join(names), sizes])
        with mock.patch.object(deploy, "run", lambda sandbox, command, timeout=300: next(answers)), \
                mock.patch.object(deploy.tasks, "collect", side_effect=AssertionError("collected again")):
            self.assertEqual(deploy.copy_quick_tasks({}), names[0])

    def test_the_smoke_task_is_the_smallest_with_its_source(self):
        self.assertEqual(deploy.smallest_task("a 50 0\nb 80 1\nc 60 1\n"), "c")


blaxel_host = sys.modules["blaxel_host"]


class BlaxelHost(unittest.TestCase):
    """The page's own sandbox on Blaxel: the deploy's Baseten-shaped requests become Blaxel's."""
    BODY = {"name": "pr-eval-host", "image": "tools-baseten/sandbox/pr-eval-host-abc:latest", "memory": 8192,
            "region": "us-pdx-1", "labels": {"app": "pr-eval-host"},
            "ports": [{"name": "web", "protocol": "HTTP", "target": 3000}, {"name": "meter", "protocol": "HTTP", "target": 8766}],
            "volumes": [{"name": "pr-eval-host-data", "mount_path": "/data", "read_only": False}],
            "lifecycle": {"expiration_policies": [{"type": "TTL_IDLE", "value": "30d", "action": "DELETE"},
                                                  {"type": "TTL_MAX_AGE", "value": "52w", "action": "DELETE"}]}}

    def test_a_sandbox_request_keeps_its_image_ports_and_volume_and_drops_the_idle_policy(self):
        # Blaxel's ttl-idle counts only standby changes as activity: a page running for weeks would be deleted.
        body = blaxel_host.sandbox_body(self.BODY)
        self.assertEqual(body["metadata"], {"name": "pr-eval-host", "labels": {"app": "pr-eval-host"}})
        self.assertEqual(body["spec"]["runtime"]["ports"][1], {"name": "meter", "target": 8766, "protocol": "HTTP"})
        self.assertEqual(body["spec"]["volumes"], [{"name": "pr-eval-host-data", "mountPath": "/data", "readOnly": False}])
        self.assertEqual(body["spec"]["lifecycle"], {"expirationPolicies": [{"type": "ttl-max-age", "value": "52w", "action": "delete"}]})
        self.assertNotIn("ttl", body["spec"]["runtime"])

    def test_a_preview_copy_gets_its_ttl(self):
        self.assertEqual(blaxel_host.sandbox_body({**self.BODY, "ttl": "7d"})["spec"]["runtime"]["ttl"], "7d")

    def test_a_volume_size_is_given_in_megabytes(self):
        self.assertEqual((blaxel_host.megabytes("30Gi"), blaxel_host.megabytes("512Mi")), (30720, 512))

    def test_a_sandbox_reads_as_the_deploy_reads_a_baseten_one(self):
        record = blaxel_host.sandbox_record({"metadata": {"name": "pr-eval-host", "url": "https://sbx.example",
                                                          "createdAt": "2026-12-09T00:00:00Z"}, "status": "DEPLOYED"})
        self.assertEqual((record["name"], record["status"], record["url"], record["created_at"]),
                         ("pr-eval-host", "DEPLOYED", "https://sbx.example", "2026-12-09T00:00:00Z"))

    def test_every_call_names_the_workspace_and_uses_the_key_as_is(self):
        client = blaxel_host.Client("bl-key", "tools-baseten")
        with mock.patch.object(blaxel_host.SandboxClient, "_send", return_value={}) as send:
            client.manage("GET", "/sandboxes")
        url, method = send.call_args.args
        self.assertEqual((url, method), ("https://api.blaxel.ai/v0/sandboxes", "GET"))
        self.assertEqual((send.call_args.kwargs["auth"], send.call_args.kwargs["headers"]),
                         ("bl-key", {"X-Blaxel-Workspace": "tools-baseten"}))

    def test_a_preview_is_made_only_when_missing(self):
        client = blaxel_host.Client("bl-key", "tools-baseten")
        calls = []

        def manage(method, path, body=None, allow=()):
            calls.append((method, path))
            return {"status": 404} if method == "GET" else {"spec": {"url": "https://web.example/"}}
        with mock.patch.object(client, "manage", manage):
            self.assertEqual(client.preview("pr-eval-host", "web", 3000), "https://web.example")
        self.assertEqual(calls, [("GET", "/sandboxes/pr-eval-host/previews/web"), ("POST", "/sandboxes/pr-eval-host/previews")])

    def test_an_application_binds_the_sandbox_and_serves_the_domain_once_verified(self):
        client = blaxel_host.Client("bl-key", "tools-baseten")
        sent = []

        def manage(method, path, body=None, allow=()):
            sent.append((method, path, body))
            return {} if method == "GET" else {"metadata": {"name": "model-eval"}}
        with mock.patch.object(client, "manage", manage):
            client.application("model-eval", "pr-eval-host", 3000, "us-pdx-1", domains=["model-eval.baseten.co"])
        method, path, body = sent[-1]
        self.assertEqual((method, path), ("PUT", "/applications/model-eval"))
        self.assertEqual(body["spec"]["extensions"], {blaxel_host.BIND: {"sandbox": "pr-eval-host"}})
        self.assertEqual(body["spec"]["urls"], [{"domain": "model-eval.baseten.co"}])

    def test_on_blaxel_the_pages_runs_still_use_the_baseten_team_and_never_get_the_blaxel_key(self):
        from types import SimpleNamespace
        page = blaxel_host.Client("bl-secret", "tools-baseten")
        runs = SimpleNamespace(key="baseten-sandbox-key", team="team-one")
        with mock.patch.object(deploy, "HOST", "blaxel"), mock.patch.object(deploy, "CLIENT", page), \
                mock.patch.object(deploy, "TRIALS", runs), mock.patch.object(deploy, "keychain", return_value=None):
            env = deploy.page_env({"BASETEN_API_KEY": "model-only"}, "https://page.example", "https://meter.example", 8766)
        self.assertEqual((env["BASETEN_SANDBOX_API_KEY"], env["BASETEN_TEAM_ID"]), ("baseten-sandbox-key", "team-one"))
        self.assertNotIn("bl-secret", json.dumps(env))

    def test_the_real_clients_say_how_old_their_sandbox_may_get(self):
        # The renew reads it from the real clients, not only from FakeSandboxes.
        from eval_sandbox import baseten
        self.assertEqual(baseten.Client("key", "team").max_age_days, 7)
        self.assertIsNone(blaxel_host.Client("bl-key", "workspace").max_age_days)

    def test_a_blaxel_sandbox_is_never_renewed(self):
        fake = FakeSandboxes("DEPLOYED", attached_polls=0)
        fake.box["created_at"] = "2020-01-01T00:00:00Z"  # years old: Baseten would recreate it
        fake.max_age_days = None
        with mock.patch.object(deploy, "CLIENT", fake), mock.patch.object(deploy, "busy", return_value=False):
            _, _, _, created = deploy.host(renew=True)
        self.assertFalse(created)
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
