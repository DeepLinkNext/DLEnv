from uenv.sdk import Environment, Observation, TaskSpec, text_part


class TutorialEnvironment(Environment):
    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        return Observation(content=[text_part(task.input.instruction)])
