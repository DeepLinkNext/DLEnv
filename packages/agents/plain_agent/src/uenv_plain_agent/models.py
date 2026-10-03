"""PlainAgent configuration is versioned with its package."""
from typing import Literal
from uenv.sdk import UEnvModel


class PlainAgentConfig(UEnvModel):
    history_policy: Literal["full", "last_generation"] = "full"
    system_prompt: str = ""
    final_answer_tool: str = ""
