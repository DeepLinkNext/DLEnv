from uenv.sdk import DatasetAdapter, PreparedSample

from .models import PubmedqaInput, PubmedqaPrivateData


class PubmedqaAdapter(DatasetAdapter):
    """Dataset-owned normalization; runtime resources are prepared by Environment."""

    @staticmethod
    def read_rows(path):
        import json

        if str(path).lower().endswith((".jsonl", ".ndjson")):
            yield from DatasetAdapter.read_rows(path)
            return

        with open(path, encoding="utf-8") as source:
            records = json.load(source)
        if not isinstance(records, dict):
            raise ValueError("PUBMEDQA_EXPECTS_ID_KEYED_JSON")
        for identity, row in records.items():
            if not isinstance(row, dict):
                raise ValueError("PUBMEDQA_EXPECTS_RECORD_OBJECT")
            if "id" in row and str(row["id"]) != identity:
                raise ValueError("PUBMEDQA_SAMPLE_ID_CONFLICT")
            yield {**row, "id": identity}

    def normalize(self, row: dict) -> PreparedSample:
        return PreparedSample(
            sample_id=str(row["id"]),
            input=PubmedqaInput(instruction=row["QUESTION"], contexts=row["CONTEXTS"]),
            private_data=PubmedqaPrivateData(answer=row["final_decision"]),
        )
