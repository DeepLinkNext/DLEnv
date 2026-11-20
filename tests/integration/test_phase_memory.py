"""Local-loopback Server/Worker acceptance for phase memory evidence.

Uses the unified-service fixture and installed role wheels. It does not
require Server-side profile storage, a real model, or a Docker daemon.
"""
import os
import unittest

from tests.integration import test_unified_services as services


@unittest.skipUnless(
    os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires prepared isolated role rootfs"
)
class PhaseMemoryServices(unittest.TestCase):
    def test_completed_task_persists_phase_memory(self):
        services.UnifiedServices.run_case(
            self, cancel=False, packaged=True, phase_memory_case=True
        )

    def test_pause_and_resume_persist_separate_phase_memory(self):
        services.UnifiedServices.run_case(
            self,
            cancel=False,
            packaged=True,
            workspace_tools=True,
            checkpoint_case="pause",
            phase_memory_case=True,
            timeout_ms=180000,
        )
