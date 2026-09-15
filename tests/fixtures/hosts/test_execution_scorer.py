from uenv.sdk import Scorer, evaluate_tests


class Gsm8kScorer(Scorer):
    def score(self, request, context):
        return evaluate_tests(request, context)
