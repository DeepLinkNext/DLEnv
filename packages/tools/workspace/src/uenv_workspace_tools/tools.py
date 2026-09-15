"""Work on the selected Environment workspace through its existing Session."""

import json
from uenv.sdk import Observation, text_part
from uenv.sdk.tools import tool


@tool(
    execution_scope="sandbox",
    side_effect="non_idempotent",
    required_capabilities=("exec.v1", "filesystem.v1"),
)
def terminal(argv: list[str], cwd: str, *, context) -> Observation:
    """Run an explicit command in the task workspace; use shell -c explicitly if needed."""
    result = context.session.run(argv, context.remaining_timeout_ms(), cwd=cwd)
    return Observation(
        [
            text_part(
                json.dumps(
                    {
                        "exit_code": result["exit_code"],
                        "stdout": result["stdout"].decode("utf-8", errors="replace"),
                        "stderr": result["stderr"].decode("utf-8", errors="replace"),
                    },
                    ensure_ascii=False,
                )
            )
        ]
    )


@tool(
    execution_scope="sandbox",
    side_effect="read_only",
    required_capabilities=("filesystem.v1",),
)
def read_file(path: str, *, context) -> Observation:
    """Read a UTF-8 text file within the task workspace, up to 1 MiB."""
    return Observation(content=[text_part(context.session.read_file(path).decode("utf-8"))])


@tool(
    execution_scope="sandbox",
    side_effect="idempotent",
    required_capabilities=("filesystem.v1",),
)
def write_file(path: str, content: str, *, context) -> Observation:
    """Replace a UTF-8 file within the task workspace; its parent must exist."""
    context.session.write_file(path, content.encode("utf-8"))
    return Observation(content=[])


@tool(
    execution_scope="sandbox",
    side_effect="idempotent",
    required_capabilities=("filesystem.v1",),
)
def export_file(path: str, media_type: str, *, context) -> Observation:
    """Export a workspace file up to 1 MiB as an attempt-owned ArtifactRef."""
    reference = context.artifacts.put_bytes(context.session.read_file(path), media_type)
    return Observation([{"kind": "artifact", "artifact": reference}])
