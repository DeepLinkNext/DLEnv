from uenv.sdk import Environment, Observation, TaskSpec
from .repository import prepare_repository


class SweLiteEnvironment(Environment):
    """Prepare the original repository for the agent's independent workspace."""
    checkpoint_replay_safe = True

    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        prepare_repository(task, self.workspace, self.artifacts.copy_artifact)
        return Observation(content=task.input)
