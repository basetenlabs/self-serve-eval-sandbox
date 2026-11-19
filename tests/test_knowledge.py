"""The knowledge-work sample and what its judges read."""

import tempfile
import unittest
from pathlib import Path

from eval_sandbox import knowledge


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


if __name__ == "__main__":
    unittest.main()
