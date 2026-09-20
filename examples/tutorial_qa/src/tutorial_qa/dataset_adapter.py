from uenv.sdk import DatasetAdapter, PreparedSample
from .models import Question, ReferenceAnswer


class TutorialAdapter(DatasetAdapter):
    def normalize(self, row: dict) -> PreparedSample:
        sample_id = row.get("id")
        if type(sample_id) not in (str, int) or not str(sample_id).strip():
            raise ValueError("id 必须是非空字符串或整数")
        prompt = row.get("prompt")
        expected = row.get("expected")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt 必须是非空文本")
        if not isinstance(expected, str) or not expected.strip():
            raise ValueError("expected 必须是非空文本")
        return PreparedSample(
            sample_id=str(sample_id),
            input=Question(instruction=prompt.strip()),
            private_data=ReferenceAnswer(answer=expected.strip()),
        )
