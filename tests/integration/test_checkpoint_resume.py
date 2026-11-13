"""R2 acceptance through installed components and the real service entry points.

Only the model HTTP service is simulated. Pause migrates to empty Worker
storage under a distinct Worker identity; repeated crash uses the same
owned database and reclaims the same safe boundary. These tests exercise
real Process workspace execution, scoring, artifact delivery and cleanup.
"""
import os
import unittest
from tests.integration import test_unified_services as services

@unittest.skipUnless(os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires prepared isolated role rootfs")
class CheckpointResumeServices(unittest.TestCase):
    def test_pause_resume_imports_ledger_into_empty_worker(self):
        services.UnifiedServices.run_case(self, cancel=False, packaged=True, checkpoint_case="pause", timeout_ms=180000)

    def test_pause_resume_restores_exact_workspace_into_empty_worker(self):
        services.UnifiedServices.run_case(self, cancel=False, packaged=True, workspace_tools=True, checkpoint_case="pause", timeout_ms=180000)

    def test_crash_resume_restores_committed_workspace(self):
        services.UnifiedServices.run_case(self, cancel=False, packaged=True, workspace_tools=True, checkpoint_case="crash", timeout_ms=180000)

    def test_detached_tool_process_refuses_pause_and_is_cleaned(self):
        services.UnifiedServices.run_case(self, cancel=False, packaged=True, workspace_tools=True, checkpoint_case="background", timeout_ms=180000)

    def test_lost_model_reservation_exhausts_retry_budget(self):
        services.UnifiedServices.run_case(self, cancel=False, packaged=True, checkpoint_case="budget_exhausted", timeout_ms=180000)

    def test_repeated_crash_reclaims_same_checkpoint(self):
        services.UnifiedServices.run_case(self, cancel=False, packaged=True, workspace_tools=True, checkpoint_case="repeat_crash", timeout_ms=180000)

if __name__ == "__main__":
    unittest.main()
