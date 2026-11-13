"""Opt-in admission acceptance through the real Server, Worker and Process backend.

Uses the unified-service fixture, installed wheels, public Bridge submission,
real scoring and cleanup. Two repeats of one fixture sample only verify
execution overlap; they do not establish production capacity or throughput.
"""
import os
import unittest

from tests.integration import test_unified_services as services


@unittest.skipUnless(os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires prepared isolated role rootfs")
class ResourceAdmissionServices(unittest.TestCase):
    def test_resource_mode_executes_two_tasks_with_capacity_one(self):
        services.UnifiedServices.run_case(
            self, cancel=False, resource_admission_case="resources", timeout_ms=60000
        )

    def test_slot_mode_runs_the_same_tasks_sequentially(self):
        services.UnifiedServices.run_case(
            self, cancel=False, resource_admission_case="slots", timeout_ms=60000
        )


if __name__ == "__main__":
    unittest.main()
