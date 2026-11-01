"""Identity of the actual sampling tokenizer; verification belongs to training.py."""
import hashlib
import json

def tokenizer_identity(tokenizer, *, identifier="tokenizers/verl"):
    if not tokenizer.is_fast or not tokenizer.chat_template:
        raise ValueError("UEnv training requires a fast tokenizer with a chat template")
    content = json.dumps({"tokenizer": tokenizer.backend_tokenizer.to_str(),
                          "special_tokens": tokenizer.special_tokens_map,
                          "chat_template": tokenizer.chat_template}, sort_keys=True).encode()
    return {"id": identifier, "version": "1.0.0",
            "digest": "sha256:" + hashlib.sha256(content).hexdigest()}
