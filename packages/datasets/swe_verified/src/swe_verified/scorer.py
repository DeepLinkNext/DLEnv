from uenv.sdk import ScoreInput, Scorer, ScoreResult, ScoringContext, evaluate_harness


class SweVerifiedScorer(Scorer):
    """Dataset-specific scoring using the Worker-bound harness function."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        return evaluate_harness(request, context)
