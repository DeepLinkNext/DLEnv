from uenv.sdk import (
    Scorer, ScoreInput, ScoreResult, read_reference_text,
)


def grade_text(predicted: str, expected: str) -> bool:
    """忽略两端空白，对完整答案进行严格匹配。"""
    return bool(expected.strip()) and predicted.strip() == expected.strip()


class TutorialScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        predicted, reference = read_reference_text(request)
        return ScoreResult.binary(grade_text(predicted, reference["answer"]))
