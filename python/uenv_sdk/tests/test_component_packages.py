"""Real independent wheels, common schemas and fresh-process loading."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uenv.sdk import AgentRunner, SchemaRegistry, ToolExecutor
from uenv.sdk.package_release import build_release, install_release
from uenv.sdk.package_loader import load_package, validate_declaration, validate_author_package
from uenv.sdk.package_release import package_catalog, package_installation

ROOT = Path(__file__).resolve().parents[3]


class ComponentPackageTests(unittest.TestCase):
    def test_legacy_sdk_tool_executor_warns_without_becoming_a_definition(self):
        from uenv.sdk import ToolDefinition
        with self.assertWarnsRegex(DeprecationWarning, "removed in 0.2.0"):
            class Legacy(ToolExecutor):
                async def execute(self, arguments, context):
                    return {}
        self.assertNotIsInstance(Legacy({}), ToolDefinition)

    def test_agent_lifecycle_validation_checks_signatures_without_preparing(self):
        package = load_package(ROOT / "packages/agents/plain_agent")
        calls = []
        class Valid(AgentRunner):
            def prepare(self, context, bindings, native_factories, python_definitions, workspace, model_id):
                calls.append("prepare")
                return {}
            def close(self):
                calls.append("close")
            async def run(self, context):
                return []
        validate_author_package({**package, "agent": Valid})
        self.assertEqual(calls, [])
        async def asynchronous(self, *args): pass
        def synchronous(self, *args): pass
        def generator(self, *args): yield None
        async def async_generator(self, *args): yield None
        def wrong_signature(self): pass
        for method, invalid in (
            ("prepare", asynchronous), ("close", asynchronous),
            ("prepare", generator), ("close", async_generator),
            ("prepare", wrong_signature), ("close", lambda self, required: None),
            ("run", synchronous), ("run", async_generator),
        ):
            with self.subTest(method=method, invalid=invalid):
                cls = type("Invalid", (AgentRunner,), {"run": Valid.run, method: invalid})
                with self.assertRaises(TypeError):
                    validate_author_package({**package, "agent": cls})

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.releases = {}
        for role, source in (
            ("agent", "packages/agents/plain_agent"),
            ("tools", "packages/tools/arithmetic"),
        ):
            directory = cls.root / role
            identity = build_release(ROOT / source, directory)
            cls.releases[role] = (directory, identity)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_agent_and_tools_load_from_wheels_without_author_sources(self):
        for role, (directory, identity) in self.releases.items():
            installed = install_release(directory, self.root / "cache", identity)
            script = """
import asyncio,json,sys
from uenv.sdk.package_release import load_release
p=load_release(sys.argv[1],json.loads(sys.argv[2]))
if sys.argv[3]=='tools':
    from uenv.sdk import Observation,text_part
    assert asyncio.run(p['tools']['add'].execute({'left':2,'right':3},None)) == Observation(content=[text_part('5')])
    from types import SimpleNamespace
    assert asyncio.run(p['tools']['multiply'].execute({'left':2,'right':3},SimpleNamespace(config={'scale':2}))) == Observation(content=[text_part('12')])
else:
    from uenv.sdk import Observation,text_part
    class Context:
        observation=Observation([text_part('2+3?')])
        async def generate(self,messages):
            return {'response':[text_part('5')],'finish_reason':'stop'}
    assert asyncio.run(p['agent']({'history_policy':'full','system_prompt':''}).run(Context())) == [text_part('5')]
"""
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(installed),
                    json.dumps(identity),
                    role,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                package_installation(installed, identity),
                {"component": identity, "directory": str(installed)},
            )
            catalog = package_catalog(installed, identity)
            for entry in catalog["components"]:
                self.assertFalse({"native_profiles", "default_runtime", "runtime_kind"} & entry.keys())
            self.assertEqual(
                catalog["components"][0]["roles"],
                ["agent"] if role == "agent" else ["tool"],
            )
            self.assertEqual(
                catalog["components"][0]["component"]["digest"], identity["digest"]
            )

    def test_role_conflicts_and_duplicate_declarations_are_rejected(self):
        declaration = load_package(ROOT / "packages/agents/plain_agent")["declaration"]
        for field in ("internet_access", "runtime"):
            invalid = deepcopy(declaration)
            invalid[field] = False if field == "internet_access" else {}
            with self.assertRaises(ValueError):
                validate_declaration(invalid)
        directory, identity = self.releases["agent"]
        manifest = json.loads((directory / "manifest.json").read_bytes())
        manifest["entrypoints"]["environment"] = "wrong:Environment"
        with self.assertRaises(Exception):
            SchemaRegistry.bundled().validate("PackageManifest", manifest)

    def test_native_profiles_are_worker_dataset_installation_settings(self):
        directory, identity = self.releases["agent"]
        for invalid in ("native", ["native", "native"], [""], [" native"]):
            with self.assertRaises(ValueError):
                package_installation(directory, identity, native_profiles=invalid)
        with self.assertRaisesRegex(ValueError, "dataset installation"):
            package_installation(directory, identity, native_profiles=["native"])

    def test_generated_tool_schema_matches_executable_definition(self):
        directory, identity = self.releases["tools"]
        manifest = json.loads((directory / "manifest.json").read_bytes())
        tool = manifest["provided_tools"][0]
        self.assertEqual(tool["implementation"]["id"], identity["id"] + "/tools/add")
        schema = json.loads((directory / tool["input_schema"]["uri"]).read_bytes())
        self.assertEqual(set(schema["properties"]), {"left", "right"})
        configured = manifest["provided_tools"][1]
        self.assertEqual(
            configured["config_schema"],
            "uenv://packages/tools/arithmetic/1.0.0/MultiplicationConfig",
        )
        registry = SchemaRegistry.bundled()
        for ref in manifest["schemas"]:
            registry.register_artifact(ref, (directory / ref["uri"]).read_bytes())
        self.assertEqual(
            registry.apply_defaults(configured["config_schema"], {}), {"scale": 1}
        )
        with self.assertRaises(Exception):
            registry.validate(configured["config_schema"], {"scale": "two"})
