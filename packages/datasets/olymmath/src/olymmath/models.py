from typing import Annotated, Literal

from uenv.sdk import Field, UEnvModel


class OlymmathInput(UEnvModel):
    """Model-visible OlymMATH problem."""

    instruction: Annotated[str, Field("Math problem", min_length=1)]
    language: Annotated[
        Literal["en", "zh"] | None,
        Field("Optional source language; absent in original rows"),
    ] = None
    difficulty: Annotated[
        Literal["easy", "hard"] | None,
        Field("Optional source difficulty; absent in original rows"),
    ] = None
    subject: Annotated[str, Field("Math subject")] = ""


class OlymmathPrivateData(UEnvModel):
    """Scorer-only OlymMATH reference answer."""

    answer: Annotated[str, Field("Reference answer", min_length=1)]
