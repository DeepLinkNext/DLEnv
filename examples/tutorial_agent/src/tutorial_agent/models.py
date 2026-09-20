from uenv.sdk import UEnvModel


class TutorialAgentConfig(UEnvModel):
    system_prompt: str = "只回答最终答案。"
