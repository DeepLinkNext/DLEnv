"""Real role hosts for the cross-process pipeline test; only LLM is scripted.

This verifies contracts and process routing, not Linux sandbox isolation.
"""

import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from uenv.sdk import SchemaRegistry, tool
from uenv.worker.session import SandboxSession as Session
from uenv.worker.component_host import ComponentHost
from uenv.worker.environment_host import EnvironmentHost
from uenv.worker.scorer_host import ScorerHost
from uenv.worker.model_host import ModelHost
from uenv.sdk.package_loader import load_package


ROOT = Path(__file__).resolve().parents[3]


def package():
    return load_package(ROOT / "packages/datasets/gsm8k")


def registry():
    registry = SchemaRegistry.bundled()
    for path in (ROOT / "tests/fixtures/contracts/packages/gsm8k/schemas").glob(
        "*.json"
    ):
        registry.register(json.loads(path.read_text()))
    return registry


def identity():
    # This fixture contains no task or private scoring data.
    return json.loads(os.environ["UENV_TEST_COMPONENT"])


@tool
def add(left: int, right: int, *, context) -> str:
    # Any accidental execution in Agent/Model Host fails: only the environment
    # role receives a Session and the actual dataset instance.
    assert context.session.identity["session_id"] == "rpc-pipeline"
    assert context.environment is not None
    context.session.write_file("sum.txt", str(left + right).encode())
    content = context.session.read_file("sum.txt")
    reference = context.artifacts.put_bytes(content, "text/plain")
    assert context.artifacts.read_artifact(reference) == content
    import hashlib

    digest = "sha256:" + hashlib.sha256(b"foreign").hexdigest()
    foreign = dict(
        uri="uenv-file://" + digest,
        digest=digest,
        size_bytes=7,
        media_type="text/plain",
    )
    try:
        context.artifacts.read_artifact(foreign)
    except Exception as error:
        assert "ENVIRONMENT_ARTIFACT_ACCESS_DENIED" in str(error)
    else:
        raise AssertionError("Tool read a foreign stored file")
    return content.decode()


def create_environment():
    workspace = os.environ["UENV_TEST_WORKSPACE"]
    session = Session(
        {
            "session_id": "rpc-pipeline",
            "backend": json.loads(os.environ["UENV_TEST_BACKEND"]),
        },
        workspace,
    )
    return EnvironmentHost(
        package(), identity(), registry(), session, None, {"tools/add": add}
    )


def create_scorer():
    return ScorerHost(package(), identity(), registry())


@tool(execution_scope="agent_state")
def agent_add(left: int, right: int, *, context) -> str:
    assert context.environment is None
    assert not hasattr(context, "session")
    content = str(left + right).encode()
    reference = context.artifacts.put_bytes(content, "text/plain")
    assert context.artifacts.read_artifact(reference) == content
    return content.decode()


def create_agent():
    definition = agent_add if os.environ.get("UENV_TEST_AGENT_STATE") else add
    from uenv.sdk.package_loader import load_package
    package = load_package(Path(__file__).resolve().parents[3] / "packages/agents/plain_agent")
    return ComponentHost(registry(), {"tools/add": definition}, agent_types={"agents/plain": package["agent"]})


def create_model():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request["model"] == "example"
            assert "private_data" not in json.dumps(request)
            message, reason = {"content": "5"}, "stop"
            if request.get("tools") and not any(
                m["role"] == "tool" for m in request["messages"]
            ):
                message = {
                    "content": "calculate",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "add",
                                "arguments": '{"left":2,"right":3}',
                            },
                        }
                    ],
                }
                reason = "tool_calls"
            data = json.dumps(
                {
                    "choices": [{"message": message, "finish_reason": reason}],
                    "usage": {"completion_tokens": 1},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class FixtureModel(ModelHost):
        def bind(self, peer):
            return {
                **super().bind(peer),
                "fixture.endpoint": lambda _: f"http://127.0.0.1:{server.server_port}/v1",
            }

        def close(self, params=None):
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    return FixtureModel(registry(), {"add": add})


def create_external_service():
    from uenv.worker.external_tool_host import ExternalToolHost

    @tool(execution_scope="external_service")
    def external_add(left: int, right: int, *, context) -> str:
        assert context.environment is None
        assert not hasattr(context, "session")
        assert context.remaining_timeout_ms() > 0
        content = str(left + right).encode()
        reference = context.artifacts.put_bytes(content, "text/plain")
        assert context.artifacts.read_artifact(reference) == content
        return content.decode()

    return ExternalToolHost(registry(), {"tools/add": external_add})
