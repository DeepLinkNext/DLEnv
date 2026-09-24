"""Execute public author examples from the user guide against an installed SDK."""
import ast
from pathlib import Path
import re
import textwrap
import unittest

from uenv.sdk import SchemaRegistry, ScoreInput, ScoreResult, Scorer, TaskSpec
from tutorial_qa.models import TutorialInput, TutorialPrivateData


GUIDE = Path(__file__).resolve().parents[1] / "docs/user/04-扩展UEnv/4.1-接入新的数据集.md"


class DatasetAuthoringDocTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blocks = re.findall(r"```python\n(.*?)\n```", GUIDE.read_text(encoding="utf-8"), re.S)

    def block(self, marker):
        matching = [code for code in self.blocks if marker in code]
        self.assertEqual(len(matching), 1, marker)
        return matching[0]

    def test_documented_python_syntax(self):
        for code in self.blocks:
            with self.subTest(code=code[:80]):
                ast.parse(code)

    def test_complete_event_and_process_score(self):
        namespace = {}
        exec(self.block('"event_id": "event-1"'), namespace)
        event = namespace["event"]
        SchemaRegistry.bundled().validate("TrajectoryEvent", event)
        code = self.block('rewards = []')
        scope = dict(Scorer=Scorer, ScoreResult=ScoreResult)
        exec("class DocumentedScorer(Scorer):\n    def score(self, request):\n"
             + textwrap.indent(code, "        "), scope)
        scorer = scope["DocumentedScorer"](workspace=None, workspace_factory=None, read_artifact=None,
                                             read_trajectory=lambda _: [event])
        task = TaskSpec({}, "qa-1", TutorialInput(instruction="2+3?"))
        request = ScoreInput(task, event["payload"]["response"], {},
                             private_data=TutorialPrivateData(answer="5"))
        result = scorer.score(request)
        self.assertEqual(result.reward, 1.0)
        self.assertEqual(result.generation_rewards, [{"generation_id": "gen-1", "reward": 1.0}])
        event["payload"]["response"][0]["text"] = "4"
        self.assertEqual(scorer.score(request).reward, 0.0)

if __name__ == "__main__":
    unittest.main()
