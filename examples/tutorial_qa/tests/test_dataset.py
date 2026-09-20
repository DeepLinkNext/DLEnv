import unittest
from tutorial_qa.dataset_adapter import TutorialAdapter
from tutorial_qa.scorer import grade_text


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


if __name__ == "__main__":
    unittest.main()
