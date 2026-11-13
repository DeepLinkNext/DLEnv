from uenv.sdk import Environment, Observation, TaskSpec
from .repository import prepare_repository


class SweVerifiedEnvironment(Environment):
    """Prepare the original repository for the agent's independent workspace."""
    checkpoint_replay_safe = True

    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        prepare_repository(task, self.workspace, self.artifacts.copy_artifact)
        return Observation(content=task.input)


    def finalize(self, task: TaskSpec, final_answer: list[dict]) -> list[dict]:
        # Explicit submissions are already attempt-owned artifacts. Keep their
        # exact bytes; the scorer reads and validates the referenced artifact.
        if any(part["kind"] == "artifact" for part in final_answer):
            return final_answer
        from uenv.sdk.workspace import export_git_patch
        from uenv.sdk import to_wire
        reference = export_git_patch(self.workspace, cwd=task.input.workspace_path,
                                     base=task.input.base_commit, include_untracked=True)
        return to_wire(Observation(reference).content)
