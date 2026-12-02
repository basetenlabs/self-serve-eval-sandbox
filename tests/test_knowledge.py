import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from eval_sandbox import app, config, judge, knowledge, pipeline
from eval_sandbox.config import Judge, Model, Panel


class KnowledgeTest(unittest.TestCase):
    def test_default_sample_loads(self):
        sample = knowledge.load(knowledge.DEFAULT_TASKS)
        ids = [t.id for t in sample.tasks]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 10)
        for t in sample.tasks:
            self.assertTrue(t.request.strip() and t.checklist and t.documents, t.id)

    def test_summary_lists_each_task(self):
        s = knowledge.summary()
        self.assertEqual(s["tasks"], len(s["items"]))
        self.assertTrue(all(i["title"] and i["category"] and i["request"] and i["checklist"] for i in s["items"]))
        self.assertTrue(all(isinstance(name, str) for i in s["items"] for name in i["documents"]))

    def test_default_sample_has_two_tasks_per_subject_listed_together(self):
        order = [t.category for t in knowledge.load(knowledge.DEFAULT_TASKS).tasks]
        subjects = list(dict.fromkeys(order))
        self.assertEqual(order, [s for s in subjects for _ in range(2)])

    def test_judges_read_the_setting_and_checklist_but_the_model_does_not(self):
        sample = knowledge.load(knowledge.DEFAULT_TASKS)
        task = sample.tasks[0]
        seen = knowledge.prompt(task)
        graded = knowledge.evidence(task, "An answer.", sample.context())
        self.assertNotIn("## Checklist", seen)
        self.assertIn(sample.today, graded)
        self.assertIn("## Checklist", graded)
        self.assertTrue(graded.rstrip().endswith("An answer."))

    def test_only_keeps_the_named_tasks_in_file_order(self):
        sample = knowledge.load(knowledge.DEFAULT_TASKS)
        first, second = sample.tasks[0].id, sample.tasks[1].id
        self.assertEqual([t.id for t in knowledge.only(sample, [second, first]).tasks], [first, second])
        self.assertIs(knowledge.only(sample, None), sample)
        self.assertEqual(knowledge.only(sample, [first]).today, sample.today)
        with self.assertRaises(SystemExit):
            knowledge.only(sample, ["no-such-task"])

    def test_bad_files_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "tasks.toml"
            path.write_text('[context]\ncompany = "C"\ntoday = "T"\n'
                            '[[tasks]]\nid = "a__b"\ntitle = "x"\ncategory = "y"\nrequest = "r"\nchecklist = ["c"]\n')
            with self.assertRaises(SystemExit):
                knowledge.load(path)


    def test_a_knowledge_run_has_one_try_and_its_judges_decide(self):
        with tempfile.TemporaryDirectory() as d:
            meta = pipeline.new_job(pipeline.Request(knowledge=True), [], Panel([Judge(model="j")]), tries=3, name="k",
                                    jobs_dir=Path(d)).meta
        self.assertEqual((meta["kind"], meta["backend"], meta["harness"], meta["tries"]), ("knowledge", "api", "api", 1))
        self.assertIs(meta["judge"]["review"], False)

    def test_an_answer_and_its_judges_count_toward_the_spend_limits(self):
        sample = knowledge.load(knowledge.DEFAULT_TASKS)
        model = Model(key="m", label="M", kind="open", provider="baseten", model="m", effort="")
        verdict = {"verdict": "pass", "reason": "ok",
                   "panel": [{"model": "j1", "cost_usd": 0.02, "verdict": "pass"},
                             {"model": "j2", "error": "no answer"}],
                   "chair": {"model": "c", "cost_usd": 0.03, "verdict": "pass"}}
        with tempfile.TemporaryDirectory() as d:
            job = Path(d) / "k"
            job.mkdir()
            (job / "access.json").write_text(json.dumps({"owner": "a@example.com"}))
            with mock.patch.object(knowledge, "answer", return_value={"text": "An answer.", "cost_usd": 0.01,
                                                                      "tokens": {"input": 1, "output": 1}}), \
                    mock.patch.object(knowledge, "grade", return_value=verdict):
                knowledge.attempt(sample, sample.tasks[0], model, 1, job, Panel([Judge(model="j1")]))
            ledger = [json.loads(line) for line in (job / "spend.jsonl").read_text().splitlines()]
            self.assertEqual([(e["kind"], e["model"], e["usd"]) for e in ledger],
                             [("call", "m", 0.01), ("judge", "j1", 0.02), ("judge", "c", 0.03)])
            total, by_owner = app.spending([(job, {})])
            self.assertAlmostEqual(total, 0.06)
            self.assertAlmostEqual(by_owner["a@example.com"], 0.06)

    def test_knowledge_runs_dont_price_coding_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d) / "k"
            run.mkdir()
            (run / "run.json").write_text(json.dumps({"kind": "knowledge", "tasks": ["k__a"]}))
            (run / "report.json").write_text(json.dumps({"summary": {"m": {"valid": 2, "cost_per_attempt": 0.01}}}))
            self.assertEqual(pipeline.measured([run])[0], {})


    def test_a_claude_answer_waits_for_a_place_for_claude_code_as_the_judges_do(self):
        held = []

        @contextlib.contextmanager
        def hold(kind, *args, **kwargs):
            held.append(kind)
            yield True
            held.remove(kind)

        def run(*args, **kwargs):
            self.assertEqual(held, ["judges"])
            self.assertFalse(judge._processes.acquire(blocking=False))
            return SimpleNamespace(stdout=json.dumps({"result": "the answer", "usage": {}}), stderr="", returncode=0)
        model = config.load()[0]["claude-opus"]
        judge.limit_processes(1)
        try:
            with mock.patch.object(knowledge.shutil, "which", return_value="/usr/bin/claude"), \
                    mock.patch.object(config, "claude_credential", return_value={"CLAUDE_CODE_OAUTH_TOKEN": "t"}), \
                    mock.patch.object(knowledge.slots, "hold", hold), \
                    mock.patch.object(knowledge.subprocess, "run", side_effect=run):
                self.assertEqual(knowledge.answer_claude(model, "system", "user")["text"], "the answer")
        finally:
            judge.limit_processes(None)
        self.assertEqual(held, [])

    def test_a_runs_tasks_file_is_found_after_its_release_is_pruned(self):
        stored = knowledge.recorded(knowledge.DEFAULT_TASKS)
        self.assertEqual(stored, "configs/knowledge_tasks.toml")
        self.assertEqual(knowledge.tasks_file(stored), knowledge.DEFAULT_TASKS)
        self.assertEqual(knowledge.tasks_file(None), knowledge.DEFAULT_TASKS)
        pruned = "/data/app/releases/20261119-080000-aaaaaaa/configs/knowledge_tasks.toml"
        self.assertEqual(knowledge.tasks_file(pruned), knowledge.DEFAULT_TASKS)
        titles = app.report.knowledge_tasks({"request": {"knowledge_tasks": pruned}})
        self.assertEqual(len(titles), len(knowledge.load().tasks))
        with tempfile.TemporaryDirectory() as d:
            own = Path(d) / "tasks.toml"
            own.write_text("")
            self.assertEqual(knowledge.recorded(own), str(own.resolve()))
            self.assertEqual(knowledge.tasks_file(str(own.resolve())), own.resolve())

    def test_a_finished_knowledge_run_with_answers_not_scored_can_be_resumed(self):
        def describe(root, kind, trials):
            path = Path(root) / kind
            path.mkdir()
            (path / "run.json").write_text(json.dumps({
                "run_id": kind, "request": {"knowledge": True} if kind == "knowledge" else {"repos": ["o/r"]},
                **({"kind": "knowledge"} if kind == "knowledge" else {}), "tasks": ["a"], "models": [],
                "backend": "api" if kind == "knowledge" else "baseten", "status": {"phase": "done"}}))
            (path / "report.json").write_text(json.dumps({"models": [], "summary": {}, "trials": trials}))
            return app.App(Path(root)).describe(path)
        trials = [{"outcome": "failed"}, {"outcome": "invalid", "invalid_reason": "judge-error"}]
        with tempfile.TemporaryDirectory() as root:
            answers, coding = describe(root, "knowledge", trials), describe(root, "coding", trials)
        self.assertEqual((answers["lost"], answers["resumable"]), (1, True))
        self.assertEqual((coding["lost"], coding["resumable"]), (0, False))


if __name__ == "__main__":
    unittest.main()
