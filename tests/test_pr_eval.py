"""pr-eval unit tests: no Docker, no network, no keys."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval_sandbox import app, cli, config, judge, pi, pipeline, report, rundir, runner, runtime, tasks, trace  # noqa: E402
from eval_sandbox.config import Judge, Model, Panel  # noqa: E402

WEB = Path(__file__).resolve().parents[1] / "web"


def web_source(entry: str) -> str:
    """A web/ source file, or every file under a web/ folder, as one string."""
    full = WEB / entry
    paths = sorted(p for p in full.rglob("*") if p.is_file()) if full.is_dir() else [full]
    return "\n".join(p.read_text() for p in paths)


def mock_env(**values):
    from unittest import mock
    return mock.patch.dict("os.environ", values)


KEY = "test-real-key-" + "0123456789abcdef"  # stands in for a company model key


def baseten_model() -> Model:
    return Model(key="glm-5.3", label="GLM-5.3", kind="open", provider="baseten", model="zai-org/GLM-5.3",
                 effort="high", prices={"zai-org/GLM-5.3": {"input": 1.40, "cached_input": 0.14, "output": 4.40}})


def anthropic_model() -> Model:
    return Model(key="claude-opus", label="Claude Opus 5.5", kind="closed", provider="anthropic",
                 model="claude-opus-5-5", effort="high",
                 prices={"claude-opus-5-5": {"input": 4.0, "cache_write": 5.0, "cache_write_1h": 8.0,
                                             "cached_input": 0.2, "output": 20.0},
                         "claude-haiku-4-5": {"input": 1.0, "cached_input": 0.1, "output": 5.0}})


class ConfigTest(unittest.TestCase):
    def test_catalog_parses_dotted_keys(self):
        models, judge = config.load()
        self.assertIn("glm-5.3", models)  # a bare TOML key would have split at the dot
        self.assertEqual(models["glm-5.3"].model, "zai-org/GLM-5.3")
        self.assertEqual(models["claude-opus"].kind, "closed")
        for model in models.values():
            self.assertIn(model.model, model.prices, f"{model.key} has no price for its own id")
        self.assertEqual([j.model for j in judge.judges], ["claude-opus-5-5", "gpt-6.1-sol", "moonshotai/Kimi-K3.1-Pro"])
        self.assertEqual(judge.chair.model, "moonshotai/Kimi-K3.1-Pro")

    def test_closed_models_name_their_maker(self):
        # The report says who serves each model it compares: Baseten for an open one, a closed one's maker.
        models, _ = config.load()
        self.assertEqual(models["claude-opus"].maker, "Anthropic")
        for model in models.values():
            if model.kind == "closed":
                self.assertTrue(model.maker, f"{model.key} names no maker")

    def test_new_runs_offer_the_standard_glm_and_deepseek_not_their_fast_variants(self):
        models, _ = config.load()
        self.assertEqual(pipeline.DEFAULT_MODELS, ["claude-opus", "deepseek-v4.1-flash", "glm-5.4"])
        self.assertTrue(set(pipeline.DEFAULT_MODELS) <= set(models))
        self.assertEqual(models["glm-5.4"].model, "zai-org/GLM-5.4")
        self.assertEqual(models["glm-5.3"].model, "zai-org/GLM-5.3")
        self.assertEqual(models["deepseek-v4.1-flash"].model, "deepseek-ai/DeepSeek-V4.1-Flash-1017")
        self.assertEqual(models["deepseek-v4.1-flash"].label, "DeepSeek V4.1 Flash 1017")
        self.assertEqual([m.key for m in models.values() if "fast" in m.key.lower() or "fast" in m.model.lower()], [])
        for old, new in pipeline.RETIRED.items():
            self.assertNotIn(old, models)
            self.assertIn(new, models)

    def test_glm_5_4_is_the_default_glm_and_glm_5_3_stays_offered(self):
        models, _ = config.load()
        self.assertNotIn("glm-5.3", pipeline.DEFAULT_MODELS)
        self.assertNotIn("glm-5.3", pipeline.RETIRED)
        self.assertEqual(list(models).index("glm-5.4") + 1, list(models).index("glm-5.3"))
        self.assertEqual(models["glm-5.4"].estimate_from, ["glm-5.3"])
        self.assertAlmostEqual(models["glm-5.4"].price({"zai-org/GLM-5.4": {"inputTokens": 1_000_000, "outputTokens": 1_000_000}}),
                               1.40 + 4.40)
        entry, = pi.models_json(models["glm-5.4"], "http://relay")["providers"]["baseten"]["models"]
        self.assertEqual((entry["id"], entry["contextWindow"], entry["maxTokens"]), ("zai-org/GLM-5.4", 1048576, 262144))

    def test_price_from_table(self):
        usage = {"zai-org/GLM-5.3": {"inputTokens": 1_000_000, "cacheReadInputTokens": 1_000_000, "outputTokens": 100_000}}
        self.assertAlmostEqual(baseten_model().price(usage), 1.40 + 0.14 + 0.44)

    def test_dated_model_ids_match_their_prefix(self):
        usage = {"claude-haiku-4-5-20251001": {"inputTokens": 1_000_000, "outputTokens": 0}}
        self.assertAlmostEqual(anthropic_model().price(usage), 1.0)

    def test_one_hour_cache_writes_cost_more(self):
        usage = {"claude-opus-5-5": {"cacheCreationInputTokens": 2_000_000, "cacheCreation1hInputTokens": 1_000_000}}
        self.assertAlmostEqual(anthropic_model().price(usage), 5.0 + 8.0)

    def test_unknown_model_is_unpriced_not_free(self):
        self.assertIsNone(baseten_model().price({"someone/else": {"inputTokens": 10, "outputTokens": 10}}))

    def test_a_run_keeps_the_models_it_recorded(self):
        model = baseten_model()
        model.max_concurrent = 2
        self.assertEqual(Model.from_dict(json.loads(json.dumps(model.as_dict()))), model)

    def test_a_misspelled_setting_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "models.toml"
            path.write_text('[models.m]\nkind = "open"\nprovider = "baseten"\nmodel = "m"\nmax_concurent = 2\n'
                            '[judge]\n[[judge.panel]]\nmodel = "j"\nbase_url = "http://x"\napi_key_env = "K"\n')
            with self.assertRaises(SystemExit) as caught:
                config.load(path)
        self.assertIn("max_concurent", str(caught.exception))

    def test_a_config_from_before_panels_has_its_one_judge(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "models.toml"
            path.write_text('[models.m]\nkind = "open"\nprovider = "baseten"\nmodel = "m"\n'
                            '[judge]\nmodel = "j"\nlabel = "J"\neffort = "high"\nbase_url = "http://x/"\napi_key_env = "K"\n')
            _, panel = config.load(path)
        self.assertEqual([(j.model, j.base_url, j.effort) for j in panel.judges], [("j", "http://x", "high")])
        self.assertIsNone(panel.chair)


class CostTest(unittest.TestCase):
    def test_anthropic_uses_claude_codes_list_price(self):
        usage = {"claude-opus-5-5": {"inputTokens": 20, "outputTokens": 3839, "cacheReadInputTokens": 204617,
                                     "cacheCreationInputTokens": 27462, "costUSD": 0.3374794, "costBasis": "list"}}
        cost, source = runner.agent_cost(anthropic_model(), usage)
        self.assertAlmostEqual(cost, 0.3374794)
        self.assertEqual(source, "claude-code-list-price")

    def test_open_model_ignores_claude_codes_figure(self):
        usage = {"zai-org/GLM-5.3": {"inputTokens": 79205, "outputTokens": 11520, "cacheReadInputTokens": 1225600,
                                     "costUSD": 1.296825, "costBasis": "unknown"}}
        cost, source = runner.agent_cost(baseten_model(), usage)
        self.assertEqual(source, "price-table")
        self.assertAlmostEqual(cost, (79205 * 1.40 + 1225600 * 0.14 + 11520 * 4.40) / 1e6)


class AgentScriptTest(unittest.TestCase):
    def test_gpt_uses_the_same_harness_and_only_the_relay_holds_the_key(self):
        m = config.load()[0]["gpt-6.2-sol"]
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "unit-test-credential"}, clear=True):
            env, auth = config.sandbox_credential(config.credential_env(m))
        self.assertNotIn("unit-test-credential", str(env))
        self.assertEqual(auth, {"Authorization": "Bearer unit-test-credential"})
        relay, script, harness = runner.agent_script(m, "https://meter.example")
        self.assertIn("--upstream https://meter.example/openai/v1", relay)
        self.assertIn('--model gpt-6.2-sol', script)
        self.assertIn('ANTHROPIC_AUTH_TOKEN="$OPENAI_API_KEY"', script)
        self.assertEqual(harness["ANTHROPIC_DEFAULT_HAIKU_MODEL"], m.model)

    def test_gpt_report_prices_each_call_at_its_own_context_length(self):
        m = config.load()[0]["gpt-6.2-sol"]
        usage = {"input_tokens": 180_000, "cache_read_input_tokens": 10_000,
                 "cache_creation_input_tokens": 10_000, "output_tokens": 4000}
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "proxy.log"
            line = "turn=1 /v1/messages shape=responses effort=high -> 200 in 1s usage=" + json.dumps(usage)
            log.write_text((line + "\n") * 2)
            result = runner.price_agent({}, m, Path(d) / "agent.jsonl", log)
        self.assertEqual(result["tokens"]["input"], 360_000)
        self.assertAlmostEqual(result["cost_usd"], 2 * (180_000 * 2 + 10_000 * .1 + 10_000 * 2.5 + 4000 * 10) / 1e6)

    def test_an_open_model_goes_through_the_relay_with_web_tools_off(self):
        relay, script, env = runner.agent_script(baseten_model())
        self.assertIn("proxy.py --upstream https://inference.baseten.co/v1 --effort high ", relay)
        self.assertIn(f"--socket {runner.RELAY_SOCKET}", relay)
        self.assertIn("--disallowedTools WebFetch,WebSearch", script)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{runner.PROXY_PORT}")
        self.assertEqual(env["ANTHROPIC_SMALL_FAST_MODEL"], "zai-org/GLM-5.3")
        self.assertNotIn("BASETEN_API_KEY=", relay + script)  # keys arrive through the process environment

    def test_a_claude_models_requests_go_through_the_relay_as_they_are(self):
        relay, script, env = runner.agent_script(anthropic_model())
        self.assertIn("proxy.py --upstream https://api.anthropic.com --socket", relay)
        self.assertNotIn("--effort", relay)  # nothing to translate or force: Claude Code speaks to its own API
        self.assertEqual(env["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{runner.PROXY_PORT}")
        self.assertIn("--model claude-opus-5-5", script)

    def test_the_agent_runs_in_a_jail_whose_one_way_out_is_the_relay(self):
        for model in (baseten_model(), anthropic_model()):
            relay, script, _ = runner.agent_script(model)
            self.assertIn(f"exec {runner.JAIL} --net none --bridge {runner.PROXY_PORT}={runner.RELAY_SOCKET} -- claude -p", script)
            self.assertNotIn("jail.py", relay)  # the relay stays outside, where the provider can be reached
            self.assertEqual(script.count("claude -p"), 1)

    def test_through_the_meter_the_relay_calls_the_meter_not_the_provider(self):
        relay, _, env = runner.agent_script(baseten_model(), "https://meter.example")
        self.assertIn("--upstream https://meter.example/baseten/v1 ", relay)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{runner.PROXY_PORT}")

    def test_stream_keeps_final_usage(self):
        self.assertIn("--include-partial-messages", runner.agent_script(anthropic_model())[1])

    def test_every_step_is_jailed_and_only_installing_dependencies_gets_the_network(self):
        from unittest import mock
        done = runner.runtime.Execution(0, "", "")
        with mock.patch.object(runner.runtime, "execute", return_value=done) as run:
            runner.sh("trial", "pytest -q", timeout=9)
            runner.sh("trial", "pip install .", timeout=9, network=True)
        offline, online = (call.args[1] for call in run.call_args_list)
        self.assertEqual(offline, f"{runner.JAIL} --net none -- bash -c 'pytest -q'")
        self.assertEqual(online, f"{runner.JAIL} --net host -- bash -c 'pip install .'")
        # A sandbox that can't make the jail loses the attempt to infrastructure; the step never ran unjailed.
        refused = runner.runtime.Execution(1, "", "pr-eval jail: no namespaces of its own for the command: Operation not permitted")
        with mock.patch.object(runner.runtime, "execute", return_value=refused), \
                self.assertRaisesRegex(runner.runtime.RuntimeError, "can't keep a step off the network"):
            runner.sh("trial", "pytest -q", timeout=9)


class PiTest(unittest.TestCase):
    """Pi, the harness every model runs in by default: how it starts, and what is read back from its log."""

    @staticmethod
    def answer(*blocks, stop="toolUse", error=None, **usage):
        message = {"role": "assistant", "content": list(blocks), "model": "zai-org/GLM-5.3", "stopReason": stop,
                   "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, **usage}}
        return {"type": "message_end", "message": {**message, **({"errorMessage": error} if error else {})}}

    @staticmethod
    def log(d, events) -> Path:
        path = Path(d) / "agent.jsonl"
        path.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events))  # as Pi writes it
        return path

    def test_each_model_speaks_its_own_api_through_the_relay_from_the_jail(self):
        gpt = config.load()[0]["gpt-6.2-sol"]
        for model in (baseten_model(), anthropic_model(), gpt):
            with self.subTest(model.key):
                relay, script, env = runner.agent_script(model, harness=pi.NAME)
                # The relay only signs each call and passes it on: nothing to translate, no effort to force.
                self.assertIn(f"proxy.py --upstream {config.PROVIDER_URLS[model.provider]} --socket {runner.RELAY_SOCKET}", relay)
                self.assertNotIn("--effort", relay)
                self.assertIn(f"exec {runner.JAIL} --net none --bridge {runner.PROXY_PORT}={runner.RELAY_SOCKET} -- "
                              f"pi --mode json --no-session --no-approve --model {model.provider}/{model.model} "
                              f"--thinking {model.effort} ", script)
                self.assertIn(f">{pi.CONFIG_DIR}/models.json", script)
                self.assertEqual(pi.models_json(model, f"http://127.0.0.1:{runner.PROXY_PORT}"),
                                 {"providers": {model.provider: {"baseUrl": f"http://127.0.0.1:{runner.PROXY_PORT}"}}})
                self.assertEqual(env, pi.ENV)  # its own config, offline, and no key

    def test_a_model_pis_catalog_lacks_comes_with_its_limits(self):
        muse = config.load()[0]["muse-spark"]
        entry, = pi.models_json(muse, "http://relay")["providers"]["baseten"]["models"]
        self.assertEqual((entry["id"], entry["api"], entry["contextWindow"], entry["maxTokens"]),
                         (muse.model, "openai-completions", 1048576, 262144))
        self.assertFalse(entry["compat"]["supportsStore"])

    def test_a_claude_subscription_token_is_pis_oauth_token(self):
        self.assertEqual(pi.credential_env({"CLAUDE_CODE_OAUTH_TOKEN": "pr-eval-placeholder-x"}),
                         {"ANTHROPIC_OAUTH_TOKEN": "sk-ant-oat01-pr-eval-placeholder-x"})
        self.assertEqual(pi.credential_env({"BASETEN_API_KEY": "p"}), {"BASETEN_API_KEY": "p"})

    def test_pis_log_gives_the_report_the_same_numbers_as_claude_codes(self):
        with tempfile.TemporaryDirectory() as d:
            summary = pi.summarize(self.log(d, [
                {"type": "harness", "name": "pi", "version": "1.6.0"},
                {"type": "auto_retry_start", "attempt": 1, "delayMs": 2000, "errorMessage": "429: slow down"},
                self.answer({"type": "thinking", "thinking": "look"},
                            {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": "ls"}},
                            input=1000, output=100),
                {"type": "message_end", "message": {"role": "toolResult", "toolCallId": "c1", "toolName": "bash",
                                                    "content": [{"type": "text", "text": "a.py"}], "isError": False}},
                self.answer({"type": "text", "text": "Fixed it."}, stop="stop", input=200, output=20, cacheRead=1000),
                {"type": "agent_end"},
            ]), baseten_model())
        self.assertEqual((summary["harness_version"], summary["subtype"], summary["is_error"], summary["num_turns"]),
                         ("1.6.0", "success", False, 2))
        self.assertEqual((summary["tool_calls"], summary["final_message"]), ({"bash": 1}, "Fixed it."))
        self.assertEqual((summary["api_retries"], summary["rate_limited_retries"], summary["retry_wait_seconds"]), (1, 1, 2.0))
        self.assertEqual(runner.token_totals(summary["model_usage"]),
                         {"input": 1200, "cached_input": 1000, "cache_write": 0, "output": 120})
        self.assertAlmostEqual(summary["cost_usd"], (1200 * 1.40 + 1000 * 0.14 + 120 * 4.40) / 1e6)

    def test_an_error_pi_gave_up_on_is_a_provider_error_and_a_run_cut_off_has_no_end(self):
        with tempfile.TemporaryDirectory() as d:
            failed = pi.summarize(self.log(d, [self.answer(stop="error", error='429: {"error": "rate limited"}'),
                                               {"type": "agent_end"}]), baseten_model())
            cut = pi.summarize(self.log(d, [self.answer({"type": "text", "text": "Still going"}, input=10, output=5)]),
                               baseten_model())
        self.assertEqual((failed["subtype"], failed["is_error"]), ("error", True))
        self.assertTrue(runner.PROVIDER_ERROR.search(failed["final_message"]))
        self.assertNotIn("subtype", cut)  # the time limit stopped it: no answer to judge it by
        self.assertEqual(cut["cost_source"], "rebuilt-partial")

    def test_the_kept_log_holds_each_message_once(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.log(d, [{"type": "message_update", "message": {"content": "partial"}},
                                {"type": "tool_execution_update", "partialResult": "x"},
                                self.answer({"type": "text", "text": "done"}, stop="stop"),
                                {"type": "turn_end", "message": {"content": "again"}},
                                {"type": "agent_end", "messages": [{"role": "user"}]}])
            pi.compact(path)
            kept = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual([e["type"] for e in kept], ["message_end", "turn_end", "agent_end"])
        self.assertEqual(kept[1:], [{"type": "turn_end"}, {"type": "agent_end"}])


class FirstMessageTest(unittest.TestCase):
    def test_the_first_message_says_how_the_change_is_checked_without_naming_the_tests(self):
        for test, files in (("python -m pytest -q tests/test_parser.py 'tests/test_more.py'",
                             ["tests/test_parser.py", "tests/test_more.py"]),
                            ("go test -count=1 ./parser ./more", ["parser/parser_test.go", "more/more_test.go"])):
            task = SimpleNamespace(instruction="Fix the parser.\n\n## Names the tests use\n- `Parse`\n",
                                   meta={"task": {"repo": "public/example"},
                                         "verifier": {"test": test, "test_files": files}})
            with self.subTest(test):
                message = runner.first_message(task, 3600)
                self.assertIn("a checkout of the public/example repository: the current directory", message)
                self.assertIn(f"\n    {test.split(' ')[0]} ", message)
                self.assertEqual(message.count("<the pull request's tests>"), 1)
                for hidden in ("parser.py", "test_more", "./parser", "./more"):
                    self.assertNotIn(hidden, message)
                for said in ("There is no network", "You have an hour", "Nobody is available", "Names the tests use"):
                    self.assertIn(said, message)
        self.assertEqual(runner.duration(1800), "30 minutes")


class ParsingTest(unittest.TestCase):
    def test_diff_stats(self):
        self.assertEqual(runner.diff_stats("3\t1\tsrc/a.py\n-\t-\tlogo.png\n10\t0\ttests/t.py\n"),
                         {"files": 3, "added": 13, "removed": 1})

    def test_test_summary_lines(self):
        self.assertIn("2 failed", runner.test_summary("x\n== 2 failed, 10 passed in 1.2s ==\n"))
        # pytest -q has no ===, and stderr comes after it: the verdict, not stderr's last line
        self.assertEqual(runner.test_summary("FAILED t.py::a\n1 failed, 3 passed in 2.10s\n  return result\n"),
                         "1 failed, 3 passed in 2.10s")
        self.assertEqual(runner.test_summary("ERROR t.py\n1 error in 0.50s\n  return result\n"), "1 error in 0.50s")
        self.assertEqual(runner.test_summary("ok  \tgithub.com/x/y\t0.1s\nok  \tgithub.com/x/z\t0.1s\n"), "2 packages ok")
        self.assertTrue(runner.test_summary("ok  \tx/y\t0.1s\nFAIL\tx/z\t0.2s\n").startswith("1 of 2 packages failed"))
        # vitest prints its summary above the failure details, in color
        vitest = "\x1b[31m Test Files  1 failed (1)\n      Tests  2 failed | 9 passed (11)\n" + "detail\n" * 80
        self.assertEqual(runner.test_summary(vitest), "Tests  2 failed | 9 passed (11)")

    def test_stream_summary(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "agent.jsonl"
            path.write_text("\n".join(json.dumps(e) for e in [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
                {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "result": "done",
                 "modelUsage": {"m": {"inputTokens": 1, "outputTokens": 2}}},
            ]) + "\nnot json\n")
            summary = runner.summarize_stream(path)
        self.assertEqual(summary["tool_calls"], {"Bash": 1})
        self.assertEqual(summary["num_turns"], 2)
        self.assertEqual(runner.token_totals(summary["model_usage"])["output"], 2)


def assistant(message_id, model="claude-opus-5-5", output=1, **usage):
    return {"type": "assistant", "parent_tool_use_id": None,
            "message": {"id": message_id, "model": model, "content": [{"type": "text", "text": "x"}],
                        "usage": {"input_tokens": 10, "cache_read_input_tokens": 1000,
                                  "cache_creation_input_tokens": 100, "output_tokens": output,
                                  "cache_creation": {"ephemeral_1h_input_tokens": 100}, **usage}}}


def stream_event(kind, **fields):
    return {"type": "stream_event", "parent_tool_use_id": None, "event": {"type": kind, **fields}}


class StoppedRunTest(unittest.TestCase):
    """An attempt stopped at the time limit has no `result` event; its cost comes from the log."""

    def write(self, d, events):
        path = Path(d) / "agent.jsonl"
        path.write_text("\n".join(json.dumps(e, separators=(",", ":")) for e in events) + "\n")
        return path

    def test_output_comes_from_message_deltas(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.write(d, [
                stream_event("message_start", message={"id": "m1"}), assistant("m1"), assistant("m1"),
                stream_event("message_delta", usage={"output_tokens": 500}),
                stream_event("message_start", message={"id": "m2"}), assistant("m2"),  # cut off here
                assistant("s", model="<synthetic>"),
            ])
            usage, complete = runner.rebuild_usage(path, anthropic_model())
        self.assertTrue(complete)
        self.assertEqual(list(usage), ["claude-opus-5-5"])
        counts = usage["claude-opus-5-5"]
        self.assertEqual((counts["inputTokens"], counts["cacheReadInputTokens"], counts["outputTokens"]), (20, 2000, 501))
        self.assertEqual(counts["cacheCreation1hInputTokens"], 200)

    def test_without_deltas_output_is_partial(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.write(d, [assistant("m1"), assistant("m2")])
            agent = runner.price_agent({"timed_out": True}, anthropic_model(), path)
        self.assertEqual(agent["cost_source"], "rebuilt-partial")
        self.assertEqual(agent["tokens"]["input"], 20)
        self.assertGreater(agent["cost_usd"], 0)

    def test_proxy_log_gives_open_model_output(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.write(d, [assistant("m1", model="zai-org/GLM-5.3", cache_creation_input_tokens=0,
                                            cache_creation={})])
            proxy = Path(d) / "proxy.log"
            proxy.write_text("proxy listening\nturn=1 /v1/messages -> 200 in=1010 out=700\n"
                             "turn=2 /v1/messages -> 429 in=None out=None\n")
            agent = runner.price_agent({"timed_out": True}, baseten_model(), path, proxy)
        self.assertEqual(agent["cost_source"], "rebuilt")
        self.assertEqual(agent["tokens"]["output"], 700)
        self.assertAlmostEqual(agent["cost_usd"], (10 * 1.40 + 1000 * 0.14 + 700 * 4.40) / 1e6)

    def test_served_model_id_is_priced_as_the_configured_model(self):
        # A served deployment answered as "glm-53-sgl-agg-fast"; the table prices "zai-org/GLM-5.3".
        with tempfile.TemporaryDirectory() as d:
            path = self.write(d, [assistant("m1", model="glm-53-sgl-agg-fast", cache_creation_input_tokens=0,
                                            cache_creation={})])
            proxy = Path(d) / "proxy.log"
            proxy.write_text("turn=1 /v1/messages -> 200 in=1010 out=700\n")
            agent = runner.price_agent({"timed_out": True}, baseten_model(), path, proxy)
        self.assertEqual(list(agent["model_usage"]), ["zai-org/GLM-5.3"])
        self.assertEqual(agent["cost_source"], "rebuilt")
        self.assertAlmostEqual(agent["cost_usd"], (10 * 1.40 + 1000 * 0.14 + 700 * 4.40) / 1e6)

    def test_finished_run_keeps_claude_codes_figures(self):
        usage = {"zai-org/GLM-5.3": {"inputTokens": 1_000_000, "outputTokens": 0}}
        agent = runner.price_agent({"model_usage": usage}, baseten_model(), Path("/nonexistent"))
        self.assertEqual((agent["cost_source"], agent["cost_usd"]), ("price-table", 1.40))

    def test_compaction_drops_token_deltas_only(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.write(d, [stream_event("message_start", message={"id": "m1"}),
                                  *[stream_event("content_block_delta", delta={"text": "x"})] * 50,
                                  assistant("m1"), stream_event("message_delta", usage={"output_tokens": 9})])
            runner.compact_stream(path)
            kinds = [(e["type"], (e.get("event") or {}).get("type")) for e in map(json.loads, path.read_text().splitlines())]
        self.assertEqual(kinds, [("stream_event", "message_start"), ("assistant", None),
                                 ("stream_event", "message_delta")])


class RecipeTest(unittest.TestCase):
    def test_recipes_cover_the_sample_languages(self):
        self.assertIn("go test", tasks.recipe("go-chi/chi", "Go", [])["test"])
        self.assertIn("pytest", tasks.recipe("someone/any-python-repo", "Python", [])["test"])
        hono = tasks.recipe("honojs/hono", "TypeScript", ["src/a.test.ts", "README.md"], {"packageManager": "pnpm@9.1.0"})
        self.assertIn("src/a.test.ts", hono["test"])
        self.assertNotIn("README.md", hono["test"])
        self.assertTrue(hono["setup"].startswith("corepack pnpm@9.1.0 install"))
        grafana = tasks.recipe("grafana/grafana", "TypeScript", ["pkg/a/x_test.go", "pkg/a/y_test.go", "pkg/b/z_test.go"],
                               imports=["k8s.io/api/core/v1"])
        self.assertEqual(grafana["test"], "go test -count=1 -timeout=600s ./pkg/a ./pkg/b")
        self.assertIn("go list -e -deps -test ./pkg/a ./pkg/b k8s.io/api/core/v1 ", grafana["setup"])
        self.assertEqual(grafana["memory"], 16384)
        with self.assertRaises(tasks.Skip):
            tasks.recipe("grafana/grafana", "TypeScript", ["public/app/a.test.tsx"])
        posthog = tasks.recipe("PostHog/posthog", "Python", ["posthog/test/test_a.py", "frontend/src/a.test.ts"])
        self.assertTrue(posthog["test"].endswith("pytest -q --tb=short -p no:cacheprovider posthog/test/test_a.py"))
        self.assertIn("UV_LINK_MODE=hardlink", posthog["setup"])
        self.assertEqual(posthog["memory"], 16384)
        with self.assertRaises(tasks.Skip):
            tasks.recipe("PostHog/posthog", "Python", ["frontend/src/a.test.ts"])
        with self.assertRaises(tasks.Skip):
            tasks.recipe("someone/rust", "Rust", [])

    def test_a_repository_that_needs_a_bigger_sandbox_gets_one(self):
        grafana = SimpleNamespace(meta={"environment": {"memory_mb": 16384}})
        self.assertEqual(runner.sandbox_memory(grafana, runner.Settings(memory=4096)), 16384)
        self.assertEqual(runner.sandbox_memory(grafana, runner.Settings(memory=32768)), 32768)
        self.assertEqual(runner.sandbox_memory(SimpleNamespace(meta={"environment": {}}), runner.Settings()), 4096)

    def test_sample_list_parses(self):
        sample = tasks.sample()
        self.assertEqual(sum(map(len, sample.values())), 42)
        self.assertIn(1159, sample["go-chi/chi"])

    def test_the_quick_sample_is_posthog_pull_requests_with_a_large_one(self):
        quick = tasks.sample(quick=True)
        self.assertEqual(list(quick), ["PostHog/posthog"])
        self.assertEqual(len(set(quick["PostHog/posthog"])), 11)
        self.assertIn(140688, quick["PostHog/posthog"])  # 770 lines in 10 files, beside ten small ones
        self.assertEqual(pipeline.Request(quick=True).describe(), "the quick sample")
        self.assertTrue(pipeline.default_name(pipeline.Request(quick=True)).startswith("quick-"))

    def test_the_quick_sample_card_counts_only_the_prs_a_run_keeps(self):
        statuses = {1: "valid", 2: "request-misses-tests", 3: "reference-fails", 4: "sandbox-error: boom", 5: None}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(tasks, "DEFAULT_TASKS", Path(d)), \
                mock.patch.object(tasks, "sample", return_value={"o/r": list(statuses)}):
            for n, status in statuses.items():
                if status:
                    (Path(d) / f"o__r-{n}" / "validation").mkdir(parents=True)
                    (Path(d) / f"o__r-{n}" / "validation" / "result.json").write_text(json.dumps({"status": status}))
            quick = app.quick_sample()
        self.assertEqual(quick["tasks"], 3)  # the screened-out and the failing ones are left out; a sandbox error runs again
        self.assertEqual((quick["repos"], quick["names"], quick["at_once"]), (1, ["o/r"], app.QUICK_CONCURRENCY))

    def test_the_quick_sample_card_says_its_mix_of_sizes(self):
        sizes = {1: "small", 2: "large", 3: "small", 4: "large", 5: None}  # 3 is left out; 5 isn't collected yet
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(tasks, "DEFAULT_TASKS", Path(d)), \
                mock.patch.object(tasks, "sample", return_value={"o/r": list(sizes)}):
            for n, size in sizes.items():
                (Path(d) / f"o__r-{n}" / "validation").mkdir(parents=True)
                if size:
                    (Path(d) / f"o__r-{n}" / "task.toml").write_text(f'[task]\nsize_bucket = "{size}"\n')
            (Path(d) / "o__r-3" / "validation" / "result.json").write_text(json.dumps({"status": "reference-fails"}))
            quick = app.quick_sample()
        self.assertEqual(list(quick["sizes"].items()), [("small", 1), ("large", 2)])  # small first, then up

    def test_spread_mixes_repositories(self):
        rows = [{"repo": "a", "n": i} for i in range(5)] + [{"repo": "b", "n": i} for i in range(5)]
        picked = tasks.spread(rows, 4)
        self.assertEqual(sorted(r["repo"] for r in picked), ["a", "a", "b", "b"])


class CollectTest(unittest.TestCase):
    """A merged PR in a throwaway repository, exported the way `pr-eval collect` does it."""

    def setUp(self):
        import subprocess
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name) / "repo"
        self.repo.mkdir()

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo,
                                  check=True, capture_output=True, text=True).stdout.strip()
        self.git = git
        (self.repo / "tests").mkdir()
        (self.repo / "lib.py").write_text("def double(x):\n    return x\n")
        (self.repo / "tests" / "test_lib.py").write_text("old test\n")
        (self.repo / "tests" / "test_gone.py").write_text("removed by the PR\n")
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("commit", "-qm", "base")
        self.base = git("rev-parse", "HEAD")
        git("checkout", "-qb", "fix")
        (self.repo / "lib.py").write_text("def double(x):\n    return 2 * x\n")
        (self.repo / "tests" / "test_lib.py").write_text("hidden test: double(2) == 4\n")
        git("rm", "-q", "tests/test_gone.py")
        git("commit", "-qam", "fix")
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", "fix", "-m", "merge")
        self.pr = {"number": 7, "title": "Fix double", "body": "Fixes #3", "merge_commit_sha": git("rev-parse", "HEAD"),
                   "html_url": "https://github.com/o/r/pull/7", "merged_at": "2026-10-01T00:00:00Z"}
        self.out = Path(self.dir.name) / "tasks"
        self.out.mkdir()

    def tearDown(self):
        self.dir.cleanup()

    def export(self, commits=(), mirror=None, **kwargs):
        from unittest import mock
        issue = {"title": "double() returns its input", "body": "double(2) should be 4, but it returns 2. " * 3}

        def github(endpoint):
            return [{"commit": {"message": m}} for m in commits] if endpoint.endswith("/commits?per_page=100") else issue
        with mock.patch.object(tasks, "gh", side_effect=github):
            return tasks.export_task(mirror or self.repo / ".git", "o/r", "Python", self.pr, self.out, **kwargs)

    def test_go_imports_leave_out_the_standard_library(self):
        (self.repo / "a.go").write_text('package a\n\nimport (\n\t"fmt"\n\tv1 "k8s.io/api/core/v1"\n)\n\n'
                                        'import "github.com/x/y"\n')
        self.git("add", "a.go")
        self.git("commit", "-qm", "go")
        self.assertEqual(tasks.go_imports(self.repo / ".git", "HEAD", ["a.go", "missing.go"]),
                         ["github.com/x/y", "k8s.io/api/core/v1"])

    def test_the_answer_stays_out_of_the_agents_copy(self):
        import tarfile
        task = tasks.load(self.export())
        with tarfile.open(task.path / "environment" / "source.tar.gz") as tar:
            source = {m.name: tar.extractfile(m).read().decode() for m in tar.getmembers() if m.isfile()}
        self.assertEqual(source["lib.py"], "def double(x):\n    return x\n")
        self.assertEqual(source["tests/test_lib.py"], "old test\n")
        self.assertEqual((task.path / "tests/files/tests/test_lib.py").read_text(), "hidden test: double(2) == 4\n")
        self.assertEqual((task.path / "tests/deleted.txt").read_text(), "tests/test_gone.py\n")
        self.assertIn("+    return 2 * x", (task.path / "solution/reference.patch").read_text())
        self.assertEqual(task.meta["task"]["base_sha"], self.base)
        self.assertEqual(task.meta["task"]["instruction_source"], "linked-issue")
        self.assertTrue(task.instruction.startswith("# Fix double\n\ndouble() returns its input\n\n"))
        self.assertNotIn("## Names the tests use", task.instruction)  # the tests call nothing new

    def test_an_older_tasks_plain_snapshot_is_compressed_on_first_use(self):
        import gzip
        task = tasks.load(self.export())
        packed = task.path / "environment" / "source.tar.gz"
        plain = packed.with_suffix("")
        source = gzip.decompress(packed.read_bytes())
        plain.write_bytes(source)
        packed.unlink()
        self.assertEqual(tasks.snapshot(task), packed)
        self.assertFalse(plain.exists())
        self.assertEqual(gzip.decompress(packed.read_bytes()), source)
        self.assertEqual(tasks.snapshot(task), packed)  # and only once

    def test_the_request_gives_the_names_the_tests_call_but_never_the_code(self):
        (self.repo / "lib.py").write_text("def double(x):\n    return x\n\n\ndef label(x) -> str | None:\n    return None\n")
        self.git("commit", "-qam", "more base")
        (self.repo / "lib.py").write_text("def double(x, times=2):\n    return _scale(x, times)\n\n\n"
                                          "def _scale(x, by):\n    return by * x\n\n\n"
                                          "def label(x) -> str:\n    return 'the answer'\n")
        (self.repo / "tests" / "test_lib.py").write_text("assert double(2) == _scale(2, 2) and label(1)\n")
        self.git("commit", "-qam", "fix, squash-merged")
        self.pr["merge_commit_sha"] = self.git("rev-parse", "HEAD")
        names = tasks.load(self.export()).instruction.split("## Names the tests use", 1)[1]
        self.assertIn("- `lib.py`: `def double(x, times=2)`", names)  # its parameters changed
        self.assertIn("- `lib.py`: `def _scale(x, by)`", names)  # new, and the tests call it
        self.assertNotIn("label", names)  # only its return type changed, which is the behavior under test
        self.assertNotIn("return", names)
        self.assertEqual(list(tasks.signatures(["ROW_LIMIT = 31", "LIMIT: int = 5", "x = 1", "if A == b:"])),
                         [("ROW_LIMIT", "ROW_LIMIT"), ("LIMIT", "LIMIT: int")])  # Python constants, never their value
        self.assertEqual(list(tasks.signatures(['var Host = "https://example.com"', "func (t *T) add(ctx context.Context,",
                                                "\tname string) error {"])),
                         [("Host", "var Host"), ("add", "func (t *T) add(ctx context.Context, name string) error")])

    def test_own_commands_and_changed_test_files(self):
        task = tasks.load(self.export(setup="make deps", test="pytest {test_files}"))
        self.assertEqual(task.meta["environment"]["setup"], "make deps")
        self.assertEqual(task.meta["verifier"]["test"], "pytest tests/test_lib.py")  # not the test it deleted

    def test_a_rebase_merge_starts_before_all_of_the_prs_commits(self):
        self.git("checkout", "-q", "-b", "rebased", self.base)  # the PR's two commits, laid on main one by one
        (self.repo / "lib.py").write_text("def double(x):\n    return x + x\n")
        self.git("commit", "-qam", "first part")
        (self.repo / "tests" / "test_lib.py").write_text("hidden test: double(2) == 4\n")
        self.git("commit", "-qam", "second part")
        self.pr["merge_commit_sha"] = self.git("rev-parse", "HEAD")
        task = tasks.load(self.export(commits=["first part", "second part"]))
        self.assertEqual(task.meta["task"]["base_sha"], self.base)  # not "first part", which holds the fix
        self.assertIn("return x + x", (task.path / "solution/reference.patch").read_text())

    def test_new_commands_make_the_task_again(self):
        from unittest import mock
        self.export()
        github = {"repos/o/r": {"language": "Python"}, "repos/o/r/pulls/7": self.pr}
        with mock.patch.object(tasks, "gh", side_effect=github.get), \
                mock.patch.object(tasks, "clone", return_value=self.repo / ".git"), \
                mock.patch.object(tasks, "export_task") as export:
            tasks.collect("o/r", self.out, prs=[7])
            export.assert_not_called()  # same commands: the folder and its check are kept
            tasks.collect("o/r", self.out, prs=[7], setup="make deps", test="pytest")
            export.assert_called_once()

    def test_a_blobless_clone_fetches_a_tasks_files_in_one_batch(self):
        import subprocess
        import tarfile
        from unittest import mock
        (self.repo / "other.py").write_text("untouched by the PR\n")
        self.git("add", "other.py")
        self.git("commit", "-qm", "more base")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "lib.py").write_text("def double(x):\n    return x + x\n")
        (self.repo / "tests" / "test_lib.py").write_text("assert double(3) == 6\n")
        self.git("commit", "-qam", "fix, squash-merged")
        self.pr["merge_commit_sha"] = self.git("rev-parse", "HEAD")
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        mirror = Path(self.dir.name) / "mirror.git"
        subprocess.run(["git", "clone", "-q", "--bare", "--filter=blob:none", f"file://{self.repo}", str(mirror)], check=True)
        with mock.patch.object(tasks.subprocess, "run", wraps=subprocess.run) as run:
            task = tasks.load(self.export(mirror=mirror))
        batches = [c.args[0] for c in run.call_args_list if "--stdin" in c.args[0]]
        self.assertEqual(len(batches), 1)  # the base tree's missing files, all at once
        listing = tasks.git(mirror, "rev-list", "--objects", "--no-walk", "--missing=print", base).decode()
        self.assertNotIn("?", listing)
        with tarfile.open(task.path / "environment" / "source.tar.gz") as tar:
            self.assertEqual(tar.extractfile("other.py").read().decode(), "untouched by the PR\n")
            self.assertEqual(tar.extractfile("lib.py").read().decode(), "def double(x):\n    return 2 * x\n")

    def checkout(self, setup):
        """The agent's /workspace for a PR squash-merged after two more commits, set up locally."""
        import subprocess
        for n in (1, 2):
            (self.repo / "other.py").write_text(f"older version {n}\n")
            self.git("add", "-A")
            self.git("commit", "-qm", f"before the PR {n}")
        (self.repo / "lib.py").write_text("def double(x):\n    return x + x\n")
        (self.repo / "tests" / "test_lib.py").write_text("assert double(3) == 6\n")
        self.git("commit", "-qam", "the PR, squash-merged")
        self.pr["merge_commit_sha"] = self.git("rev-parse", "HEAD")
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        root = Path(self.dir.name)
        repos, work, tmp = root / "repos", root / "workspace", root / "tmp"
        subprocess.run(["git", "clone", "-q", "--bare", "--filter=blob:none", f"file://{self.repo}",
                        str(repos / "o__r.git")], check=True)
        task = tasks.load(self.export(mirror=repos / "o__r.git"))
        task.meta["environment"]["setup"] = setup
        work.mkdir()
        tmp.mkdir()

        def local_sh(container, script, *, timeout, **_):  # the sandbox's /workspace and /tmp, here
            script = script.replace("/tmp/", f"{tmp}/").replace("/workspace", str(work))
            p = subprocess.run(["bash", "-c", script], cwd=work, capture_output=True, text=True,
                               env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
            return p.returncode, p.stdout + p.stderr, False
        history = tasks.history
        with mock.patch.object(runner, "sh", local_sh), \
                mock.patch.object(tasks, "HISTORY_COMMITS", 2), \
                mock.patch.object(tasks, "history", lambda t: history(t, repos)), \
                mock.patch.object(runner.runtime, "upload",
                                  side_effect=lambda c, local, remote, **_: shutil.copy(local, tmp / Path(remote).name)):
            reason, stats = runner.prepare_workspace("unused", task, root, history=True)
        self.assertIsNone(reason)

        def run(script):
            return local_sh(None, script, timeout=9)[1].strip()
        return run, stats, local_sh

    def test_the_agents_checkout_has_the_history_before_the_pr_and_nothing_after(self):
        run, stats, local_sh = self.checkout("echo built >'odd [name].txt' && mkdir -p build && echo x >build/out && "
                                             "echo setup >>other.py")
        self.assertEqual(stats["history_commits"], 2)
        self.assertEqual(run("git log --format=%s"), "before the PR 2\nbefore the PR 1")  # stops where it should
        self.assertEqual(run("git show HEAD~1:other.py"), "older version 1")
        self.assertEqual(run("git for-each-ref --format='%(refname)'; git remote"), "refs/heads/main")
        merged_lib = self.git("rev-parse", f"{self.pr['merge_commit_sha']}:lib.py")
        for later in (self.pr["merge_commit_sha"], merged_lib):  # the PR's commit and its version of lib.py
            self.assertIn("missing", run(f"git cat-file -e {later} 2>&1 || echo missing"))
        # Setup's own files are out of sight, and its change to a tracked file stays uncommitted.
        self.assertEqual(run("git status --porcelain"), "M other.py")
        run("echo agent >lib.py")
        with mock.patch.object(runner, "sh", local_sh), mock.patch.object(
                runner.runtime, "download", side_effect=lambda c, remote, local, **_: local.write_bytes(
                    Path(remote.replace("/workspace", str(Path(self.dir.name) / "workspace"))).read_bytes())):
            patch, numstat = runner.capture_patch("unused", stats["baseline"], Path(self.dir.name) / "agent.patch")
        self.assertIn("+agent", patch)
        self.assertEqual(runner.diff_stats(numstat)["files"], 1)  # the agent's change alone

    def test_a_source_that_differs_from_the_base_commit_gets_no_history(self):
        (self.repo / ".gitattributes").write_text("other.py export-ignore\n")  # git archive leaves it out
        self.git("add", ".gitattributes")
        run, stats, _ = self.checkout("true")
        self.assertEqual((stats["history_commits"], run("git log --format=%s")), (0, "setup\nbase"))

    def test_a_scan_skips_unfit_prs_by_githubs_file_list_and_reports_counts(self):
        from unittest import mock

        def pr(n, title, files):
            return {"number": n, "title": title, "body": "", "html_url": f"u{n}", "merged_at": "2026-10-01T00:00:00Z",
                    "merge_commit_sha": "x", "files": [{"path": p, "role": tasks.role(p), "lines": 5} for p in files]}
        fit = ["lib.py", "tests/test_lib.py"]
        listing = [pr(1, "Fix a", fit), pr(2, "Docs", ["README.md"]), pr(3, "Bump deps", fit), pr(4, "Fix b", fit),
                   pr(5, "Fix c", fit)]
        said = []
        with mock.patch.object(tasks, "gh", return_value={"language": "Python"}), \
                mock.patch.object(tasks, "clone", return_value=self.repo / ".git"), \
                mock.patch.object(tasks, "merged_prs", return_value=iter(listing)), \
                mock.patch.object(tasks, "export_task", side_effect=lambda m, r, l, p, o, **k: o / str(p["number"])) as export:
            written = tasks.collect("o/r", self.out, limit=2, on_progress=said.append, workers=1)
        self.assertEqual(sorted(p.name for p in written), ["1", "4"])
        self.assertEqual(sorted(c.args[3]["number"] for c in export.call_args_list), [1, 4])  # never the docs or the bump
        self.assertEqual(said[0], "Cloning o/r")
        self.assertEqual(said[-1], "Reading o/r's merged pull requests: 2 of 2 tasks found, 4 looked at")

    def test_pull_requests_in_the_forms_people_paste(self):
        for text in ("https://github.com/o/r/pull/12", "github.com/o/r/pull/12/files", " o/r#12 ",
                     "https://github.com/o/r/pull/12#discussion_r1", "https://www.github.com/o/r/pulls/12?w=1"):
            self.assertEqual(tasks.parse_pull(text), ("o/r", 12), text)
        for text in ("o/r", "https://github.com/o/r", "https://github.com/o/r/issues/12", "o/r#x", "#12"):
            self.assertIsNone(tasks.parse_pull(text), text)

    def test_a_pr_fits_when_it_changes_code_and_tests_at_a_reviewable_size(self):
        code, test = {"path": "a.go", "role": "implementation", "lines": 10}, {"path": "a_test.go", "role": "test", "lines": 10}
        self.assertIsNone(tasks.unfit([code, test]))
        self.assertIn("both code and tests", tasks.unfit([code]))
        self.assertIn("too large", tasks.unfit([code, {**test, "lines": tasks.MAX_LINES}]))
        self.assertEqual([tasks.role(p) for p in ("pkg/a_test.go", "src/a.ts", "docs/a.py", "README.md")],
                         ["test", "implementation", "support", "support"])

    def test_recent_prs_say_which_can_be_tasks(self):
        listing = [{"number": n, "title": t, "html_url": f"u{n}", "merged_at": m, "user": {"login": "a"}}
                   for n, t, m in ((1, "Fix parser", "2026-10-02"), (2, "Bump deps", "2026-10-03"), (3, "Open", None))]
        files = {1: [{"filename": "p.go", "additions": 5, "deletions": 1}, {"filename": "p_test.go", "additions": 9, "deletions": 0}],
                 2: [{"filename": "go.mod", "additions": 1, "deletions": 1}]}

        def gh(endpoint, token=None):
            if endpoint.endswith("per_page=100") and "/files" in endpoint:
                return files[int(endpoint.split("/pulls/")[1].split("/")[0])]
            return listing
        with mock.patch.object(tasks, "gh", side_effect=gh):
            rows = tasks.browse("o/r")
            self.assertEqual([r["number"] for r in tasks.browse("o/r", count=1)], [2])  # "Show older merges" asks for more
        self.assertEqual([r["number"] for r in rows], [2, 1])  # merged only, newest first
        self.assertEqual((rows[1]["why"], rows[1]["lines"], rows[1]["tests"]), (None, 15, 1))
        self.assertIn("both code and tests", rows[0]["why"])
        self.assertTrue(rows[0]["maintenance"])
        self.assertTrue(tasks.MAINTENANCE.search("Merge stable into main"))  # a branch sync, not a change to make

        unmerged = [{"number": 100 + n, "merged_at": None} for n in range(100)]  # a page of PRs closed unmerged
        with mock.patch.object(tasks, "gh", side_effect=lambda e, token=None: files[1] if "/files" in e
                               else unmerged if e.endswith("page=1") else listing[:1]):
            self.assertEqual([r["number"] for r in tasks.browse("o/r")], [1])  # found on the next page

        def by_number(endpoint, token=None):
            if "/files" in endpoint:
                return gh(endpoint)
            number = int(endpoint.rsplit("/", 1)[1])
            if number == 404:
                raise RuntimeError("HTTP 404")
            return next(pr for pr in listing if pr["number"] == number)
        with mock.patch.object(tasks, "gh", side_effect=by_number):
            pasted = tasks.browse("o/r", [1, 3, 404])
        self.assertEqual([(r["number"], r["why"]) for r in pasted],
                         [(1, None), (3, "not merged"), (404, "GitHub has no such pull request")])

    def test_searching_a_repositorys_merged_prs(self):
        found = {"items": [{"number": 7}, {"number": 3}]}
        with mock.patch.object(tasks, "gh", return_value=found) as gh:
            self.assertEqual(tasks.search("o/r", "  context  binding! ", "tok"), [7, 3])
            self.assertEqual(tasks.search("o/r", "#42"), [42])  # a number is that pull request, no search
            self.assertEqual(tasks.search("o/r", "!!"), [])
        endpoint, token = gh.call_args.args
        self.assertIn("q=repo%3Ao/r%20is%3Apr%20is%3Amerged%20context%20binding&", endpoint)
        self.assertEqual((gh.call_count, token), (1, "tok"))

    def test_a_pr_that_only_changes_tests_is_skipped(self):
        (self.repo / "tests" / "test_lib.py").write_text("another test\n")
        self.git("commit", "-qam", "tests only, squash-merged")
        self.pr["merge_commit_sha"] = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(tasks.Skip, "both code and tests"):
            self.export()


class PatchCaptureTest(unittest.TestCase):
    def test_work_the_agent_committed_still_counts(self):
        import subprocess
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            def local_sh(container, script, *, timeout, **_):  # the container's /workspace, here
                p = subprocess.run(["bash", "-c", script], cwd=d, capture_output=True, text=True)
                return p.returncode, p.stdout + p.stderr, False
            git = "git -c user.name=t -c user.email=t@t"
            local_sh(None, f"git init -q -b main && echo old > a.txt && git add -A && {git} commit -qm setup", timeout=9)
            baseline = local_sh(None, "git rev-parse HEAD", timeout=9)[1].strip()
            # What Muse Spark did: a branch of its own, the fix committed, plus one uncommitted file
            local_sh(None, f"git checkout -qb fix && echo new > a.txt && {git} commit -qam fix && echo b > b.txt", timeout=9)
            def local_download(container, remote, local, **_):  # the patch file, byte for byte
                local.write_bytes((Path(d) / remote.removeprefix("/workspace/")).read_bytes())
            with mock.patch.object(runner, "sh", local_sh), \
                    mock.patch.object(runner.runtime, "download", side_effect=local_download):
                patch, numstat = runner.capture_patch("unused", baseline, Path(d) / "agent.patch")
        self.assertIn("+new", patch)
        self.assertIn("b.txt", patch)
        self.assertEqual(runner.diff_stats(numstat)["files"], 2)


    def test_caches_from_running_code_are_not_part_of_the_diff(self):
        import subprocess
        import tarfile
        with tempfile.TemporaryDirectory() as d:
            work, source = Path(d) / "workspace", Path(d) / "source.tar.gz"
            work.mkdir()
            (Path(d) / "lib.py").write_text("old\n")
            with tarfile.open(source, "w:gz") as tar:  # an archive without the repository's .gitignore
                tar.add(Path(d) / "lib.py", "lib.py")

            def local_sh(container, script, *, timeout, **_):  # /workspace and /tmp, here
                script = script.replace("/tmp/source.tar.gz", str(source)).replace("/workspace", str(work))
                p = subprocess.run(["bash", "-c", script], cwd=work, capture_output=True, text=True,
                                   env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
                return p.returncode, p.stdout + p.stderr, False
            task = tasks.Task(id="t", path=Path(d), instruction="", meta={"environment": {
                "setup": "mkdir -p __pycache__ && echo setup > __pycache__/lib.cpython-314.pyc"}})
            with mock.patch.object(runner, "sh", local_sh), mock.patch.object(runner, "snapshot", return_value=source), \
                    mock.patch.object(runner.runtime, "upload"):
                reason, setup = runner.prepare_workspace("unused", task, Path(d))
                self.assertIsNone(reason)
                local_sh(None, "echo new > lib.py && echo run > __pycache__/lib.cpython-314.pyc && "
                               "mkdir -p .pytest_cache && echo x > .pytest_cache/v", timeout=9)
                with mock.patch.object(runner.runtime, "download",
                                       side_effect=lambda c, remote, local, **_: local.write_bytes(
                                           Path(remote.replace("/workspace", str(work))).read_bytes())):
                    patch, numstat = runner.capture_patch("unused", setup["baseline"], Path(d) / "agent.patch")
        self.assertIn("+new", patch)
        self.assertEqual(runner.diff_stats(numstat)["files"], 1)

    def test_a_setup_whose_download_dropped_is_tried_again(self):
        task = tasks.Task(id="t", path=Path("/nonexistent"), instruction="", meta={"environment": {"setup": "SETUP"}})
        eof = (1, 'go: read "https://proxy.golang.org/x.zip": unexpected EOF', False)
        for setups, expected in (([eof, eof, (0, "ok", False)], None),
                                 ([eof, eof, eof], "setup-error"),
                                 ([(1, "no such module", False)], "setup-error"),  # not a download: not again
                                 ([(1, "", True)], "setup-timeout")):  # nor after a timeout
            answers = list(setups)
            def fake_sh(container, script, *, timeout, network=False):
                if script == "SETUP":
                    self.assertTrue(network)  # only installing dependencies has it
                    return answers.pop(0)
                return 0, "a" * 40 if "rev-parse" in script else "", False
            with tempfile.TemporaryDirectory() as d, mock.patch.object(runner, "sh", fake_sh), \
                    mock.patch.object(runner, "snapshot"), mock.patch.object(runner.runtime, "upload"), \
                    mock.patch.object(runner.time, "sleep"):
                reason, _ = runner.prepare_workspace("unused", task, Path(d))
                log = (Path(d) / "setup.log").read_text()
            self.assertEqual((reason, answers), (expected, []))
            self.assertIn(setups[0][1], log)

    def test_the_agents_own_tests_are_set_aside_before_the_hidden_ones(self):
        import subprocess
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            def local_sh(container, script, *, timeout, **_):
                p = subprocess.run(["bash", "-c", script], cwd=d, capture_output=True, text=True)
                return p.returncode, p.stdout + p.stderr, False
            git = "git -c user.name=t -c user.email=t@t"
            local_sh(None, "git init -q -b main && echo code > lib.go && echo old > lib_test.go && git add -A && "
                           f"{git} commit -qm setup", timeout=9)
            baseline = local_sh(None, "git rev-parse HEAD", timeout=9)[1].strip()
            # the agent fixes the code, edits a test and adds one whose name may clash with the PR's
            local_sh(None, "echo fixed > lib.go && echo mine > lib_test.go && echo TestFix > fix_test.go && git add -A",
                     timeout=9)
            with mock.patch.object(runner, "sh", local_sh):
                set_aside = runner.set_aside_agent_tests("unused", baseline)
            files = {name: (Path(d) / name).read_text().strip() if (Path(d) / name).exists() else None
                     for name in ("lib.go", "lib_test.go", "fix_test.go")}
        self.assertEqual(sorted(set_aside), ["fix_test.go", "lib_test.go"])
        self.assertEqual(files, {"lib.go": "fixed", "lib_test.go": "old", "fix_test.go": None})

    def test_the_hidden_tests_run_jailed_without_the_network(self):
        task = tasks.Task(id="t", path=Path("/nonexistent"), instruction="", meta={"verifier": {}})
        passed = runner.runtime.Execution(0, "1 passed", "")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(runner.runtime, "upload"):
            with mock.patch.object(runner.runtime, "execute", return_value=passed) as run:
                self.assertTrue(runner.run_tests("unused", task, Path(d) / "tests.log")["passed"])
            self.assertEqual(run.call_args.args[1], f"{runner.JAIL} --net none -- bash -c 'bash /tests/test.sh'")
            # without a jail, the attempt is lost to infrastructure, not failed
            refused = runner.runtime.Execution(1, "", "pr-eval jail: no namespaces of its own for the command: Operation not permitted")
            with mock.patch.object(runner.runtime, "execute", return_value=refused), \
                    self.assertRaises(runner.runtime.RuntimeError):
                runner.run_tests("unused", task, Path(d) / "tests.log")
            # a check made anywhere else, or before the jail, is made again
            (Path(d) / "validation").mkdir()
            (Path(d) / "validation" / "result.json").write_text(json.dumps(
                {"backend": "blaxel", "workspace": "w", "image": "i", "region": "r", "status": "reference-fails"}))
            checked = tasks.Task(id="t", path=Path(d), instruction="", meta={})
            settings = runner.Settings(image="i", region="r")
            self.assertIsNone(runner.validation_status(checked, settings))
            self.assertEqual(runner.validation_status(checked), "reference-fails")

class QueueTest(unittest.TestCase):
    def test_a_task_runs_as_soon_as_its_own_check_passes(self):
        from unittest import mock
        events, fast_trial = [], threading.Event()

        def validate(task, *_):
            if task.id == "slow":
                fast_trial.wait(5)  # still checking when the other task's attempt starts
            events.append(("checked", task.id))
            return {"task_id": task.id, "status": "reference-fails" if task.id == "bad" else "valid"}

        def trial(task, *_):
            events.append(("trial", task.id))
            if task.id == "fast":
                fast_trial.set()
            return {"trial": task.id, "outcome": "solved"}
        candidates = [SimpleNamespace(id=i) for i in ("slow", "fast", "bad", "known")]
        seen = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(runner, "needs_check", side_effect=lambda t, _: t.id != "known"), \
                mock.patch.object(runner, "validation_status", return_value="valid"), \
                mock.patch.object(runner, "validate_task", side_effect=validate), \
                mock.patch.object(runner, "prepare_trial", return_value=None), \
                mock.patch.object(runner, "run_trial", side_effect=trial):
            runner.check_and_run(candidates, [baseten_model()], 1, Path(d), runner.Settings(concurrency=2), "r",
                                 on_checked=lambda t, status, left: seen.append((t.id, status, left)))
        self.assertLess(events.index(("trial", "fast")), events.index(("checked", "slow")))
        self.assertEqual(sorted(t for kind, t in events if kind == "trial"), ["fast", "known", "slow"])
        self.assertEqual(seen[0], ("known", "valid", 3))  # checked in an earlier run: not checked again
        self.assertEqual(seen[-1], ("slow", "valid", 0))


class PipelineTest(unittest.TestCase):
    def test_resume_adds_new_models_after_the_runs_own(self):
        meta = {"models": [{"key": "claude-opus"}, {"key": "glm-5.3"}]}
        self.assertEqual(pipeline.resumed_models(meta, None), (["claude-opus", "glm-5.3"], []))
        self.assertEqual(pipeline.resumed_models(meta, ["glm-5.3", "muse-spark"]),
                         (["claude-opus", "glm-5.3", "muse-spark"], ["muse-spark"]))

    def test_a_retired_model_is_refused_with_its_replacement_named(self):
        with self.assertRaises(SystemExit) as refused:
            pipeline.preflight(["claude-opus", "glm-5.3-fast", "deepseek-v4.1-flash-1017-fast"], "none")
        self.assertEqual(str(refused.exception.code), "glm-5.3-fast is no longer offered: use glm-5.3; "
                         "deepseek-v4.1-flash-1017-fast is no longer offered: use deepseek-v4.1-flash")

    def test_resume_keeps_the_runs_own_judge(self):
        self.assertEqual(pipeline.resumed_judge({"judge": None}, None), "none")  # no judge key needed
        self.assertEqual(pipeline.resumed_judge({"judge": {"model": "gpt-x"}}, None), "gpt-x")
        self.assertEqual(pipeline.resumed_judge({"judge": None}, "gpt-y"), "gpt-y")  # named on the command line
        self.assertEqual(pipeline.resumed_judge({"judge": None}, "default"), "default")  # --judge alone: the panel
        self.assertEqual(pipeline.resumed_judge({}, None), "default")  # a run from before judges were recorded
        panel = Panel([Judge(model="a"), Judge(model="b")], Judge(model="b"))
        self.assertEqual(pipeline.resumed_judge({"judge": panel.as_dict()}, None), "default")
        self.assertEqual(pipeline.resumed_judge({"judge": Panel([Judge(model="a")]).as_dict()}, None), "a")
        # How the run asked for them: the judges that can run here, even when that left out the chair.
        self.assertEqual(pipeline.resumed_judge({"judge": Panel([Judge(model="a")], choice="default").as_dict()}, None),
                         "default")
        self.assertEqual(pipeline.resumed_judge({"judge": panel.only("b").as_dict()}, None), "b")

    def job(self, d, request):
        return pipeline.new_job(request, [baseten_model()], None, name="r1", jobs_dir=Path(d) / "jobs",
                                tasks_dir=Path(d) / "tasks")

    def test_a_run_says_why_it_failed(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tasks").mkdir()
            job = self.job(d, pipeline.Request(task_ids=["missing-task"]))
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                pipeline.execute(job, [baseten_model()], runner.Settings())
            status = pipeline.Job(job.path).meta["status"]
        self.assertEqual(status["phase"], "failed")
        self.assertIn("missing-task", status["detail"])

    def test_collecting_shows_each_step_on_the_page(self):
        with tempfile.TemporaryDirectory() as d:
            job = self.job(d, pipeline.Request(repos=["o/r"]))
            job.status("collecting", "Finding merged pull requests in o/r")
            tell = pipeline.collecting(job)
            for text in ("Cloning o/r: receiving objects 10%", "Cloning o/r: receiving objects 20%",
                         "Reading o/r's merged pull requests: 0 of 10 tasks found, 0 looked at"):
                tell(text)
                if "10%" in text:
                    self.assertEqual(pipeline.Job(job.path).meta["status"]["detail"], text)
            status = pipeline.Job(job.path).meta["status"]
        self.assertEqual(status["phase"], "collecting")  # the page reads the step and counts from the detail
        self.assertEqual(status["detail"], "Reading o/r's merged pull requests: 0 of 10 tasks found, 0 looked at")

    def test_a_stopped_run_can_be_resumed(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            job = self.job(d, pipeline.Request(repos=["o/r"]))
            with mock.patch.object(pipeline, "find_tasks", side_effect=KeyboardInterrupt), \
                    mock.patch.object(runner, "cleanup") as cleanup, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pipeline.execute(job, [baseten_model()], runner.Settings()), 130)
            meta = pipeline.Job(job.path).meta
        cleanup.assert_called_once_with("r1")  # only this run's sandboxes
        self.assertEqual(meta["status"]["phase"], "stopped")
        self.assertEqual(meta["request"]["repos"], ["o/r"])  # what resume needs to start over
        self.assertEqual(meta["tasks"], [])

    def end_run_on_clone(self, private: bool, other: dict | None = None) -> tuple[bool, list]:
        """Stop run r1 on o/secret beside its bare clone and task folders, and maybe another run;
        whether they are left."""
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            repos, task_dir = Path(d) / "repos", Path(d) / "tasks"
            (repos / "o__secret.git").mkdir(parents=True)
            for name in ("o__secret-7", "o__secret-x-3"):  # the second is o/secret-x's, not o/secret's
                (task_dir / name / "tests").mkdir(parents=True)
            if other:
                (Path(d) / "jobs" / "r2").mkdir(parents=True)
                (Path(d) / "jobs" / "r2" / "run.json").write_text(json.dumps(other))
            job = self.job(d, pipeline.Request(repos=["o/secret"]))
            with mock.patch.object(tasks, "DEFAULT_REPOS", repos), \
                    mock.patch.object(tasks, "gh", return_value={"private": private}) as gh, \
                    mock.patch.object(pipeline, "alive", return_value=True), \
                    mock.patch.object(pipeline, "find_tasks", side_effect=KeyboardInterrupt), \
                    mock.patch.object(runner, "cleanup"), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pipeline.execute(job, [baseten_model()], runner.Settings()), 130)
            kept = (repos / "o__secret.git").exists()
            self.assertEqual((task_dir / "o__secret-7").exists(), kept)  # the clone and the task folders go together
            self.assertTrue((task_dir / "o__secret-x-3").exists())
            self.assertTrue((job.path / "run.json").is_file())  # the run and its results stay
            return kept, [c for c in gh.call_args_list if c != mock.call("repos/o/secret-x")]

    def test_a_private_repositorys_clone_goes_with_its_last_run(self):
        kept, asked = self.end_run_on_clone(private=True)
        self.assertFalse(kept)
        self.assertEqual(asked, [mock.call("repos/o/secret")])

    def test_a_private_clone_stays_while_another_run_on_it_is_going(self):
        going = {"request": {"repos": []}, "tasks": ["O__Secret-7"],  # another account's run, named by its tasks
                 "status": {"phase": "running", "pid": 1}}
        self.assertTrue(self.end_run_on_clone(private=True, other=going)[0])
        ended = {**going, "status": {"phase": "done", "pid": 1}}
        self.assertFalse(self.end_run_on_clone(private=True, other=ended)[0])

    def test_a_public_repositorys_clone_stays(self):
        self.assertTrue(self.end_run_on_clone(private=False)[0])

    def test_the_samples_repositories_count_as_public_without_asking_github(self):
        """The hosted page's anonymous GitHub lookups can fail; the quick sample's tasks must stay anyway."""
        with mock.patch.object(pipeline.tasks, "gh", side_effect=RuntimeError("rate limited")) as gh, \
                mock.patch.object(pipeline, "public_to_anyone", return_value=False):
            self.assertFalse(pipeline.private("Go-Chi/chi"))
            self.assertTrue(pipeline.private("o/unknown"))
        gh.assert_called_once_with("repos/o/unknown")

    def test_starting_sweeps_clones_that_dead_runs_left(self):
        """A run whose process died never cleaned up: the next `pr-eval run` or `pr-eval serve` does."""
        with tempfile.TemporaryDirectory() as d:
            repos, jobs, task_dir = Path(d) / "repos", Path(d) / "jobs", Path(d) / "tasks"
            for name in ("o__orphan-1", "o__inuse-2", "o__public-3", "o__unknown-4"):
                (task_dir / name).mkdir(parents=True)
            runs = {"dead": ("o/orphan", 111), "live": ("o/inuse", 222)}
            for name, (repo, pid) in runs.items():
                (jobs / name).mkdir(parents=True)
                (jobs / name / "run.json").write_text(json.dumps(
                    {"request": {"repos": [repo]}, "status": {"phase": "running", "pid": pid}}))
            for clone in ("o__orphan.git", "o__inuse.git", "o__public.git"):
                (repos / clone).mkdir(parents=True)
            def gh(path):
                if path == "repos/o/unknown":
                    raise RuntimeError("HTTP 404")  # GitHub won't say: counts as private
                return {"private": path != "repos/o/public"}
            with mock.patch.object(tasks, "DEFAULT_REPOS", repos), mock.patch.object(tasks, "DEFAULT_TASKS", task_dir), \
                    mock.patch.object(tasks, "gh", side_effect=gh), \
                    mock.patch.object(pipeline, "public_to_anyone", return_value=False), \
                    mock.patch.object(pipeline, "alive", side_effect=lambda pid: pid == 222), \
                    contextlib.redirect_stdout(io.StringIO()):
                pipeline.sweep_private(jobs)
            self.assertEqual(sorted(p.name for p in repos.iterdir()), ["o__inuse.git", "o__public.git"])
            self.assertEqual(sorted(p.name for p in task_dir.iterdir()), ["o__inuse-2", "o__public-3"])

    def test_without_a_github_login_a_public_repository_still_reads_as_public(self):
        """The hosted page has no GitHub login of its own: GitHub tells anyone a repository is public."""
        def answer(body: dict):
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(body).encode()
            return response
        with mock.patch.object(tasks, "gh", side_effect=RuntimeError("gh: not logged in")):
            with mock.patch.object(pipeline.urllib.request, "urlopen", return_value=answer({"private": False})):
                self.assertFalse(pipeline.private("pallets/click"))
            with mock.patch.object(pipeline.urllib.request, "urlopen", side_effect=OSError("HTTP Error 404")):
                self.assertTrue(pipeline.private("o/secret"))

    def test_a_resumed_run_collects_the_tasks_its_end_deleted_again(self):
        with tempfile.TemporaryDirectory() as d:
            task_dir = Path(d) / "tasks"
            (task_dir / "o__kept-1").mkdir(parents=True)
            (task_dir / "o__kept-1" / "task.toml").write_text("")
            with mock.patch.object(tasks, "collect") as collect, \
                    mock.patch.object(tasks, "discover", return_value=["found"]) as discover:
                found = pipeline.restore_tasks(["o__kept-1", "o__secret-7", "o__secret-9", "local-task"], task_dir,
                                               {"setup": "make", "test": "make test"})
            collect.assert_called_once_with("o/secret", task_dir, prs=[7, 9], setup="make", test="make test", language=None)
            discover.assert_called_once_with(task_dir, ["o__kept-1", "o__secret-7", "o__secret-9", "local-task"])
            self.assertEqual(found, ["found"])

    def test_a_rebuilt_report_keeps_what_it_said_of_deleted_tasks(self):
        with tempfile.TemporaryDirectory() as d:
            job = self.job(d, pipeline.Request(repos=["o/secret"]))
            job.meta["tasks"] = ["o__secret-7"]
            job.save()
            told = {"id": "o__secret-7", "repo": "o/secret", "title": "Fix the parser", "reference_patch": "diff"}
            (job.path / "report.json").write_text(json.dumps({"tasks": [told]}))
            self.assertEqual(report.build_data(job.path)["tasks"], [told])

    def private_run_with_transcripts(self, d: str, ended: timedelta) -> Path:
        run = Path(d) / "jobs" / "r1"
        (run / "trials" / "t__m__1").mkdir(parents=True)
        ended_at = (datetime.now(timezone.utc) - ended).isoformat(timespec="seconds")
        (run / "run.json").write_text(json.dumps({"request": {"repos": ["o/secret"]},
                                                  "status": {"phase": "done", "pid": 1, "updated_at": ended_at}}))
        for name in (*pipeline.TRANSCRIPTS, "result.json", "agent.patch"):
            (run / "trials" / "t__m__1" / name).write_text("x")
        (run / "report.html").write_text("report")
        return run

    def test_private_runs_lose_their_transcripts_after_the_retention_days(self):
        with tempfile.TemporaryDirectory() as d:
            old = self.private_run_with_transcripts(d, timedelta(days=8))
            jobs = old.parent
            (old / "trials" / "t__m__1" / runner.TRIES / "1").mkdir(parents=True)  # a try the model failed before
            (old / "trials" / "t__m__1" / runner.TRIES / "1" / "agent.jsonl").write_text("x")
            with mock.patch.object(tasks, "gh", return_value={"private": True}), \
                    mock.patch.object(pipeline, "alive", return_value=False), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch.dict(os.environ, {"PR_EVAL_PRIVATE_RETENTION_DAYS": ""}):
                    pipeline.expire_transcripts(jobs)  # unset: kept
                self.assertTrue((old / "trials" / "t__m__1" / "agent.jsonl").exists())
                with mock.patch.dict(os.environ, {"PR_EVAL_PRIVATE_RETENTION_DAYS": "30"}):
                    pipeline.expire_transcripts(jobs)  # not old enough yet
                self.assertTrue((old / "trials" / "t__m__1" / "agent.jsonl").exists())
                with mock.patch.dict(os.environ, {"PR_EVAL_PRIVATE_RETENTION_DAYS": "7"}):
                    with mock.patch.object(tasks, "gh", return_value={"private": False}):
                        pipeline.expire_transcripts(jobs)  # a public repository's run keeps them
                    self.assertTrue((old / "trials" / "t__m__1" / "agent.jsonl").exists())
                    pipeline.expire_transcripts(jobs)
            self.assertEqual(sorted(p.name for p in (old / "trials" / "t__m__1").iterdir()), ["agent.patch", "result.json", "tries"])
            self.assertFalse((old / "trials" / "t__m__1" / runner.TRIES / "1" / "agent.jsonl").exists())
            self.assertTrue((old / "report.html").exists())

    def test_a_starting_run_keeps_the_clones_it_is_about_to_use(self):
        with tempfile.TemporaryDirectory() as d:
            repos = Path(d) / "repos"
            (repos / "o__secret.git").mkdir(parents=True)
            job = self.job(d, pipeline.Request(repos=["o/secret"]))
            # Its own tasks folder too: the run's sweep would otherwise delete this checkout's real ones.
            with mock.patch.object(tasks, "DEFAULT_REPOS", repos), mock.patch.object(tasks, "DEFAULT_TASKS", Path(d) / "tasks"), \
                    mock.patch.object(tasks, "gh", return_value={"private": True}), \
                    mock.patch.object(pipeline, "alive", side_effect=lambda pid: pid == os.getpid()), \
                    mock.patch.object(pipeline, "preflight", return_value=([baseten_model()], None)), \
                    mock.patch.object(pipeline, "new_job", return_value=job), \
                    mock.patch.object(pipeline, "execute", side_effect=lambda *a, **k: (repos / "o__secret.git").exists()), \
                    mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(cli.main(["run", "o/secret", "--jobs", str(Path(d) / "jobs"), "--name", "r1"]))

    def test_tasks_join_the_run_as_their_checks_pass(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            job = self.job(d, pipeline.Request(repos=["o/r"]))
            saved = []

            def check_and_run(candidates, *_, on_checked, on_result, **__):
                on_checked(candidates[0], "valid", 1)
                meta = pipeline.Job(job.path).meta
                saved.append((meta["status"]["phase"], meta["tasks"]))
                on_checked(candidates[1], "reference-fails", 0)
            with mock.patch.object(runner, "check_and_run", side_effect=check_and_run), \
                    mock.patch.object(pipeline.report, "build"), contextlib.redirect_stdout(io.StringIO()):
                pipeline.check_and_run(job, [SimpleNamespace(id="a"), SimpleNamespace(id="b")],
                                       [baseten_model()], runner.Settings())
                meta = pipeline.Job(job.path).meta
            with tempfile.TemporaryDirectory() as other, \
                    mock.patch.object(runner, "check_and_run",
                                      side_effect=lambda c, *_, on_checked, **__: on_checked(c[0], "setup-error", 0)), \
                    mock.patch.object(pipeline.report, "build"), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, "None of the 1"):
                pipeline.check_and_run(self.job(other, pipeline.Request()), [SimpleNamespace(id="c")],
                                       [baseten_model()], runner.Settings())
        self.assertEqual(saved, [("checking", ["a"])])  # saved while b was still being checked
        self.assertEqual((meta["tasks"], meta["left_out"], meta["checked"]), (["a"], {"b": "reference-fails"}, True))
        self.assertEqual(meta["status"]["phase"], "running")

    def test_the_claude_code_version_comes_from_the_first_agent_and_needs_no_sandbox_of_its_own(self):
        with tempfile.TemporaryDirectory() as d:
            job = self.job(d, pipeline.Request())
            log = Path(d) / "agent.jsonl"
            log.write_text(json.dumps({"type": "system", "subtype": "init", "claude_code_version": "2.1.296"}) + "\n")
            agent = runner.summarize_stream(log)
            progress = pipeline.progress_printer(job)
            with contextlib.redirect_stdout(io.StringIO()):
                progress({"trial": "t", "outcome": "failed", "agent": {"claude_code_version": None}}, 1, 2)
                progress({"trial": "t", "outcome": "failed", "agent": agent}, 2, 2)
            self.assertEqual(pipeline.Job(job.path).meta["harness_version"], "2.1.296")
        self.assertFalse(hasattr(runtime, "image_claude_version"))

    def test_resume_runs_again_the_attempts_lost_to_infrastructure(self):
        model, task = baseten_model(), SimpleNamespace(id="t")
        reasons = {1: "sandbox-error", 2: "verifier-setup-timeout", 3: "provider-error", 4: "runner-error: boom",
                   5: "verifier-apply-error", 6: "verifier-timeout", 7: "agent-crashed", 8: "judge-error", 9: None}
        with tempfile.TemporaryDirectory() as d:
            for attempt, reason in reasons.items():
                path = Path(d) / "trials" / runner.trial_name(task, model, attempt)
                path.mkdir(parents=True)
                (path / "result.json").write_text(json.dumps(
                    {"outcome": "invalid" if reason else "solved", "invalid_reason": reason}))
            pending = runner.pending_trials([task], [model], 10, Path(d))
            self.assertEqual(runner.lost_trials(Path(d)), 4)
        # Only infrastructure: a diff that won't apply or tests that hang may be the model's doing.
        self.assertEqual([attempt for _, _, attempt, _ in pending], [1, 2, 3, 4, 10])

    def test_tries_are_saved_with_the_run_and_a_resume_keeps_or_raises_them(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(pipeline, "preflight", return_value=([baseten_model()], None)), \
                mock.patch.object(pipeline, "execute", return_value=0), mock.patch.object(pipeline, "sweep_private"), \
                mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()):
            jobs = Path(d) / "jobs"

            def tries(run_id):
                return pipeline.Job(jobs / run_id).meta.get("tries")
            cli.main(["run", "o/r", "--jobs", str(jobs), "--name", "r1"])
            cli.main(["run", "o/r", "--jobs", str(jobs), "--name", "r2", "--tries", "1"])
            self.assertEqual((tries("r1"), tries("r2")), (pipeline.DEFAULT_TRIES, 1))
            cli.main(["run", "--resume", str(jobs / "r2")])
            self.assertEqual(tries("r2"), 1)  # kept
            cli.main(["run", "--resume", str(jobs / "r2"), "--tries", "2"])
            self.assertEqual(tries("r2"), 2)  # raised
            old = pipeline.Job(jobs / "r1")
            del old.meta["tries"]
            old.save()
            cli.main(["run", "--resume", str(jobs / "r1")])
            self.assertEqual(tries("r1"), 1)  # a run from before tries were recorded had one

    def test_judges_review_a_run_by_default_and_a_resume_keeps_the_switch(self):
        panel = Panel([Judge(model="a"), Judge(model="b")], Judge(model="b"), "default")

        def preflight(keys, choice, *_):
            return [baseten_model()], None if choice == "none" else panel if choice == "default" else panel.only(choice)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(pipeline, "preflight", side_effect=preflight) as checked, \
                mock.patch.object(pipeline, "execute", return_value=0) as execute, \
                mock.patch.object(pipeline, "sweep_private"), mock.patch.dict(os.environ), \
                contextlib.redirect_stdout(io.StringIO()):
            jobs = Path(d) / "jobs"

            def run(*argv):
                cli.main(["run", *argv, "--jobs", str(jobs)])
                return checked.call_args.args[1], execute.call_args.args[2].judge
            self.assertEqual(run("o/r", "--name", "panel"), ("default", panel))  # the default: the judges here
            self.assertEqual(run("o/r", "--name", "tests", "--judge", "none"), ("none", None))  # the hidden tests alone
            self.assertEqual(run("o/r", "--name", "one", "--judge", "a")[0], "a")
            self.assertIsNone(pipeline.Job(jobs / "tests").meta["judge"])
            self.assertEqual(pipeline.Job(jobs / "panel").meta["judge"]["chair"]["model"], "b")
            self.assertEqual(pipeline.Job(jobs / "panel").meta["judge"]["choice"], "default")
            self.assertEqual(run("--resume", str(jobs / "tests")), ("none", None))  # stays tests only
            self.assertEqual(run("--resume", str(jobs / "panel")), ("default", panel))  # keeps its judges
            self.assertEqual(run("--resume", str(jobs / "one"))[0], "a")  # and its one judge
            self.assertEqual(run("--resume", str(jobs / "tests"), "--judge")[0], "default")
            with self.assertRaisesRegex(SystemExit, "at least 1"):
                cli.main(["run", "o/r", "--jobs", str(jobs), "--name", "r3", "--tries", "0"])

    def test_a_resumed_run_still_lists_the_prs_it_left_out_before(self):
        job = SimpleNamespace(meta={"left_out": {"old": "reference-fails"}})
        with contextlib.redirect_stdout(io.StringIO()):
            pipeline.leave_out(job, {"a": "valid", "b": "base-passes"})  # resume checks only the kept tasks
            self.assertEqual(job.meta["left_out"], {"old": "reference-fails", "b": "base-passes"})
            pipeline.leave_out(job, {"old": "valid", "b": "valid"})  # checked again, and passing now
        self.assertEqual(job.meta["left_out"], {})

    def test_a_run_name_is_the_repository_and_the_time(self):
        self.assertTrue(pipeline.default_name(pipeline.Request(repos=["o/my-repo"])).startswith("my-repo-"))
        self.assertTrue(pipeline.default_name(pipeline.Request(pulls={"o/picked": [1]})).startswith("picked-"))
        self.assertTrue(pipeline.default_name(pipeline.Request()).startswith("sample-"))

    def test_pasted_prs_are_collected_by_number_from_each_repository(self):
        request = pipeline.Request(repos=["o/scan"], pulls={"o/a": [1, 2], "x/b": [9]}, limit=3)
        with mock.patch.object(pipeline.tasks, "collect", return_value=[]) as collect, \
                mock.patch.object(pipeline.tasks, "load"):
            pipeline.find_tasks(request, Path("/nonexistent"))
        asked = {c.args[0]: c.kwargs["prs"] for c in collect.call_args_list}
        self.assertEqual(asked, {"o/scan": None, "o/a": [1, 2], "x/b": [9]})
        self.assertEqual(request.describe(), "o/scan, o/a, x/b")
        self.assertEqual(pipeline.Request(**json.loads(json.dumps(pipeline.asdict(request)))), request)  # resumes

    def test_the_command_line_takes_pr_links_beside_repositories(self):
        args = SimpleNamespace(repos=["o/scan", "https://github.com/o/a/pull/1", "o/a#2", "x/b#9"], pr=None)
        self.assertEqual(cli.wanted(args), (["o/scan"], {"o/a": [1, 2], "x/b": [9]}))
        with self.assertRaises(SystemExit):
            cli.wanted(SimpleNamespace(repos=["o/a#1"], pr=[3]))  # --pr still needs one repository to scan


class AppTest(unittest.TestCase):
    def test_repositories_in_the_forms_people_paste(self):
        for text in ("o/r", " o/r ", "https://github.com/o/r", "github.com/o/r/pull/12", "git@github.com:o/r.git",
                     "https://github.com/o/r.git"):
            self.assertEqual(app.parse_repo(text), "o/r", text)
        for text in ("", "o", "o/r/x y", "https://gitlab.com/o/r; rm -rf /"):
            self.assertIsNone(app.parse_repo(text), text)

    def test_runs_show_their_phase_progress_and_results(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            old = jobs / "old"  # a run from before status was recorded, and finished
            (old / "trials" / "t-1__m__1").mkdir(parents=True)
            (old / "trials" / "t-1__m__1" / "result.json").write_text("{}")
            (old / "run.json").write_text(json.dumps({"run_id": "old", "tasks": ["o__r-1"], "attempts": 1,
                                                      "models": [{"key": "m", "label": "M"}]}))
            dead = jobs / "dead"  # says it is running, but its process is gone
            dead.mkdir()
            (dead / "run.json").write_text(json.dumps({"run_id": "dead", "request": {"repos": ["o/r"]}, "tasks": [],
                                                       "backend": "baseten",
                                                       "models": [], "status": {"phase": "running", "pid": 999999}}))
            (dead / "log.txt").write_text("cloning o/r\nTraceback: boom\n")
            page = app.App(jobs)
            old_run, dead_run = page.describe(old), page.describe(dead)
        self.assertEqual((old_run["phase"], old_run["title"], old_run["progress"]), ("done", "o/r", {"done": 1, "total": 1}))
        self.assertEqual(dead_run["phase"], "stopped")
        self.assertTrue(dead_run["resumable"])
        self.assertIn("boom", dead_run["log"])

    def test_estimates_come_from_a_run_over_the_same_repositories(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            for run_id, request, task_ids, cost in (("big", {"repos": ["O/Big"]}, ["O__Big-1"], 2.0),
                                                     ("quick", {"quick": True}, ["o__r-1", "o__s-2"], 0.2)):
                (jobs / run_id).mkdir()
                (jobs / run_id / "run.json").write_text(json.dumps({"run_id": run_id, "request": request, "tasks": task_ids}))
                (jobs / run_id / "report.json").write_text(json.dumps(
                    {"summary": {"m": {"valid": 1, "solved": 1, "cost_per_attempt": cost, "median_seconds": 60}}}))
            found = app.App(jobs).estimates([{"id": "big"}, {"id": "quick"}])  # newest first
        self.assertEqual(found["m"]["cost_per_attempt"], 2.0)  # with nothing closer, the most recent run
        solved_first = {"tries_per_attempt": 1.0, "solve_rate": 1.0, "seconds_per_attempt": 60}
        self.assertEqual(found["m"]["by_scope"], {"o/big": {"cost_per_attempt": 2.0, "cost_per_try": 2.0, **solved_first},
                                                  "o/r,o/s": {"cost_per_attempt": 0.2, "cost_per_try": 0.2, **solved_first}})

    def test_estimates_count_the_tries_an_attempt_is_likely_to_take(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            (jobs / "r").mkdir()
            (jobs / "r" / "run.json").write_text(json.dumps({"run_id": "r", "tasks": ["o__r-1"]}))
            # Four attempts took eight tries and solved one: a try solves it one time in eight.
            (jobs / "r" / "report.json").write_text(json.dumps({"summary": {"m": {
                "valid": 4, "solved": 1, "tries": 8, "cost_per_attempt": 2.0, "cost_per_try": 1.0,
                "median_seconds": 200, "median_seconds_per_try": 100}}}))
            found = app.App(jobs).estimates([{"id": "r"}])["m"]
        expected = 1 + 7 / 8 + (7 / 8) ** 2  # a second try when the first fails, a third when both do
        self.assertAlmostEqual(found["tries_per_attempt"], expected)
        self.assertAlmostEqual(found["cost_per_attempt"], expected)
        self.assertAlmostEqual(found["seconds_per_attempt"], 100 * expected)
        self.assertEqual((app.expected_tries(1.0, 3), app.expected_tries(0.0, 3), app.expected_tries(None, 3)), (1, 3, 3))

    def test_a_board_cell_counts_every_try(self):
        cell = app.cell("m", 1, {"outcome": "solved", "try": 2, "started_at": "2026-10-23T18:01:00+00:00",
                                 "finished_at": "2026-10-23T18:02:00+00:00", "agent": {"cost_usd": 0.5},
                                 "earlier_tries": [{"try": 1, "started_at": "2026-10-23T18:00:00+00:00",
                                                    "finished_at": "2026-10-23T18:00:30+00:00", "agent": {"cost_usd": 1.0}}]})
        self.assertEqual((cell["seconds"], cell["cost"], cell["try"]), (90, 1.5, 2))
        self.assertNotIn("try", app.cell("m", 1, {"outcome": "solved", "agent": {"cost_usd": 0.5}}))

    def test_the_board_shows_each_attempt_live(self):
        with tempfile.TemporaryDirectory() as d:
            jobs, tasks_dir = Path(d) / "jobs", Path(d) / "tasks"
            for task_id, pr in (("o__r-1", 1), ("o__r-2", 2), ("o__r-3", 3)):
                (tasks_dir / task_id / "validation").mkdir(parents=True)
                (tasks_dir / task_id / "task.toml").write_text(
                    f'[task]\nid = "{task_id}"\nrepo = "o/r"\npr_number = {pr}\ntitle = "Fix {pr}"\nlanguage = "Go"\n'
                    f'size_bucket = "{"large" if pr == 1 else "small"}"\nlines_changed = {770 if pr == 1 else 10}\n')
            job = jobs / "quick-1"
            (job / "trials" / "o__r-1__m__1").mkdir(parents=True)
            (job / "trials" / "o__r-1__m__1" / "stage.json").write_text(json.dumps({"stage": "agent", "at": "x"}))
            (job / "trials" / "o__r-2__m__1").mkdir(parents=True)
            (job / "trials" / "o__r-2__m__1" / "result.json").write_text(json.dumps(
                {"outcome": "solved", "started_at": "2026-10-23T18:00:00+00:00", "finished_at": "2026-10-23T18:02:05+00:00",
                 "agent": {"cost_usd": 0.5}, "tests": {"passed": True}, "judge": {"verdict": "pass"}}))
            (tasks_dir / "o__r-3" / "validation" / "stage.json").write_text(json.dumps({"stage": "base", "run_id": "quick-1"}))
            (job / "trials" / "o__r-3__m__1").mkdir(parents=True)  # set up while its task is checked
            (job / "trials" / "o__r-3__m__1" / "stage.json").write_text(json.dumps({"stage": "setup", "at": "x"}))
            (job / "run.json").write_text(json.dumps({
                "run_id": "quick-1", "request": {"quick": True}, "candidates": ["o__r-1", "o__r-2", "o__r-3"],
                "tasks": ["o__r-1", "o__r-2"], "tasks_dir": str(tasks_dir), "models": [{"key": "m", "label": "M"}],
                "status": {"phase": "checking", "pid": os.getpid()}}))
            page = app.App(jobs)
            with mock.patch.object(app, "alive", return_value=True):
                run = page.describe(job)
                board = page.board(run)
        self.assertEqual(run["title"], "Quick sample")
        self.assertEqual(run["again"], {"quick": True, "models": ["m"], "judges": False})
        rows = {r["id"]: r for r in board["rows"]}
        self.assertEqual((rows["o__r-2"]["cells"][0]["judge"], rows["o__r-2"]["cells"][0]["judge_reason"]), ("pass", None))
        self.assertEqual(rows["o__r-1"]["title"], "Fix 1")
        self.assertEqual((rows["o__r-1"]["size"], rows["o__r-1"]["lines"], rows["o__r-2"]["size"]), ("large", 770, "small"))
        self.assertEqual(rows["o__r-1"]["cells"][0]["stage"], "agent")
        self.assertEqual((rows["o__r-2"]["cells"][0]["stage"], rows["o__r-2"]["cells"][0]["seconds"]), ("solved", 125))
        self.assertEqual((rows["o__r-3"]["check"]["stage"], rows["o__r-3"]["cells"][0]["stage"]), ("base", "setup"))
        # the agent's two, the check's one, and the one set up beside the check with no verifier yet
        self.assertEqual(board["sandboxes"], app.SANDBOXES["agent"] + 1 + 1)

    def test_run_again_brings_back_the_same_prs_models_and_commands(self):
        models = [{"key": "a", "label": "A", "model": "org/A-1017"}, {"key": "b", "label": "B"}]
        latest = {"request": {"repos": ["o/my-repo"], "limit": 10, "setup": "npm ci", "test": "npx t"}, "models": models,
                  "candidates": ["o__my-repo-1", "o__my-repo-2", "o__my-repo-3"], "tasks": ["o__my-repo-3", "o__my-repo-1"]}
        # the PRs the check kept, not the repository's latest merges, which move on
        self.assertEqual(app.again(latest), {"pulls": {"o/my-repo": [3, 1]}, "setup": "npm ci", "test": "npx t", "models": ["a", "b"],
                                             "judges": False})
        self.assertTrue(app.again({**latest, "judge": Panel([Judge(model="j")]).as_dict()})["judges"])  # the switch as it was
        stopped = {"request": {"pulls": {"o/r": [5], "x/y": [2]}}, "candidates": ["o__r-5", "x__y-2"], "tasks": [], "models": []}
        self.assertEqual(app.again(stopped)["pulls"], {"o/r": [5], "x/y": [2]})  # stopped while checking
        self.assertIsNone(app.again({"request": {"repos": ["o/r"]}, "models": models}))  # stopped before it found any
        self.assertIsNone(app.again({"tasks": [f"o__r-{n}" for n in range(1, app.MAX_LIMIT + 2)], "models": models}))

    def test_run_again_puts_the_standard_model_in_place_of_a_retired_fast_one(self):
        fast = [{"key": "claude-opus"}, {"key": "deepseek-v4.1-flash-1017-fast"}, {"key": "glm-5.3-fast"}, {"key": "glm-5.3"}]
        self.assertEqual(app.again({"request": {"quick": True}, "models": fast}),
                         {"quick": True, "models": ["claude-opus", "deepseek-v4.1-flash", "glm-5.3"], "judges": False})

    def test_each_site_lists_starts_and_resumes_only_its_own_runs(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            for run_id, extra in (("coding-1", {"request": {"repos": ["o/r"]}, "backend": "baseten"}),
                                  ("knowledge-1", {"request": {"knowledge": True}, "kind": "knowledge", "backend": "api"})):
                (jobs / run_id).mkdir()
                (jobs / run_id / "run.json").write_text(json.dumps({"run_id": run_id, "tasks": [], "models": [], **extra,
                                                                    "status": {"phase": "stopped"}}))
            coding, knowledge_page = app.App(jobs), app.App(jobs, site="knowledge")
            self.assertEqual([r["id"] for _, r in coding.everyone()], ["coding-1"])
            self.assertEqual([r["id"] for _, r in knowledge_page.everyone()], ["knowledge-1"])
            self.assertIsNone(coding.manageable_run("knowledge-1"))
            self.assertIsNone(knowledge_page.manageable_run("coding-1"))
            self.assertEqual(knowledge_page.manageable_run("knowledge-1")["id"], "knowledge-1")
            with mock.patch.object(coding, "state", return_value={"blocked": None}), \
                    mock.patch.object(knowledge_page, "state", return_value={"blocked": None}):
                self.assertIn("knowledge-work page", coding._start({"knowledge": True, "models": ["m"]})["error"])
                self.assertIn("knowledge-work tasks only", knowledge_page._start({"quick": True, "models": ["m"]})["error"])
        with self.assertRaises(ValueError):
            app.App(Path("/nonexistent"), site="other")

    def test_the_knowledge_site_checks_no_sandboxes_or_github(self):
        with mock.patch.object(app.runtime, "check_connection", side_effect=AssertionError("no sandboxes")), \
                mock.patch.object(app.subprocess, "run", side_effect=AssertionError("no gh")):
            checked = app.App(Path("/nonexistent"), site="knowledge").check()
        self.assertEqual((checked["sandboxes"], checked["gh"], checked["image"]), (False, False, False))

    def test_a_knowledge_run_needs_the_judges(self):
        page = app.App(Path("/nonexistent"), site="knowledge")
        state = {"blocked": None, "judges": {"on": False, "note": "No judge key is set."}, "knowledge": {"tasks": 3}}
        with mock.patch.object(page, "state", return_value=state), mock.patch.object(app.pipeline, "preflight"), \
                mock.patch.object(page, "spawn") as spawn:
            answer = page._start({"knowledge": True, "models": ["m"]})
        self.assertEqual(answer["error"], "The judges grade every knowledge-work answer, and none can run here. "
                                          "No judge key is set.")
        spawn.assert_not_called()

    def test_the_page_is_marked_with_its_site(self):
        built = app.PAGE.read_bytes()
        for site, title in (("coding", "Self-Serve Model Eval Sandbox"), ("knowledge", "Knowledge Work Model Eval")):
            handler = SimpleNamespace(app=app.App(Path("/nonexistent"), site=site))
            marked = app.Handler.with_site(handler, built)
            tag = marked[marked.index(b"<html"):marked.index(b">", marked.index(b"<html")) + 1]
            self.assertEqual(b'data-site="knowledge"' in tag, site == "knowledge")
            self.assertIn(b'lang="en"', tag)
            self.assertIn(f"<title>{title} \u00b7 Baseten</title>".encode(), marked)

    def test_a_run_with_a_retired_model_is_not_resumed(self):
        page = app.App(Path("/nonexistent"))
        run = {"resumable": True, "models": [{"key": "claude-opus", "label": "Claude Opus 5.5"},
                                             {"key": "glm-5.3-fast", "label": "GLM-5.3 Fast"}]}
        with mock.patch.object(page, "manageable_run", return_value=run), mock.patch.object(page, "spawn") as spawn:
            answer = page._resume("r1")
        self.assertEqual(answer, {"error": "GLM-5.3 Fast is no longer offered, so this run can't be resumed. "
                                           "Run again starts it over with the models that replaced them."})
        spawn.assert_not_called()

    def test_the_hosted_page_refuses_private_repositories(self):
        page = app.App(Path("/nonexistent"))
        with mock.patch.object(app.tasks, "gh", return_value={"private": True, "language": "Go"}):
            self.assertNotIn("error", page.repo_info("o/r"))
            with mock_env(PR_EVAL_PUBLIC_REPOS_ONLY="1"), mock.patch.object(app, "PAGE_GITHUB_TOKEN", "page-tok"):
                self.assertIn("public repositories only", page.repo_info("o/r")["error"])
        page = app.App(Path("/nonexistent"))
        with mock.patch.object(app.tasks, "gh", return_value={"private": False, "language": "Go"}), \
                mock_env(PR_EVAL_PUBLIC_REPOS_ONLY="1"), mock.patch.object(app, "PAGE_GITHUB_TOKEN", "page-tok"):
            self.assertNotIn("error", page.repo_info("o/r"))

    def test_github_is_asked_about_a_repository_once_while_it_is_picked(self):
        page = app.App(Path("/nonexistent"))
        with mock.patch.object(app.tasks, "gh", side_effect=RuntimeError("gh api repos/o/r: Not Found (HTTP 404)")) as gh:
            self.assertIn("error", page.repo_info("o/r"))
            self.assertIn("error", page.repo_info("o/r"))  # a failure isn't kept: it's asked again
        self.assertEqual(gh.call_count, 2)
        with mock.patch.object(app.tasks, "gh", return_value={"private": False, "language": "Go"}) as gh, \
                mock.patch.object(app.tasks, "browse", return_value=[{"number": 7}]) as browse:
            self.assertEqual(page.repo_info("o/r")["language"], "Go")
            self.assertEqual(page.pulls("o/r")["prs"], [{"number": 7}])
            self.assertEqual(page.pulls("o/r")["prs"], [{"number": 7}])  # the listing found a moment ago
            page.repo_info("o/r", "a@x.co")  # anyone else picking it gets the same answer
        self.assertEqual([c.args for c in gh.call_args_list], [("repos/o/r", None)])
        self.assertEqual(browse.call_count, 1)

    def test_the_hosted_page_without_its_own_token_runs_the_quick_sample_only(self):
        page = app.App(Path("/nonexistent"))
        with mock.patch.object(app.tasks, "gh") as gh, mock_env(PR_EVAL_PUBLIC_REPOS_ONLY="1"), \
                mock.patch.object(app, "PAGE_GITHUB_TOKEN", None), \
                mock.patch.object(page, "state", return_value={"checks": {"sandboxes": True, "gh": False}}):
            self.assertEqual(page.repo_info("o/public", "a@x.co")["error"], app.NO_PAGE_TOKEN)
            with mock.patch.object(app, "quick_collected", return_value=False):  # the quick sample isn't collected yet
                self.assertEqual(page._start({"quick": True, "models": ["a"]}, "a@x.co")["error"], app.NO_PAGE_TOKEN)
        gh.assert_not_called()  # the page has no GitHub login of its own to fall back on

    def test_the_pages_own_token_reads_public_repositories(self):
        jobs = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, jobs, True)
        page = app.App(jobs)
        answers = {"repos/o/public": {"private": False, "language": "Go"}}

        def gh(endpoint, token=None):
            if endpoint not in answers:
                raise RuntimeError("gh api: HTTP 404")  # a public-only token can't see a private repository
            return answers[endpoint]
        with mock.patch.object(app.tasks, "gh", side_effect=gh) as asked, \
                mock.patch.object(app, "PAGE_GITHUB_TOKEN", "page-tok"), mock_env(PR_EVAL_PUBLIC_REPOS_ONLY="1"), \
                mock.patch.object(page, "spawn") as spawn, mock.patch.object(app.pipeline, "preflight"), \
                mock.patch.object(page, "state", return_value={"blocked": None, "quick": {"tasks": 10}, "checks": {
                    "sandboxes": True, "gh": False}}):
            self.assertEqual(page.repo_info("o/public", "a@x.co")["language"], "Go")
            self.assertEqual(asked.call_args.args, ("repos/o/public", "page-tok"))
            self.assertIn("public repositories only", page.repo_info("o/private", "a@x.co")["error"])
            self.assertEqual(page._start({"repo": "o/public", "models": ["a"]}, "a@x.co"), {"id": mock.ANY})
            spawn.assert_called_once()
            self.assertIn("public repositories only", page._start({"repo": "o/private", "models": ["a"]}, "b@x.co")["error"])
            answers["repos/o/secret"] = {"private": True, "language": "Go"}  # even if the token could read one
            self.assertIn("public repositories only", page.repo_info("o/secret", "a@x.co")["error"])

    def test_a_run_reads_and_clones_with_the_pages_own_token(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app.subprocess, "Popen") as popen:
            page = app.App(Path(d))
            page.spawn("r1", ["o/a"])
            self.assertIsNone(popen.call_args.kwargs["env"])  # locally: the `gh` login
            with mock.patch.object(app, "PAGE_GITHUB_TOKEN", "page-tok"):
                page.spawn("r2", ["o/a"])
            self.assertEqual(popen.call_args.kwargs["env"]["GH_TOKEN"], "page-tok")

    def test_the_hosted_page_offers_no_github_sign_in(self):
        import http.client
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d) / "jobs")
            handler = type("H", (app.Handler,), {"app": page})
            server = app.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for path in ("/api/github/device", "/api/github/poll", "/api/github/sign-out"):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
                    conn.request("POST", path, body="{}", headers={"content-type": "application/json",
                                                                   "x-forwarded-email": "a@x.co"})
                    self.assertEqual(conn.getresponse().status, 404, path)
            finally:
                server.shutdown()

    def test_the_hosted_page_does_not_resume_a_private_run(self):
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d))
            (Path(d) / "r1").mkdir()
            (Path(d) / "r1" / "run.json").write_text(json.dumps({"request": {"repos": ["o/a"]}, "tasks": []}))
            (Path(d) / "r1" / app.ACCESS).write_text(json.dumps({"owner": "a@x.co", "private": True}))
            run = {"resumable": True, "models": [], "progress": {"total": 0, "done": 0}, "lost": 0}
            with mock.patch.object(page, "manageable_run", return_value=run), mock.patch.object(page, "spawn") as spawn, \
                    mock.patch.object(page, "state", return_value={"blocked": None}), \
                    mock.patch.object(app, "PAGE_GITHUB_TOKEN", "page-tok"):
                with mock_env(PR_EVAL_PUBLIC_REPOS_ONLY="1"):
                    self.assertIn("public repositories only", page._resume("r1", "a@x.co")["error"])
                spawn.assert_not_called()
                self.assertEqual(page._resume("r1", "a@x.co"), {"id": "r1"})  # locally the `gh` login reads it

    def test_a_guests_private_run_is_seen_only_by_who_started_it(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d) / "jobs"
            for run_id in ("open", "mine"):
                (jobs / run_id).mkdir(parents=True)
                (jobs / run_id / "run.json").write_text(json.dumps({"run_id": run_id, "tasks": [], "models": []}))
            (jobs / "mine" / app.ACCESS).write_text(json.dumps({"owner": "a@x.co", "private": True}))
            (jobs / "mine" / "report.json").write_text("{}")
            page = app.App(jobs)
            with mock.patch.object(page, "checks", return_value={"sandboxes": True}), \
                    mock.patch.object(app.config, "load", return_value=({}, Panel([]))):
                seen = {u: sorted(r["id"] for r in page.state(user=u)["runs"]) for u in ("a@x.co", "b@x.co", None)}
            # Signed in: only their own runs; "open" has no owner recorded, so it is no one's. Locally: all but theirs.
            self.assertEqual(seen, {"a@x.co": ["mine"], "b@x.co": [], None: ["open"]})
            self.assertIsNone(page.manageable_run("mine", "b@x.co"))
            self.assertEqual(page.stop("mine", "b@x.co"), page.stop("nope", "b@x.co"))  # as if it weren't there
            (jobs / "mine" / "trials" / "t__m__1").mkdir(parents=True)
            self.assertNotIn("no trace", page.trace("mine", "t__m__1", "b@x.co")["error"])  # no such attempt, for them
            self.assertIn("no trace", page.trace("mine", "t__m__1", "a@x.co")["error"])  # there, not yet traced

    def test_hosted_a_guests_public_repository_run_is_only_its_starters(self):
        import http.client
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            self.add_run(jobs, "a-run", "a@x.co", phase="interrupted")  # both on public repositories
            self.add_run(jobs, "b-run", "b@x.co", phase="interrupted")
            page = app.App(jobs)
            seen = {u: sorted(r["id"] for r in self.hosted_state(page, u)["runs"]) for u in ("a@x.co", "b@x.co", None)}
            self.assertEqual(seen, {"a@x.co": ["a-run"], "b@x.co": ["b-run"], None: ["a-run", "b-run"]})
            self.assertIsNone(page.manageable_run("b-run", "a@x.co"))
            self.assertEqual(page.manageable_run("a-run", "a@x.co")["id"], "a-run")
            gone = page.stop("nope", "a@x.co")
            with mock.patch.object(app, "alive", return_value=True), mock.patch.object(app.os, "kill") as kill, \
                    mock.patch.object(page, "spawn") as spawn, \
                    mock.patch.object(page, "describe", side_effect=lambda p: {"id": p.name, "phase": "running", "resumable": True}):
                self.assertEqual(page.stop("b-run", "a@x.co"), gone)  # as if it weren't there
                self.assertEqual(page.resume("b-run", "a@x.co"), {"error": "That run can't be resumed."})
                kill.assert_not_called()
                spawn.assert_not_called()
                self.assertEqual(page.stop("b-run", "b@x.co"), {"ok": True})  # its starter still can
            (jobs / "b-run" / "trials" / "t__m__1").mkdir(parents=True)
            self.assertEqual(page.trace("b-run", "t__m__1", "a@x.co"), {"error": "No such attempt."})
            handler = type("H", (app.Handler,), {"app": page})
            server = app.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()

            def get(path, user):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
                conn.request("GET", path, headers={"x-forwarded-email": user})
                return conn.getresponse().status
            try:
                self.assertEqual(get("/b-run/report.json", "a@x.co"), 404)
                self.assertEqual(get("/a-run/report.json", "a@x.co"), 200)
                self.assertEqual(get("/b-run/report.json", "b@x.co"), 200)
            finally:
                server.shutdown()

    def test_internal_run_sharing_is_read_only_and_guest_runs_stay_private(self):
        import http.client
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d) / "jobs")
            staff, teammate, guest = "one@baseten.co", "two@blaxel.ai", "guest@example.org"
            for name, owner in [("first", staff), ("second", teammate), ("guest", guest), ("legacy", None)]:
                self.add_run(page.jobs_dir, name, owner)
            first = page.jobs_dir / "first"
            (first / app.ACCESS).write_text(json.dumps({"owner": staff, "private": True}))
            for who in (staff, teammate):
                runs = {r["id"]: (r["owner"], r["read_only"]) for r in self.hosted_state(page, who)["runs"]}
                self.assertEqual(runs, {"first": (staff, who != staff), "second": (teammate, who != teammate)})
            for who in (guest, "other@example.org", "one@sub.baseten.co"):
                runs = [r["id"] for r in self.hosted_state(page, who)["runs"]]
                self.assertEqual(runs, ["guest"] if who == guest else [])
            (first / "trials" / "t__m__1").mkdir(parents=True)
            self.assertIn("no trace", page.trace("first", "t__m__1", teammate)["error"])
            self.assertEqual(page.trace("first", "t__m__1", guest)["error"], "No such attempt.")
            self.assertIsNone(page.manageable_run("first", teammate))
            self.assertEqual(page.stop("first", teammate), page.stop("missing", teammate))
            self.assertEqual(page.resume("first", teammate), page.resume("missing", teammate))

            (first / "report.html").write_text("<html>Saved report</html>")
            handler = type("H", (app.Handler,), {"app": page})
            with app.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    for who, expected in [(teammate, 200), (guest, 404)]:
                        for report_file in ("report.json", "report.html"):
                            conn = http.client.HTTPConnection(*server.server_address)
                            try:
                                conn.request("GET", f"/first/{report_file}", headers={app.USER_HEADER: who})
                                self.assertEqual(conn.getresponse().status, expected)
                            finally:
                                conn.close()
                finally:
                    server.shutdown()

    def test_beausite_only_reaches_a_signed_in_person(self):
        import http.client
        with tempfile.TemporaryDirectory() as d:
            jobs, fonts = Path(d) / "jobs", Path(d) / "fonts"
            jobs.mkdir()
            fonts.mkdir()
            for name in app.BEAUSITE.values():
                (fonts / name).write_bytes(b"wOF2")
            page = app.App(jobs)
            handler = type("H", (app.Handler,), {"app": page})
            server = app.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()

            def get(path, user=None):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
                conn.request("GET", path, headers={"x-forwarded-email": user} if user else {})
                res = conn.getresponse()
                return res.status, res.read()
            try:
                with mock.patch.object(app, "FONTS", fonts):
                    self.assertNotIn(b"@font-face{font-family:\"Beausite", get("/")[1])  # locally, or before sign-in: Geist
                    self.assertEqual(get("/fonts/BeausiteClassic-400.woff2")[0], 404)
                    self.assertIn(b'@font-face{font-family:"Beausite Classic"', get("/", "a@x.co")[1])
                    self.assertEqual(get("/fonts/BeausiteClassic-400.woff2", "a@x.co"), (200, b"wOF2"))
                with mock.patch.object(app, "FONTS", Path(d) / "none"):
                    self.assertNotIn(b"@font-face{font-family:\"Beausite", get("/", "a@x.co")[1])  # no files fetched: Geist
            finally:
                server.shutdown()

    def test_hosted_an_admin_sees_and_opens_every_run(self):
        import http.client
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d) / "jobs"
            jobs.mkdir()
            self.add_run(jobs, "a-run", "a@x.co", phase="interrupted")
            self.add_run(jobs, "b-run", "b@x.co", phase="interrupted")
            (jobs / "b-run" / app.ACCESS).write_text(json.dumps({"owner": "b@x.co", "private": True}))
            (Path(d) / "data").mkdir()
            (Path(d) / "data" / "access.json").write_text(json.dumps({"admins": ["Boss@X.co"], "emails": [], "domains": ["x.co"]}))
            page = app.App(jobs)
            boss = self.hosted_state(page, "boss@x.co")
            self.assertTrue(boss["admin"])
            self.assertEqual({r["id"]: r["owner"] for r in boss["runs"]}, {"a-run": "a@x.co", "b-run": "b@x.co"})
            a = self.hosted_state(page, "a@x.co")
            self.assertFalse(a["admin"])
            self.assertEqual([r["id"] for r in a["runs"]], ["a-run"])
            self.assertNotIn("owner", a["runs"][0])
            self.assertFalse(self.hosted_state(page, None)["admin"])  # locally: no admins
            self.assertEqual(page.manageable_run("b-run", "boss@x.co")["id"], "b-run")
            (jobs / "b-run" / "trials" / "t__m__1").mkdir(parents=True)
            self.assertNotEqual(page.trace("b-run", "t__m__1", "boss@x.co"), {"error": "No such attempt."})
            handler = type("H", (app.Handler,), {"app": page})
            server = app.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()

            def get(path, user):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
                conn.request("GET", path, headers={"x-forwarded-email": user})
                return conn.getresponse().status
            try:
                self.assertEqual(get("/b-run/report.json", "boss@x.co"), 200)
                self.assertEqual(get("/b-run/report.json", "a@x.co"), 404)
                (Path(d) / "data" / "access.json").write_text(json.dumps({"admins": ["a@x.co"]}))  # boss removed
                self.assertEqual(get("/b-run/report.json", "boss@x.co"), 404)
                self.assertEqual(get("/b-run/report.json", "a@x.co"), 200)
            finally:
                server.shutdown()

    def test_a_run_on_a_private_repository_belongs_to_its_starter(self):
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d))
            ready = {"busy": False, "runs": [], "checks": {"sandboxes": True, "gh": True}}
            with mock.patch.object(page, "state", return_value=ready), mock.patch.object(page, "spawn") as spawn, \
                    mock.patch.object(app.pipeline, "preflight"), \
                    mock.patch.object(page, "repo_info", return_value={"repo": "o/a", "defaults": True, "private": True}):
                started = page.start({"pulls": {"o/a": [1]}, "models": ["m"]}, "a@x.co")
            access = json.loads((Path(d) / started["id"] / app.ACCESS).read_text())
        self.assertEqual(access, {"owner": "a@x.co", "private": True})
        spawn.assert_called_once()

    def test_the_page_starts_runs_with_its_llm_judges_switch(self):
        def started(form: dict, judges_on: bool = True) -> list[str]:
            with tempfile.TemporaryDirectory() as d:
                page = app.App(Path(d))
                state = {"busy": False, "runs": [], "checks": {"sandboxes": True, "gh": True},
                         "judges": {"on": judges_on, "cost_per_attempt": 0.1}}
                with mock.patch.object(page, "state", return_value=state), \
                        mock.patch.object(page, "spawn") as spawn, \
                        mock.patch.object(app.pipeline, "preflight") as preflight, \
                        mock.patch.object(page, "repo_info", return_value={"repo": "o/a", "defaults": True}):
                    self.assertIn("id", page.start({"pulls": {"o/a": [1]}, "models": ["m"], **form}))
            self.assertEqual(preflight.call_args.args[1], "none")  # the models' keys; the run picks its judges
            return [a for a in spawn.call_args.args[1] if a in ("--judge", "none")]
        self.assertEqual(started({}), [])  # on by default: the run's own default, the judges that can run
        self.assertEqual(started({"judges": True}), [])
        self.assertEqual(started({"judges": False}), ["--judge", "none"])  # off: the hidden tests alone
        self.assertEqual(started({"judges": True}, judges_on=False), ["--judge", "none"])  # no judge key here

    def test_judges_are_asked_only_when_a_run_wants_them(self):
        panel = mock.Mock(spec=Panel)
        with mock.patch.object(app.pipeline.config, "load", return_value=({}, panel)):
            self.assertEqual(app.pipeline.preflight([], "none"), ([], None))  # the hidden tests alone decide
            panel.available.assert_not_called()
            panel.only.return_value.problem.return_value = "the judge needs KEY"
            with self.assertRaises(SystemExit):  # named, a judge that can't run stops the run before it starts
                app.pipeline.preflight([], "a")

    @staticmethod
    def add_run(jobs: Path, run_id: str, owner: str | None, phase: str = "running", cost: float = 0.0,
                request: dict | None = None, age: timedelta = timedelta()) -> None:
        (jobs / run_id).mkdir(parents=True)
        started = (datetime.now(timezone.utc) - age).isoformat(timespec="seconds")
        (jobs / run_id / "run.json").write_text(json.dumps({
            "run_id": run_id, "created_at": started, "request": request or {"repos": ["o/a"]},
            "tasks": [], "models": [], "status": {"phase": phase, "pid": 1}}))
        (jobs / run_id / "report.json").write_text(json.dumps({"models": [], "trials": [], "summary": {"m": {"cost_usd": cost}}}))
        if cost:  # what it paid for, in its ledger, when it started
            (jobs / run_id / rundir.SPEND_LEDGER).write_text(json.dumps(
                {"at": started, "kind": "agent", "trial": "t", "model": "m", "usd": cost}) + "\n")
        if owner:
            (jobs / run_id / app.ACCESS).write_text(json.dumps({"owner": owner, "private": False}))

    def hosted_state(self, page: app.App, user: str | None) -> dict:
        with mock.patch.object(page, "checks", return_value={"sandboxes": True}), mock.patch.object(app, "alive", return_value=True), \
                mock.patch.object(app.config, "load", return_value=({}, Panel([]))):
            return page.state(user=user)

    def test_the_hosted_page_says_where_people_open_it(self):
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d))
            with mock.patch.object(app, "APP_ORIGIN", "https://eval.example"):
                self.assertIsNone(self.hosted_state(page, None)["origin"])  # locally there's no address to move to
                with mock_env(PR_EVAL_PUBLIC_REPOS_ONLY="1"):
                    self.assertEqual(self.hosted_state(page, "a@x.co")["origin"], "https://eval.example")

    def test_how_many_runs_go_at_once_in_all_and_for_one_person(self):
        quick = next(iter(app.tasks.sample(True))).lower()
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            self.add_run(jobs, "r1", "a@x.co")
            page = app.App(jobs)
            self.assertIn("already going", self.hosted_state(page, None)["blocked"])  # locally: one at a time, as before
            with mock.patch.object(app, "MAX_RUNS", 2), mock.patch.object(app, "alive", return_value=True):
                self.assertIn("Your run is still going", self.hosted_state(page, "a@x.co")["blocked"])
                self.assertIsNone(self.hosted_state(page, "b@x.co")["blocked"])
                self.assertIn("using o/a", page.taken({"o/a", "o/b"}))  # it would clone and check o/a at once
                self.assertIsNone(page.taken({"o/b"}))
                self.assertIsNone(page.taken(None))  # the quick sample doesn't read o/a
                self.add_run(jobs, "r2", "c@x.co", request={"quick": True})
                self.assertIsNone(page.taken(None))  # two quick samples only read their checked tasks
                self.assertIn(f"using {quick}", page.taken({quick}))
                self.assertIn("2 runs are going", self.hosted_state(page, "b@x.co")["blocked"])
                page.claims["r3"] = {"o/c"}
                (jobs / "r3").mkdir()  # started a moment ago: no run.json yet
                page.children["r3"] = SimpleNamespace(poll=lambda: None)
                self.assertIn("using o/c", page.taken({"o/c"}))
            self.assertIsNone(page.taken({"o/a"}))  # one run at a time: nothing to share with

    def test_spending_limits_count_the_last_day_in_all_and_for_one_person(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app, "SPEND_PER_PERSON", 50.0), \
                mock.patch.object(app, "SPEND_TOTAL", 100.0):
            jobs = Path(d)
            self.add_run(jobs, "r1", "a@x.co", phase="done", cost=45)
            self.add_run(jobs, "old", "a@x.co", phase="done", cost=1000, age=timedelta(days=2))
            page = app.App(jobs)
            state = self.hosted_state(page, "a@x.co")
            self.assertEqual((state["spend"], state["blocked"]), ({"spent": 45, "cap": 50, "reserved": 0}, None))
            self.assertIsNone(self.hosted_state(page, None)["spend"])  # locally, no one's own limit
            model = {"key": "m", "cost_per_try": 1.0, "solve_rate": 1.0,
                     "by_scope": {"o/a": {"cost_per_try": 0.1, "solve_rate": 1.0}}}
            state["models"] = [model]
            self.assertIn("about $10.00, and you have $5.00 left of your $50.00", page.over_budget(state, ["m"], 10, "o/x", "a@x.co"))
            self.assertIsNone(page.over_budget(state, ["m"], 10, "o/a", "a@x.co"))  # cheaper on this repository
            model["solve_rate"] = 0.0  # never solves on the first try: every attempt pays for every try
            self.assertIn("about $30.00", page.over_budget(state, ["m"], 10, "o/x", "a@x.co", tries=3))
            self.assertIn("about $10.00", page.over_budget(state, ["m"], 10, "o/x", "a@x.co", tries=1))
            # No earlier run prices "other": each of its tries counts as the dearest of UNKNOWN_ATTEMPT_COST and every try seen.
            self.assertIn(f"about {app.usd(app.UNKNOWN_ATTEMPT_COST * 10 * pipeline.DEFAULT_TRIES)}",
                          page.over_budget(state, ["other"], 10, "o/a", "a@x.co"))
            with mock.patch.object(app, "UNKNOWN_ATTEMPT_COST", 0.01):
                self.assertIn("about $10.00", page.over_budget(state, ["other"], 10, "o/a", "a@x.co", tries=1))
            self.add_run(jobs, "r2", "a@x.co", phase="done", cost=10)
            self.assertIn("reached your $50.00 limit", self.hosted_state(page, "a@x.co")["blocked"])
            self.add_run(jobs, "r3", None, phase="done", cost=50)
            state = self.hosted_state(page, "b@x.co")
            self.assertIn("reached its $100 limit", state["blocked"])
            self.assertEqual(state["spend"], {"spent": 0, "cap": 50, "reserved": 0})

    def test_runs_going_hold_what_they_are_still_expected_to_spend(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app, "SPEND_PER_PERSON", 50.0), \
                mock.patch.object(app, "SPEND_TOTAL", 100.0), mock.patch.object(app, "RUNS_PER_PERSON", 3), \
                mock.patch.object(app, "MAX_RUNS", 20):
            jobs = Path(d)
            self.add_run(jobs, "a-going", "a@x.co", cost=10)  # estimated at $40 when it started: $30 still to come
            access = jobs / "a-going" / app.ACCESS
            access.write_text(json.dumps({**json.loads(access.read_text()), "estimate": 40.0}))
            self.add_run(jobs, "b-going", "b@x.co", cost=50)  # past its estimate: holds nothing more
            access = jobs / "b-going" / app.ACCESS
            access.write_text(json.dumps({**json.loads(access.read_text()), "estimate": 20.0}))
            page = app.App(jobs)
            state = self.hosted_state(page, "a@x.co")
            self.assertEqual((state["spend"], state["reserved_total"]), ({"spent": 10, "cap": 50, "reserved": 30}, 30))
            self.assertIsNone(state["blocked"])  # a second run of their own may start beside the first
            state["models"] = [{"key": "m", "cost_per_try": 1.0, "solve_rate": 1.0}]
            self.assertIsNone(page.over_budget(state, ["m"], 10, "o/x", "a@x.co", tries=1))  # 10 + 30 + 10 fits 50
            self.assertIn("you have $10.00 left of your $50.00 for the last 24 hours, counting what your runs going are expected to spend.",
                          page.over_budget(state, ["m"], 11, "o/x", "a@x.co", tries=1))
            other = self.hosted_state(page, "c@x.co")  # the page: 60 spent and 30 still to come of 100
            other["models"] = state["models"]
            self.assertIn("this page has $10.00 left of its $100 for the last 24 hours, counting what the runs going are expected to spend.",
                          page.over_budget(other, ["m"], 11, "o/x", "c@x.co", tries=1))

    def test_a_run_started_with_limits_keeps_its_estimate(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app, "SPEND_PER_PERSON", 500.0):
            page = app.App(Path(d))
            ready = {"busy": False, "runs": [], "checks": {"sandboxes": True, "gh": True}, "spend": {"spent": 0, "cap": 500},
                     "spent_total": 0, "quick": {"tasks": 10}, "models": [{"key": "m", "cost_per_try": 2.0, "solve_rate": 1.0}]}
            with mock.patch.object(page, "state", return_value=ready), mock.patch.object(page, "spawn"), \
                    mock.patch.object(app.pipeline, "preflight"), \
                    mock.patch.object(page, "repo_info", return_value={"repo": "o/a", "defaults": True}):
                started = page.start({"pulls": {"o/a": [1, 2, 3]}, "models": ["m"]}, "a@x.co")
            access = json.loads((Path(d) / started["id"] / app.ACCESS).read_text())
            self.assertEqual(access, {"owner": "a@x.co", "private": False, "estimate": 6.0})

    def test_spending_counts_each_runs_ledger_by_when_it_was_spent(self):
        def ledger(jobs: Path, run_id: str, *entries: tuple) -> None:
            (jobs / run_id / rundir.SPEND_LEDGER).write_text("".join(
                json.dumps({"at": (datetime.now(timezone.utc) - age).isoformat(timespec="seconds"), "kind": kind,
                            "trial": "t", "model": model, "usd": cost}) + "\n" for kind, model, cost, age in entries) + '{"at": "half')
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app, "SPEND_PER_PERSON", 50.0):
            jobs = Path(d)
            # Started two days ago, resumed now: what it spent today counts, not what it spent then.
            self.add_run(jobs, "resumed", "a@x.co", phase="done", cost=999, age=timedelta(days=2))
            ledger(jobs, "resumed", ("agent", "m", 30.0, timedelta(days=2)), ("agent", "m", 4.0, timedelta()),
                   ("judge", "kimi", 0.5, timedelta()))
            # An attempt that ran with no price counts as its model's cost per attempt, an unpriced judge UNKNOWN_JUDGE_COST.
            self.add_run(jobs, "unpriced", "a@x.co", phase="done", cost=0)
            ledger(jobs, "unpriced", ("agent", "m", None, timedelta()), ("agent", "new", None, timedelta()),
                   ("judge", "gpt", None, timedelta()))
            everyone = app.App(jobs).everyone()
            spent, by_owner = app.spending(everyone, {"m": 2.0, "": 5.0})
            self.assertEqual(by_owner, {"a@x.co": spent})
            self.assertAlmostEqual(spent, 4.5 + 2.0 + 5.0 + app.UNKNOWN_JUDGE_COST)
            self.assertEqual(app.App(jobs).unpriced(everyone)[""], app.UNKNOWN_ATTEMPT_COST)

    def test_each_charge_is_one_line_in_its_runs_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            trial_dir = Path(d) / "trials" / "t1"
            trial_dir.mkdir(parents=True)
            runner.charge(trial_dir, "agent", "m", 1.25)
            runner.charge(trial_dir, "judge", "kimi", None)
            lines = [json.loads(line) for line in (Path(d) / rundir.SPEND_LEDGER).read_text().splitlines()]
        self.assertEqual([(e["kind"], e["trial"], e["model"], e["usd"]) for e in lines],
                         [("agent", "t1", "m", 1.25), ("judge", "t1", "kimi", None)])

    def test_going_runs_stop_once_their_owner_or_the_page_passes_its_limit(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app, "SPEND_PER_PERSON", 50.0), \
                mock.patch.object(app, "SPEND_TOTAL", 100.0), mock.patch.object(app, "alive", return_value=True), \
                mock.patch.object(app.os, "kill") as kill, contextlib.redirect_stdout(io.StringIO()):
            jobs = Path(d)
            self.add_run(jobs, "a-done", "a@x.co", phase="done", cost=30)
            self.add_run(jobs, "a-going", "a@x.co", cost=10)
            self.add_run(jobs, "b-going", "b@x.co", cost=5)
            page = app.App(jobs)
            self.assertEqual(page.enforce_spending(), [])  # a has spent 40 of 50
            with (jobs / "a-going" / rundir.SPEND_LEDGER).open("a") as ledger:  # its next attempt costs 15
                ledger.write(json.dumps({"at": rundir.now(), "kind": "agent", "trial": "t2", "model": "m", "usd": 15}) + "\n")
            self.assertEqual(page.enforce_spending(), ["a-going"])  # a passed 50 while it ran; b's run goes on
            kill.assert_called_once_with(1, app.signal.SIGINT)
            self.assertEqual(page.enforce_spending(), [])  # told once: a second Ctrl-C would cut its cleanup short
            self.add_run(jobs, "c-done", "c@x.co", phase="done", cost=45)
            self.assertEqual(page.enforce_spending(), ["b-going"])  # the page passed 100: every run stops
            self.assertIn("this page reached its $100 limit", (jobs / "b-going" / app.OVER_LIMIT).read_text())
            run = json.loads((jobs / "a-going" / "run.json").read_text())
            run["status"]["phase"] = "stopped"
            (jobs / "a-going" / "run.json").write_text(json.dumps(run))
            self.assertIn("its owner reached their $50.00 limit", page.describe(jobs / "a-going")["detail"])

    def test_a_run_started_while_signed_in_records_its_starter(self):
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d))
            ready = {"busy": False, "runs": [], "checks": {"sandboxes": True, "gh": True}}
            with mock.patch.object(page, "state", return_value=ready), mock.patch.object(page, "spawn"), \
                    mock.patch.object(app.pipeline, "preflight"), \
                    mock.patch.object(page, "repo_info", return_value={"repo": "o/a", "defaults": True}):
                started = page.start({"pulls": {"o/a": [1]}, "models": ["m"]}, "a@x.co")
                page.state.return_value = {**ready, "blocked": "Your run is still going."}
                refused = page.start({"pulls": {"o/a": [1]}, "models": ["m"]}, "a@x.co")
            access = json.loads((Path(d) / started["id"] / app.ACCESS).read_text())
        self.assertEqual(access, {"owner": "a@x.co", "private": False})  # only they see it; it counts as theirs
        self.assertEqual(refused, {"error": "Your run is still going."})

    def test_runs_started_in_the_same_second_get_their_own_folders(self):
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d))
            ready = {"busy": False, "runs": [], "checks": {"sandboxes": True, "gh": True}, "quick": {"tasks": 10}}
            with mock.patch.object(page, "state", return_value=ready), mock.patch.object(page, "spawn"), \
                    mock.patch.object(app.pipeline, "preflight"), \
                    mock.patch.object(app, "datetime", SimpleNamespace(now=lambda: datetime(2026, 10, 29, 9, 0, 0))):
                ids = [page.start({"quick": True, "models": ["m"]}, who)["id"] for who in ("a@x.co", "b@x.co")]
        self.assertEqual(ids, ["quick-20261029-090000", "quick-20261029-090000-2"])

    def test_a_run_lands_in_the_pages_jobs_folder(self):
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d))
            with mock.patch.object(app.subprocess, "Popen") as popen:
                page.spawn("r1", ["o/a#1"])
        self.assertEqual(popen.call_args.args[0][-3:], ["o/a#1", "--jobs", d])  # not the default jobs/ folder

    def test_favorite_prs_are_kept_per_person_newest_first(self):
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d) / "jobs")
            page.favorite({"repo": "o/r", "number": 1, "title": "One", "saved": True}, "a@x.co")
            page.favorite({"repo": "https://github.com/o/r", "number": 2, "title": "Two", "saved": True}, "a@x.co")
            page.favorite({"repo": "O/R", "number": 1, "title": "One", "saved": True}, "a@x.co")  # saved again: first
            page.favorite({"repo": "x/y", "number": 9, "saved": True})  # locally, no one in particular
            self.assertEqual([(f["repo"], f["number"]) for f in app.App(Path(d) / "jobs").favorites("a@x.co")],
                             [("O/R", 1), ("o/r", 2)])  # kept on disk, once each
            page.favorite({"repo": "o/r", "number": 1, "saved": False}, "a@x.co")
            self.assertEqual([f["number"] for f in page.favorites("a@x.co")], [2])
            self.assertEqual([f["number"] for f in page.favorites(None)], [9])
            self.assertEqual(page.favorites("b@x.co"), [])
            for bad in ({"repo": "nope", "number": 1}, {"repo": "o/r", "number": "1"}, {"repo": "o/r", "number": 0}):
                self.assertIn("error", page.favorite({**bad, "saved": True}, "a@x.co"))

    def test_finding_prs_by_words(self):
        page = app.App(Path("/nonexistent"))
        with mock.patch.object(page, "repo_info", return_value={"repo": "o/r"}), \
                mock.patch.object(app.tasks, "search", return_value=[7, 3]) as search, \
                mock.patch.object(app.tasks, "browse", return_value=[{"number": 7}, {"number": 3}]) as browse:
            self.assertEqual(page.pulls("o/r", words="binding")["prs"], [{"number": 7}, {"number": 3}])
            search.return_value = []
            self.assertEqual(page.pulls("o/r", words="nothing like it")["prs"], [])
        self.assertEqual(browse.call_args.args[:2], ("o/r", [7, 3]))
        self.assertEqual(search.call_count, 2)

    def test_picked_prs_become_the_runs_arguments(self):
        self.assertEqual(app.App.chosen_pulls({"https://github.com/o/a": [2, 1, 2], "x/b": [9], "y/c": []}),
                         {"o/a": [1, 2], "x/b": [9]})
        for bad in ({"o/a": ["1"]}, {"o/a": [0]}, {"not a repo": [1]}, {"o/a": list(range(1, app.MAX_LIMIT + 2))}):
            self.assertIsInstance(app.App.chosen_pulls(bad), str, bad)
        with tempfile.TemporaryDirectory() as d:
            page = app.App(Path(d))
            ready = {"busy": False, "checks": {"sandboxes": True, "gh": True}}
            with mock.patch.object(page, "state", return_value=ready), mock.patch.object(page, "spawn") as spawn, \
                    mock.patch.object(app.pipeline, "preflight"), \
                    mock.patch.object(page, "repo_info", return_value={"repo": "o/a", "defaults": True}):
                started = page.start({"pulls": {"o/a": [3, 1]}, "models": ["m"]})
                refused = page.start({"pulls": {"o/a": [1], "x/b": [2]}, "models": ["m"], "setup": "npm ci", "test": "npx t"})
        self.assertTrue(started["id"].startswith("a-"))
        self.assertEqual(spawn.call_args.args[1], ["o/a#1", "o/a#3", "--models", "m", "--name", started["id"]])
        self.assertIn("one repository", refused["error"])

    def test_the_page_serves_reports_and_traces_but_not_raw_logs(self):
        import http.client
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d) / "r1" / "trials" / "t__m__1"
            trial.mkdir(parents=True)
            (trial / "agent.jsonl").write_text("{}\n")
            (Path(d) / "r1" / "report.json").write_text("{}")
            (Path(d) / "r2").mkdir()  # someone's run on a private repository
            (Path(d) / "r2" / "report.json").write_text("{}")
            (Path(d) / "r2" / app.ACCESS).write_text(json.dumps({"owner": "a@x.co", "private": True}))
            handler = type("H", (app.Handler,), {"app": app.App(Path(d))})
            server = app.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            port = server.server_address[1]

            def get(path, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port)
                conn.request("GET", path, headers=headers or {})
                response = conn.getresponse()
                return response.status, response.read()
            try:
                self.assertEqual(get("/r1/report.json")[0], 200)
                self.assertEqual(get("/r2/report.json")[0], 404)
                self.assertEqual(get("/r2/report.json", {"x-forwarded-email": "b@x.co"})[0], 404)
                self.assertEqual(get("/r2/report.json", {"x-forwarded-email": "a@x.co"})[0], 200)
                # Any other identity header names no one.
                self.assertEqual(get("/r2/report.json", {"x-pr-eval-user": "a@x.co"})[0], 404)
                self.assertEqual(get("/r1/trials/t__m__1/agent.jsonl")[0], 404)
                self.assertEqual(get("/r1/run.json")[0], 404)
                # HEAD says nothing about files, not even whether another person's run has them.
                for path in ("/r2/report.json", "/r2/", "/r1/run.json"):
                    conn = http.client.HTTPConnection("127.0.0.1", port)
                    conn.request("HEAD", path, headers={"x-forwarded-email": "b@x.co"})
                    self.assertEqual(conn.getresponse().status, 405)
                status, body = get("/api/trace?run=r1&trial=t__m__1")
                self.assertEqual((status, json.loads(body)["steps"]), (200, []))
                self.assertEqual(get("/api/trace?run=..&trial=r1")[0], 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_only_this_page_can_start_runs(self):
        import http.client
        import threading
        with tempfile.TemporaryDirectory() as d:
            handler = type("H", (app.Handler,), {"app": app.App(Path(d))})
            server = app.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            port = server.server_address[1]

            def post(headers):
                conn = http.client.HTTPConnection("127.0.0.1", port)
                conn.request("POST", "/api/runs/x/stop", body="{}", headers=headers)
                return conn.getresponse().status
            try:
                self.assertEqual(post({"content-type": "text/plain"}), 403)  # a form on another site
                self.assertEqual(post({"content-type": "application/json", "origin": "https://evil.example"}), 403)
                self.assertEqual(post({"content-type": "application/json", "host": "evil.example"}), 403)
                self.assertEqual(post({"content-type": "application/json", "origin": f"http://127.0.0.1:{port}"}), 400)
                # Hosted, the browser's Origin is the public site's, and only that one.
                with mock.patch.object(app, "APP_ORIGIN", "https://eval.example"):
                    self.assertEqual(post({"content-type": "application/json", "origin": "https://eval.example"}), 400)
                    self.assertEqual(post({"content-type": "application/json", "origin": "https://other.example"}), 403)
                    self.assertEqual(post({"content-type": "application/json", "origin": "https://eval.example.evil"}), 403)
            finally:
                server.shutdown()
                server.server_close()


class ReportTest(unittest.TestCase):
    def trial(self, task, model, outcome, cost):
        return {"trial": f"{task}__{model}__1", "task_id": task, "model": model, "attempt": 1, "outcome": outcome,
                "agent": {"cost_usd": cost, "seconds": 60, "num_turns": 5, "tokens": {"input": 10, "output": 5}},
                "tests": {"passed": outcome == "solved"}, "judge": {"verdict": "pass"}}

    def test_summary_definitions(self):
        trials = [self.trial("t1", "m", "solved", 1.0), self.trial("t2", "m", "failed", 1.0),
                  self.trial("t3", "m", "invalid", 5.0)]
        s = report.summarize(trials)
        self.assertEqual((s["valid"], s["invalid"], s["solved"]), (2, 1, 1))
        self.assertEqual(s["pass_at_1"], 0.5)
        self.assertEqual(s["cost_per_solved"], 2.0)  # the failure is paid for; the invalid one is not counted

    def test_a_run_from_before_tries_reads_as_before(self):
        trials = [self.trial("t1", "m", "solved", 1.0), self.trial("t2", "m", "failed", 1.0)]
        s = report.summarize(trials)
        self.assertEqual((s["cost_per_attempt"], s["cost_per_solved"], s["median_seconds"], s["median_turns"],
                          s["mean_output_tokens"]), (1.0, 2.0, 60, 5, 5))
        self.assertEqual((s["tries"], s["cost_per_try"], s["solved_on"]), (2, 1.0, [1]))
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x").mkdir()
            (Path(d) / "x" / "result.json").write_text(json.dumps(trials[0]))
            record = report.trial_record(Path(d) / "x")
        self.assertNotIn("try", record)
        self.assertNotIn("earlier_tries", record)

    def test_an_attempt_pays_for_every_try_and_says_which_one_solved_it(self):
        later = {**self.trial("t1", "m", "solved", 1.0), "try": 2,
                 "started_at": "2026-10-20T00:01:00+00:00", "finished_at": "2026-10-20T00:02:00+00:00",
                 "earlier_tries": [{"try": 1, "outcome": "failed", "started_at": "2026-10-20T00:00:00+00:00",
                                    "finished_at": "2026-10-20T00:00:30+00:00",
                                    "agent": {"cost_usd": 2.0, "seconds": 30, "num_turns": 2, "tokens": {"output": 7}}}]}
        s = report.summarize([later, self.trial("t2", "m", "failed", 1.0)])
        self.assertEqual((s["solved"], s["cost_usd"], s["cost_per_attempt"], s["cost_per_solved"]), (1, 4.0, 2.0, 4.0))
        self.assertEqual((s["tries"], s["solved_on"]), (3, [0, 1]))
        self.assertAlmostEqual(s["cost_per_try"], 4 / 3)
        self.assertEqual((s["median_seconds"], s["median_turns"], s["mean_output_tokens"]), (75, 6, 8.5))  # 90 and 60, ...
        timing = report.summarize_timing([later])
        self.assertEqual((timing["elapsed_seconds"], timing["total_working_seconds"], timing["timed_attempts"]), (90, 90, 1))

    def test_rate_limit_waits_are_not_working_time(self):
        with tempfile.TemporaryDirectory() as d:
            trial_dir = Path(d) / "x__glm-5.3__1"
            trial_dir.mkdir()
            trial = self.trial("x", "glm-5.3", "solved", 0.5)
            trial["agent"].update(seconds=100, retry_wait_seconds=30)
            (trial_dir / "result.json").write_text(json.dumps(trial))
            record = report.trial_record(trial_dir)
        self.assertEqual(record["agent"]["working_seconds"], 70)
        self.assertEqual(report.summarize([record])["median_seconds"], 70)

    def test_a_run_from_another_machine_reads_this_checkouts_tasks(self):
        with tempfile.TemporaryDirectory() as d:
            job, tasks_dir = Path(d) / "job", Path(d) / "tasks"
            (job / "trials" / "o__r-1__m__1").mkdir(parents=True)
            (job / "trials" / "o__r-1__m__1" / "result.json").write_text(json.dumps(self.trial("o__r-1", "m", "solved", 1.0)))
            (job / "run.json").write_text(json.dumps({"run_id": "job", "models": [{"key": "m", "label": "M"}], "attempts": 1,
                                                       "tasks": ["o__r-1"], "tasks_dir": "/Users/someone-else/tasks"}))
            (tasks_dir / "o__r-1").mkdir(parents=True)
            (tasks_dir / "o__r-1" / "instruction.md").write_text("# Fix it\n")
            (tasks_dir / "o__r-1" / "task.toml").write_text(
                '[task]\nid = "o__r-1"\nrepo = "o/r"\npr_number = 1\nurl = "u"\ntitle = "Fix it"\nlanguage = "Go"\n'
                'size_bucket = "small"\nlines_changed = 3\nfiles_changed = 1\nmerged_at = "2026-10-20"\n[verifier]\ntest = "go test"\n')
            with mock.patch.object(report, "DEFAULT_TASKS", tasks_dir):
                data = report.build_data(job)
        self.assertEqual(data["tasks"][0]["repo"], "o/r")

    def test_pages_hide_docker_wording(self):
        page = app.PAGE.read_text()
        self.assertNotIn("Docker", page)
        self.assertNotIn("Docker", report.TEMPLATE.read_text())
        self.assertIn("Baseten Sandboxes, where attempts run", page)
        self.assertNotIn("Blaxel workspace", page)
        self.assertNotIn("Blaxel CLI", page)
        self.assertNotIn("run.image", web_source("src/features/report"))  # the trial image stays out of reports

    def test_report_header_omits_judge_metadata(self):
        view = web_source("src/features/report/ReportView.tsx")
        header = view.split("export function reportFacts", 1)[1].split("export function Banners", 1)[0]
        self.assertNotIn("judge", header.lower())
        self.assertIn("if (r.judge)", web_source("src/features/report/TaskSheet.tsx"))  # verdicts stay in the attempt details

    def test_total_timing_distinguishes_parallel_work_from_elapsed_time(self):
        trials = [
            {"started_at": "2026-10-20T00:00:00+00:00", "finished_at": "2026-10-20T00:00:10+00:00",
             "agent": {"seconds": 8, "working_seconds": 6}},
            {"started_at": "2026-10-20T00:00:05+00:00", "finished_at": "2026-10-20T00:00:15+00:00",
             "agent": {"seconds": 9, "working_seconds": 7}, "outcome": "invalid"},
        ]
        timing = report.summarize_timing(trials)
        self.assertEqual(timing["elapsed_seconds"], 15)  # parallel spans are not added together
        self.assertEqual(timing["total_working_seconds"], 13)  # waits excluded; invalid work still took time
        self.assertEqual(timing["timed_attempts"], 2)
        run = report.summarize_timing(trials, "2026-10-19T23:59:55+00:00")
        self.assertEqual(run["elapsed_seconds"], 20)  # includes setup before the first attempt

    def test_wall_clock_leaves_out_the_time_a_stopped_run_sat_idle(self):
        trials = [
            {"started_at": "2026-10-20T00:00:00+00:00", "finished_at": "2026-10-20T00:10:00+00:00"},
            {"started_at": "2026-10-20T00:05:00+00:00", "finished_at": "2026-10-20T00:12:00+00:00"},
            {"started_at": "2026-10-21T09:00:00+00:00", "finished_at": "2026-10-21T09:03:00+00:00"},  # resumed next day
        ]
        self.assertEqual(report.summarize_timing(trials)["elapsed_seconds"], 15 * 60)
        self.assertEqual(report.summarize_timing(trials, "2026-10-19T23:58:00+00:00")["elapsed_seconds"], 17 * 60)

    def test_total_timing_does_not_invent_missing_measurements(self):
        self.assertIsNone(report.summarize_timing([])["elapsed_seconds"])
        self.assertIsNone(report.summarize_timing([])["total_working_seconds"])
        partial = report.summarize_timing([
            {"started_at": "2026-10-20T00:00:00+00:00", "finished_at": "2026-10-20T00:00:10+00:00",
             "agent": {"seconds": 8}},
            {"agent": None},
        ])
        self.assertIsNone(partial["elapsed_seconds"])
        self.assertEqual(partial["total_working_seconds"], 8)
        self.assertEqual((partial["timed_attempts"], partial["attempts"]), (1, 2))

    def test_report_has_ranked_cards_and_three_way_task_comparison(self):
        template = report.TEMPLATE.read_text()
        for heading in ("Head to head", "All models", "Quality against cost", "Total wall clock"):
            self.assertIn(heading, template)
        self.assertNotIn("By task type", template)
        view = web_source("src/features/report")
        for metric in ("pass_at_1", "cost_per_solved", "median_seconds"):
            self.assertIn(f'"{metric}"', view)
        self.assertIn("Agent's diff", template)
        self.assertIn("Merged diff", template)
        self.assertNotIn("How this was measured", template)

    def test_built_pages_match_their_sources(self):
        # Each page carries a hash of the web/ sources it was built from (web/build.ts computes it the
        # same way). A mismatch means web/ changed without `cd web && npm ci && npm run build`.
        digest = hashlib.sha256()
        files = []
        for entry in ("src", "index.html", "report.html", "vite.config.ts", "build.ts", "package-lock.json"):
            full = WEB / entry
            files += [p for p in full.rglob("*") if p.is_file()] if full.is_dir() else [full]
        for rel in sorted(p.relative_to(WEB).as_posix() for p in files):
            digest.update(rel.encode() + b"\0" + (WEB / rel).read_bytes() + b"\0")
        for page in (app.PAGE, report.TEMPLATE):
            built = page.read_text().partition('<meta name="pr-eval-build" content="')[2][:64]
            self.assertEqual(built, digest.hexdigest(), f"{page.name} is stale: run `cd web && npm run build`")

    def test_report_template_keeps_one_slot_for_data_and_title(self):
        template = report.TEMPLATE.read_text()
        self.assertEqual(template.count("__REPORT_DATA__"), 1)
        self.assertEqual(template.count("__REPORT_TITLE__"), 1)
        self.assertNotIn("__REPORT_DATA__", app.PAGE.read_text())

    def test_report_builds_from_a_job_directory(self):
        with tempfile.TemporaryDirectory() as d:
            job = Path(d) / "jobs" / "r1"
            for model, outcome in (("claude-opus", "solved"), ("glm-5.3", "failed")):
                trial_dir = job / "trials" / f"x__{model}__1"
                trial_dir.mkdir(parents=True)
                (trial_dir / "result.json").write_text(json.dumps(self.trial("x", model, outcome, 0.5)))
                (trial_dir / "agent.patch").write_text("diff --git a/x b/x\n+</script><b>\n+<!--<script>\n+" + KEY)
            (job / "run.json").write_text(json.dumps({
                "run_id": "r1", "created_at": "2026-10-16T00:00:00+00:00", "attempts": 1, "tasks": ["x"],
                "tasks_dir": str(Path(d) / "tasks"), "image": "img", "harness_version": "2.1.296", "judge": None,
                "models": [anthropic_model().as_dict(), baseten_model().as_dict()]}))
            with mock.patch.dict(os.environ, {"BASETEN_API_KEY": KEY}):
                html = report.build(job).read_text()
            self.assertNotIn(KEY, html + (job / "report.json").read_text())  # a known key is masked
            data = json.loads((job / "report.json").read_text())
            self.assertTrue(data["complete"])
            self.assertEqual(data["summary"]["claude-opus"]["solved"], 1)
            self.assertNotIn("+</script><b>", html)  # an agent's diff can't end the data block
            self.assertNotIn("<!--<script>", html)  # nor keep the real end tag from closing it
            block = html.split('<script id="report-data" type="application/json">', 1)[1].split("</script>", 1)[0]
            self.assertNotIn("<", block)
            self.assertEqual(json.loads(block)["summary"]["claude-opus"]["solved"], 1)  # still valid JSON
            # A report written in an older design opens in today's: the page builds it again from report.json.
            (job / "report.html").write_text("old design")
            served = report.current_html(job).decode()
            self.assertIn("<title>Self-Serve Model Eval Sandbox · r1</title>", served)
            self.assertNotIn("+</script><b>", served)
            (job / "report.json").write_text("{")
            self.assertIsNone(report.current_html(job))  # unreadable: the page serves report.html as written


def judged_task(d: str) -> tasks.Task:
    (Path(d) / "solution").mkdir()
    (Path(d) / "solution" / "reference.patch").write_text("diff")
    return tasks.Task(id="x", path=Path(d), meta={"task": {"repo": "a/b"}}, instruction="do it")


def chat_reply(content: str):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())


