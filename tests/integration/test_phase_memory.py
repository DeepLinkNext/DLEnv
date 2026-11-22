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


@unittest.skipUnless(
    os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Linux role rootfs"
)
class PhaseActivityServices(unittest.TestCase):
    def test_cpu_throttling_and_tmpfs(self):
        services.UnifiedServices.run_case(
            self, cancel=False, packaged=True, workspace_tools=True,
            phase_activity_case="tmpfs", timeout_ms=60000
        )

    @unittest.skipUnless(
        os.environ.get("UENV_PHASE_ACTIVITY_BLOCK_FIXTURE"),
        "Requires /var/tmp/uenv-phase-io.bin as an 8 MiB disk-backed file in the test rootfs",
    )
    def test_cpu_and_direct_block_reads(self):
        services.UnifiedServices.run_case(
            self, cancel=False, packaged=True, workspace_tools=True,
            phase_activity_case="block", timeout_ms=60000
        )

    @unittest.skipUnless(
        os.environ.get("UENV_DOCKER_TEST_IMAGE") and os.environ.get("UENV_PHASE_ACTIVITY_BLOCK_FIXTURE"),
        "Requires a dedicated Docker engine with the disk-backed fixture in the pinned image",
    )
    def test_docker_cpu_and_direct_block_reads(self):
        services.UnifiedServices.run_case(
            self, cancel=False, packaged=True, docker=True, workspace_tools=True,
            phase_activity_case="block", timeout_ms=60000
        )

    def test_checkpoint_and_resume_payloads(self):
        services.UnifiedServices.run_case(
            self, cancel=False, packaged=True, workspace_tools=True,
            checkpoint_case="pause", phase_activity_case="resume", timeout_ms=180000
        )
