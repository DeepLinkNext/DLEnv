from uenv.sdk import DatasetAdapter, PreparedSample

from .models import Gsm8kInput, Gsm8kPrivateData


class Gsm8kAdapter(DatasetAdapter):
    """Dataset-owned normalization; runtime resources are prepared by Environment."""

    def normalize(self, row: dict) -> PreparedSample:
        if "prompt" in row or "reward_model" in row:
            row = self._source_row(row)
        return PreparedSample(
            sample_id=str(row["id"]),
            input=Gsm8kInput(instruction=row["question"]),
            private_data=Gsm8kPrivateData(
                answer=row["answer"].rsplit("####", 1)[-1].strip()
            ),
        )

    @staticmethod
    def read_rows(path):
        from pathlib import Path

        if Path(path).suffix.lower() != ".parquet":
            yield from DatasetAdapter.read_rows(path)
            return
        try:
            import pyarrow.parquet as parquet
        except ImportError as exc:
            raise RuntimeError(
                "Install uenv-dataset-gsm8k[parquet] in the preparation environment"
            ) from exc
        for batch in parquet.ParquetFile(path).iter_batches(batch_size=128):
            yield from batch.to_pylist()

    def _source_row(self, row):
        import hashlib
        import json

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
            raise ValueError("GSM8K_SYSTEM_PROMPT_DIFFERS_FROM_RUNSPEC")
        question = messages[1]["content"]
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
            "id": hashlib.sha256(
                json.dumps(row, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest(),
            "question": question,
            "answer": reference["ground_truth"],
        }
