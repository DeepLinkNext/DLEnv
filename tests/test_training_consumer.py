from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock
from uenv.sdk import SchemaRegistry
from uenv.bridge import UEnvClient
from uenv.bridge.training import TrainingSampleBuilder
from uenv.bridge.verl_adapter import VerlAdapter

ROOT = Path(__file__).resolve().parents[1]


class TrainingConsumerTests(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry.bundled()
        from uenv.sdk.package_loader import load_package
        from uenv.sdk.data_preparation import normalize_rows

        list(
            normalize_rows(
                load_package(ROOT / "packages/datasets/gsm8k"),
                {"id": "test-data", "revision": "v1", "split": "train", "subset": ""},
                [{"id": "one", "question": "2+3?", "answer": "#### 5"}],
                registry=self.registry,
            )
        )
        self.batch = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_text()
        )
        self.run = self.batch["run_spec"]
        self.run["purpose"] = "training"
        self.run["model"]["source"] = "real"
        self.run["training"] = dict(
            parallel_mode="sync",
            require_token_trace=True,
            version_policy="fixed_episode",
            requested_policy_version="policy-4",
            max_policy_lag=1,
        )
        self.identity = dict(
            run_id=self.run["run_id"],
            episode_id=self.batch["episodes"][0]["episode_id"],
            attempt_id=1,
            task_id=self.batch["episodes"][0]["task"]["task_id"],
        )
        self.component = dict(
            id="tokenizers/test", version="1.0.0", digest="sha256:" + "1" * 64
        )
        self.reference = dict(
            uri="uenv-file://sha256:" + "2" * 64,
            digest="sha256:" + "2" * 64,
            size_bytes=1,
            media_type="application/json",
        )
        self.score = dict(
            status="ok",
            success=True,
            reward=1.0,
            metrics=[],
            evidence=[],
            scorer=dict(
                id="datasets/gsm8k", version="1.0.0", digest="sha256:" + "3" * 64
            ),
            generation_rewards=[dict(generation_id="generation-2", reward=0.4)],
        )
        self.generations = []
        for index, (prompt, output) in enumerate(
            [([1, 2], [3, 4]), ([1, 2, 3, 4, 8, 9], [5])], 1
        ):
            self.generations.append(
                dict(
                    generation_id=f"generation-{index}",
                    model_id=self.run["model"]["model_id"],
                    source="real",
                    policy_version="policy-4",
                    parameter_version=4,
                    tokenizer=self.component,
                    messages=[
                        dict(role="user", content=[dict(kind="text", text="question")])
                    ],
                    response=[dict(kind="text", text="answer")],
                    input_token_ids=prompt,
                    output_token_ids=output,
                    output_token_count=len(output),
                    output_logprobs=[-0.2] * len(output),
                    loss_mask=[1] * len(output),
                    finish_reason="stop",
                    duration_ms=1,
                )
            )
        usage = dict(generation_count=2, tool_call_count=0, output_token_count=3)
        payloads = [("generation", g) for g in self.generations] + [
            ("score", self.score),
            ("terminal", dict(execution_status="completed", usage=usage)),
        ]
        self.events = [
            dict(
                self.identity,
                schema_version="vnext.3",
                event_id=f"event-{i}",
                sequence=i,
                occurred_at_ms=i + 1,
                kind=kind,
                payload=deepcopy(payload),
            )
            for i, (kind, payload) in enumerate(payloads)
        ]
        self.manifest = dict(
            self.identity,
            schema_version="vnext.3",
            event_count=len(self.events),
            event_segments=[self.reference],
            trajectory_status="final_complete",
            created_at_ms=5,
        )
        self.result = dict(
            self.identity,
            execution_status="completed",
            score=deepcopy(self.score),
            final_answer=[dict(kind="text", text="answer")],
            termination_reason="final_answer",
            trajectory_ref=self.reference,
            usage=usage,
            started_at_ms=1,
            finished_at_ms=5,
            cleanup_status="completed",
        )

    def build(self, version=5):
        return TrainingSampleBuilder(self.registry).build(
            self.run,
            self.result,
            self.manifest,
            self.events,
            current_parameter_version=version,
            tokenizer=self.component,
        )

    def test_preserves_generation_rewards_and_actual_tokens(self):
        result = self.build()
        self.assertEqual(result, self.generations)
        fields = VerlAdapter.output_fields(self.result, result)
        self.assertEqual(fields["prompt_ids"], [1, 2])
        self.assertEqual(fields["response_ids"], [3, 4, 8, 9, 5])
        self.assertEqual(fields["response_mask"], [1, 1, 0, 0, 1])
        self.assertEqual(fields["response_logprobs"], [-0.2, -0.2, 0, 0, -0.2])
        self.assertEqual(fields["reward_score"], 1.0)
        self.assertEqual(fields["extra_fields"]["score"], self.score)
        positions = fields["extra_fields"]["generations"]
        self.assertEqual(
            [(g["response_token_start"], g["response_token_end"]) for g in positions],
            [(0, 2), (4, 5)],
        )
        for position, generation in zip(positions, self.generations, strict=True):
            start, end = (
                position["response_token_start"],
                position["response_token_end"],
            )
            self.assertEqual(
                fields["response_ids"][start:end], generation["output_token_ids"]
            )
            self.assertEqual(position["generation_id"], generation["generation_id"])
        # The process score for generation-2 addresses generated token 5,
        # not the intervening tool/environment tokens 8 and 9.
        rewarded = {g["generation_id"]: g for g in positions}["generation-2"]
        self.assertEqual(
            fields["response_ids"][
                rewarded["response_token_start"] : rewarded["response_token_end"]
            ],
            [5],
        )

    def test_rejects_future_stale_mixed_and_simulated_versions(self):
        for version in (3, 6):
            with (
                self.subTest(version=version),
                self.assertRaisesRegex(ValueError, "POLICY_LAG"),
            ):
                self.build(version)
        self.events[1]["payload"]["parameter_version"] = 5
        with self.assertRaisesRegex(ValueError, "PARAMETER_VERSION_CHANGED"):
            self.build()
        self.events[1]["payload"]["parameter_version"] = 4
        self.events[0]["payload"]["source"] = "simulated"
        with self.assertRaisesRegex(ValueError, "SIMULATED"):
            self.build()

    def test_rejects_missing_tokens_foreign_scores_and_partial_traces(self):
        original = deepcopy(self.events)
        del self.events[0]["payload"]["output_logprobs"]
        with self.assertRaisesRegex(ValueError, "TOKEN_TRACE_REQUIRED"):
            self.build()
        self.events = deepcopy(original)
        self.events[2]["payload"]["reward"] = 0.0
        with self.assertRaisesRegex(ValueError, "SCORE_IDENTITY"):
            self.build()
        self.events = deepcopy(original)
        self.manifest["trajectory_status"] = "final_partial"
        with self.assertRaisesRegex(ValueError, "INCOMPLETE"):
            self.build()

    def test_rejects_retokenized_history_instead_of_guessing(self):
        generations = self.build()
        generations[1]["input_token_ids"][2] = 100
        with self.assertRaisesRegex(ValueError, "NONCONTIGUOUS"):
            VerlAdapter.output_fields(self.result, generations)

    def test_ready_and_ordered_readers_share_identity_checks(self):
        client = object.__new__(UEnvClient)
        client.registry = self.registry
        client.results = Mock(return_value=[dict(sequence=1, result=self.result)])
        self.assertEqual(list(client.iter_results(self.batch)), [self.result])
        self.assertEqual(client.wait(self.batch), [self.result])
        other = deepcopy(self.result)
        other["task_id"] = "foreign-task"
        client.results.return_value = [dict(sequence=1, result=other)]
        with self.assertRaisesRegex(ValueError, "identity"):
            client.wait(self.batch)

    def test_training_consumption_checks_current_version_when_each_result_is_read(self):
        client = object.__new__(UEnvClient)
        client.registry = self.registry
        client.wait = Mock(return_value=[self.result])
        client.iter_results = Mock(return_value=iter([self.result]))
        client.load_trajectory = Mock(return_value=(self.manifest, self.events))
        version = Mock(return_value=5)
        outputs = list(
            client.training_results(
                self.batch, current_parameter_version=version, tokenizer=self.component
            )
        )
        self.assertEqual(outputs[0], (self.result, self.generations))
        version.assert_called_once()
        client.iter_results.assert_not_called()
        self.run["training"]["parallel_mode"] = "fully_async"
        client.wait.reset_mock()
        list(
            client.training_results(
                self.batch, current_parameter_version=version, tokenizer=self.component
            )
        )
        client.wait.assert_not_called()
        client.iter_results.assert_called_once()
