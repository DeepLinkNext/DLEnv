"""Official OpenHands tools: unchanged action schemas and executor factories.

Only tools selected in RunSpec.tools are instantiated, inside the task sandbox.
Imports below publish metadata; they never create a Conversation or executor.
"""

import shlex
import shutil

from openhands.sdk.tool import ToolExecutor

from openhands.sdk.tool.builtins.finish import (
    FinishTool,
    FinishAction,
    TOOL_DESCRIPTION as FINISH_DESCRIPTION,
)
from openhands.sdk.tool.builtins.think import ThinkTool, ThinkAction, THINK_DESCRIPTION
from openhands.tools.terminal.definition import (
    TerminalTool,
    TerminalAction,
    TOOL_DESCRIPTION as TERMINAL_DESCRIPTION,
)
from openhands.tools.terminal.utils.command import escape_bash_special_chars
from openhands.tools.file_editor.definition import (
    FileEditorTool,
    FileEditorAction,
    TOOL_DESCRIPTION as EDITOR_DESCRIPTION,
)
from openhands.tools.task_tracker.definition import (
    TaskTrackerTool,
    TaskTrackerAction,
    TASK_TRACKER_DESCRIPTION,
)
from openhands.tools.apply_patch.definition import (
    ApplyPatchTool,
    ApplyPatchAction,
    _DESCRIPTION as PATCH_DESCRIPTION,
)
from openhands.tools.glob.definition import (
    GlobTool,
    GlobAction,
    TOOL_DESCRIPTION as GLOB_DESCRIPTION,
)
from openhands.tools.grep.definition import (
    GrepTool,
    GrepAction,
    TOOL_DESCRIPTION as GREP_DESCRIPTION,
)
from openhands.tools.planning_file_editor.definition import (
    PlanningFileEditorTool,
    PlanningFileEditorAction,
    TOOL_DESCRIPTION as PLANNING_DESCRIPTION,
)
from openhands.tools.gemini.read_file.definition import (
    ReadFileTool,
    ReadFileAction,
    TOOL_DESCRIPTION as READ_DESCRIPTION,
)
from openhands.tools.gemini.write_file.definition import (
    WriteFileTool,
    WriteFileAction,
    TOOL_DESCRIPTION as WRITE_DESCRIPTION,
)
from openhands.tools.gemini.edit.definition import (
    EditTool,
    EditAction,
    TOOL_DESCRIPTION as EDIT_DESCRIPTION,
)
from openhands.tools.gemini.list_directory.definition import (
    ListDirectoryTool,
    ListDirectoryAction,
    TOOL_DESCRIPTION as LIST_DESCRIPTION,
)
from .agent import export_native_tool
from .browser import browser_exports

globals().update(browser_exports())

finish = export_native_tool(
    FinishTool,
    FinishAction,
    FINISH_DESCRIPTION,
    execution_scope="agent_state",
    side_effect="idempotent",
)
think = export_native_tool(
    ThinkTool,
    ThinkAction,
    THINK_DESCRIPTION,
    execution_scope="agent_state",
    side_effect="read_only",
)
class LiteralCommandExecutor(ToolExecutor):
    """Preserve shell text at the pinned 1.15 terminal's escaping boundary.

    TerminalSession doubles unquoted \\; and \\| before writing to its PTY.
    A single-quoted eval argument survives that transformation unchanged and
    executes in the same shell, retaining cwd, variables and job control.
    Input, special keys, timeouts, reset and cleanup remain upstream-owned.
    """

    def __init__(self, executor):
        self.executor = executor

    def __call__(self, action, conversation=None):
        command = action.command.strip()
        if (command and not action.is_input
                and not self.executor.session._is_special_key(command)
                and escape_bash_special_chars(command) != command):
            encoded = action.model_copy(update={"command": "eval -- " + shlex.quote(command)})
            result = self.executor(encoded, conversation)
            return result.model_copy(update={"command": action.command})
        return self.executor(action, conversation)

    def close(self):
        return self.executor.close()


class PortableTerminalTool(TerminalTool):
    @classmethod
    def create(cls, conv_state, **kwargs):
        # The upstream tmux probe only catches FileNotFoundError. An inaccessible
        # PATH entry makes execvp raise PermissionError when tmux is absent.
        # Reuse its supported subprocess backend without changing the task PATH.
        if shutil.which("tmux") is None:
            kwargs.setdefault("terminal_type", "subprocess")
        definitions = TerminalTool.create(conv_state, **kwargs)
        try:
            return [definition.model_copy(update={
                "executor": LiteralCommandExecutor(definition.executor)
            }) for definition in definitions]
        except BaseException:
            for definition in definitions:
                definition.executor.close()
            raise


terminal = export_native_tool(PortableTerminalTool, TerminalAction, TERMINAL_DESCRIPTION)
file_editor = export_native_tool(FileEditorTool, FileEditorAction, EDITOR_DESCRIPTION)
task_tracker = export_native_tool(
    TaskTrackerTool,
    TaskTrackerAction,
    TASK_TRACKER_DESCRIPTION,
    execution_scope="agent_state",
)
apply_patch = export_native_tool(ApplyPatchTool, ApplyPatchAction, PATCH_DESCRIPTION)
glob = export_native_tool(
    GlobTool, GlobAction, GLOB_DESCRIPTION, side_effect="read_only"
)
grep = export_native_tool(
    GrepTool, GrepAction, GREP_DESCRIPTION, side_effect="read_only"
)
planning_file_editor = export_native_tool(
    PlanningFileEditorTool, PlanningFileEditorAction, PLANNING_DESCRIPTION
)
read_file = export_native_tool(
    ReadFileTool, ReadFileAction, READ_DESCRIPTION, side_effect="read_only"
)
write_file = export_native_tool(WriteFileTool, WriteFileAction, WRITE_DESCRIPTION)
edit = export_native_tool(EditTool, EditAction, EDIT_DESCRIPTION)
list_directory = export_native_tool(
    ListDirectoryTool, ListDirectoryAction, LIST_DESCRIPTION, side_effect="read_only"
)
