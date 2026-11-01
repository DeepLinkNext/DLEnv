"""VeRL Dataset for canonical samples produced by uenv training prepare."""
import torch
from torch.utils.data import Dataset


class UEnvDataset(Dataset):
    def __init__(self, data_files, tokenizer, config, processor=None, max_samples=-1):
        del tokenizer, processor, config
        from ...training_data import PreparedTrainingInput
        self.rows = PreparedTrainingInput(data_files, max_samples=max_samples)

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index):
        row = self.rows[index]
        # raw_prompt is VeRL bookkeeping, never an alternative source of task
        # instructions. The UEnv Environment prepares the Agent's observation.
        return {"task": row["task"], "private_data": row.get("private_data"),
                "raw_prompt": [], "index": index, "data_source": "uenv",
                "dummy_tensor": torch.tensor([0], dtype=torch.uint8)}
