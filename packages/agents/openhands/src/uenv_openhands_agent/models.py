"""OpenHands 专用参数；发布工具从这里生成配置 schema，无需修改系统 proto。"""

from typing import Annotated

from uenv.sdk import Field, UEnvModel


class OpenHandsAgentConfig(UEnvModel):
    """用户填写，Bridge 校验并补默认值，OpenHandsAgent 读取以装配会话。"""

    system_prompt: Annotated[
        str, Field("用户附加的系统提示；空字符串表示不额外添加提示。")
    ] = ""
