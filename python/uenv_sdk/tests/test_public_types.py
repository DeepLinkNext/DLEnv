"""Installed SDK must expose useful types without importing service code."""
import importlib.resources
import unittest
from typing import NotRequired, get_args, get_origin, get_type_hints

from uenv.sdk import (
    ArtifactReference, ArtifactStore, CommandResult, ContentItem, DatasetRef,
    GenerationEvent, PreparedSample, RuntimeSpec, ScoreInput, Scorer,
    SchemaRegistry, Workspace, TaskSpec, TrajectoryEvent,
)
from uenv.sdk import public_types


class PublicTypeTests(unittest.TestCase):
    def test_discriminated_types_match_bundled_contract(self):
        definitions = SchemaRegistry.bundled().core["$defs"]
        for schema_name, alias in [("ContentPart", ContentItem), ("TrajectoryEvent", TrajectoryEvent)]:
            variants = get_args(alias)
            observed = {}
            for variant in variants:
                fields = get_type_hints(variant, include_extras=True)
                kind, = get_args(fields["kind"])
                observed[kind] = fields
            self.assertEqual(set(observed), set(definitions[schema_name]["properties"]["kind"]["enum"]))
        for branch in definitions["TrajectoryEvent"]["allOf"]:
            kind = branch["if"]["properties"]["kind"]["const"]
            reference = branch["then"]["properties"]["payload"]["$ref"].split("/")[-1]
            self.assertEqual(observed[kind]["payload"], getattr(public_types, reference))

    def test_required_and_optional_fields_match_schema(self):
        definitions = SchemaRegistry.bundled().core["$defs"]
        for name in ("ArtifactRef", "DatasetRef", "RuntimeSpec", "GenerationEvent", "ToolCall", "ToolResult"):
            schema = definitions[name]
            fields = get_type_hints(getattr(public_types, name), include_extras=True)
            self.assertEqual(set(fields), set(schema["properties"]))
            required = {key for key, value in fields.items() if get_origin(value) is not NotRequired}
            self.assertEqual(required, set(schema["required"]))
            self.assertEqual(getattr(public_types, name).__required_keys__, required)

    def test_public_signatures_keep_dictionary_values(self):
        self.assertEqual(get_type_hints(TaskSpec)["dataset"], DatasetRef)
        self.assertEqual(get_type_hints(PreparedSample)["runtime"], RuntimeSpec | None)
        self.assertEqual(get_type_hints(ScoreInput)["final_answer"], list[ContentItem])
        self.assertEqual(get_type_hints(Scorer.read_trajectory)["return"], list[TrajectoryEvent])
        self.assertEqual(get_type_hints(Workspace.run)["return"], CommandResult)
        self.assertEqual(get_type_hints(ArtifactStore.read_artifact)["return"], bytes)
        ref = ArtifactReference(uri="test", digest="sha256:" + "a" * 64,
                                size_bytes=0, media_type="text/plain")
        self.assertIs(type(ref), dict)
        self.assertTrue(importlib.resources.files("uenv.sdk").joinpath("py.typed").is_file())


if __name__ == "__main__":
    unittest.main()
