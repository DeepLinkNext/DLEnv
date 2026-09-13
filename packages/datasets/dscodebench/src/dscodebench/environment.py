from uenv.sdk import Environment, Observation, structured_part, text_part


class DscodebenchEnvironment(Environment):
    """Code submission task; tests execute only in the private scoring role."""

    def reset(self, task, context) -> Observation:
        context.check()
        input_data = task.input
        return Observation(
            content=[
                text_part("Generate a Python solution."),
                structured_part(input_data),
            ]
        )
