from typing import Annotated
from uenv.sdk import Field, UEnvModel


class TutorialInput(UEnvModel):
    """智能体可见的题目。"""

    instruction: Annotated[str, Field("题目正文", min_length=1)]


class TutorialPrivateData(UEnvModel):
    """仅供评分使用的参考答案。"""

    answer: Annotated[str, Field("标准答案", min_length=1)]