class TaskScreenTest(unittest.TestCase):
    """A task whose tests need what its request never states is the task's fault, not a model's."""
    PATCH = ("diff --git a/src/lib.py b/src/lib.py\n--- a/src/lib.py\n+++ b/src/lib.py\n@@ -1 +1,2 @@\n"
             "+ROW_LIMIT = 31\n+def page(n):\ndiff --git a/tests/test_lib.py b/tests/test_lib.py\n"
             "+++ b/tests/test_lib.py\n+from src.lib import ROW_LIMIT, Helper\n")

    def task(self, d: str, instruction: str = "Page the campaigns.") -> tasks.Task:
        (Path(d) / "solution").mkdir(exist_ok=True)
        (Path(d) / "solution" / "reference.patch").write_text(self.PATCH)
        return tasks.Task(id="o__r-1", path=Path(d), meta={"task": {"repo": "o/r"}, "environment": {}},
                          instruction=instruction)

    def test_a_test_that_cannot_import_an_unstated_name_is_the_tasks_fault(self):
        out = "ERROR tests/test_lib.py\nE   ImportError: cannot import name 'ROW_LIMIT' from 'src.lib'\n1 error in 1s\n"
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(runner.unstated_name(out, self.task(d)), "ROW_LIMIT")
        with tempfile.TemporaryDirectory() as d:  # the request gave the name: the model's miss
            self.assertIsNone(runner.unstated_name(out, self.task(d, "Add `ROW_LIMIT`.")))
        with tempfile.TemporaryDirectory() as d:  # the merged code never defines it: not the task's doing
            self.assertIsNone(runner.unstated_name(out.replace("ROW_LIMIT", "Helper"), self.task(d)))
            self.assertIsNone(runner.unstated_name("1 failed in 1s", self.task(d)))

    def test_the_check_leaves_out_a_task_the_screen_fails_without_a_sandbox(self):
        panel = Panel([Judge(model="j")])
        with tempfile.TemporaryDirectory() as d:
            task = self.task(d)
            verdict = {"verdict": "fail", "reason": "tests want a message the request never gives"}
            with mock.patch.object(judge, "ask", return_value=verdict) as asked, \
                    mock.patch.object(runner, "start_container") as started:
                record = runner.validate_task(task, runner.Settings(judge=panel))
                self.assertEqual(record["status"], runner.UNSTATED)
                self.assertIn("never gives", record["screen"]["reason"])
                started.assert_not_called()
                self.assertFalse(runner.needs_check(task, runner.Settings(judge=panel)))
                runner.validate_task(task, runner.Settings(judge=panel))
                self.assertEqual(asked.call_count, 1)  # kept in the task folder, asked once
            self.assertIn(runner.UNSTATED, pipeline.LEFT_OUT)  # the page says why it was left out

    def test_a_task_checked_before_the_screen_is_screened_without_a_new_sandbox(self):
        panel = Panel([Judge(model="j")])
        settings = runner.Settings(judge=panel)
        with tempfile.TemporaryDirectory() as d:
            task = self.task(d)
            (Path(d) / "validation").mkdir()
            runner.write_json(Path(d) / "validation" / "result.json",
                              {"status": "valid", **runner.environment_identity(settings)})
            self.assertTrue(runner.needs_check(task, settings))
            self.assertFalse(runner.needs_check(task, runner.Settings()))  # tests only
            with mock.patch.object(judge, "ask", return_value={"verdict": "pass", "reason": "ok"}), \
                    mock.patch.object(runner, "start_container") as started:
                self.assertEqual(runner.validate_task(task, settings)["status"], "valid")
            started.assert_not_called()
            self.assertFalse(runner.needs_check(task, settings))

    def test_a_screen_that_errs_does_not_block_the_task(self):
        with tempfile.TemporaryDirectory() as d:
            task = self.task(d)
            with mock.patch.object(judge, "ask", return_value={"error": "no key"}):
                self.assertEqual(runner.screen_task(task, Panel([Judge(model="j")]))["error"], "no key")
            self.assertFalse((Path(d) / "screen.json").exists())  # asked again next time


