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


SCITAB_ALIASES = {
    **dict.fromkeys(("supports", "support", "supported", "true"), "supports"),
    **dict.fromkeys(("refutes", "refute", "refuted", "false"), "refutes"),
    **dict.fromkeys(
        (
            "not enough info",
            "not enough information",
            "nei",
            "insufficient",
            "insufficient information",
            "unverifiable",
        ),
        "not enough info",
    ),
}

SCITAB_PHRASES = tuple(
    ("not enough info", value)
    for value in (
        "not enough info",
        "not enough information",
        "insufficient information",
        "insufficient evidence",
    )
)

SCITAB_WORDS = tuple(
    (key, value)
    for key, values in (
        ("supports", ("supports", "support", "supported")),
        ("refutes", ("refutes", "refute", "refuted")),
        ("not enough info", ("nei",)),
    )
    for value in values
)


def score_scitab(answer, private_data):
    return score_label(
        answer, private_data, SCITAB_ALIASES, SCITAB_PHRASES, SCITAB_WORDS
    )


def score_label(answer, private_data, aliases, phrases, words):
    expected = _label(private_data["answer"], aliases, phrases, words)
    predicted = _label(answer, aliases, phrases, words)
    return binary_score(expected is not None and predicted == expected)


class ScitabScorer(Scorer):
    """Dataset-specific scoring; reuse rule functions without intermediate bases."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        answer, private_data = read_reference_text(request)
        return score_scitab(answer, private_data)
