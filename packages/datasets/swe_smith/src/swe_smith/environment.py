from uenv.sdk import Environment, Observation, TaskSpec
from .repository import prepare_repository
from .context import repository_context

PATCH_INSTRUCTIONS = """Repair the public issue using the current source excerpts below.
Repository setup has already completed using the public setup_argv in the task input.
Each terminal tool call starts a new process: environment activation and exports
inside a setup shell do not persist into later calls. For commands that need the
repository dependencies, use the environment activation from setup_argv in that
same terminal command. A missing command in the default shell does not by itself
mean dependencies need reinstalling into a different Python environment.
When file editing and Git diff export tools are available, edit the actual source files
and submit the Git-generated patch artifact through the configured final-answer tool.
Do not handwrite a diff in this mode. Follow tool schemas and use exact source matches.
Without those tools, return only a unified diff for paths relative to the repository root, with a/ and b/ prefixes.
Use exact existing source lines as context. Hunk old/new line counts must match the actual diff.
Do not invent file paths, use placeholder lines, emit explanations or Markdown fences.
End the patch with a newline. The scorer adds a missing final newline only; it does not
repair hunk counts, paths or context. Do not modify tests. A syntactically valid patch
must still apply to the repository and pass the original tests to receive reward.
Source blocks below are excerpts; their line labels are metadata, not source text."""


class SweSmithEnvironment(Environment):
    """Prepare the original repository for the agent's independent workspace."""
    checkpoint_replay_safe = True

    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        prepare_repository(task, self.workspace, self.artifacts.copy_artifact)
        context = repository_context(task, self.workspace)
        source = '\n\n'.join(context['files']) or 'No matching source excerpt was found; do not invent repository contents.'
        note = context['note']
        if context['retrieval_limited']:
            note += ' The source scan reached its size limit; additional relevant files may exist.'
        return Observation(content=[task.input, PATCH_INSTRUCTIONS, note, source])


    def finalize(self, task: TaskSpec, final_answer: list[dict]) -> list[dict]:
        from uenv.sdk.workspace import export_git_patch
        from uenv.sdk import to_wire
        reference = export_git_patch(self.workspace, cwd=task.input.workspace_path,
                                     base=task.input.base_commit, include_untracked=True)
        return to_wire(Observation(reference).content)
