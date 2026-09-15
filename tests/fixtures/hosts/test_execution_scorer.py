from uenv.sdk import Scorer


class Gsm8kScorer(Scorer):
    def score(self, request):
        return self.evaluate_tests(request)