class JudgeTest(unittest.TestCase):
    task = tasks.Task(id="x", path=Path("/nonexistent"), meta={"task": {"repo": "a/b"}}, instruction="do it")
    judge = Judge(model="m", base_url="http://localhost:9", api_key_env="PR_EVAL_TEST_UNSET")

    def test_a_judge_that_cannot_run_is_caught_before_the_run(self):
        self.assertIn("PR_EVAL_TEST_UNSET", self.judge.problem())
        with mock_env(CLAUDE_CODE_OAUTH_TOKEN="t"), mock.patch.object(config.shutil, "which", return_value="/bin/claude"):
            self.assertIn("PR_EVAL_TEST_UNSET", Panel([Judge(model="c", provider="anthropic"), self.judge]).problem())
        with mock_env(PR_EVAL_TEST_KEY="k"):
            unreachable = Judge(model="m", base_url="http://127.0.0.1:9", api_key_env="PR_EVAL_TEST_KEY")
            self.assertIsNone(unreachable.problem())  # a network hiccup doesn't stop a run

    def test_a_claude_judge_needs_claude_code(self):
        with mock.patch.object(config.shutil, "which", return_value=None):
            self.assertIn("runs through Claude Code", Judge(model="claude-x", provider="anthropic", label="C").problem())

    def test_missing_key_is_an_error_not_a_verdict(self):
        with tempfile.TemporaryDirectory() as d:
            graded = judge.grade(Panel([self.judge]), judged_task(d), "diff", {"passed": True}, "")
        self.assertIn("PR_EVAL_TEST_UNSET", graded["error"])
        self.assertNotIn("verdict", graded)

    def test_the_judge_asks_for_its_configured_reasoning_effort(self):
        self.assertEqual({j.effort for j in config.load()[1].judges}, {"high"})
        sent = {}

        def respond(request, timeout):
            sent.update(json.loads(request.data))
            return chat_reply('{"verdict": "pass", "reason": "ok"}')
        with mock_env(PR_EVAL_TEST_KEY="k"), mock.patch.object(judge.urllib.request, "urlopen", side_effect=respond):
            graded = judge.ask_chat(Judge(model="m", base_url="http://x", api_key_env="PR_EVAL_TEST_KEY", effort="high"),
                                    "system", "user")
        self.assertEqual((sent["reasoning_effort"], sent["response_format"]), ("high", {"type": "json_object"}))
        self.assertEqual(graded["verdict"], "pass")

    def test_judges_read_text_changes_and_only_the_names_of_binary_ones(self):
        cache = "diff --git a/x.pyc b/x.pyc\nnew file mode 100644\nGIT binary patch\nliteral 9\nzcmV\n\n"
        code = "diff --git a/lib.py b/lib.py\n--- a/lib.py\n+++ b/lib.py\n@@ -1 +1 @@\n-old\n+new\n"
        shown = judge.readable(cache * 3 + code)
        self.assertTrue(shown.startswith(code))
        self.assertIn("[3 binary files not shown: x.pyc, x.pyc, x.pyc]", shown)
        self.assertEqual(judge.readable(code), code)

    def test_a_verdict_is_read_from_a_fenced_or_chatty_reply(self):
        self.assertEqual(judge.parse('{"verdict": "fail", "reason": "x"}')["verdict"], "fail")
        self.assertEqual(judge.parse('Here:\n```json\n{"verdict": "pass", "reason": "ok"}\n```')["verdict"], "pass")
        for reply in (None, "", "pass", '{"verdict": "maybe"}'):
            with self.assertRaises(ValueError):
                judge.parse(reply)

    def test_the_configured_panel_reaches_each_judge_where_it_runs(self):
        _, panel = config.load()
        opus, gpt, kimi = panel.judges
        self.assertEqual(opus.provider, "anthropic")  # Claude Code, with the Claude models' credential
        self.assertEqual((gpt.base_url, gpt.api_key_env), ("https://api.openai.com/v1", "OPENAI_API_KEY"))
        self.assertEqual((kimi.base_url, kimi.api_key_env), (config.BASETEN_URL, "BASETEN_API_KEY"))
        self.assertIs(panel.chair, kimi)
        self.assertEqual(panel.only("GPT-6.1 Sol").judges, [gpt])
        with self.assertRaises(SystemExit):
            panel.only("gpt-x")

    def test_a_judge_model_the_provider_does_not_list_is_caught(self):
        listing = io.BytesIO(json.dumps({"data": [{"id": "other"}]}).encode())
        with mock_env(PR_EVAL_TEST_KEY="k"), mock.patch.object(config.urllib.request, "urlopen", return_value=listing):
            problem = Judge(model="m", base_url="http://x", api_key_env="PR_EVAL_TEST_KEY").problem()
        self.assertIn("can't use the judge model m", problem)

    def test_the_judges_review_an_attempt_and_never_decide_it(self):
        for verdict in ({"verdict": "pass"}, {"verdict": "fail", "reason": "gamed"}, {"error": "HTTP 500"}):
            with tempfile.TemporaryDirectory() as d, mock.patch.object(runner.judge_mod, "grade", return_value=dict(verdict)):
                saved = runner.judge_attempt(Panel([self.judge]), self.task, "diff", {"passed": True}, "", Path(d))
                self.assertEqual(json.loads((Path(d) / "judge.json").read_text())["seconds"], saved["seconds"])
            self.assertEqual({k: saved[k] for k in verdict}, verdict)  # the verdict only: no outcome comes back

    def test_a_review_lists_its_problems_before_its_verdict(self):
        for prompt in (judge.SYSTEM, judge.CHAIR):
            self.assertLess(prompt.index("First ask what is wrong"), prompt.index("Only then"))
            self.assertIn('{"problems": [', prompt)
        reply = ('{"problems": ["It never handles the empty page.", "", "Edits an unrelated file."], '
                 '"verdict": "fail", "reason": "Misses the empty case."}')
        self.assertEqual(judge.answer(judge.parse(reply)),
                         {"verdict": "fail", "reason": "Misses the empty case.",
                          "problems": ["It never handles the empty page.", "Edits an unrelated file."]})
        self.assertEqual(judge.answer(judge.parse('{"problems": [], "verdict": "pass", "reason": "ok"}'))["problems"], [])
        many = json.dumps({"problems": ["x" * 999] * 20, "verdict": "fail", "reason": "r"})
        self.assertEqual([len(p) for p in judge.parse(many)["problems"]], [judge.MAX_PROBLEM_CHARS] * judge.MAX_PROBLEMS)
        self.assertNotIn("problems", judge.answer(judge.parse('{"verdict": "pass", "reason": "ok"}')))  # a screen's
        with mock_env(PR_EVAL_TEST_KEY="k"), \
                mock.patch.object(judge.urllib.request, "urlopen", return_value=chat_reply(reply)):
            graded = judge.ask_chat(Judge(model="m", base_url="http://x", api_key_env="PR_EVAL_TEST_KEY"), "s", "u")
        self.assertEqual((graded["verdict"], len(graded["problems"])), ("fail", 2))


