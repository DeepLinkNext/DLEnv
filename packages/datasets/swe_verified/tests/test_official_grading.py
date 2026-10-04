import unittest
from swe_verified.scorer import grade_report, required_test_passed

class OfficialGradingTests(unittest.TestCase):
    def test_parameter_paths_use_repository_specific_parser(self):
        key = "tests/test_self.py::TestRunTC::test_stdin[/mymodule.py]"
        result = grade_report("PASSED tests/test_self.py::TestRunTC::test_stdin[/tmp/mymodule.py]", [key], [], repo="pylint-dev/pylint")
        self.assertTrue(result["success"])

    def test_spaces_and_truncated_parameter_are_preserved(self):
        key = "tests/t.py::test_a[file-AttributeError-'str'"
        log = "tests/t.py::test_a[file-AttributeError-'str' object-Count] PASSED\n" + "tests/t.py::test_a[file-AttributeError-'str' object-Hash] XFAIL\n"
        self.assertTrue(grade_report(log, [key], [], repo="scikit-learn/scikit-learn")["success"])
        self.assertFalse(grade_report(log.replace("XFAIL", "FAILED"), [key], [], repo="scikit-learn/scikit-learn")["success"])

    def test_skip_only_maintains_p2p_and_no_loose_prefix(self):
        sm = {"a": "SKIPPED", "b[one]": "PASSED", "b[two]": "FAILED"}
        self.assertFalse(required_test_passed("a", sm))
        self.assertTrue(required_test_passed("a", sm, maintained=True))
        self.assertFalse(required_test_passed("b[", sm))
        self.assertFalse(required_test_passed("b", sm))
        self.assertFalse(required_test_passed("missing", sm, maintained=True))

    def test_django_canonical_id(self):
        self.assertTrue(grade_report("test_a (suite.Case) ... ok", ["suite.Case.test_a"], [], repo="django/django")["success"])

    def test_nonzero_exit_cannot_claim_all_passed(self):
        grade = grade_report("PASSED test_example.py::test_a", ["test_example.py::test_a"], [],
                             repo="pytest-dev/pytest", exit_code=2)
        self.assertFalse(grade["execution_consistent"])

    def test_nonzero_exit_cannot_claim_all_passed(self):
        grade = grade_report("PASSED test_example.py::test_a", ["test_example.py::test_a"], [],
                             repo="pytest-dev/pytest", exit_code=2)
        self.assertFalse(grade["execution_consistent"])

if __name__ == "__main__": unittest.main()
