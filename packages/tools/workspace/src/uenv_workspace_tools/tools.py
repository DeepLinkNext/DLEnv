"""Work on the selected Environment workspace through its existing Workspace."""

import json
from uenv.sdk import Observation
from uenv.sdk.tools import tool


@tool(
    execution_scope="sandbox",
    side_effect="non_idempotent",
    required_capabilities=("exec.v1", "filesystem.v1"),
)
def terminal(argv: list[str], cwd: str, *, context) -> Observation:
    """Run an explicit command in the task workspace; use shell -c explicitly if needed."""
    result = context.workspace.run(argv, context.remaining_timeout_ms(), cwd=cwd)
    return Observation(
        json.dumps(
            {
                "exit_code": result["exit_code"],
                "stdout": result["stdout"].decode("utf-8", errors="replace"),
                "stderr": result["stderr"].decode("utf-8", errors="replace"),
            },
            ensure_ascii=False,
        )
    )


@tool(
    execution_scope="sandbox",
    side_effect="read_only",
    required_capabilities=("filesystem.v1",),
)
def read_file(path: str, *, context) -> Observation:
    """Read a UTF-8 text file within the task workspace, up to 64 MiB."""
    return Observation(content=context.workspace.read_file(path).decode('utf-8'))


@tool(
    execution_scope="sandbox",
    side_effect="idempotent",
    required_capabilities=("filesystem.v1",),
)
def write_file(path: str, content: str, *, context) -> Observation:
    """Replace a UTF-8 file within the task workspace; its parent must exist."""
    context.workspace.write_file(path, content.encode("utf-8"))
    return Observation(content=[])


@tool(
    execution_scope="sandbox",
    side_effect="idempotent",
    required_capabilities=("filesystem.v1",),
)
def export_file(path: str, media_type: str, *, context) -> Observation:
    """Export a workspace file up to 64 MiB as an attempt-owned ArtifactRef."""
    reference = context.workspace.export_file(path, media_type=media_type)
    return Observation(reference)


@tool(
    execution_scope="sandbox",
    side_effect="non_idempotent",
    required_capabilities=("filesystem.v1",),
)
def edit_file(path: str, old_text: str, new_text: str, *, context) -> Observation:
    """Replace exactly one occurrence of old_text in an existing UTF-8 file.

    Copy old_text verbatim from the source, including indentation and newlines.
    Empty, missing or ambiguous matches return feedback without changing the file.
    """
    feedback = _edit_file(path, old_text, new_text, context)
    if feedback is not None:
        return Observation(feedback)
    return Observation("File edited successfully.")


def _edit_file(path, old_text, new_text, context):
    if not old_text:
        return "EDIT_REQUIRES_NONEMPTY_MATCH: Supply a nonempty exact source fragment; no file was changed."
    original = context.workspace.read_file(path).decode("utf-8")
    if original.count(old_text) != 1:
        return "EDIT_REQUIRES_UNIQUE_MATCH: The source fragment must occur exactly once; no file was changed."
    context.workspace.write_file(path, original.replace(old_text, new_text, 1).encode("utf-8"))


@tool(
    execution_scope="sandbox",
    side_effect="idempotent",
    required_capabilities=("exec.v1", "filesystem.v1"),
)
def export_git_diff(cwd: str, *, context) -> Observation:
    """Export Git's exact diff of tracked files against HEAD as a patch artifact.

    Call after editing existing repository files. Includes staged and unstaged
    edits, deletions and binary changes. Untracked files are not included; add
    new files to the Git index first if needed. No commit or index is changed.
    """
    return _export_git_diff(cwd, context)


def _export_git_diff(cwd, context):
    result = context.workspace.run(
        ["git", "-c", "safe.directory=*", "-c", "core.hooksPath=/dev/null",
         "diff", "--no-ext-diff", "--no-textconv", "--binary", "--no-color",
         "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--"],
        context.remaining_timeout_ms(), cwd=cwd,
    )
    if result["exit_code"]:
        raise RuntimeError("GIT_DIFF_EXPORT_FAILED: " + result["stderr"].decode("utf-8", errors="replace"))
    reference = context.artifacts.put_bytes(result["stdout"], "text/x-diff")
    return Observation(reference)


@tool(
    execution_scope="sandbox",
    side_effect="non_idempotent",
    required_capabilities=("exec.v1", "filesystem.v1"),
)
def edit_file_and_export_git_diff(
    path: str, old_text: str, new_text: str, cwd: str, *, context
) -> Observation:
    """Edit one existing file and return Git's patch artifact in the same call.

    Copy a nonempty, unique old_text verbatim from the source. path is relative
    to the workspace root; cwd is the Git repository within that workspace.
    Git generates hunk counts from the real edit, including other tracked edits
    already in that repository. No model-written diff is accepted or repaired.
    Invalid matches return feedback without writing or exporting. If export fails after
    editing, the edit remains and the call fails without a patch artifact.
    """
    feedback = _edit_file(path, old_text, new_text, context)
    if feedback is not None:
        return Observation(feedback)
    return _export_git_diff(cwd, context)
