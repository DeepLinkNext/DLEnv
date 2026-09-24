from uenv.sdk import Environment, Observation, TaskSpec


class TutorialEnvironment(Environment):
    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        return Observation(content=task.input.instruction)
