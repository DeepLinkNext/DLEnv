from uenv.sdk import ScoreInput, Scorer, ScoreResult


class SweVerifiedScorer(Scorer):
    """Dataset-specific scoring using the Worker-bound test execution function."""

    def score(self, request: ScoreInput) -> ScoreResult:
        return self.evaluate_tests(request)
