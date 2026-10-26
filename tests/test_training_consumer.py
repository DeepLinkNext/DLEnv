from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock
from uenv.sdk import SchemaRegistry
from uenv.bridge import UEnvClient
from uenv.bridge.training import TrainingSampleBuilder
from uenv.bridge.integrations.verl.adapter import VerlAdapter

ROOT = Path(__file__).resolve().parents[1]


class TrainingConsumerTests(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry.bundled()
        from uenv.sdk.package_loader import load_package
        from uenv.sdk.data_preparation import normalize_rows

        normalized = list(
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
        # Bind the static episode fixture to the package schema registered above.
        self.batch["episodes"][0]["task"]["input"] = deepcopy(normalized[0]["task"]["input"])
        self.batch["episodes"][0]["private_data"] = deepcopy(normalized[0]["private_data"])
        self.run = self.batch["run_spec"]
        self.run["purpose"] = "training"
        self.run["model"]["source"] = "real"
        self.run["training"] = dict(

            require_token_trace=True,



        )
        self.identity = dict(
            run_id=self.run["run_id"],
            episode_id=self.batch["episodes"][0]["episode_id"],
            attempt_id=1,
            dataset=deepcopy(self.batch["episodes"][0]["task"]["dataset"]),
            sample_id=self.batch["episodes"][0]["task"]["sample_id"],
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

    def build(self):
        return TrainingSampleBuilder(self.registry).build(
            self.run,
            self.result,
            self.manifest,
            self.events,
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

    def test_resumed_generation_survives_protobuf_roundtrip(self):
        from uenv.bridge.wire import encode, decode
        from uenv.v1.interaction_pb2 import GenerationEvent
        from jsonschema import ValidationError
        generation = deepcopy(self.generations[0])
        generation.pop("parameter_version")
        generation.pop("policy_version")
        generation["parameter_version_range"] = {"min": 4, "max": 5}
        generation["finish_reason"] = "completed"
        self.assertEqual(decode(encode(generation, GenerationEvent, self.registry), self.registry), generation)
        generation["parameter_version"] = 5
        with self.assertRaises(ValidationError):
            encode(generation, GenerationEvent, self.registry)

    def test_preserves_mixed_parameter_versions_without_enforcing_trainer_policy(self):
        self.events[0]["payload"].pop("parameter_version")
        self.events[0]["payload"].pop("policy_version")
        self.events[0]["payload"]["parameter_version_range"] = {"min": 4, "max": 5}
        self.events[0]["payload"]["finish_reason"] = "completed"
        self.events[1]["payload"]["parameter_version"] = 6
        fields = VerlAdapter.output_fields(self.result, self.build())
        self.assertEqual(fields["extra_fields"]["min_global_steps"], 4)
        self.assertEqual(fields["extra_fields"]["max_global_steps"], 6)
        self.assertEqual(fields["extra_fields"]["generations"][0]["parameter_version_range"], {"min":4,"max":5})
        self.events[0]["payload"]["parameter_version_range"] = {"min": 6, "max": 5}
        with self.assertRaisesRegex(ValueError, "VERSION"):
            self.build()
        self.events[0]["payload"]["parameter_version_range"] = {"min": 4, "max": 5}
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
        other["sample_id"] = "foreign-task"
        client.results.return_value = [dict(sequence=1, result=other)]
        with self.assertRaisesRegex(ValueError, "identity"):
            client.wait(self.batch)


    def test_gateway_training_loads_selected_package_schemas_before_consumption(self):
        from types import SimpleNamespace
        from jsonschema.exceptions import ValidationError
        from unittest.mock import patch
        from uenv.bridge.gateway_training import GatewayTrainingClient
        extension={"$schema":"https://json-schema.org/draft/2020-12/schema",
            "$id":"uenv://packages/agents/custom/1.0.0/Config","type":"object",
            "properties":{"prefix":{"type":"string"}},"required":["prefix"],"additionalProperties":False}
        run=deepcopy(self.run)
        run['agent']['config']={'schema_ref':extension['$id'],'data':{'prefix':'custom'}}
        client=GatewayTrainingClient(SimpleNamespace(management='http://127.0.0.1:1',management_token_file=None),
            session_id='session',training_id='training')
        client.registry=self.registry
        client.submit_run=Mock(return_value={'id':'operation'})
        client.wait_submission=Mock(return_value=run['run_id'])
        client.run_spec=Mock(return_value=run)
        client.observation_plan=Mock(return_value={})
        client.iter_results=Mock(return_value=iter([self.result]))
        client.load_trajectory=Mock(return_value=(self.manifest,self.events))
        package={'id':'datasets/custom','version':'1.0.0','digest':'sha256:'+'a'*64}
        with patch('uenv.bridge.gateway_hub.GatewayHubClient') as hub_type, patch(
                'uenv.sdk.component_registry.run_catalog',return_value={'schemas':[extension]}) as catalog:
            hub=hub_type.return_value;hub.cache=None
            hub.data.return_value={'dataset_package':package}
            prepared=client.submit_training(run,[{'task':self.batch['episodes'][0]['task']}])
            values=list(client.training_results(prepared,tokenizer=self.component))
            self.assertEqual(values,[(self.result,self.generations)])
            hub.data.assert_called_once_with(self.identity['dataset'])
            args=catalog.call_args.args
            self.assertIs(args[0].hub,hub)
            self.assertEqual(args[1],{**run,'dataset_package':package})
            self.assertEqual(args[2:],([],{}))  # No private execution index is delivered.
            hub.dataset_release.assert_not_called()
        broken=deepcopy(run);broken['agent']['config']['data']['prefix']=7
        with self.assertRaises(ValidationError):client.registry.validate('RunSpec',broken)

    def test_training_consumption_streams_verified_records(self):
        client = object.__new__(UEnvClient)
        client.registry = self.registry
        client.wait = Mock()
        client.iter_results = Mock(return_value=iter([self.result]))
        client.load_trajectory = Mock(return_value=(self.manifest, self.events))
        outputs = list(client.training_results(self.batch, tokenizer=self.component))
        self.assertEqual(outputs[0], (self.result, self.generations))
        client.wait.assert_not_called()
        client.iter_results.assert_called_once()
