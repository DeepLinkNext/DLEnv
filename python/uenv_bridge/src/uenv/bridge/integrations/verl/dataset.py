"""VeRL Dataset for canonical samples produced by uenv training prepare."""
import json
from pathlib import Path
import torch
from torch.utils.data import Dataset


class UEnvDataset(Dataset):
    def __init__(self, data_files, tokenizer, config, processor=None, max_samples=-1):
        del tokenizer, processor, config
        self.records = []
        paths = [data_files] if isinstance(data_files, (str, Path)) else data_files
        for filename in paths:
            path = Path(filename).resolve()
            with path.open("rb") as stream:
                while True:
                    offset = stream.tell()
                    line = stream.readline()
                    if not line:
                        break
                    if line.strip():
                        self.records.append((str(path), offset))
                        if max_samples > 0 and len(self.records) >= max_samples:
                            break
            if max_samples > 0 and len(self.records) >= max_samples:
                break
        if not self.records:
            raise ValueError("Nonempty prepared UEnv training samples required")

    def __len__(self):
        return len(self.records)

    def __getitem__(self, index):
        filename, offset = self.records[index]
        with open(filename, "rb") as stream:
            stream.seek(offset)
            row = json.loads(stream.readline())
        if not isinstance(row, dict) or "task" not in row or row.keys() - {"task", "private_data"}:
            raise ValueError("Expected a prepared UEnv task/private_data record")
        # raw_prompt is VeRL bookkeeping, never an alternative source of task
        # instructions. The UEnv Environment prepares the Agent's observation.
        return {"task": row["task"], "private_data": row.get("private_data"),
                "raw_prompt": [], "index": index, "data_source": "uenv",
                "dummy_tensor": torch.tensor([0], dtype=torch.uint8)}
