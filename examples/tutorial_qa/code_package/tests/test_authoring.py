"""Author-side acceptance using only the public SDK and this example package.

These test doubles model public capabilities, not Worker/Runtime internals.
Actual backend/image availability is checked by a deployed task.
"""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from uenv.sdk import (
    ArtifactRef, DatasetAdapter, Environment, Observation, PreparedSample,
    SchemaRegistry, ScoreInput, ScoreResult, Scorer, TaskSpec, UEnvModel,
    model_json_schema,
)


class PublicInput(UEnvModel):
    instruction: str
    document: ArtifactRef


class PrivateData(UEnvModel):
    answer: str
    tests: ArtifactRef


class JsonAdapter(DatasetAdapter):
    @staticmethod
    def read_rows(path):
        with open(path, encoding="utf-8") as source:
            rows = json.load(source)
        if not isinstance(rows, list):
            raise ValueError("Expected a JSON array")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Each record must be an object")
            yield row

    def normalize(self, row):
        return PreparedSample(
            sample_id=row["id"],
            input=PublicInput(
                instruction=row["prompt"],
                document=self.store_file(row["document"], media_type="text/plain"),
            ),
            private_data=PrivateData(
                answer=row["expected"],
                tests=self.store_text(row["test_script"], media_type="text/x-python"),
            ),
            runtime={"image": "example/task@sha256:" + "a" * 64},
        )


class FileStore:
    """In-memory test implementation of the documented file API."""
    def __init__(self):
        self.contents = {}

    def put_bytes(self, content, media_type):
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        self.contents[digest] = content
        return dict(uri="uenv-file://" + digest, digest=digest,
                    size_bytes=len(content), media_type=media_type)

    def read_artifact(self, reference):
        return self.contents[reference["digest"]]

    def copy_artifact(self, reference, output):
        output.write(self.read_artifact(reference))


class AttachmentEnvironment(Environment):
    def reset(self, task, *, seed):
        text = self.artifacts.read_artifact(task.input.document).decode("utf-8")
        return Observation(content=[task.input.instruction, text])


class ProcessScorer(Scorer):
    def score(self, request):
        if request.private_data is None:
            raise ValueError("Reference data required")
        expected = request.private_data.answer.strip()
        if not expected:
            raise ValueError("Reference answer cannot be empty")
        rewards = []
        for event in self.read_trajectory(request):
            if event["kind"] != "generation":
                continue
            generation = event["payload"]
            parts = generation["response"]
            if any(part["kind"] != "text" for part in parts):
                raise ValueError("Text generation required")
            text = "".join(part["text"] for part in parts)
            rewards.append(dict(generation_id=generation["generation_id"],
                                reward=float(expected in text)))
        return ScoreResult(reward=rewards[-1]["reward"] if rewards else 0.0,
                           generation_rewards=rewards)


def generation_event():
    return dict(
        schema_version="vnext.3", event_id="event-0", run_id="run-1",
        episode_id="episode-1", attempt_id=1, sample_id="qa-1",
        dataset=dict(id="example", revision="v1", split="test", subset=""),
        sequence=0, occurred_at_ms=1, kind="generation",
        payload=dict(generation_id="gen-1", model_id="example-model", source="real",
                     messages=[dict(role="user", content=[dict(kind="text", text="2+3?")])],
                     response=[dict(kind="text", text="5")], output_token_count=1,
                     finish_reason="stop", duration_ms=120),
    )


