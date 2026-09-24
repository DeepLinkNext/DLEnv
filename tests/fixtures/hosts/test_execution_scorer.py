import json
from dataclasses import replace
from uenv.sdk import Scorer, ScoreResult, read_reference_text

class Gsm8kScorer(Scorer):
    def score(self, request):
        actual, reference = read_reference_text(request)
        with self.create_workspace() as clean:
            clean.write_file("private-grading.txt", b"not in default")
        sandbox = self.workspace
        probe = sandbox.run(["python3", "-c", '''
from pathlib import Path
assert not Path('/tmp/uenv-candidate').exists()
assert not Path('/workspace/private-grading.txt').exists()
'''])
        assert probe["exit_code"] == 0, probe
        sandbox.write_file("private-grading.txt", b"scorer-only")
        # Files written through the SDK remain writable by sandbox commands.
        append = sandbox.run(["python3", "-c", "open('private-grading.txt','ab').write(b'-persisted')"])
        assert append["exit_code"] == 0, append
        assert sandbox.read_file("private-grading.txt") == b"scorer-only-persisted"
        run = sandbox.run(request.private_data.evaluation_plan["test_argv"])
        passed = actual == reference["answer"] and run["stdout"] == b"5\n"
        sandbox.write_file("report.json", json.dumps({"candidate_unmounted": True, "private_workspace": True, "success": passed}).encode())
        ref = sandbox.export_file("report.json", media_type="application/json")
        result=ScoreResult.binary(passed)
        return replace(result, evidence=[ref])
