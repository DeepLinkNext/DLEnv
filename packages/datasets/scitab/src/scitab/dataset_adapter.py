from uenv.sdk import DatasetAdapter, PreparedSample

from .models import ScitabInput, ScitabPrivateData


class ScitabAdapter(DatasetAdapter):
    """Dataset-owned normalization; runtime resources are prepared by Environment."""

    @staticmethod
    def read_rows(path):
        import json

        if str(path).lower().endswith((".jsonl", ".ndjson")):
            yield from DatasetAdapter.read_rows(path)
            return

        with open(path, encoding="utf-8") as source:
            records = json.load(source)
        if not isinstance(records, list):
            raise ValueError("SCITAB_EXPECTS_JSON_ARRAY")
        yield from records

    def normalize(self, row: dict) -> PreparedSample:
        return PreparedSample(
            sample_id=str(row["id"]),
            input=ScitabInput(
                claim=row["claim"],
                paper=row.get("paper", ""),
                paper_id=row.get("paper_id", ""),
                table_id=row.get("table_id", ""),
                caption=row.get("table_caption", ""),
                columns=row["table_column_names"],
                rows=row["table_content_values"],
            ),
            private_data=ScitabPrivateData(answer=row["label"]),
        )
