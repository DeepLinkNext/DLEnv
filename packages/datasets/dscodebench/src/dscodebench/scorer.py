from uenv.sdk import ScoreInput, Scorer, ScoreResult, ScoringContext, evaluate_tests


class DscodebenchScorer(Scorer):
    """Dataset-specific scoring using the Worker-bound test execution function."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        return evaluate_tests(request, context)
