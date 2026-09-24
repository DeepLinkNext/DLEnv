import unittest
from unittest.mock import Mock

from uenv.sdk import ScoreInput, TaskSpec
from tutorial_qa.environment import TutorialEnvironment
from tutorial_qa.models import TutorialInput, TutorialPrivateData
from tutorial_qa.dataset_adapter import TutorialAdapter
from tutorial_qa.scorer import TutorialScorer, grade_text


class DatasetTests(unittest.TestCase):
    def test_normalization(self):
        sample = TutorialAdapter().normalize(
            {"id": "qa-1", "prompt": "只回答巴黎", "expected": "巴黎"}
        )
        self.assertEqual(sample.sample_id, "qa-1")
        self.assertEqual(sample.input.instruction, "只回答巴黎")
        self.assertEqual(sample.private_data.answer, "巴黎")

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            TutorialAdapter().normalize({"id": True, "prompt": "题目", "expected": "答案"})

    def test_grading(self):
        self.assertTrue(grade_text(" 巴黎\n", "巴黎"))
        self.assertFalse(grade_text("巴黎。", "巴黎"))
        self.assertFalse(grade_text("", "巴黎"))

    def test_environment_exposes_question_only(self):
        session, artifacts = Mock(), Mock()
        environment = TutorialEnvironment(session=session, artifacts=artifacts)
        task = TaskSpec("task-1", {"id": "tutorial-qa"}, "qa-1",
                        TutorialInput(instruction="只回答城市名"))
        observation = environment.reset(task, seed=0)
        self.assertEqual(observation.content, [{"kind": "text", "text": "只回答城市名"}])
        self.assertFalse(observation.terminated)
        self.assertIsNone(environment.state_snapshot())
        environment.close()
        self.assertEqual(session.mock_calls, [])
        self.assertEqual(artifacts.mock_calls, [])

    def test_scorer_returns_success_and_reward(self):
        callbacks = dict(sandbox=Mock(), read_artifact=Mock(), read_trajectory=Mock())
        scorer = TutorialScorer(**callbacks)
        task = TaskSpec("task-1", {"id": "tutorial-qa"}, "qa-1",
                        TutorialInput(instruction="只回答城市名"))
        for answer, expected in [(" 巴黎\n", True), ("巴黎。", False), ("", False)]:
            with self.subTest(answer=answer):
                request = ScoreInput(task, [{"kind": "text", "text": answer}], {},
                                     private_data=TutorialPrivateData(answer="巴黎"))
                result = scorer.score(request)
                self.assertEqual(result.success, expected)
                self.assertEqual(result.reward, float(expected))
                self.assertEqual(result.metrics[0]["value"], float(expected))
        for callback in callbacks.values():
            callback.assert_not_called()

    def test_scorer_rejects_missing_reference(self):
        scorer = TutorialScorer(sandbox=Mock(), read_artifact=Mock(), read_trajectory=Mock())
        task = TaskSpec("task-1", {"id": "tutorial-qa"}, "qa-1",
                        TutorialInput(instruction="只回答城市名"))
        with self.assertRaisesRegex(ValueError, "requires reference material"):
            scorer.score(ScoreInput(task, [{"kind": "text", "text": "巴黎"}], {}))


if __name__ == "__main__":
    unittest.main()
