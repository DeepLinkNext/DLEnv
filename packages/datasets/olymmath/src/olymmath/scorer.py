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


def _numeric(text, depth=0):
    if depth > 32:
        return None
    try:
        text = text.strip().strip("$").strip()
        match = re.match(r"([+-]?)\\(?:dfrac|tfrac|frac)\{", text)
        if match:
            numerator, rest = _take_braced(text[match.end() :])
            if not rest.startswith("{"):
                return None
            denominator, tail = _take_braced(rest[1:])
            if tail.strip():
                return None
            a, b = _numeric(numerator, depth + 1), _numeric(denominator, depth + 1)
            if a is None or b is None:
                return None
            value = (-1 if match[1] == "-" else 1) * a / b
        elif text.count("/") == 1:
            a, b = (_numeric(part, depth + 1) for part in text.split("/"))
            if a is None or b is None:
                return None
            value = a / b
        else:
            # Commas may group thousands; they cannot erase tuple separators.
            if not re.fullmatch(
                r"[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?",
                text,
            ):
                return None
            value = float(text.replace(",", ""))
        return value if math.isfinite(value) else None
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def numeric_equivalent(left, right):
    a, b = _numeric(left), _numeric(right)
    if a is None or b is None:
        return None
    return abs(a - b) <= 1e-9 * max(abs(a), abs(b), 1.0)


def extract_boxed(text):
    last = None
    index = 0
    marker = "\\boxed{"
    while index < len(text):
        if text.startswith(marker, index) and (index == 0 or text[index - 1] != "\\"):
            start = index + len(marker)
            depth = 1
            end = start
            while end < len(text):
                if text[end - 1] != "\\":
                    depth += (text[end] == "{") - (text[end] == "}")
                if depth == 0:
                    last = text[start:end]
                    index = end + 1
                    break
                end += 1
            else:
                index = start
        else:
            index += 1
    return last


def _assignment(text):
    if "=" in text:
        left, right = text.split("=", 1)
        if re.fullmatch(r"[A-Za-z0-9_]{1,3}", left.strip()) and right.strip():
            return right.strip()
    return text


def _math_normalize(text):
    # Only remove presentation differences. Braces, case, operators and unknown
    # characters are mathematical information, not disposable punctuation.
    text = re.sub(r"\\(?:dfrac|tfrac)\b", r"\\frac", text)
    text = re.sub(r"\\(?:cdot|times)\b", "*", text)
    text = re.sub(r"\\(?:left|right)\b", "", text)
    return re.sub(r"\s+", "", text).strip("$")


def score_olymmath(answer, private_data):
    target = private_data["answer"].strip()
    boxed = extract_boxed(answer)
    predicted = (boxed if boxed is not None else answer.rsplit("####", 1)[-1]).strip()
    if not target or not predicted:
        return binary_score(False)
    if predicted == target:
        return binary_score(True)
    predicted = _assignment(predicted)
    numeric = numeric_equivalent(predicted, target)
    if numeric is not None:
        return binary_score(numeric)
    # Explicit reference-policy correction to the inspected Rust fallback.
    supported = {"frac", "dfrac", "tfrac", "cdot", "times", "left", "right"}
    if any(
        command not in supported
        for command in re.findall(r"\\([A-Za-z]+)", predicted + " " + target)
    ):
        return binary_score(False)
    left, right = _assignment(_math_normalize(predicted)), _math_normalize(target)
    return binary_score(bool(left and right and left == right))


class OlymmathScorer(Scorer):
    """Dataset-specific scoring; reuse rule functions without intermediate bases."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        answer, private_data = read_reference_text(request)
        return score_olymmath(answer, private_data)
