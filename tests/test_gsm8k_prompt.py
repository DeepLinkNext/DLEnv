"""Dataset-owned answer instructions reach PlainAgent without changing stored data."""
import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest

import yaml

from uenv.sdk import TaskSpec
from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / "packages/datasets/gsm8k")
load_package(ROOT / "packages/agents/plain_agent")
from gsm8k.dataset_adapter import Gsm8kAdapter
from gsm8k.environment import Gsm8kEnvironment
from uenv_plain_agent.agent import PlainAgent


class Gsm8kPromptTests(unittest.TestCase):
    def test_reset_and_agent_preserve_question_and_add_user_instruction(self):
        question = "A box contains 3 red balls and 5 blue balls. How many in total?"
        source = {"id": "prompt-check", "question": question, "answer": "#### 8"}
        original = deepcopy(source)
        sample = Gsm8kAdapter().normalize(source)
        env = Gsm8kEnvironment(workspace=None, artifacts=None)
        expected = question + "\n\nPlease solve this problem step by step. Finish with your calculated answer on a separate final line in this format: #### numeric_answer.\nReplace numeric_answer with the number you calculated for this problem. For example, if the calculated answer were 25, the final line would be: #### 25. That number is only a format example; calculate this problem's own answer.\nUse ####, not \\boxed{}. The final line must contain only ####, one space, and the numeric answer. Do not add units, code, or explanation after it."
        for split in ("train", "test"):
            task = TaskSpec(
                dataset={"id": "gsm8k", "revision": "sha256:" + "0" * 64,
                         "split": split, "subset": ""},
                sample_id=sample.sample_id, input=sample.input,
            )
            observation = env.reset(task, seed=42)
            self.assertEqual(observation.content, [{"kind": "text", "text": expected}])
            self.assertEqual(env.reset(task, seed=43).content, observation.content)
            messages_seen = []

            async def generate(messages):
                messages_seen.append(deepcopy(messages))
                return {"response": [{"kind": "text", "text": "#### 8"}],
                        "finish_reason": "stop"}

            agent = PlainAgent({"system_prompt": "", "history_policy": "full", "final_answer_tool": ""})
            result = asyncio.run(agent.run(SimpleNamespace(
                observation=observation, generate=generate)))
            self.assertEqual(messages_seen, [[{"role": "user", "content": observation.content}]])
            self.assertEqual(result, [{"kind": "text", "text": "#### 8"}])
        self.assertEqual(source, original)
        self.assertEqual(sample.input.instruction, question)
        self.assertEqual(sample.private_data.answer, "8")

    def test_examples_do_not_duplicate_dataset_answer_format(self):
        for name in ("evaluation.yaml", "collection.yaml", "train.yaml"):
            path = ROOT / "examples/datasets/gsm8k" / name
            with self.subTest(path=path.name):
                run = yaml.safe_load(path.read_text(encoding="utf-8"))
                prompt = run["agent"]["config"]["system_prompt"]
                self.assertNotIn("####", prompt)
                self.assertNotIn("boxed", prompt)


if __name__ == "__main__":
    unittest.main()
