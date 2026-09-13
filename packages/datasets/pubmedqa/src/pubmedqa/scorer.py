import re

from uenv.sdk import (
    ScoreInput,
    Scorer,
    ScoreResult,
    ScoringContext,
    binary_score,
    read_reference_text,
)


def _label(text, aliases, phrases, words):
    lower = text.strip().translate(
        str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
    )
    if lower in aliases:
        return aliases[lower]
    best = (-1, None)
    for canonical, phrase in phrases:
        position = lower.rfind(phrase)
        if position >= 0 and position >= best[0]:
            best = (position, canonical)
    for canonical, word in words:
        matches = list(
            re.finditer(
                r"(?<![A-Za-z0-9])" + re.escape(word) + r"(?![A-Za-z0-9])", lower
            )
        )
        if matches and matches[-1].start() >= best[0]:
            best = (matches[-1].start(), canonical)
    return best[1]


PUBMEDQA_ALIASES = {
    "yes": "yes",
    "y": "yes",
    "no": "no",
    "n": "no",
    "maybe": "maybe",
    "uncertain": "maybe",
}

PUBMEDQA_PHRASES = ()

PUBMEDQA_WORDS = (("yes", "yes"), ("no", "no"), ("maybe", "maybe"))


def score_pubmedqa(answer, private_data):
    return score_label(
        answer, private_data, PUBMEDQA_ALIASES, PUBMEDQA_PHRASES, PUBMEDQA_WORDS
    )


def score_label(answer, private_data, aliases, phrases, words):
    expected = _label(private_data["answer"], aliases, phrases, words)
    predicted = _label(answer, aliases, phrases, words)
    return binary_score(expected is not None and predicted == expected)


class PubmedqaScorer(Scorer):
    """Dataset-specific scoring; reuse rule functions without intermediate bases."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        answer, private_data = read_reference_text(request)
        return score_pubmedqa(answer, private_data)
