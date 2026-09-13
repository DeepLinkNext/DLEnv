"""Integration fixture only: observe two generations through the real scorer RPC."""
from dataclasses import replace
from uenv.sdk import Scorer, read_reference_text, read_scoring_trajectory
from uenv.sdk import binary_score


class Gsm8kScorer(Scorer):
    def score(self, request, context):
        events = read_scoring_trajectory(request, context)
        generations = [event['payload'] for event in events if event['kind'] == 'generation']
        if len(generations) != 2:
            raise ValueError('Fixture expects two actual model generations')
        answer, private_data = read_reference_text(request)
        return replace(binary_score(answer.strip() == private_data["answer"].strip()), generation_rewards=[
            {'generation_id': generation['generation_id'], 'reward': reward}
            for generation, reward in zip(generations, [0.25, 0.5])])
