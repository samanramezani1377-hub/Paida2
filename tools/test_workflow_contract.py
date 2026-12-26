import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


def workflow_triggers(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "on:")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i] and not lines[i][0].isspace()),
        len(lines),
    )
    return {
        line.strip().removesuffix(":")
        for line in lines[start + 1 : end]
        if line and line[0].isspace() and not line.lstrip().startswith("#")
        and not line.lstrip().startswith("-")
    }


class WorkflowSafetyContractTests(unittest.TestCase):
    def test_expensive_judge_index_is_manual_only(self):
        triggers = workflow_triggers(ROOT / ".github/workflows/build-judge-index.yml")
        self.assertEqual(triggers, {"workflow_dispatch"})

    def test_ci_is_separate_and_runs_on_code_changes(self):
        triggers = workflow_triggers(ROOT / ".github/workflows/ci.yml")
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("workflow_run", triggers)


if __name__ == "__main__":
    unittest.main()
