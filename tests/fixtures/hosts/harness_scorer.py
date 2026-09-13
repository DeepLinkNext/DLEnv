from uenv.sdk import Scorer, evaluate_harness


class Gsm8kScorer(Scorer):
    def score(self, request, context):
        return evaluate_harness(request, context)