class AuthoringTests(unittest.TestCase):
    def test_json_attachment_flow(self):
        store = FileStore()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "problem.txt").write_text("2 + 3", encoding="utf-8")
            records = [dict(id="qa-1", prompt="Solve", expected="5",
                            document="problem.txt", test_script="assert True")]
            path = base / "source.json"
            path.write_text(json.dumps(records), encoding="utf-8")
            adapter = JsonAdapter()
            # A standalone unit test supplies the public preparation capability;
            # data publish supplies it automatically in normal use.
            adapter.bind_preparation(upload_file=lambda path, *, media_type:
                store.put_bytes((base / path).read_bytes(), media_type))
            sample = adapter.normalize(next(iter(adapter.read_rows(path))))
            task = TaskSpec(dict(id="example", revision="v1", split="test", subset=""),
                            sample.sample_id, sample.input, sample.runtime)
            environment = AttachmentEnvironment(workspace=None, artifacts=store)
            observation = environment.reset(task, seed=0)
            self.assertEqual(observation.content, [dict(kind="text", text="Solve"),
                                                   dict(kind="text", text="2 + 3")])
            self.assertNotIn("private_data", vars(task))
            self.assertEqual(store.read_artifact(sample.private_data.tests), b"assert True")
            with (base / "copy.txt").open("wb") as output:
                store.copy_artifact(sample.input.document, output)
            self.assertEqual((base / "copy.txt").read_bytes(), b"2 + 3")
            SchemaRegistry.bundled().validate("RuntimeSpec", sample.runtime)
            path.write_text('{}', encoding="utf-8")
            with self.assertRaises(ValueError):
                list(adapter.read_rows(path))

    def test_process_rewards_use_recorded_generation_ids(self):
        event = generation_event()
        SchemaRegistry.bundled().validate("TrajectoryEvent", event)
        scorer = ProcessScorer(workspace=None, workspace_factory=None, read_artifact=None, read_trajectory=lambda _: [event])
        private = PrivateData(answer="5", tests={})
        task = TaskSpec({}, "qa-1", PublicInput(instruction="Solve", document={}))
        request = ScoreInput(task, [dict(kind="text", text="5")], {}, private_data=private)
        score = scorer.score(request)
        self.assertEqual(score.reward, 1.0)
        self.assertEqual(score.generation_rewards, [dict(generation_id="gen-1", reward=1.0)])
        event["payload"]["response"] = [dict(kind="text", text="4")]
        self.assertEqual(scorer.score(request).reward, 0.0)
        event["payload"]["response"] = [dict(kind="artifact", artifact={})]
        with self.assertRaises(ValueError):
            scorer.score(request)
        def failed_read(_):
            raise ValueError("Cannot read trajectory")
        scorer = ProcessScorer(workspace=None, workspace_factory=None, read_artifact=None, read_trajectory=failed_read)
        with self.assertRaisesRegex(ValueError, "Cannot read trajectory"):
            scorer.score(request)

    def test_scoring_command_and_export_use_public_capabilities(self):
        store = FileStore()
        calls = []
        files = {}
        def sandbox_operation(operation, **parameters):
            calls.append(operation)
            if operation == "open":
                return {"session_id": "test-sandbox"}
            if operation == "write":
                files[parameters["path"]] = bytes(parameters["content"])
                return {}
            if operation == "run":
                self.assertEqual(parameters["argv"], ["python3", "candidate.py"])
                return dict(exit_code=0, stdout=list(b"5\n"), stderr=[])
            if operation == "export":
                return store.put_bytes(files[parameters["path"]], parameters["media_type"])
            if operation == "close":
                files.clear()
                return {}
            raise AssertionError(operation)
        from uenv.sdk.workspace import RemoteWorkspace
        with RemoteWorkspace(sandbox_operation) as workspace:
            scorer = ProcessScorer(workspace=workspace, workspace_factory=sandbox_operation,
                                   read_artifact=store.read_artifact, read_trajectory=lambda _: [])
            scorer.workspace.write_file("candidate.py", b"print(5)")
            result = scorer.workspace.run(["python3", "candidate.py"])
            self.assertEqual(result, dict(exit_code=0, stdout=b"5\n", stderr=b""))
            scorer.workspace.write_file("report.txt", result["stdout"])
            reference = scorer.workspace.export_file("report.txt", media_type="text/plain")
        score = ScoreResult(reward=1.0, evidence=[reference])
        self.assertEqual(scorer.read_artifact(score.evidence[0]), b"5\n")
        self.assertEqual(calls, ["open", "write", "run", "write", "export", "close"])

    def test_optional_fields_and_defaults(self):
        class Input(UEnvModel):
            instruction: str
            tags: list[str] = []
            image: ArtifactRef | None = None
        first, second = Input(instruction="a"), Input(instruction="b")
        first.tags.append("math")
        self.assertEqual(second.tags, [])
        self.assertIsNone(first.image)
        schema = model_json_schema(Input)
        self.assertEqual(schema["required"], ["instruction"])


if __name__ == "__main__":
    unittest.main()