class JudgesHereTest(unittest.TestCase):
    """The judges a run gets by default: every configured judge whose provider has a key here, on the page and in
    `pr-eval run` alike. The chair goes with its key; with no judge key the run is scored on its tests alone."""
    KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "BASETEN_API_KEY")
    panel = config.load()[1]

    @contextlib.contextmanager
    def keys(self, *names, claude: str | None = "/bin/claude", problem=None):
        env = {k: v for k, v in os.environ.items() if k not in self.KEYS} | {n: "k" for n in names}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(config, "keychain", return_value=None), \
                mock.patch.object(config.shutil, "which", return_value=claude), \
                mock.patch.object(Judge, "problem", autospec=True, side_effect=problem or (lambda j: None)), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            yield said

    def test_every_judge_and_the_chair_review_by_default_with_every_key(self):
        with self.keys("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "BASETEN_API_KEY") as said:
            _, here = pipeline.preflight([])
            offer = pipeline.judges_offer(self.panel)
        self.assertEqual((here.name, here.choice), (self.panel.name, "default"))
        self.assertEqual(said.getvalue(), "")  # nobody left out
        self.assertEqual((offer["on"], offer["judges"], offer["chair"], offer["left_out"]),
                         (True, [j.name for j in self.panel.judges], self.panel.chair.name, []))
        self.assertIn(f"{self.panel.chair.name} has the final word", offer["note"])

    def test_only_a_claude_key_gives_the_claude_judge_alone(self):
        with self.keys("ANTHROPIC_API_KEY") as said:
            _, here = pipeline.preflight([])
            offer = pipeline.judges_offer(self.panel)
            hosted = pipeline.judges_offer(self.panel, hosted=True)
        self.assertEqual(([j.provider for j in here.judges], here.chair, here.choice), (["anthropic"], None, "default"))
        self.assertIn("left out", said.getvalue())
        self.assertEqual((offer["on"], offer["judges"], offer["chair"]), (True, [here.judges[0].name], None))
        self.assertIn("(no OPENAI_API_KEY)", offer["note"])
        self.assertNotIn("_KEY", hosted["note"])  # the hosted page never names a variable
        with self.keys("BASETEN_API_KEY"):  # the chair alone is one judge: asked once, not twice
            _, here = pipeline.preflight([])
        self.assertEqual(([j.model for j in here.judges], here.chair), ([self.panel.chair.model], None))

    def test_no_judge_key_turns_the_judges_off_and_says_why(self):
        with self.keys() as said:
            self.assertEqual(pipeline.preflight([]), ([], None))
            offer = pipeline.judges_offer(self.panel)
            hosted = pipeline.judges_offer(self.panel, hosted=True)
        self.assertIn("tests alone", said.getvalue())
        self.assertEqual((offer["on"], offer["judges"], offer["cost_per_attempt"]), (False, [], 0))
        self.assertIn("ANTHROPIC_API_KEY", offer["note"])
        self.assertNotIn("_KEY", hosted["note"])
        with self.keys("CLAUDE_CODE_OAUTH_TOKEN", claude=None):  # a Claude key without Claude Code
            self.assertIn("Claude Code", pipeline.judges_offer(self.panel)["note"])

    def test_judge_none_and_a_named_judge(self):
        with self.keys("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "BASETEN_API_KEY"):
            self.assertEqual(pipeline.preflight([], "none"), ([], None))
            _, one = pipeline.preflight([], self.panel.judges[1].model)
        self.assertEqual(([j.model for j in one.judges], one.as_dict()["choice"]),
                         ([self.panel.judges[1].model], self.panel.judges[1].model))
        with self.keys("ANTHROPIC_API_KEY", problem=lambda j: "no key" if j.provider != "anthropic" else None), \
                self.assertRaises(SystemExit):
            pipeline.preflight([], self.panel.judges[1].model)  # named, it must run

    def test_a_key_that_cannot_use_its_judge_leaves_that_judge_out(self):
        cannot = lambda j: "can't use the judge model" if j.api_key_env == "OPENAI_API_KEY" else None  # noqa: E731
        with self.keys("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "BASETEN_API_KEY", problem=cannot) as said:
            _, here = pipeline.preflight([])
        self.assertNotIn("OPENAI_API_KEY", [j.api_key_env for j in here.judges])
        self.assertEqual(here.chair.model, self.panel.chair.model)
        self.assertIn("left out", said.getvalue())

    def test_the_estimate_prices_each_answer_of_one_review(self):
        with self.keys("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "BASETEN_API_KEY"):
            guessed = pipeline.judges_offer(self.panel)["cost_per_attempt"]
            measured = pipeline.judges_offer(self.panel, measured={j.model: 0.01 for j in self.panel.judges})
        answers = len(self.panel.judges) + 1  # and the chair's
        self.assertAlmostEqual(guessed, pipeline.JUDGE_ANSWER_COST * answers)
        self.assertAlmostEqual(measured["cost_per_attempt"], 0.01 * answers)

    def test_a_report_keeps_what_each_judges_answers_cost_and_the_page_estimates_from_it(self):
        trials = [{"judge": {"panel": [{"model": "a", "cost_usd": 0.02}, {"model": "b", "cost_usd": None}],
                             "chair": {"model": "a", "cost_usd": 0.04}}}, {"judge": None}, {}]
        self.assertEqual(report.judging(trials), {"a": {"answers": 2, "cost_usd": 0.06}})
        with tempfile.TemporaryDirectory() as d:
            for run_id, data in (("new", {"judging": {"a": {"answers": 2, "cost_usd": 0.06}}}),
                                 ("old", {"judging": {"a": {"answers": 1, "cost_usd": 1.0}, "b": {"answers": 1, "cost_usd": 0.5}}})):
                (Path(d) / run_id).mkdir()
                (Path(d) / run_id / "report.json").write_text(json.dumps(data))
            _, judging = app.App(Path(d)).measured([{"id": "new"}, {"id": "old"}])  # newest first
        self.assertEqual({k: round(v, 4) for k, v in judging.items()}, {"a": 0.03, "b": 0.5})

    def test_the_spending_estimate_includes_the_judges_when_they_are_on(self):
        state = {"models": [{"key": "m", "cost_per_try": 1.0, "solve_rate": 1.0}], "spend": {"cap": 10.5, "spent": 0},
                 "spent_total": 0, "judges": {"cost_per_attempt": 0.1}}
        with mock.patch.object(app, "SPEND_PER_PERSON", 100), mock.patch.object(app, "SPEND_TOTAL", 0):
            self.assertIsNone(app.App.over_budget(state, ["m"], 10, "", "a@x.co"))  # $10
            self.assertIn("about $11.00", app.App.over_budget(state, ["m"], 10, "", "a@x.co", judged=True))

    def test_the_board_shows_the_judges_review_beside_the_tests(self):
        def judged(verdict):
            return app.cell("m", 1, {"outcome": "solved", "tests": {"passed": True}, "judge": verdict})
        self.assertEqual({k: judged({"verdict": "fail", "reason": "gamed"})[k] for k in ("stage", "judge", "judge_reason")},
                         {"stage": "solved", "judge": "fail", "judge_reason": "gamed"})
        self.assertEqual(judged({"error": "HTTP 500"})["judge"], "error")
        self.assertNotIn("judge", judged(None))  # a run without judges
        self.assertNotIn("judge", judged({"verdict": "fail", "skipped": True}))  # nothing to review


class PanelTest(unittest.TestCase):
    panel = Panel([Judge(model="a", label="A"), Judge(model="b", label="B"), Judge(model="c", label="C")],
                  Judge(model="c", label="C"))

    def grade(self, votes: dict, chair: dict) -> tuple[dict, list[str]]:
        """The panel's record when each judge answers with `votes[model]` and the chair with `chair`."""
        asked = []

        def ask(j, system, user):
            asked.append(user)
            return dict(chair) if system == judge.CHAIR else dict(votes[j.model])
        with tempfile.TemporaryDirectory() as d, mock.patch.object(judge, "ask", side_effect=ask):
            return judge.grade(self.panel, judged_task(d), "diff", {"passed": True}, ""), asked

    def test_the_chair_reads_every_verdict_and_gives_the_final_one(self):
        votes = {"a": {"verdict": "pass", "reason": "fine"}, "b": {"verdict": "fail", "reason": "gamed"},
                 "c": {"verdict": "pass", "reason": "ok"}}
        graded, asked = self.grade(votes, {"verdict": "fail", "reason": "B is right: it hardcodes the value."})
        self.assertEqual((graded["verdict"], graded["reason"]), ("fail", "B is right: it hardcodes the value."))
        self.assertEqual([v["label"] for v in graded["panel"]], ["A", "B", "C"])
        self.assertEqual(graded["chair"]["label"], "C")
        self.assertIn("- B: fail. gamed", asked[-1])  # the chair sees the judges' reasons
        self.assertEqual(graded["model"], "a+b+c>c")

    def test_the_chair_reads_each_judges_problems_and_gives_its_own(self):
        votes = {"a": {"verdict": "pass", "reason": "fine", "problems": []},
                 "b": {"verdict": "fail", "reason": "gamed", "problems": ["Hardcodes the expected value."]},
                 "c": {"verdict": "pass", "reason": "ok", "problems": []}}
        graded, asked = self.grade(votes, {"verdict": "fail", "reason": "B is right.", "problems": ["Hardcoded."]})
        self.assertIn("- B: fail. gamed\n  - problem: Hardcodes the expected value.", asked[-1])
        self.assertEqual(graded["problems"], ["Hardcoded."])

    def test_without_a_chair_the_judges_decide_together(self):
        def grade(votes: dict) -> dict:
            with tempfile.TemporaryDirectory() as d, mock.patch.object(judge, "ask", side_effect=lambda j, s, u: dict(votes[j.model])):
                return judge.grade(Panel([Judge(model=m, label=m.upper()) for m in votes]), judged_task(d), "diff",
                                   {"passed": True}, "")
        one = grade({"a": {"verdict": "fail", "reason": "incomplete", "problems": ["Half done."]}})
        self.assertEqual((one["verdict"], one["reason"], one["problems"]), ("fail", "incomplete", ["Half done."]))
        both = grade({"a": {"verdict": "pass", "reason": "fine"}, "b": {"verdict": "pass", "reason": "ok"}})
        self.assertEqual((both["verdict"], both["reason"]), ("pass", "All 2 judges agreed; fine"))
        split = grade({"a": {"verdict": "pass", "reason": "fine", "problems": []},
                       "b": {"verdict": "fail", "reason": "gamed", "problems": ["Hardcodes it."]}})
        self.assertEqual((split["verdict"], split["reason"], split["problems"]),
                         ("fail", "The judges split; B said no: gamed", ["Hardcodes it."]))  # a pass needs them all
        self.assertNotIn("chair", split)

    def test_a_judge_that_fails_to_answer_leaves_the_rest_of_the_panel(self):
        votes = {"a": {"verdict": "pass", "reason": "fine"}, "b": {"error": "HTTP 503"}, "c": {"verdict": "pass", "reason": "ok"}}
        graded, asked = self.grade(votes, {"verdict": "pass", "reason": "Both judges that answered agree."})
        self.assertEqual(graded["verdict"], "pass")
        self.assertIn("- B: no verdict", asked[-1])
        votes["c"] = {"error": "HTTP 429"}
        graded, _ = self.grade(votes, {"verdict": "pass", "reason": "x"})
        self.assertIn("B: HTTP 503", graded["error"])  # one of three is not a panel

    def test_a_unanimous_panel_stands_when_the_chair_fails(self):
        votes = {k: {"verdict": "fail", "reason": "incomplete"} for k in "abc"}
        graded, _ = self.grade(votes, {"error": "HTTP 500"})
        self.assertEqual(graded["verdict"], "fail")
        votes["a"] = {"verdict": "pass", "reason": "fine"}
        graded, _ = self.grade(votes, {"error": "HTTP 500"})
        self.assertIn("chair", graded["error"])  # a split panel needs its chair

    def test_a_claude_judge_runs_claude_code_with_no_tools_and_only_its_credential(self):
        ran = {}

        def run(command, **kw):
            ran.update(command=command, **kw)
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"result": '{"verdict": "pass", "reason": "ok"}', "total_cost_usd": 0.02,
                 "usage": {"input_tokens": 5, "cache_read_input_tokens": 100, "output_tokens": 40}}))
        with mock_env(CLAUDE_CODE_OAUTH_TOKEN="tok", BASETEN_API_KEY="secret"), \
                mock.patch.object(judge.shutil, "which", return_value="/bin/claude"), \
                mock.patch.object(judge.subprocess, "run", side_effect=run):
            graded = judge.ask_claude(Judge(model="claude-x", provider="anthropic", effort="high"), "be fair", "the diff")
        command = ran["command"]
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertEqual(command[command.index("--effort") + 1], "high")
        self.assertEqual(command[command.index("--system-prompt") + 1], "be fair")
        self.assertEqual(ran["input"], "the diff")
        self.assertEqual(ran["env"]["CLAUDE_CODE_OAUTH_TOKEN"], "tok")
        self.assertNotIn("BASETEN_API_KEY", ran["env"])  # no other key reaches it
        self.assertEqual(ran["env"]["HOME"], ran["cwd"])  # a throwaway home: no user settings, hooks or memory
        self.assertEqual((graded["verdict"], graded["input_tokens"], graded["cost_usd"]), ("pass", 105, 0.02))


if __name__ == "__main__":
    unittest.main()


class TraceTest(unittest.TestCase):
    def write(self, trial: Path, events: list[dict], seconds: float | None = 100) -> None:
        trial.mkdir(parents=True, exist_ok=True)
        (trial / "agent.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events) + "not json\n")
        if seconds:
            (trial / "result.json").write_text(json.dumps({"agent": {"seconds": seconds}}))

    @staticmethod
    def said(*blocks, parent=None):
        return {"type": "assistant", "parent_tool_use_id": parent, "message": {"content": list(blocks)}}

    @staticmethod
    def returned(tool_id, output, at, error=False):
        return {"type": "user", "timestamp": at, "message": {"content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": output, "is_error": error}]}}

    def test_steps_pair_each_call_with_its_result_and_time(self):
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d) / "t"
            self.write(trial, [
                {"type": "system", "subtype": "init"}, {"type": "stream_event"},
                self.said({"type": "thinking", "thinking": "", "signature": "x"}),
                self.said({"type": "thinking", "thinking": "Look at the parser."},
                          {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "grep -rn parse .\nls"}}),
                self.returned("a", "p.go:1: parse", "2026-10-20T00:00:30Z"),
                self.said({"type": "tool_use", "id": "b", "name": "Edit", "input": {
                    "file_path": "/workspace/p.go", "old_string": "a - b", "new_string": "a + b"}}),
                self.returned("b", [{"type": "text", "text": "no such file"}], "2026-10-20T00:01:40Z", error=True),
                self.said({"type": "text", "text": "Done."}),
                {"type": "result", "subtype": "success", "num_turns": 3, "duration_ms": 100000},
            ])
            got = trace.condense(trial)
        kinds = [(s["kind"], s.get("tool")) for s in got["steps"]]
        self.assertEqual(kinds, [("thinking", None), ("tool", "Bash"), ("tool", "Edit"), ("text", None)])
        bash, edit = got["steps"][1], got["steps"][2]
        self.assertEqual((bash["title"], bash["detail"], bash["output"], bash["at"]), ("grep -rn parse .", "grep -rn parse .\nls", "p.go:1: parse", 30))
        self.assertEqual((edit["title"], edit["detail"], edit["error"], edit["at"]), ("p.go", "- a - b\n+ a + b", True, 100))
        self.assertEqual((got["hidden_thinking"], got["tool_calls"], got["tool_errors"], got["finished"]["turns"]), (1, 2, 1, 3))

    def test_a_pi_log_reads_the_same(self):
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d) / "t"
            start = datetime(2026, 10, 20, tzinfo=timezone.utc).timestamp() * 1000
            self.write(trial, [
                {"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse", "content": [
                    {"type": "thinking", "thinking": "Look at the parser."},
                    {"type": "toolCall", "id": "a", "name": "edit", "arguments": {
                        "path": "/workspace/p.go", "edits": [{"oldText": "a - b", "newText": "a + b"}]}}]}},
                {"type": "message_end", "message": {"role": "toolResult", "toolCallId": "a", "toolName": "edit",
                                                    "content": [{"type": "text", "text": "ok"}], "isError": False,
                                                    "timestamp": start + 30000}},
                {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                    "content": [{"type": "text", "text": "Done."}]}},
                {"type": "agent_end"},
            ], seconds=40)
            got = trace.condense(trial)
        self.assertEqual([(s["kind"], s.get("tool")) for s in got["steps"]], [("thinking", None), ("tool", "edit"), ("text", None)])
        edit = got["steps"][1]
        self.assertEqual((edit["title"], edit["detail"], edit["output"], edit["error"]), ("p.go", "- a - b\n+ a + b", "ok", False))
        self.assertEqual(got["finished"], {"turns": 2, "seconds": 40.0, "error": False, "subtype": "success"})

    def test_credentials_never_leave_in_a_trace(self):
        with tempfile.TemporaryDirectory() as d, mock_env(SOME_SERVICE_TOKEN="plain-words-but-secret"):
            trial = Path(d) / "t"
            self.write(trial, [
                self.said({"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "env"}}),
                self.returned("a", "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwx\nX=plain-words-but-secret\n"
                                   "Authorization: Bearer abcdefghijklmnop12345\ntoken = read_token()", "2026-10-20T00:00:30Z"),
            ])
            text = json.dumps(trace.condense(trial))
        for secret in ("sk-proj-abc", "plain-words-but-secret", "abcdefghijklmnop12345"):
            self.assertNotIn(secret, text)
        self.assertIn("token = read_token()", text)  # code that only names a secret stays readable

    def test_long_outputs_keep_their_start_and_end(self):
        clipped = trace.clip("a" * 5000 + "END", 300)
        self.assertTrue(clipped.startswith("a" * 100) and clipped.endswith("END"))
        self.assertLess(len(clipped), 400)

    def test_a_hosted_page_reads_the_condensed_copy(self):
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d)
            self.assertIsNone(trace.load(trial))
            (trial / "trace.json").write_text(json.dumps({"steps": [{"kind": "text", "text": "hi"}]}))
            self.assertEqual(trace.load(trial)["steps"][0]["text"], "hi")
