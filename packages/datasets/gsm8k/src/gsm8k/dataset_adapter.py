# 数据准备阶段的入口，由 Bridge/SDK 调用，不属于 Agent 的交互循环。
# 输入：普通的 id/question/answer 样本，或 VeRL 使用的 prompt/reward_model 样本。
# 输出：PreparedSample，分别保存样本编号、Agent 可见题目和 Scorer 使用的标准答案。
# 后续统一准备流程负责组装 TaskSpec、固定数据身份并提交 Server；本类不自行调度 Worker。

from uenv.sdk import DatasetAdapter, PreparedSample

from .models import Gsm8kInput, Gsm8kPrivateData


class Gsm8kAdapter(DatasetAdapter):
    """Dataset-owned normalization; runtime resources are prepared by Environment."""

    def normalize(self, row: dict) -> PreparedSample:
        # 两种源数据格式先归一到 id/question/answer，随后共用同一个转换过程。
        if "prompt" in row or "reward_model" in row:
            row = self._source_row(row)
        sample_id = row.get("id")
        # 只接收非空字符串或整数编号；bool 虽然属于 int 子类，也不是有效编号。
        # 先校验再转字符串，避免把 null、列表和对象伪装成有效样本编号。
        if type(sample_id) not in (str, int) or (
            isinstance(sample_id, str) and not sample_id.strip()
        ):
            raise ValueError("GSM8K_SAMPLE_ID_MUST_BE_NONEMPTY_STRING_OR_INTEGER")
        return PreparedSample(
            # 这是数据中的样本编号，不是系统为一次执行分配的 episode_id。
            sample_id=str(sample_id),
            input=Gsm8kInput(instruction=row["question"]),
            private_data=Gsm8kPrivateData(
                # GSM8K 常用“推导过程 #### 最终答案”格式，只保留最后一个 #### 后的答案。
                # 没有该分隔符时保留整段文本；strip 仅移除两端空白。
                answer=row["answer"].rsplit("####", 1)[-1].strip()
            ),
        )

    @staticmethod
    def read_rows(path):
        # 调用方传入文件路径时使用此入口；返回逐行样本，之后仍交给 normalize。
        from pathlib import Path

        if Path(path).suffix.lower() != ".parquet":
            # 其他后缀使用 SDK 的默认 JSONL 读取器：文件每行是一条 JSON 样本。
            yield from DatasetAdapter.read_rows(path)
            return
        try:
            # 只有读取 Parquet 时才需要这项可选依赖，不要求所有数据准备环境安装它。
            import pyarrow.parquet as parquet
        except ImportError as exc:
            raise RuntimeError(
                "Install uenv-dataset-gsm8k[parquet] in the preparation environment"
            ) from exc
        # 每次读取 128 行并逐行交出，避免把完整数据集一次性加载到内存。
        for batch in parquet.ParquetFile(path).iter_batches(batch_size=128):
            yield from batch.to_pylist()

    def _source_row(self, row):
        # 将 VeRL 的一行数据转成 normalize 后半段使用的普通样本格式。
        # 这里仅接受明确支持的 system + user 两条消息，不猜测其他聊天格式。
        import hashlib
        import json

        # 统一数据准备代码注入本次 RunSpec，用来核对源数据中的系统提示词。
        # 数据行不能再提供一套独立生效的 Agent 配置。
        run = getattr(self, "_preparation_run_spec", None)
        if run is None:
            raise ValueError("GSM8K_RUNSPEC_REQUIRED_FOR_SYSTEM_PROMPT")
        system_prompt = (
            run.get("agent", {})
            .get("config", {})
            .get("data", {})
            .get("system_prompt", "")
        )
        if not isinstance(row, dict):
            raise TypeError("GSM8K_SOURCE_ROW_MUST_BE_OBJECT")
        if {"id", "question", "answer"} & row.keys():
            # 拒绝在同一行混用两种格式，避免题目、答案或编号出现多个来源。
            raise ValueError("GSM8K_EXPECTS_VERL_SOURCE_FIELDS")
        messages = row.get("prompt")
        if not isinstance(messages, list) or len(messages) != 2:
            raise ValueError("GSM8K_EXPECTS_SYSTEM_AND_USER_MESSAGES")
        if any(
            not isinstance(message, dict) or set(message) != {"role", "content"}
            for message in messages
        ):
            raise ValueError("GSM8K_UNSUPPORTED_MESSAGE_FIELDS")
        if [message["role"] for message in messages] != ["system", "user"]:
            raise ValueError("GSM8K_EXPECTS_SYSTEM_AND_USER_MESSAGES")
        if messages[0]["content"] != system_prompt:
            # 配置不一致时直接报错，不覆盖 RunSpec，也不把系统提示词拼进题目。
            raise ValueError("GSM8K_SYSTEM_PROMPT_DIFFERS_FROM_RUNSPEC")
        question = messages[1]["content"]
        # reward_model 是 VeRL 源数据的字段名；这里只读取其中的 ground_truth 标准答案，
        # 不会加载或调用另一个奖励模型。
        reference = row.get("reward_model")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("GSM8K_QUESTION_REQUIRED")
        if (
            not isinstance(reference, dict)
            or not isinstance(reference.get("ground_truth"), str)
            or not reference["ground_truth"].strip()
        ):
            raise ValueError("GSM8K_GROUND_TRUTH_REQUIRED")
        return {
            # 该源格式没有在此接口中使用独立样本编号，因此从整行内容计算稳定编号。
            # 同样内容得到同样编号；修改源行内容后编号也会改变。它不是访问权限凭据。
            "id": hashlib.sha256(
                json.dumps(row, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest(),
            "question": question,
            "answer": reference["ground_truth"],
        }
