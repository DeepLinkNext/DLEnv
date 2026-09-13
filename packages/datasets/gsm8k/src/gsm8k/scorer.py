import math
import re

from uenv.sdk import (
    ScoreInput,
    Scorer,
    ScoreResult,
    ScoringContext,
    binary_score,
    read_reference_text,
)


def _take_braced(text):
    depth = 1
    for index, character in enumerate(text):
        depth += (character == "{") - (character == "}")
        if depth == 0:
            return text[:index], text[index + 1 :]
    raise ValueError("Unbalanced braces")


def _numeric(text):
    try:
        text = text.strip()
        for command in ("\\dfrac{", "\\tfrac{", "\\frac{"):
            while command in text:
                start = text.index(command)
                numerator, rest = _take_braced(text[start + len(command) :])
                if not rest.startswith("{"):
                    return None
                denominator, tail = _take_braced(rest[1:])
                text = (
                    text[:start] + numerator.strip() + "/" + denominator.strip() + tail
                )
        cleaned = ""
        for character in text:
            if character in "0123456789./-":
                cleaned += character
            elif character == "+" and not cleaned:
                pass
            elif character in ",$ \t\n\r":
                pass
            else:
                return None
        if "/" in cleaned:
            numerator, denominator = cleaned.split("/", 1)
            value = float(numerator) / float(denominator)
        else:
            value = float(cleaned)
        return value if math.isfinite(value) else None
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def numeric_equivalent(left, right):
    a, b = _numeric(left), _numeric(right)
    if a is None or b is None:
        return None
    return abs(a - b) <= 1e-9 * max(abs(a), abs(b), 1.0)


def score_gsm8k(answer, private_data):
    target = private_data["answer"].strip()
    predicted = answer.rsplit("####", 1)[-1].strip()
    if not target or not predicted:
        return binary_score(False)
    if answer.strip() == target or predicted == target:
        return binary_score(True)
    numeric = numeric_equivalent(predicted, target)
    if numeric is not None:
        return binary_score(numeric)
    normalize = lambda text: re.sub(r"[^A-Za-z0-9.\-/]", "", text).lower()
    left, right = normalize(predicted), normalize(target)
    return binary_score(bool(left and right and left == right))


class Gsm8kScorer(Scorer):
    """Dataset-specific scoring; reuse rule functions without intermediate bases."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        answer, private_data = read_reference_text(request)
        return score_gsm8k(answer, private_data)
