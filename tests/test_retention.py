import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from eval_sandbox import app, config, judge, knowledge, rundir, runner
from eval_sandbox.config import Judge


def chat_reply(content: str):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}],
                                  "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode())


class TranscriptTest(unittest.TestCase):
    def test_a_graded_attempt_keeps_its_result_but_not_its_transcript(self):
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d)
            for name in [*rundir.TRANSCRIPT, "result.json", "agent.patch", "verifier.log", "proxy.log"]:
                (trial / name).write_text("x")
            with mock.patch.object(config, "KEEP_TRANSCRIPTS", False):
                rundir.forget(trial)
            self.assertEqual(sorted(p.name for p in trial.iterdir()),
                             ["agent.patch", "proxy.log", "result.json", "verifier.log"])

    def test_keeping_transcripts_is_a_choice_made_on_your_own_machine(self):
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d)
            for name in rundir.TRANSCRIPT:
                (trial / name).write_text("x")
            with mock.patch.object(config, "KEEP_TRANSCRIPTS", True):
                rundir.forget(trial)
            self.assertEqual(sorted(p.name for p in trial.iterdir()), sorted(rundir.TRANSCRIPT))

    def test_a_knowledge_answer_is_kept_only_in_its_result(self):
        sample = knowledge.load(knowledge.DEFAULT_TASKS)
        model = config.load()[0]["glm-5.4"]
        got = {"text": "the answer", "tokens": {"input": 10, "cached_input": 0, "output": 5}, "cost_usd": 0.001}
        verdict = {"verdict": "pass", "reason": "ok", "panel": []}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "KEEP_TRANSCRIPTS", False), \
                mock.patch.object(knowledge, "answer", return_value=got), \
                mock.patch.object(knowledge, "grade", return_value=verdict):
            result = knowledge.attempt(sample, sample.tasks[0], model, 1, Path(d), panel=mock.Mock())
            folder = Path(d) / "trials" / result["trial"]
            self.assertEqual([p.name for p in folder.iterdir()], ["result.json"])
            self.assertEqual(json.loads((folder / "result.json").read_text())["agent"]["final_message"], "the answer")

    def test_the_page_says_a_graded_attempts_trace_was_not_kept(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            trial = jobs / "run-1" / "trials" / "t-1"
            trial.mkdir(parents=True)
            (jobs / "run-1" / "run.json").write_text(json.dumps({"run_id": "run-1", "status": {"phase": "done"}}))
            (trial / "result.json").write_text("{}")
            with mock.patch.object(config, "KEEP_TRANSCRIPTS", False):
                self.assertIn("zero data retention", app.App(jobs).trace("run-1", "t-1")["error"])

    def test_a_graded_attempts_transcript_left_from_before_is_never_shown(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            trial = jobs / "run-1" / "trials" / "t-1"
            trial.mkdir(parents=True)
            (jobs / "run-1" / "run.json").write_text(json.dumps({"run_id": "run-1", "status": {"phase": "done"}}))
            (trial / "trace.json").write_text(json.dumps({"steps": ["kept from an earlier version"]}))
            (trial / "result.json").write_text("{}")
            with mock.patch.object(config, "KEEP_TRANSCRIPTS", False):
                self.assertIn("zero data retention", app.App(jobs).trace("run-1", "t-1")["error"])
            with mock.patch.object(config, "KEEP_TRANSCRIPTS", True):
                self.assertEqual(app.App(jobs).trace("run-1", "t-1"), {"steps": ["kept from an earlier version"]})

    def test_an_attempt_that_broke_after_its_agent_ran_keeps_no_transcript(self):
        model = config.load()[0]["glm-5.4"]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t__glm-5.4__1"

            def broken(*args):
                path.mkdir(parents=True)
                for name in ("prompt.md", "agent.jsonl", "agent.stderr"):
                    (path / name).write_text("x")
                raise ValueError("pr-eval broke")
            with mock.patch.object(runner, "run_trial", side_effect=broken), \
                    mock.patch.object(config, "KEEP_TRANSCRIPTS", False):
                result = runner.trial_runner([model], runner.Settings(), "r1")((SimpleNamespace(id="t"), model, 1, path))
            self.assertEqual(result["invalid_reason"], "runner-error")
            self.assertEqual(sorted(p.name for p in path.iterdir()), ["error.log", "result.json"])


class ProviderTest(unittest.TestCase):
    def test_openai_is_never_asked_to_keep_a_response(self):
        self.assertEqual(config.no_store("https://api.openai.com/v1"), {"store": False})
        self.assertEqual(config.no_store(config.BASETEN_URL), {})
        self.assertEqual(config.no_store("http://localhost:8080/v1"), {})

    def test_the_openai_judge_sends_store_false_and_the_baseten_one_does_not(self):
        for url, store in (("https://api.openai.com/v1", False), (config.BASETEN_URL, None)):
            sent = {}

            def respond(request, timeout):
                sent.update(json.loads(request.data))
                return chat_reply('{"verdict": "pass", "reason": "ok"}')
            with mock.patch.dict(os.environ, {"PR_EVAL_TEST_KEY": "k"}), \
                    mock.patch.object(judge.urllib.request, "urlopen", side_effect=respond):
                judge.ask_chat(Judge(model="m", base_url=url, api_key_env="PR_EVAL_TEST_KEY"), "system", "user")
            self.assertEqual(sent.get("store"), store, url)

    def test_a_knowledge_answer_from_openai_sends_store_false(self):
        model = config.load()[0]["gpt-6.2-sol"]
        sent = {}

        def respond(request, timeout):
            sent.update(json.loads(request.data))
            return chat_reply("the answer")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}), \
                mock.patch.object(knowledge.urllib.request, "urlopen", side_effect=respond):
            self.assertEqual(knowledge.answer_chat(model, "system", "user")["text"], "the answer")
        self.assertIs(sent["store"], False)

    def test_each_judge_is_known_by_whose_servers_it_calls(self):
        panel = config.load()[1]
        self.assertEqual({j.name: config.company(j.provider, j.base_url) for j in panel.judges},
                         {"Claude Opus 5.5": "anthropic", "GPT-6.1 Sol": "openai", "Kimi K3.1 Pro": "baseten"})

    def test_the_page_names_only_the_providers_its_admins_vouch_for(self):
        catalog, panel = config.load()
        with mock.patch.object(config, "ZDR_PROVIDERS", frozenset({"baseten"})):
            shown = app.App.retention(catalog, panel)
        self.assertEqual(shown["providers"], ["anthropic", "baseten", "openai"])
        self.assertEqual(shown["zdr"], ["baseten"])
        self.assertEqual(shown["judges_outside"], ["Claude Opus 5.5", "GPT-6.1 Sol"])
        with mock.patch.object(config, "ZDR_PROVIDERS", frozenset({"baseten", "anthropic", "openai"})):
            shown = app.App.retention(catalog, panel)
        self.assertEqual((shown["zdr"], shown["judges_outside"]), (["anthropic", "baseten", "openai"], []))

    def test_baseten_keeps_nothing_whoever_s_key_it_is(self):
        self.assertIn("baseten", config.ZDR_PROVIDERS)


if __name__ == "__main__":
    unittest.main()
