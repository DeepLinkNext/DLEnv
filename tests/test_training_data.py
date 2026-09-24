"""Public training preparation reuses Hub normalization without sampling."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
import yaml
from uenv.bridge.commands import main
from uenv.bridge.training_data import prepare_training


class TrainingDataTests(unittest.TestCase):
    def test_cli_exports_all_prepared_rows_without_model_or_submission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root/"train.yaml"
            source = {"purpose":"training", "dataset":{"id":"any-dataset", "split":"train"}}
            run.write_text(yaml.safe_dump(source), encoding="utf-8")
            rows = [{"task":{"sample_id":str(i)},"private_data":{"answer":str(i)}} for i in range(1101)]
            client = Mock()
            client.prepare_hub.return_value = {"run_spec":{"purpose":"training","run_id":"resolved"},"episodes":rows}
            manager = Mock(__enter__=Mock(return_value=client), __exit__=Mock(return_value=False))
            connection = SimpleNamespace(server="http://localhost:19100",hub="http://localhost:19120")
            with patch("uenv.bridge.training_data.UEnvClient",return_value=manager), patch("uenv.bridge.training_data.load_client_settings",return_value=connection) as settings, redirect_stdout(StringIO()) as out:
                self.assertEqual(main(["training","prepare","--run",str(run),"--output",str(root/"prepared"),"--config",str(root/"client.yaml")]), 0)
            settings.assert_called_once_with(root/"client.yaml")
            client.prepare_hub.assert_called_once()
            self.assertEqual(client.prepare_hub.call_args.args[0],source)
            self.assertEqual(json.loads(out.getvalue())["samples"],1101)
            actual=[json.loads(line) for line in (root/"prepared/samples.jsonl").read_text().splitlines()]
            self.assertEqual(actual,rows)
            self.assertEqual(yaml.safe_load((root/"prepared/train.yaml").read_text())["run_id"],"resolved")
            client.submit_prepared.assert_not_called()
            with self.assertRaises(FileExistsError):
                prepare_training(run,root/"prepared")

    def test_wrong_purpose_rejected_before_connecting(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);run=root/"evaluation.yaml"
            run.write_text("purpose: evaluation",encoding="utf-8")
            with patch("uenv.bridge.training_data.UEnvClient") as client, self.assertRaises(ValueError):
                prepare_training(run,root/"output")
            client.assert_not_called()
            self.assertFalse((root/"output").exists())
