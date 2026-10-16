"""OpenHands 专用参数；发布工具从这里生成配置 schema，无需修改系统 proto。"""

from typing import Annotated

from uenv.sdk import Field, UEnvModel


class OpenHandsAgentConfig(UEnvModel):
    """用户填写，Bridge 校验并补默认值，OpenHandsAgent 读取以装配会话。"""

    final_answer_tool: Annotated[
        str, Field("将所选工具的真实返回内容直接作为最终答案；为空时沿用模型回答和 finish。")
    ] = ""

    system_prompt: Annotated[
        str, Field("用户附加的系统提示；空字符串表示不额外添加提示。")
    ] = ""

    context_condensation: Annotated[
        bool, Field("启用官方上下文摘要；摘要使用本任务同一模型、生成预算与轨迹，默认关闭。")
    ] = False

    current_datetime: Annotated[
        str, Field("OpenHands 上下文的固定日期时间字符串；为空时沿用 SDK 当前时间。只在会话初始化时设置。")
    ] = ""
