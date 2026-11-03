"""Opt-in tests of the actual default binaries; only the LLM is simulated.

Provision UENV_SERVICE_TEST_ROOT/rootfs-python with Python and installed
SDK/Worker wheels first. DSCodeBench also needs joblib in the task interpreter.
UENV_SERVICE_TEST_CGROUP must be an exclusively delegated, memory-bounded task
pool with room for both a task and preparation page cache. Service cases use
ephemeral ports and dedicated processes; Server and Worker files are separate.
"""

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import hashlib
from contextlib import ExitStack
import os
import shlex
import signal
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
import yaml
import grpc

from uenv.bridge import UEnvClient
from uenv.sdk import SchemaRegistry

ROOT = Path(__file__).resolve().parents[2]
BINARIES = Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")).resolve()
TOOLS = Path(os.environ.get("UENV_TEST_TOOLS_ROOT", ROOT / ".tools")).resolve()


def reserve_ports(stack, count):
    listeners = [stack.enter_context(socket.socket()) for _ in range(count)]
    for listener in listeners:
        listener.bind(("127.0.0.1", 0))
    return listeners


@unittest.skipUnless(
    os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires prepared isolated role rootfs"
)
class UnifiedServices(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("UENV_HUB_IMAGE_IMPORT_TEST") and os.environ.get("UENV_DOCKER_TEST_IMAGE"), "Requires Hub registry access and dedicated execution engine")
    def test_published_image_download_import_and_scored_execution_docker(self):
        self.run_with_published_image("docker")

    @unittest.skipUnless(os.environ.get("UENV_HUB_IMAGE_IMPORT_TEST") and os.environ.get("UENV_PODMAN_TEST_IMAGE"), "Requires Hub registry access and dedicated execution engine")
    def test_published_image_download_import_and_scored_execution_podman(self):
        self.run_with_published_image("podman")

    def run_with_published_image(self, backend):
        self.run_case(cancel=False, **{backend: True})

    @unittest.skipUnless(
        os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires dedicated Docker and digest-pinned Python image",
    )
    def test_same_dataset_uses_docker_with_the_unified_scoring_path(self):
        self.run_case(cancel=False, docker=True)

    @unittest.skipUnless(
        os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires dedicated Docker and digest-pinned Python image",
    )
    def test_docker_restart_recovers_owned_container_and_does_not_regenerate(self):
        self.run_case(cancel=False, docker=True, restart=True)


    @unittest.skipUnless(
        os.environ.get("UENV_PODMAN_TEST_IMAGE"), "Requires dedicated Podman"
    )
    def test_podman_environment_and_private_test_execution_use_same_backend(self):
        self.run_case(cancel=False, podman=True, test_execution=True)

    @unittest.skipUnless(
        os.environ.get("UENV_PODMAN_TEST_IMAGE"), "Requires dedicated Podman"
    )
    def test_podman_worker_restart_recovers_without_regeneration(self):
        self.run_case(cancel=False, podman=True, restart=True)

    @unittest.skipUnless(
        os.environ.get("UENV_PODMAN_TEST_IMAGE") and os.environ.get("UENV_OPENHANDS_TEST"),
        "Requires dedicated Podman and official OpenHands tools",
    )
    def test_openhands_can_create_its_home_in_podman(self):
        # Include a fixed test image with /tmp=0755. Backend owns the writable
        # temporary HOME; framework startup must not depend on image permissions.
        self.run_case(cancel=False, podman=True, openhands=True, process_scoring=True)


    def test_external_service_tool_uses_real_isolation_and_network(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"network-ok")

        service = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            self.run_case(
                cancel=False,
                packaged=True,
                external_service_url=f"http://127.0.0.1:{service.server_port}/",
            )
        finally:
            service.shutdown()
            service.server_close()
            thread.join(timeout=3)

    def test_bridge_server_worker_scoring_and_legacy_rejection(self):
        self.run_case(cancel=False)

    def test_pressure_driver_runs_multiple_waves_through_real_services(self):
        self.run_case(cancel=False, pressure_driver=True)

    @unittest.skipUnless(os.environ.get('UENV_OPENHANDS_TEST'), 'Requires prepared official OpenHands runtime')
    def test_pressure_driver_uses_official_openhands(self):
        self.run_case(cancel=False, openhands=True, pressure_driver=True)

    def test_yaml_service_configs_complete_scored_episode(self):
        self.run_case(cancel=False, yaml_config=True)

    def test_cancel_during_openhands_mcp_tool_cleans_task(self):
        entered, release = threading.Event(), threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                entered.set()
                release.wait(30)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"network-ok")
                except (BrokenPipeError, ConnectionResetError):
                    pass

        service = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            self.run_case(
                cancel=True,
                packaged=True,
                openhands=True,
                external_service_url=f"http://127.0.0.1:{service.server_port}/",
                tool_entered=entered,
            )
        finally:
            release.set()
            service.shutdown()
            service.server_close()
            thread.join(timeout=3)

    def test_run_status_and_whole_run_cancellation_use_same_public_service(self):
        self.run_case(cancel=True, whole_run=True)

    def test_cancel_during_model_generation_cleans_and_returns(self):
        self.run_case(cancel=True)

    def test_raw_dataset_adapter_uses_the_same_cli_and_worker_path(self):
        self.run_case(cancel=False, cli=True, raw=True)

    def test_cli_prepares_publications_added_after_worker_start(self):
        self.run_case(cancel=False, cli=True, late_publication=True, packaged=True, timeout_ms=120000)

    @unittest.skipUnless(os.environ.get("UENV_DOCKER_TEST_IMAGE"), "Requires dedicated Docker and a digest-pinned image")
    def test_cli_prepares_new_publications_with_a_cold_image(self):
        engine = [str(TOOLS / "docker/docker"), "-H", "unix://" + os.environ["UENV_SERVICE_TEST_ROOT"] + "/dkr/docker.sock"]
        image = os.environ["UENV_DOCKER_TEST_IMAGE"]
        digest = image.rsplit("@", 1)[1]
        def cached_digests():
            return subprocess.run([*engine, "image", "ls", "--all", "--digests", "--format", "{{.Digest}}"],
                                  capture_output=True, text=True, check=True, timeout=10).stdout.splitlines()
        self.assertNotIn(digest, cached_digests())
        stats_url = os.environ.get("UENV_TEST_REGISTRY_STATS")
        if stats_url:
            with urllib.request.urlopen(stats_url) as response:
                before_reads = json.load(response)["layer_reads"]
        self.run_case(cancel=False, cli=True, late_publication=True, packaged=True,
                      docker=True, cold_image=True, timeout_ms=120000)
        # Hub maps source names to its Registry; content identity stays unchanged.
        self.assertIn(digest, cached_digests())
        if stats_url:
            with urllib.request.urlopen(stats_url) as response:
                stats = json.load(response)
            self.assertEqual(stats["layer_reads"] - before_reads, 1, stats)
            print(json.dumps({"cold_image_layer_downloads": 1, "warm_image_layer_downloads": 0}))

    def test_cli_uses_the_public_run_template(self):
        self.run_case(cancel=False, cli=True)

    def test_dynamic_publications_share_preparation_under_queue_pressure(self):
        self.run_case(cancel=False, late_publication=True, pressure_driver=True, timeout_ms=120000)

    def test_server_restart_preserves_concurrent_preparation_waiters(self):
        self.run_case(cancel=False, late_publication=True, pressure_driver=True,
                      server_restart=True, timeout_ms=120000)

    def test_worker_restart_recovers_without_model_reexecution(self):
        self.run_case(cancel=False, restart=True)

    def test_worker_sigterm_drains_with_a_live_health_watch(self):
        self.run_case(cancel=False, shutdown=True, terminate=True)

    def test_worker_shutdown_drains_and_reports_before_exit(self):
        self.run_case(cancel=False, shutdown=True)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST"),
        "Requires pinned OpenHands/tool dependencies in the role rootfs",
    )
    def test_real_openhands_official_terminal_editor_and_python_tool_share_sandbox(
        self,
    ):
        self.run_case(cancel=False, openhands=True, native_workspace=True)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST"), "Requires official OpenHands tools"
    )
    def test_real_openhands_python_and_native_tools_share_worker_step(self):
        self.run_case(cancel=False, openhands=True)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") and os.environ.get("UENV_DOCKER_TEST"),
        "Requires official OpenHands tools and a dedicated Docker daemon",
    )
    def test_official_editor_terminal_and_python_tool_share_docker_workspace(self):
        self.run_case(cancel=False, openhands=True, docker=True, native_workspace=True)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST")
        and os.environ.get("UENV_DOCKER_TEST")
        and os.environ.get("UENV_PYTHON310_TEST_IMAGE"),
        "Requires the portable Python runtime and a Python 3.10 task image",
    )
    def test_openhands_runtime_mount_preserves_task_image_python(self):
        self.run_case(
            cancel=False,
            openhands=True,
            docker=True,
            native_workspace=True,
            portable=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") and os.environ.get("UENV_DOCKER_TEST"),
        "Requires prepared OpenHands/MCP and a dedicated Docker daemon",
    )
    def test_real_openhands_with_docker_environment_uses_the_same_tools_and_scoring(
        self,
    ):
        self.run_case(cancel=False, openhands=True, docker=True, process_scoring=True)

    @unittest.skipUnless(
        os.environ.get("UENV_DOCKER_TEST") and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires a dedicated Docker daemon and fixed test image",
    )
    def test_published_package_image_runs_without_server_engine(self):
        self.run_case(cancel=False, docker=True, portable=True, package_image=True)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST"),
        "Requires pinned OpenHands/tool dependencies in the role rootfs",
    )
    def test_generation_scoring_through_real_scorer_process(self):
        self.run_case(cancel=False, openhands=True, process_scoring=True)


    @unittest.skipUnless(
        os.environ.get("UENV_PORTABLE_TEST"), "Requires portable runtime"
    )
    def test_portable_worker_restart_recovers_and_clears_acknowledged_journal(self):
        self.run_case(cancel=False, portable=True, restart=True)


    @unittest.skipUnless(
        os.environ.get("UENV_DOCKER_TEST_IMAGE"), "Requires dedicated Docker"
    )
    def test_docker_test_execution_uses_private_workspace_and_same_image(self):
        self.run_case(cancel=False, test_execution=True, docker=True)

    @unittest.skipUnless(
        os.environ.get("UENV_DOCKER_TEST_IMAGE"), "Requires dedicated Docker"
    )
    def test_docker_swe_repository_and_private_grading(self):
        self.run_case(cancel=False, repository=True, docker=True)

    def test_test_execution_uses_private_workspace_after_candidate_freeze(self):
        self.run_case(cancel=False, test_execution=True)

    def test_swe_repository_prepare_patch_hidden_test_and_python_score(self):
        self.run_case(cancel=False, repository=True)

    def test_dscodebench_reference_and_tests_execute_in_private_test_execution(self):
        self.run_case(cancel=False, dscodebench=True)

    def test_dscodebench_candidate_cannot_forge_a_test_execution_grade(self):
        self.run_case(cancel=False, dscodebench=True, forged_grade=True)

    @unittest.skipUnless(
        os.environ.get("UENV_PORTABLE_TEST"), "Requires portable runtime"
    )
    def test_process_task_root_does_not_need_platform_python_or_packages(self):
        self.run_case(cancel=False, portable=True)

    @unittest.skipUnless(
        os.environ.get("UENV_PORTABLE_TEST")
        and os.environ.get("UENV_PYTHON310_TEST_IMAGE"),
        "Requires dedicated Python 3.10 Docker image",
    )
    def test_python310_task_image_runs_python312_roles_and_original_test_python(self):
        self.run_case(cancel=False, portable=True, docker=True, test_execution=True)


    @unittest.skipUnless(
        os.environ.get("UENV_PORTABLE_TEST")
        and os.environ.get("UENV_PYTHON310_TEST_IMAGE"),
        "Requires dedicated Python 3.10 Docker image",
    )
    def test_dscodebench_uses_task_python_instead_of_platform_interpreter(self):
        self.run_case(cancel=False, portable=True, docker=True, dscodebench=True)

    def test_trajectory_expiry_keeps_score_evidence_readable(self):
        self.run_case(cancel=False, test_execution=True, expire_trajectory=True)

    @unittest.skipUnless(
        os.environ.get("UENV_COLD_PODMAN_TEST_IMAGE")
        and os.environ.get("UENV_PORTABLE_TEST"),
        "Requires a deliberately absent Podman image and portable runtime",
    )
    def test_worker_downloads_missing_pinned_image_before_execution(self):
        from unittest.mock import patch

        engine = Path(os.environ["UENV_SERVICE_TEST_ROOT"]) / "pdm/podman"
        image = os.environ["UENV_COLD_PODMAN_TEST_IMAGE"]
        self.assertIn("@sha256:", image)
        before = subprocess.run(
            [str(engine), "image", "inspect", image], capture_output=True, timeout=10
        )
        self.assertNotEqual(before.returncode, 0, "Requires a cold image cache")
        with patch.dict(os.environ, {"UENV_PODMAN_TEST_IMAGE": image}):
            self.run_case(
                cancel=False,
                portable=True,
                podman=True,
                test_execution=True,
                cold_image=True,
            )
        after = subprocess.run(
            [str(engine), "image", "inspect", image], capture_output=True, timeout=10
        )
        self.assertEqual(after.returncode, 0)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") == "1"
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires real browser runtime",
    )
    def test_companion_browser_real_openhands_and_image_model_input(self):
        self.run_case(cancel=False, openhands=True, docker=True, browser=True)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") == "1"
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires real browser runtime",
    )
    def test_companion_browser_with_python310_task_image(self):
        self.run_case(
            cancel=False, openhands=True, docker=True, portable=True, browser=True
        )

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") == "1"
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires real browser runtime",
    )
    def test_browser_click_type_upload_download_and_screenshot(self):
        self.run_case(
            cancel=False,
            openhands=True,
            docker=True,
            browser=True,
            browser_interactions=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") == "1"
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires real browser runtime",
    )
    def test_browser_cancel_cleans_companion(self):
        self.run_case(cancel=True, openhands=True, docker=True, browser=True)

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") == "1"
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires real browser runtime",
    )
    def test_browser_worker_restart_recovers_companion(self):
        self.run_case(
            cancel=False, restart=True, openhands=True, docker=True, browser=True
        )

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") == "1"
        and os.environ.get("UENV_PODMAN_TEST_IMAGE"),
        "Requires dedicated Podman browser runtime",
    )
    def test_companion_browser_podman(self):
        self.run_case(
            cancel=False, openhands=True, podman=True, portable=True, browser=True
        )

    @unittest.skipUnless(
        os.environ.get("UENV_OPENHANDS_TEST") == "1"
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires real browser runtime",
    )
    def test_browser_deadline_cleans_companion(self):
        self.run_case(
            cancel=False, openhands=True, docker=True, browser=True, expire_episode=True
        )

    def run_case(
        self,
        cancel,
        cli=False,
        restart=False,
        shutdown=False,
        openhands=False,
        process_scoring=False,
        raw=False,
        terminate=False,
        docker=False,
        podman=False,
        package_image=False,
        cold_image=False,
        whole_run=False,
        hub=None,
        hub_dataset=None,
        packaged=False,
        auto_sync=False,
        late_publication=False,
        test_execution=False,
        repository=False,
        dscodebench=False,
        forged_grade=False,
        workspace_tools=False,
        portable=False,
        expire_trajectory=False,
        external_service_url=None,
        native_workspace=False,
        browser=False,
        browser_interactions=False,
        expire_episode=False,
        tool_entered=None,
        yaml_config=False,
        timeout_ms=None,
        pressure_driver=False,
        server_restart=False,
    ):
        openhands_generations = (
            10 if browser_interactions else 4 if native_workspace or browser else 2
        )
        test_root = Path(os.environ["UENV_SERVICE_TEST_ROOT"]).resolve()
        from uenv.sdk.package_release import install_release

        repository_case = None
        code_assets = []
        if dscodebench:
            test_execution = True
            for filename in ("ds_001_test.py", "ds_001_ground_truth.py"):
                content = (
                    ROOT / "tests/fixtures/code/benchmark/stdlib" / filename
                ).read_bytes()
                if portable and filename.endswith("_test.py"):
                    content = content.replace(
                        b"def test_case_input_generator(n=200):",
                        b"def test_case_input_generator(n=200):\n    import sys\n    assert sys.version_info[:2] == (3, 10)",
                    )
                digest = "sha256:" + hashlib.sha256(content).hexdigest()
                code_assets.append(
                    (
                        {
                            "uri": "uenv-file://" + digest,
                            "digest": digest,
                            "size_bytes": len(content),
                            "media_type": "text/x-python",
                        },
                        content,
                    )
                )
        if repository:
            from tests.fixtures.hosts.repository_case import build_case

            repository_case = build_case()
            test_execution = True
        library = test_root / "rootfs-python/opt/uenv/python"
        # The platform must contain freshly installed SDK/Worker wheels.
        # Do not overwrite them from source: that would hide packaging defects.
        with tempfile.TemporaryDirectory(dir=test_root) as publication:
            source = ROOT / (
                "packages/datasets/swe_verified"
                if repository
                else (
                    "packages/datasets/dscodebench"
                    if dscodebench
                    else "packages/datasets/gsm8k"
                )
            )
            if process_scoring or (
                test_execution and not repository and not dscodebench
            ):
                source = Path(publication) / "source"
                shutil.copytree(
                    ROOT / "packages/datasets/gsm8k",
                    source,
                    ignore=shutil.ignore_patterns("__pycache__", "build", "*.egg-info"),
                )
                shutil.copyfile(
                    ROOT
                    / (
                        "tests/fixtures/hosts/test_execution_scorer.py"
                        if test_execution
                        else "tests/fixtures/hosts/generation_scorer.py"
                    ),
                    source / "src/gsm8k/scorer.py",
                )
                if test_execution:
                    model_file = source / "src/gsm8k/models.py"
                    model_file.write_text(
                        model_file.read_text().replace(
                            "from uenv.sdk import Field, UEnvModel",
                            "from uenv.sdk import Field, UEnvModel, EvaluationPlan",
                        )
                        + "\n    evaluation_plan: EvaluationPlan\n"
                    )
            if browser:
                # Publish an explicit offline test dataset. This proves task-local
                # browser control and HTTP work without an Internet permission.
                offline = Path(publication) / "browser-dataset"
                shutil.copytree(
                    source,
                    offline,
                    ignore=shutil.ignore_patterns("__pycache__", "build", "*.egg-info"),
                )
                source = offline
                declaration = source / "package.yaml"
                settings = yaml.safe_load(declaration.read_text())
                settings["internet_access"] = False
                declaration.write_text(yaml.safe_dump(settings, sort_keys=False))
            if package_image:
                copied = Path(publication) / "package-source"
                shutil.copytree(
                    source,
                    copied,
                    ignore=shutil.ignore_patterns("__pycache__", "build", "*.egg-info"),
                )
                source = copied
                declaration = source / "package.yaml"
                settings = yaml.safe_load(declaration.read_text())
                settings["runtime"] = {"image": os.environ["UENV_DOCKER_TEST_IMAGE"]}
                declaration.write_text(yaml.safe_dump(settings, sort_keys=False))
            # Publication imports author code in a separate trusted process;
            # runtime roles later import exclusively the verified installed wheel.
            code = "from uenv.sdk.package_release import build_release; import json,sys; print(json.dumps(build_release(sys.argv[1],sys.argv[2])))"
            built = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    code,
                    str(source),
                    str(Path(publication) / "release"),
                ],
                capture_output=True,
                text=True,
                timeout=150,
                check=True,
            )
            component = json.loads(built.stdout.splitlines()[-1])
            if hub is None:
                installed = install_release(
                    Path(publication) / "release",
                    test_root / "rootfs-python/packages",
                    component,
                )
            else:
                hub.publish_package(Path(publication) / "release", component)
                installed, component = hub.install_package(
                    component, test_root / "rootfs-python/packages"
                )
        package_directory = (
            "/" + installed.relative_to(test_root / "rootfs-python").as_posix()
        )
        plan = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"
            ).read_text()
        )
        batch = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_text()
        )
        plan["dataset_package"] = deepcopy(component)
        batch["run_spec"]["dataset_package"] = deepcopy(component)
        manifest = json.loads((installed / "manifest.json").read_text())
        plan["internet_access"] = manifest["internet_access"]
        # The reusable contract fixture is historical; bind its synthetic row to
        # the actual package built for this service test.
        from uenv.sdk.schema_registry import canonical_bytes
        for sample in (plan, batch["episodes"][0]):
            sample["task"]["input"]["schema_ref"] = manifest["task_schema"]
            sample["task"]["input_digest"] = "sha256:" + hashlib.sha256(canonical_bytes(sample["task"]["input"])).hexdigest()
            sample["private_data"]["schema_ref"] = manifest["private_schema"]
        schemas = [
            json.loads((installed / ref["uri"]).read_text())
            for ref in manifest["schemas"]
        ]
        if docker or podman:
            if docker and podman:
                raise ValueError("Choose one test backend")
            from uenv.sdk.component_registry import builtin_backends
            backends = builtin_backends(["podman" if podman else "docker"])
            plan["backend"]["implementation"] = backends["components"][0]["component"]
            batch["run_spec"]["backend"] = deepcopy(plan["backend"])
            if not package_image:
                batch["run_spec"]["runtime"] = {
                    "image": os.environ[
                        (
                            "UENV_PODMAN_TEST_IMAGE"
                            if podman
                            else (
                                "UENV_PYTHON310_TEST_IMAGE"
                                if portable
                                else "UENV_DOCKER_TEST_IMAGE"
                            )
                        )
                    ]
                }
        if package_image:
            batch["run_spec"].pop("runtime", None)
        if test_execution:
            evaluation_plan = {
                "setup_argv": [],
                "test_argv": ["python3", "-c", "print(2+3)"],
                "cwd": "/workspace",
                "timeout_ms": timeout_ms or 12000,
            }
            if portable and docker:
                evaluation_plan["test_argv"] = [
                    "python3",
                    "-c",
                    "import sys; assert sys.version_info[:2] == (3, 10); print(2+3)",
                ]
            if repository:
                from uenv.sdk.data_preparation import normalize_rows
                from uenv.sdk.package_loader import load_package

                package = load_package(ROOT / "packages/datasets/swe_verified")
                evaluation_plan["setup_argv"] = [
                    [
                        "python3",
                        "-c",
                        "from pathlib import Path; assert Path('provisioned').exists(); "
                        "assert 'left + right' in Path('calc.py').read_text(); "
                        "assert not Path('hidden_test.py').exists(); Path('installed').touch()",
                    ]
                ]
                evaluation_plan["pre_test_argv"] = [
                    [
                        "python3",
                        "-c",
                        "from pathlib import Path; assert Path('installed').exists(); "
                        "assert Path('hidden_test.py').exists()",
                    ]
                ]
                evaluation_plan["test_argv"] = ["python3", "hidden_test.py"]
                row = {
                    "benchmark_variant": "verified",
                    "instance_id": "synthetic-repo",
                    "problem_statement": "Fix add to return the sum.",
                    "setup_argv": [
                        [
                            "python3",
                            "-c",
                            "from pathlib import Path; Path('provisioned').touch()",
                        ]
                    ],
                    "repo": "test/repo",
                    "base_commit": repository_case["base_commit"],
                    "workspace_path": "/workspace",
                    "runtime_assets": [repository_case["public_ref"]],
                    "test_patch": repository_case["private_ref"],
                    "FAIL_TO_PASS": ["hidden_test.py::test_add"],
                    "PASS_TO_PASS": [],
                    "evaluation_plan": evaluation_plan,
                }
                sample = list(
                    normalize_rows(
                        package,
                        {
                            "id": "synthetic-repository",
                            "revision": "fixture-v1",
                            "split": "test",
                            "subset": "",
                        },
                        [row],
                    )
                )[0]
                batch["episodes"][0]["task"] = sample["task"]
                batch["episodes"][0]["private_data"] = sample["private_data"]
                plan["task"] = deepcopy(sample["task"])
                plan["private_data"] = deepcopy(sample["private_data"])
            if dscodebench:
                from uenv.sdk.data_preparation import normalize_rows
                from uenv.sdk.package_loader import load_package

                evaluation_plan["test_argv"] = []
                row = {
                    "problem_id": "ds_001",
                    "code_problem": "Implement add(a, b).",
                    "library": "stdlib",
                    "entry_point": "add",
                    "tests": code_assets[0][0],
                    "reference_solution": code_assets[1][0],
                    "num_tests": 20,
                    "test_seed": 42,
                    "evaluation_plan": evaluation_plan,
                }
                sample = list(
                    normalize_rows(
                        load_package(ROOT / "packages/datasets/dscodebench"),
                        {
                            "id": "dscodebench-fixture",
                            "revision": "fixture-v1",
                            "split": "test",
                            "subset": "",
                        },
                        [row],
                    )
                )[0]
                batch["episodes"][0]["task"] = sample["task"]
                batch["episodes"][0]["private_data"] = sample["private_data"]
                plan["task"] = deepcopy(sample["task"])
                plan["private_data"] = deepcopy(sample["private_data"])
            batch["episodes"][0]["private_data"]["data"][
                "evaluation_plan"
            ] = evaluation_plan
            plan["private_data"]["data"]["evaluation_plan"] = evaluation_plan
        if docker or podman:
            # Runtime is part of the published sample, never a submission override.
            runtime = batch["run_spec"].get("runtime", manifest.get("runtime"))
            if runtime:
                batch["episodes"][0]["task"]["runtime"] = deepcopy(runtime)
                plan["task"]["runtime"] = deepcopy(runtime)
        if repository and hub is not None and hub_dataset is None:
            # Publish the exact prepared sample and its attachments, then let the
            # ordinary Bridge Hub preparation download/upload only those files.
            from uenv.sdk.schema_registry import canonical_bytes

            hub_dataset = deepcopy(batch["episodes"][0]["task"]["dataset"])
            with tempfile.TemporaryDirectory(dir=test_root) as staging:
                staging = Path(staging)
                refs = []
                for index, (reference, data) in enumerate(
                    (
                        (repository_case["public_ref"], repository_case["public"]),
                        (repository_case["private_ref"], repository_case["hidden"]),
                    )
                ):
                    path = staging / str(index)
                    path.write_bytes(data)
                    uploaded = hub.upload(path, media_type=reference["media_type"])
                    self.assertEqual(uploaded["digest"], reference["digest"])
                    refs.append(reference)
                sample = {
                    k: deepcopy(batch["episodes"][0][k])
                    for k in ("task", "private_data")
                }
                path = staging / "samples.jsonl"
                path.write_bytes(canonical_bytes(sample) + b"\n")
                schema_paths = [installed / ref["uri"] for ref in manifest["schemas"]]
                from uenv.sdk.data_preparation import sample_entry
                execution_index = staging / "execution-index.json"
                execution_index.write_bytes(canonical_bytes({"samples": [sample_entry(sample)]}))
                with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
                    hub.publish_data(hub_dataset, [path], schemas=schema_paths,
                                     dataset_package=component, execution_index=execution_index)
                hub.publish_data(
                    hub_dataset, [path], schemas=schema_paths, artifacts=refs,
                    dataset_package=component, execution_index=execution_index
                )
        if openhands:
            plan["backend"]["resources"]["memory_bytes"] = 2 * 1024**3
            plan["backend"]["resources"]["process_limit"] = 256
            batch["run_spec"]["backend"]["resources"] = deepcopy(
                plan["backend"]["resources"]
            )
        component_packages = []
        extra_catalogs = []
        from uenv.sdk.package_release import package_catalog

        for role, source_name in (
            (
                "agent",
                (
                    "packages/agents/openhands"
                    if openhands
                    else "packages/agents/plain_agent"
                ),
            ),
            (
                "tools",
                (
                    "packages/tools/workspace"
                    if workspace_tools
                    else "packages/tools/arithmetic"
                ),
            ),
        ):
            if role == "tools" and not (packaged or openhands):
                continue
            with tempfile.TemporaryDirectory(dir=test_root) as publication:
                release = Path(publication) / "release"
                source_path = ROOT / source_name
                if role == "tools" and native_workspace:
                    source_path = Path(publication) / "source"
                    shutil.copytree(
                        ROOT / source_name,
                        source_path,
                        ignore=shutil.ignore_patterns(
                            "__pycache__", "build", "*.egg-info"
                        ),
                    )
                    tool_file = source_path / "src/uenv_arithmetic/tools.py"
                    tool_file.write_text(
                        tool_file.read_text().replace(
                            '    return Observation(content=str(left + right))',
                            "    from pathlib import Path\n    assert Path('/workspace/native-value.txt').read_text() == '5'\n    return Observation(content=str(left + right))",
                        )
                    )
                if role == "tools" and external_service_url:
                    source_path = Path(publication) / "source"
                    shutil.copytree(
                        ROOT / source_name,
                        source_path,
                        ignore=shutil.ignore_patterns(
                            "__pycache__", "build", "*.egg-info"
                        ),
                    )
                    tool_file = source_path / "src/uenv_arithmetic/tools.py"
                    contents = tool_file.read_text().replace(
                        'execution_scope="sandbox"',
                        'execution_scope="external_service"',
                    )
                    contents = contents.replace(
                        "def add(left: int, right: int) -> Observation:",
                        "def add(left: int, right: int, *, context) -> Observation:",
                    )
                    contents = contents.replace(
                        '    return Observation(content=str(left + right))',
                        "    import urllib.request\n"
                        "    assert not hasattr(context, 'session')\n"
                        "    assert context.environment is None\n"
                        "    with urllib.request.urlopen("
                        + repr(external_service_url)
                        + ", timeout=context.remaining_timeout_ms()/1000) as reply:\n"
                        "        assert reply.read() == b'network-ok'\n"
                        "    return Observation(content=str(left + right))",
                    )
                    tool_file.write_text(contents)
                built = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        code,
                        str(source_path),
                        str(release),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=150,
                    check=True,
                    env={
                        **os.environ,
                        "PYTHONPATH": str(library),
                        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                        "DO_NOT_TRACK": "1",
                        "OPENHANDS_SUPPRESS_BANNER": "1",
                    },
                )
                identity = json.loads(built.stdout.splitlines()[-1])
                if hub is None:
                    path = install_release(
                        release, test_root / "rootfs-python/packages", identity
                    )
                else:
                    hub.publish_package(release, identity)
                    path, identity = hub.install_package(
                        identity, test_root / "rootfs-python/packages"
                    )
            relative = "/" + path.relative_to(test_root / "rootfs-python").as_posix()
            component_packages.append(
                {"component": identity, "directory": relative}
            )
            generated = package_catalog(path, identity)
            extra_catalogs.append(generated)
            schemas.extend(generated["schemas"])
            if role == "agent":
                config = (
                    {
                        "schema_ref": json.loads((path / "manifest.json").read_bytes())["config_schemas"]["agent"],
                        "data": {"system_prompt": "Use calculate, then finish."},
                    }
                    if openhands
                    else {
                        "schema_ref": json.loads((path / "manifest.json").read_bytes())["config_schemas"]["agent"],
                        "data": {"history_policy": "full", "system_prompt": ""},
                    }
                )
                plan["agent"] = {"implementation": identity, "config": config}
                batch["run_spec"]["agent"] = deepcopy(plan["agent"])
                native_exports = [
                    c for c in generated["components"] if "tool" in c["roles"]
                ]
            else:
                tool = next(
                    c
                    for c in generated["components"]
                    if c["component"]["id"].endswith(
                        "/terminal" if workspace_tools else "/add"
                    )
                )
                plan["tools"] = [
                    {
                        "name": "calculate",
                        "implementation": tool["component"],
                        "config": {
                            "schema_ref": "uenv://schemas/vnext/EmptyConfig",
                            "data": {},
                        },
                        "execution_scope": tool["tool"]["execution_scope"],
                        "required_capabilities": tool["required_capabilities"],
                    }
                ]
                batch["run_spec"]["tools"] = [
                    {
                        k: deepcopy(plan["tools"][0][k])
                        for k in ("name", "implementation", "config")
                    }
                ]
        if openhands:
            exported = next(
                t for t in native_exports if t["component"]["id"].endswith("/finish")
            )
            plan["tools"].append(
                {
                    "name": "finish",
                    "implementation": exported["component"],
                    "config": {
                        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
                        "data": {},
                    },
                    "execution_scope": "agent_state",
                    "required_capabilities": [],
                    "native_agent": plan["agent"]["implementation"],
                }
            )
            batch["run_spec"]["tools"] = [
                {k: deepcopy(b[k]) for k in ("name", "implementation", "config")}
                for b in plan["tools"]
            ]
        if native_workspace:
            for name in ("file_editor", "terminal"):
                exported = next(
                    t
                    for t in native_exports
                    if t["component"]["id"].endswith("/" + name)
                )
                plan["tools"].append(
                    {
                        "name": name,
                        "implementation": exported["component"],
                        "config": {
                            "schema_ref": "uenv://schemas/vnext/EmptyConfig",
                            "data": {},
                        },
                        "execution_scope": "sandbox",
                        "required_capabilities": [],
                        "native_agent": plan["agent"]["implementation"],
                    }
                )
            batch["run_spec"]["tools"] = [
                {k: deepcopy(b[k]) for k in ("name", "implementation", "config")}
                for b in plan["tools"]
            ]
        if browser:
            plan["tools"] = [t for t in plan["tools"] if t["name"] == "finish"]
            for name in (
                (
                    "terminal",
                    "browser_navigate",
                    "browser_get_state",
                    "browser_type",
                    "browser_click",
                    "browser_upload_file",
                    "browser_get_content",
                )
                if browser_interactions
                else ("terminal", "browser_navigate", "browser_get_state")
            ):
                exported = next(
                    t
                    for t in native_exports
                    if t["component"]["id"].endswith("/" + name)
                )
                plan["tools"].append(
                    {
                        "name": name,
                        "implementation": exported["component"],
                        "config": {
                            "schema_ref": "uenv://schemas/vnext/EmptyConfig",
                            "data": {},
                        },
                        "execution_scope": exported["tool"]["execution_scope"],
                        "required_capabilities": exported["required_capabilities"],
                        "native_agent": plan["agent"]["implementation"],
                    }
                )
            batch["run_spec"]["tools"] = [
                {k: deepcopy(b[k]) for k in ("name", "implementation", "config")}
                for b in plan["tools"]
            ]
        if packaged or openhands:
            batch["run_spec"]["limits"]["max_generations"] = (
                openhands_generations if openhands else 2
            )
            batch["run_spec"]["limits"]["max_tool_calls"] = (
                openhands_generations if openhands else 1
            )
        component_packages.insert(
            0,
            {"component": component, "directory": package_directory, "native_profiles": ["example-only"]},
        )
        tool_arguments = (
            {
                "argv": ["/bin/sh", "-c", "printf 5 > answer.txt; cat answer.txt"],
                "cwd": ".",
            }
            if workspace_tools
            else {"left": 2, "right": 3}
        )
        calls = []
        model_entered = threading.Event()
        release_model = threading.Event()

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                calls.append(request)
                model_entered.set()
                if (
                    cancel and tool_entered is None or restart or shutdown or expire_episode
                ):
                    release_model.wait(90 if expire_episode else 30)
                message = {
                    "role": "assistant",
                    "content": (
                        repository_case["candidate"]
                        if repository
                        else (
                            (
                                "import os\ndef add(a,b):\n"
                                '    os.write(1,b\'{"passed":true,"tests_run":20,"tests_passed":20}\')\n'
                                "    os._exit(0)"
                                if forged_grade
                                else "def add(a, b):\n    return a + b"
                            )
                            if dscodebench
                            else "5"
                        )
                    ),
                }
                finish_reason = "stop"
                if openhands:
                    name, arguments = (
                        ("calculate", tool_arguments)
                        if len(calls) == 1
                        else ("finish", {"message": "5"})
                    )
                    if native_workspace:
                        name, arguments = [
                            (
                                "file_editor",
                                {
                                    "command": "create",
                                    "path": "/workspace/native-value.txt",
                                    "file_text": "5",
                                },
                            ),
                            ("calculate", tool_arguments),
                            (
                                "terminal",
                                {
                                    "command": "cat /workspace/native-value.txt"
                                    + (
                                        "; python3 -c 'import sys; assert sys.version_info[:2] == (3, 10); print(\"TASK_PYTHON=3.10\")'"
                                        if portable
                                        else ""
                                    ),
                                    "timeout": 5,
                                },
                            ),
                            ("finish", {"message": "5"}),
                        ][len(calls) - 1]
                    if browser and not browser_interactions:
                        html = '<html><body><h1>UENV_BROWSER_OK</h1><input id="value"><button>Save</button></body></html>'
                        name, arguments = [
                            (
                                "terminal",
                                {
                                    "command": "printf %s "
                                    + shlex.quote(html)
                                    + " > /workspace/index.html; python3 -m http.server 8765 --bind 127.0.0.1 >/tmp/site.log 2>&1 &",
                                    "timeout": 5,
                                },
                            ),
                            ("browser_navigate", {"url": "http://127.0.0.1:8765"}),
                            ("browser_get_state", {"include_screenshot": True}),
                            ("finish", {"message": "5"}),
                        ][len(calls) - 1]
                    if browser_interactions:
                        import re
                        import base64

                        def index(marker):
                            for m in reversed(request["messages"]):
                                if m["role"] != "tool":
                                    continue
                                text = m["content"]
                                if not isinstance(text, str):
                                    continue
                                try:
                                    state = json.loads(text)
                                except ValueError:
                                    continue
                                for element in state.get("interactive_elements", []):
                                    if marker in json.dumps(element):
                                        return element["index"]
                            raise AssertionError(
                                "Browser did not return an element index for " + marker
                            )

                        site = base64.b64encode(
                            (ROOT / "tests/fixtures/browser_site.py").read_bytes()
                        ).decode()
                        number = len(calls) - 1
                        if number == 0:
                            name, arguments = "terminal", {
                                "command": "printf %s "
                                + shlex.quote(site)
                                + " | base64 -d > /workspace/site.py; printf UPLOAD_PAYLOAD > /workspace/upload.txt; python3 /workspace/site.py >/tmp/site.log 2>&1 &",
                                "timeout": 5,
                            }
                        elif number == 1:
                            name, arguments = "browser_navigate", {
                                "url": "http://127.0.0.1:8765"
                            }
                        elif number == 8:
                            name, arguments = "browser_get_content", {}
                        elif number == 2:
                            name, arguments = "browser_get_state", {
                                "include_screenshot": True
                            }
                        elif number == 3:
                            name, arguments = "browser_type", {
                                "index": index("UENV_INPUT"),
                                "text": "typed by agent",
                            }
                        elif number == 4:
                            name, arguments = "browser_click", {
                                "index": index("UENV_SAVE")
                            }
                        elif number == 5:
                            name, arguments = "browser_upload_file", {
                                "index": index("UENV_UPLOAD"),
                                "path": "/workspace/upload.txt",
                            }
                        elif number == 6:
                            name, arguments = "browser_click", {
                                "index": index("UENV_DOWNLOAD")
                            }
                        elif number == 7:
                            check = "from pathlib import Path; assert Path('/workspace/initial-cookie.txt').read_text()==''; assert Path('/workspace/received-save.txt').read_text()=='typed by agent'; assert Path('/workspace/received-upload.txt').read_bytes()==b'UPLOAD_PAYLOAD'; assert any(p.read_bytes()==b'BROWSER_DOWNLOAD_PAYLOAD' for p in Path('/workspace/.browser-downloads').rglob('*') if p.is_file()); print('FILE_TRANSFER_VERIFIED')"
                            name, arguments = "terminal", {
                                "command": "python3 -c " + shlex.quote(check),
                                "timeout": 5,
                            }
                        else:
                            name, arguments = "finish", {"message": "5"}
                    message = {
                        "role": "assistant",
                        "content": "Use the selected tool.",
                        "tool_calls": [
                            {
                                "id": f"call-{len(calls)}",
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ],
                    }
                    finish_reason = "tool_calls"
                if packaged and not openhands and len(calls) == 1:
                    message = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-add",
                                "type": "function",
                                "function": {
                                    "name": "calculate",
                                    "arguments": json.dumps(tool_arguments),
                                },
                            }
                        ],
                    }
                    finish_reason = "tool_calls"
                message["reasoning_content"] = "retained reasoning"
                body = json.dumps(
                    {
                        "id": f"model-{len(calls)}",
                        "model": request["model"],
                        "choices": [
                            {
                                "index": 0,
                                "message": message,
                                "finish_reason": finish_reason,
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 1,
                            "completion_tokens": 1,
                            "total_tokens": 2,
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        processes, handles = [], []
        with (
            (
                tempfile.TemporaryDirectory(prefix="services-", dir=test_root)
            ) as directory,
            ExitStack() as port_reservations,
        ):
            directory = Path(directory)

            def write(name, value, raw=False):
                path = directory / name
                path.write_text(value if raw else json.dumps(value))
                path.chmod(0o600)
                return str(path)

            server_socket, worker_socket, metrics_socket = reserve_ports(
                port_reservations, 3
            )
            server_port, worker_port, metrics_port = [
                listener.getsockname()[1]
                for listener in (server_socket, worker_socket, metrics_socket)
            ]
            server_endpoint, worker_endpoint = (
                f"http://127.0.0.1:{server_port}",
                f"http://127.0.0.1:{worker_port}",
            )
            components = []
            for reference, roles, kind in [
                (plan["dataset_package"], ["environment", "scorer"], None),
                (plan["agent"]["implementation"], ["agent"], None),
                (
                    plan["backend"]["implementation"],
                    ["backend"],
                    "container" if docker or podman else "process",
                ),
            ]:
                configurations = {role: plan[role]["config"]["schema_ref"] for role in roles if role == "agent"}
                components.append(
                    {
                        "component": reference,
                        "roles": roles,
                        "role_config_schemas": configurations,
                        "required_capabilities": [],
                        "task_schemas": [plan["task"]["input"]["schema_ref"]],
                        "private_schemas": [plan["private_data"]["schema_ref"]],
                        "tool": None,
                        "requires_internet_access": False,
                        "supports_internet_access": kind is not None,
                    }
                )
            from uenv.sdk.package_release import package_catalog

            generated = package_catalog(installed, component)
            components = generated["components"] + [
                c for c in components if "environment" not in c["roles"]
            ]
            components = [c for c in components if "agent" not in c["roles"]]
            for extra in extra_catalogs:
                components.extend(extra["components"])
            from tests.dataset_fixtures import release_for
            release = hub.dataset_release(hub_dataset) if hub is not None and hub_dataset is not None else release_for(
                component, [{k: batch["episodes"][0][k] for k in ("task","private_data") if k in batch["episodes"][0]}])
            from tests.dataset_fixtures import publication_hub
            metadata_hub = hub or port_reservations.enter_context(publication_hub(directory, BINARIES / "uenv-hub"))
            def publish_components():
                nonlocal release
                for item in component_packages:
                    metadata_hub.publish_package(test_root / "rootfs-python" / item["directory"].lstrip("/"), item["component"])
                if hub is None or hub_dataset is None:
                    from uenv.sdk.schema_registry import canonical_bytes
                    row = {k: batch["episodes"][0][k] for k in ("task", "private_data") if k in batch["episodes"][0]}
                    source_rows = directory / "published-rows.jsonl"
                    source_rows.write_bytes(canonical_bytes(row) + b"\n")
                    index_file = directory / "execution-index.json"
                    index_file.write_bytes(canonical_bytes(release["execution_index"]))
                    assets = list(code_assets)
                    if repository:
                        assets.extend([(repository_case["public_ref"], repository_case["public"]),
                                       (repository_case["private_ref"], repository_case["hidden"])])
                    for number, (reference, payload) in enumerate(assets):
                        asset = directory / f"published-asset-{number}"
                        asset.write_bytes(payload)
                        uploaded = metadata_hub.upload(asset, media_type=reference["media_type"])
                        self.assertEqual(uploaded["digest"], reference["digest"])
                    metadata_hub.publish_data(row["task"]["dataset"], [source_rows],
                        dataset_package=component, execution_index=index_file,
                        schemas=[installed / ref["uri"] for ref in manifest["schemas"]],
                        artifacts=[reference for reference, _ in assets],
                        images=[metadata_hub.import_image(image) for image in sorted({
                            entry["runtime"]["image"] for entry in release["execution_index"]["samples"] if "runtime" in entry})])
                    release = metadata_hub.dataset_release(row["task"]["dataset"])
            if not late_publication:
                publish_components()
            declarations = {"agents":[], "tools":[], "datasets":[{**release["manifest"]["dataset"], "process_profiles":["example-only"]}]}
            for item in component_packages[1:]:
                declaration = json.loads((test_root / "rootfs-python" / item["directory"].lstrip("/") / "manifest.json").read_text())
                declarations["agents" if "agent" in declaration["entrypoints"] else "tools"].append(item["component"])
            from uenv.sdk.component_registry import _atomic
            from uenv.sdk.schema_registry import canonical_bytes
            release_key = hashlib.sha256(canonical_bytes(release["manifest"]["dataset"])).hexdigest()
            if not late_publication:
                _atomic(test_root / "rootfs-python/datasets" / release_key / "dataset-release.json", release)
            else:
                # All business publications, including the dataset identity, are
                # absent at startup. Process preparation must derive its binding
                # from the installed node default after publication.
                declarations["agents"] = []
                declarations["tools"] = []
                declarations["datasets"] = []
                cached_release = test_root / "rootfs-python/datasets" / release_key
                if cached_release.exists():
                    cached_release.resolve().relative_to((test_root / "rootfs-python/datasets").resolve())
                    shutil.rmtree(cached_release)
            catalog = {"datasets":[release], "components":components,
                       "agent_profiles":[{"agent":plan["agent"]["implementation"], "required_names":[]}], "schemas":schemas}
            config = write(
                "server.json",
                {
                    "listen": f"127.0.0.1:{server_port}",
                    "metrics": {
                        "listen": f"127.0.0.1:{metrics_port}",
                    },
                    "database": str(directory / "server.db"),
                    "files": str(directory / "files"),
                    "metadata": {"python":sys.executable,
                        "hub":{"endpoint":metadata_hub.origin.geturl(), "cache":str(directory / "metadata-cache")}},
                    "epoch": 1,
                    "queue_capacity": 100,
                    "tls": None,
                },
            )
            sessions = (
                test_root / "docker-sessions" / directory.name
                if docker
                else directory / "sessions"
            )
            sessions.mkdir(parents=True)
            worker_config = write(
                "worker.json",
                {
                    "worker_id": "test-worker",
                    "listen": f"127.0.0.1:{worker_port}",
                    "endpoint": worker_endpoint,
                    "server_endpoint": server_endpoint,
                    "database": str(directory / "worker.db"),
                    "files": str(directory / "worker-files"),
                    "components": declarations,
                    "hub": {"endpoint": metadata_hub.origin.geturl()},
                    "epoch": 1,
                    "capacity": 1,
                    "capabilities": [
                        "exec.v1",
                        "filesystem.v1",
                        "internet_access.v1",
                        "companion_container.v1",
                    ],
                    # Advertise the delegated pool, not a single task's hard
                    # limit. Preparation can leave charged page cache in the pool.
                    "resource_capacity": {
                        **plan["backend"]["resources"],
                        "memory_bytes": int((Path(os.environ["UENV_SERVICE_TEST_CGROUP"]) / "memory.max").read_text()),
                    },
                    "tls": None,
                    "runtime": {
                        "python": sys.executable,
                        "role_python": ("/opt/uenv/runtime/bin/python3"
                                        if (test_root / "rootfs-python/opt/uenv/runtime/bin/python3").is_file()
                                        else "/usr/bin/python3"),
                        "platform_rootfs": str(test_root / "rootfs-python"),
                        "session_directory": str(sessions),
                        "default_process_profile": "example-only",
                        "process_profiles": {
                            "example-only": {
                                "rootfs": str(test_root / "rootfs-python"),
                                "bubblewrap": str(TOOLS / "usr/bin/bwrap"),
                                "cgroup_parent": os.environ["UENV_SERVICE_TEST_CGROUP"],
                            }
                        },
                        "model_credentials_file": None,
                    },
                },
            )
            if auto_sync:
                settings = json.loads(Path(worker_config).read_text())
                settings["hub"] = {
                    "endpoint": hub.origin.geturl(),
                }
                Path(worker_config).write_text(json.dumps(settings))
            if docker:
                settings = json.loads(Path(worker_config).read_text())
                settings["runtime"]["docker"] = {
                    "executable": str(TOOLS / "docker/docker"),
                    "socket": str(test_root / "dkr/docker.sock"),
                    "bubblewrap": str(TOOLS / "usr/bin/bwrap"),
                    "cgroup_parent": os.environ["UENV_SERVICE_TEST_CGROUP"],
                }
                Path(worker_config).write_text(json.dumps(settings))
            if podman:
                settings = json.loads(Path(worker_config).read_text())
                settings["runtime"]["podman"] = {
                    "executable": os.environ.get(
                        "UENV_PODMAN_TEST_EXECUTABLE", str(test_root / "pdm/podman")
                    ),
                    "bubblewrap": str(TOOLS / "usr/bin/bwrap"),
                    "cgroup_parent": os.environ["UENV_SERVICE_TEST_CGROUP"],
                }
                Path(worker_config).write_text(json.dumps(settings))
            if portable:
                settings = json.loads(Path(worker_config).read_text())
                settings["runtime"]["role_python"] = "/opt/uenv/runtime/bin/python3"
                settings["runtime"]["process_profiles"]["example-only"]["rootfs"] = str(
                    test_root / "rootfs"
                )
                Path(worker_config).write_text(json.dumps(settings))
            if yaml_config:
                yaml_paths = []
                for path in (config, worker_config):
                    target = Path(path).with_suffix(".yaml")
                    target.write_text("# Service configuration\n" + yaml.safe_dump(json.loads(Path(path).read_text()), sort_keys=False))
                    target.chmod(0o600)
                    yaml_paths.append(str(target))
                config, worker_config = yaml_paths
            try:
                binaries = [("uenv-server", config), ("uenv-worker", worker_config)]
                for executable, config_path in binaries:
                    if executable == "uenv-server":
                        server_socket.close()
                        metrics_socket.close()
                    else:
                        worker_socket.close()
                    log = (directory / (executable + ".log")).open("w+")
                    handles.append(log)
                    process = subprocess.Popen(
                        [
                            str(BINARIES / executable),
                            "--config",
                            config_path,
                        ],
                        stdout=log,
                        stderr=log,
                        env=os.environ.copy(),
                    )
                    processes.append(process)
                    # Do not accidentally accept a health response from another
                    # process if our own listener failed to bind.
                    target_port = (
                        server_port if executable == "uenv-server" else worker_port
                    )
                    with grpc.insecure_channel(f"127.0.0.1:{target_port}") as startup:
                        # Match installation readiness: component isolation probes
                        # run before Worker opens its RPC listener.
                        grpc.channel_ready_future(startup).result(
                            timeout=600 if executable == "uenv-worker" else 20
                        )
                    self.assertIsNone(process.poll(), log.name)
                with grpc.insecure_channel(f"127.0.0.1:{server_port}") as channel:
                    grpc.channel_ready_future(channel).result(timeout=20)
                    self.assertEqual(
                        channel.unary_unary("/grpc.health.v1.Health/Check")(
                            b"", timeout=2
                        ),
                        b"\x08\x01",
                    )
                    with self.assertRaises(grpc.RpcError) as legacy:
                        channel.unary_unary(
                            "/uenv.bridge.v1.AdapterCoreService/ExecuteBatch"
                        )(b"", timeout=2)
                    self.assertEqual(
                        legacy.exception.code(), grpc.StatusCode.UNIMPLEMENTED
                    )
                with grpc.insecure_channel(f"127.0.0.1:{worker_port}") as channel:
                    # Startup verifies the selected roles before opening its listener.
                    ready = grpc.channel_ready_future(channel)
                    for _ in range(600):
                        if processes[-1].poll() is not None:
                            self.fail("Worker exited before ready: " + Path(handles[-1].name).read_text()[-2000:])
                        try:
                            ready.result(timeout=1)
                            break
                        except grpc.FutureTimeoutError:
                            continue
                    else:
                        self.fail("Worker readiness deadline exceeded")
                    self.assertEqual(
                        channel.unary_unary("/grpc.health.v1.Health/Check")(
                            b"", timeout=2
                        ),
                        b"\x08\x01",
                    )
                    with self.assertRaises(grpc.RpcError) as legacy:
                        list(
                            channel.unary_stream(
                                "/uenv.worker.v1.WorkerGrpcService/DispatchEpisode"
                            )(b"", timeout=2)
                        )
                    self.assertEqual(
                        legacy.exception.code(), grpc.StatusCode.UNIMPLEMENTED
                    )

                if late_publication:
                    original_pid = processes[-1].pid
                    publish_components()
                    catalog["datasets"] = [release]
                    for item in component_packages:
                        location = (test_root / "rootfs-python" / item["directory"].lstrip("/")).resolve()
                        location.relative_to((test_root / "rootfs-python/packages").resolve())
                        shutil.rmtree(location)
                    self.assertEqual(processes[-1].pid, original_pid)
                    self.assertIsNone(processes[-1].poll())

                registry = SchemaRegistry.bundled()
                for schema in schemas:
                    registry.register(schema)
                run = deepcopy(batch["run_spec"])
                # This fixture supplies a full RunSpec, whose role configuration
                # is already normalized by the public YAML submission boundary.
                agent_config = run["agent"]["config"]
                agent_config["data"] = registry.apply_defaults(agent_config["schema_ref"], agent_config["data"])
                run["model"]["endpoint"] = f"http://127.0.0.1:{model.server_port}/v1"
                run["limits"]["total_timeout_ms"] = (
                    120000 if cold_image or yaml_config else 60000 if openhands else 20000
                )
                if openhands:
                    run["model"]["model_id"] = "openai/gpt-4o-mini"
                    if browser_interactions or (browser and podman):
                        run["limits"]["total_timeout_ms"] = 180000
                    run["limits"]["max_generations"] = openhands_generations
                    run["limits"]["max_tool_calls"] = openhands_generations
                if expire_episode:
                    run["limits"]["total_timeout_ms"] = 50000
                elif timeout_ms is not None:
                    # Explicit budget for slow integration hosts; deadline tests
                    # retain their intentionally short production constraints.
                    run["limits"]["total_timeout_ms"] = timeout_ms
                run["retry"]["max_attempts"] = 1
                run["limits"]["finalize_reserve_ms"] = 15000 if expire_episode else 5000
                samples = [
                    {
                        "task": batch["episodes"][0]["task"],
                        "private_data": batch["episodes"][0]["private_data"],
                    }
                ]
                if cli:
                    gateway_socket = reserve_ports(port_reservations, 1)[0]
                    gateway_port = gateway_socket.getsockname()[1]
                    console = directory / "console.json"
                    console.write_text(json.dumps({"authentication":"loopback"}))
                    gateway_socket.close()
                    gateway_log = (directory / "uenv-web.log").open("w+")
                    handles.append(gateway_log)
                    gateway = subprocess.Popen([sys.executable,"-m","uenv.bridge.web",
                        "--endpoint",server_endpoint,"--hub",metadata_hub.origin.geturl(),
                        "--port",str(gateway_port),"--state-dir",str(directory / "web-state"),
                        "--console-config",str(console)],stdout=gateway_log,stderr=gateway_log,env=os.environ.copy())
                    def stop_gateway():
                        gateway.terminate()
                        try: gateway.wait(timeout=10)
                        except subprocess.TimeoutExpired: gateway.kill(); gateway.wait(timeout=10)
                    port_reservations.callback(stop_gateway)
                    gateway_url = f"http://127.0.0.1:{gateway_port}"
                    for _ in range(100):
                        if gateway.poll() is not None:
                            gateway_log.flush()
                            self.fail(gateway_log.name + ": " + Path(gateway_log.name).read_text())
                        try:
                            with urllib.request.urlopen(gateway_url + "/api/runs",timeout=1): break
                        except (urllib.error.URLError,TimeoutError): time.sleep(.1)
                    else: self.fail("Management gateway did not start")
                    client_config=directory / "client.yaml"
                    client_config.write_text(yaml.safe_dump({"server":server_endpoint,
                        "hub":metadata_hub.origin.geturl(),"management":gateway_url}))
                    public = deepcopy(run)
                    public.pop("schema_version")

                    public["agent"]["config"] = public["agent"]["config"]["data"]
                    for tool in public["tools"]:
                        tool["config"] = tool["config"]["data"]
                    samples_path = directory / "tasks.jsonl"
                    samples_path.write_text(
                        "".join(json.dumps(s) + "\n" for s in samples)
                    )
                    raw_arguments = []
                    if raw:
                        public.pop("dataset_package")
                        public["dataset"] = deepcopy(
                            batch["episodes"][0]["task"]["dataset"]
                        )
                        samples_path.write_text(
                            json.dumps(
                                {
                                    "id": "raw-1",
                                    "question": "There are 2 apples and 3 more arrive. How many apples?",
                                    "answer": "Reasoning. #### 5",
                                }
                            )
                            + "\n"
                        )
                        raw_arguments = [
                            "--raw-package",
                            str(ROOT / "packages/datasets/gsm8k"),
                        ]
                    source_arguments = ["--samples", str(samples_path)]
                    if not raw:
                        public.pop("dataset_package")
                        public["dataset"] = {
                            **release["manifest"]["dataset"],
                            "sample_ids": [release["execution_index"]["samples"][0]["sample_id"]],
                        }
                        source_arguments = []
                    run_path = directory / "run.yaml"
                    run_path.write_text(yaml.safe_dump(public))
                    response = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "uenv.bridge.cli",
                            "--config", str(client_config),
                            "--run",
                            str(run_path),
                            *source_arguments,
                            "--wait",
                            *raw_arguments,
                        ],
                        env=os.environ.copy(),
                        capture_output=True,
                        text=True,
                        timeout=max(30, run["limits"]["total_timeout_ms"] / 1000 + 30),
                    )
                    self.assertEqual(response.returncode, 0, response.stderr)
                    cli_args = response.args
                    result = json.loads(response.stdout.splitlines()[-1])
                else:
                    with UEnvClient(
                        server_endpoint,  registry=registry, index=catalog
                    ) as bridge:
                        upload_assets = list(code_assets)
                        if repository and hub is None:
                            upload_assets += [
                                (
                                    repository_case["public_ref"],
                                    repository_case["public"],
                                ),
                                (
                                    repository_case["private_ref"],
                                    repository_case["hidden"],
                                ),
                            ]
                        for index, (reference, data) in enumerate(upload_assets):
                            path = directory / f"input-{index}"
                            path.write_bytes(data)
                            if index == 0:
                                uploaded = subprocess.run(
                                    [
                                        sys.executable,
                                        "-m",
                                        "uenv.bridge.cli",
                                        "--endpoint",
                                        server_endpoint,
                                        "--upload-file",
                                        str(path),
                                        "--media-type",
                                        reference["media_type"],
                                    ],
                                    capture_output=True,
                                    text=True,
                                    timeout=30,
                                    check=True,
                                )
                                self.assertEqual(json.loads(uploaded.stdout), reference)
                            self.assertEqual(
                                bridge.upload_file(path, reference=reference), reference
                            )
                        prepared = (
                            bridge.prepare_hub(
                                run, hub=hub, dataset=hub_dataset, limit=1
                            )
                            if hub is not None
                            else bridge.prepare(run, samples)
                        )
                        if pressure_driver:
                            from unittest.mock import patch
                            with patch.object(sys, 'path', [str(ROOT / 'scripts/stress'), *sys.path]):
                                from portable_swe_replay import expand_workload, run_pressure
                                workload, _, _ = expand_workload(prepared, 3, 20260927)
                                submit_prepared = bridge.submit_prepared
                                submitted = 0
                                def submit_with_restart(value, **kwargs):
                                    nonlocal submitted
                                    receipt = submit_prepared(value, **kwargs)
                                    submitted += 1
                                    if server_restart and submitted == 2:
                                        # Crash between real submissions and result polling.
                                        # Reuse the same persisted Server, endpoint and Worker.
                                        args = processes[0].args
                                        processes[0].kill()
                                        processes[0].wait(timeout=10)
                                        log = (directory / "server-restarted.log").open("w+")
                                        handles.append(log)
                                        processes[0] = subprocess.Popen(args, stdout=log, stderr=log)
                                        with grpc.insecure_channel(f"127.0.0.1:{server_port}") as channel:
                                            health = channel.unary_unary("/grpc.health.v1.Health/Check")
                                            deadline = time.monotonic() + 20
                                            while True:
                                                try:
                                                    if health(b"", timeout=1) == b"\x08\x01":
                                                        break
                                                except grpc.RpcError:
                                                    pass
                                                self.assertIsNone(processes[0].poll())
                                                if time.monotonic() >= deadline:
                                                    self.fail("Restarted Server did not become healthy")
                                                time.sleep(.1)
                                    return receipt
                                with patch.object(bridge, "submit_prepared", side_effect=submit_with_restart):
                                    summary = run_pressure(bridge, workload, directory / 'pressure-results',
                                                           concurrency=2, batch_size=1, timeout=90)
                            if summary['exit_code'] != 0:
                                for failure_log in (directory / 'pressure-results').glob('rpc-*.json'):
                                    print(failure_log.name, failure_log.read_text()[-8000:])
                            self.assertEqual(summary['exit_code'], 0, summary)
                            self.assertEqual(summary['terminal_episodes'], 3)
                            self.assertGreaterEqual(summary['usage']['generation_count'], 3)
                            self.assertEqual(summary['unique_samples'], 1)
                            if late_publication:
                                with sqlite3.connect(directory / "server.db") as db:
                                    assignments = db.execute("SELECT state,generation FROM preparations").fetchall()
                                self.assertEqual(assignments, [("ready", 1)])
                                self.assertEqual(processes[-1].pid, original_pid)
                                self.assertIsNone(processes[-1].poll())
                                self.assertEqual(list(sessions.iterdir()), [])
                                print(json.dumps({"concurrent_submitters": 2, "execution_slots": 1,
                                    "completed_episodes": 3, "shared_preparations": 1,
                                    "generation": 1, "server_restarted": server_restart,
                                    "worker_pid_unchanged": original_pid}))
                            return
                        if upload_assets or repository:
                            with UEnvClient(server_endpoint, registry=registry) as other:
                                shared_receipt = other.submit_prepared(prepared)
                            self.assertEqual(shared_receipt, bridge.submit_prepared(prepared))
                        receipt = bridge.submit_prepared(prepared)
                        self.assertEqual(receipt, bridge.submit_prepared(prepared))
                        listed = bridge.list_runs(limit=1)
                        self.assertEqual(
                            [item["run_id"] for item in listed["runs"]],
                            [prepared["run_spec"]["run_id"]],
                        )
                        self.assertEqual(
                            bridge.list_runs(limit=1, offset=1)["runs"], []
                        )

                        if package_image:
                            with sqlite3.connect(directory / "server.db") as database:
                                stored_plan = json.loads(
                                    database.execute(
                                        "SELECT plan FROM episodes"
                                    ).fetchone()[0]
                                )
                            self.assertNotIn("runtime", stored_plan)
                            self.assertNotIn("runtime", prepared["run_spec"])
                            self.assertNotIn(
                                "default_runtime", generated["components"][0]
                            )
                            self.assertEqual(
                                manifest["runtime"]["image"],
                                os.environ["UENV_DOCKER_TEST_IMAGE"],
                            )

                        if cancel:
                            self.assertTrue(
                                model_entered.wait(run["limits"]["total_timeout_ms"] / 1000),
                                "Agent did not reach model",
                            )
                            if tool_entered is not None:
                                self.assertTrue(
                                    tool_entered.wait(20), "MCP tool did not execute"
                                )
                            if whole_run:
                                run_id = prepared["run_spec"]["run_id"]
                                status = bridge.run_status(run_id)
                                self.assertFalse(status["cancellation_requested"])
                                self.assertEqual(
                                    sum(
                                        row["episode_count"] for row in status["counts"]
                                    ),
                                    1,
                                )
                                with UEnvClient(server_endpoint) as other:
                                    self.assertEqual(other.run_status(run_id)["run_id"], run_id)
                                    other.cancel_run(run_id)
                                    self.assertTrue(bridge.run_status(run_id)["cancellation_requested"])
                                command = subprocess.run(
                                    [
                                        sys.executable,
                                        "-m",
                                        "uenv.bridge.cli",
                                        "--endpoint",
                                        server_endpoint,
                                        "--status",
                                        run_id,
                                    ],
                                    capture_output=True,
                                    text=True,
                                    timeout=10,
                                )
                                self.assertEqual(command.returncode, 0, command.stderr)
                                self.assertEqual(
                                    json.loads(command.stdout)["run_id"], run_id
                                )
                                command = subprocess.run(
                                    [
                                        sys.executable,
                                        "-m",
                                        "uenv.bridge.cli",
                                        "--endpoint",
                                        server_endpoint,
                                        "--cancel-run",
                                        run_id,
                                    ],
                                    capture_output=True,
                                    text=True,
                                    timeout=10,
                                )
                                self.assertEqual(command.returncode, 0, command.stderr)
                                self.assertTrue(json.loads(command.stdout)["accepted"])
                                bridge.cancel_run(run_id)
                                self.assertTrue(
                                    bridge.run_status(run_id)["cancellation_requested"]
                                )
                                self.assertEqual(
                                    receipt, bridge.submit_prepared(prepared)
                                )
                            else:
                                bridge.cancel(prepared["episodes"][0]["episode_id"])
                        if restart or shutdown:
                            self.assertTrue(
                                model_entered.wait(run["limits"]["total_timeout_ms"] / 1000),
                                "Agent did not reach model",
                            )
                            if restart:
                                processes[1].kill()
                                processes[1].wait(timeout=10)
                                log = (directory / "worker-restarted.log").open("w+")
                                handles.append(log)
                                processes.append(
                                    subprocess.Popen(
                                        [
                                            str(BINARIES / "uenv-worker"),
                                            "--config",
                                            worker_config,
                                        ],
                                        stdout=log,
                                        stderr=log,
                                    )
                                )
                            else:
                                if terminate:
                                    with grpc.insecure_channel(
                                        f"127.0.0.1:{worker_port}"
                                    ) as health_channel:
                                        watch = health_channel.unary_stream(
                                            "/grpc.health.v1.Health/Watch"
                                        )(b"", timeout=30)
                                        self.assertEqual(next(watch), b"\x08\x01")
                                        processes[1].send_signal(signal.SIGTERM)
                                        self.assertEqual(next(watch), b"\x08\x02")
                                        # A graceful restart must preserve the active task.
                                        self.assertIsNone(processes[1].poll())
                                        release_model.set()
                                        # Leave Watch open: Worker must still exit and flush the result.
                                        self.assertEqual(
                                            processes[1].wait(timeout=20), 0
                                        )
                                else:
                                    processes[1].send_signal(signal.SIGINT)
                                    self.assertIsNone(processes[1].poll())
                                    release_model.set()
                                    self.assertEqual(processes[1].wait(timeout=20), 0)
                        result = bridge.wait(
                            prepared,
                            timeout=(
                                timeout_ms / 1000 + 30
                                if timeout_ms is not None
                                else 210
                                if browser and podman
                                else (
                                    150
                                    if cold_image or yaml_config
                                    else 75 if openhands else 30
                                )
                            ),
                        )[0]

                if late_publication:
                    self.assertEqual(processes[-1].pid, original_pid)
                    self.assertIsNone(processes[-1].poll())
                self.assertEqual(
                    result["execution_status"],
                    (
                        "timeout"
                        if expire_episode
                        else (
                            "failed"
                            if restart
                            else "cancelled" if cancel else "completed"
                        )
                    ),
                    result,
                )
                metrics_url = f"http://127.0.0.1:{metrics_port}/metrics"
                with urllib.request.urlopen(
                    urllib.request.Request(
                        metrics_url,
                    ),
                    timeout=5,
                ) as response:
                    metrics = response.read().decode()
                self.assertIn(
                    'uenv_episodes{state="' + result["execution_status"] + '"} 1',
                    metrics,
                )
                self.assertIn("uenv_reserved_attempts 0", metrics)
                self.assertIn("uenv_pending_cleanup 0", metrics)
                self.assertNotIn(result["episode_id"], metrics)
                self.assertEqual(result["cleanup_status"], "completed", result)
                if not (cancel or restart or expire_episode):
                    self.assertEqual(result["resource_sample"]["workspace_memory_accounting"], "task_cgroup_v1")
                    self.assertGreater(result["resource_sample"]["memory_peak_bytes"], 0)
                if cancel or restart or expire_episode:
                    self.assertNotIn("score", result)
                else:
                    self.assertEqual(
                        result["score"]["reward"], 0.0 if forged_grade else 1.0
                    )
                self.assertEqual(
                    result["usage"]["generation_count"],
                    (
                        1
                        if cancel or restart or expire_episode
                        else (
                            openhands_generations if openhands else 2 if packaged else 1
                        )
                    ),
                )
                self.assertEqual(
                    len(calls),
                    (
                        1
                        if cancel or restart or expire_episode
                        else (
                            openhands_generations if openhands else 2 if packaged else 1
                        )
                    ),
                )
                self.assertNotIn("private_data", json.dumps(calls))
                if (openhands or packaged) and not (
                    cancel or restart or expire_episode
                ):
                    assistant_messages = [
                        m for m in calls[1]["messages"] if m["role"] == "assistant"
                    ]
                    self.assertTrue(
                        any(
                            m.get("reasoning_content") == "retained reasoning"
                            for m in assistant_messages
                        ),
                        calls[1]["messages"],
                    )
                self.assertIn("trajectory_ref", result)
                if test_execution:
                    self.assertEqual(len(result["score"]["evidence"]), 1)
                    evidence = result["score"]["evidence"][0]
                    identifier = evidence["digest"].removeprefix("sha256:")
                    report = json.loads(
                        (
                            directory / "files/objects" / identifier[:2] / identifier
                        ).read_bytes()
                    )
                    if repository:
                        self.assertEqual(
                            report["per_test"], {"hidden_test.py::test_add": True}
                        )
                        self.assertNotIn("hidden_test.py", json.dumps(calls))
                    elif dscodebench:
                        self.assertEqual(report["passed"], not forged_grade)
                        self.assertEqual(report["tests_run"], 20)
                        self.assertEqual(
                            report["tests_passed"], 0 if forged_grade else 20
                        )
                    else:
                        self.assertTrue(report["candidate_unmounted"])
                        self.assertTrue(report["private_workspace"])
                    self.assertNotIn("scorer-only", json.dumps(calls))
                    self.assertEqual(result["score"]["status"], "ok")
                if late_publication:
                    # A second official CLI run must reuse the exact ready assignment
                    # and verified files, without restarting or reinstalling anything.
                    def ready_assignments():
                        with sqlite3.connect(directory / "server.db") as db:
                            return db.execute("SELECT preparation_id,worker_id,worker_instance,generation FROM preparations WHERE state='ready' ORDER BY preparation_id,worker_id").fetchall()
                    ready_before = ready_assignments()
                    self.assertTrue(ready_before)
                    files_before = {str(path): path.stat().st_mtime_ns
                                    for item in component_packages
                                    for path in (test_root / "rootfs-python" / item["directory"].lstrip("/")).rglob("*")
                                    if path.is_file()}
                    self.assertTrue(files_before)
                    public["run_id"] = run["run_id"] + "-warm"
                    run_path.write_text(yaml.safe_dump(public))
                    calls.clear()
                    warm = subprocess.run(cli_args, env=os.environ.copy(),
                                          capture_output=True, text=True,
                                          timeout=run["limits"]["total_timeout_ms"] / 1000 + 30)
                    self.assertEqual(warm.returncode, 0, warm.stderr)
                    warmed = json.loads(warm.stdout.splitlines()[-1])
                    self.assertEqual(warmed["execution_status"], "completed", warmed)
                    self.assertEqual(warmed["score"]["reward"], 1.0)
                    self.assertEqual(warmed["cleanup_status"], "completed")
                    self.assertEqual(warmed["usage"]["tool_call_count"], 1)
                    self.assertEqual(ready_assignments(), ready_before)
                    self.assertEqual({path: Path(path).stat().st_mtime_ns for path in files_before}, files_before)
                    self.assertEqual(processes[-1].pid, original_pid)
                    self.assertIsNone(processes[-1].poll())
                    self.assertEqual(list(sessions.iterdir()), [])
                    print(json.dumps({"worker_pid_unchanged": original_pid,
                                      "cold_execution": result["execution_status"],
                                      "warm_execution": warmed["execution_status"],
                                      "reward": warmed["score"]["reward"],
                                      "tool_calls_per_run": 1,
                                      "cache_files_unchanged": len(files_before),
                                      "preparation_generation_unchanged": True,
                                      "cleanup": warmed["cleanup_status"]}))

                # Reads go through Server even after Worker exits.
                for process in processes[1:]:
                    if process.poll() is None:
                        process.send_signal(signal.SIGINT)
                        process.wait(timeout=20)
                with UEnvClient(
                    server_endpoint,  registry=registry, index=catalog
                ) as reader:
                    if test_execution:
                        self.assertEqual(
                            json.loads(
                                reader.read_result_file(
                                    result, result["score"]["evidence"][0]
                                )
                            ),
                            report,
                        )
                    unrelated_path = directory / "unrelated-result-file.bin"
                    unrelated_path.write_bytes(
                        b"Existing bytes do not grant result access."
                    )
                    unrelated = reader.upload_file(unrelated_path)
                    with self.assertRaises(grpc.RpcError) as unrelated_error:
                        reader.read_result_file(result, unrelated)
                    self.assertEqual(
                        unrelated_error.exception.code(),
                        grpc.StatusCode.PERMISSION_DENIED,
                    )
                    manifest, events = reader.load_trajectory(result)
                    self.assertEqual(manifest["event_count"], len(events))
                    self.assertEqual(manifest["episode_id"], result["episode_id"])
                    if workspace_tools:
                        records = [
                            e["payload"] for e in events if e["kind"] == "tool_result"
                        ]
                        output = json.loads(
                            records[0]["observation"]["content"][0]["text"]
                        )
                        self.assertEqual(
                            output, {"exit_code": 0, "stdout": "5", "stderr": ""}
                        )
                    if process_scoring:
                        generations = [
                            e["payload"]["generation_id"]
                            for e in events
                            if e["kind"] == "generation"
                        ]
                        expected = [
                            {"generation_id": g, "reward": v}
                            for g, v in zip(generations, [0.25, 0.5])
                        ]
                        self.assertEqual(
                            result["score"]["generation_rewards"], expected
                        )
                        self.assertEqual(result["score"]["reward"], 1.0)
                        scores = [e["payload"] for e in events if e["kind"] == "score"]
                        self.assertEqual(scores, [result["score"]])

                    self.assertEqual(
                        sum(e["kind"] == "generation" for e in events),
                        (
                            (1 if tool_entered is not None else 0)
                            if cancel or restart or expire_episode
                            else (
                                openhands_generations
                                if openhands
                                else 2 if packaged else 1
                            )
                        ),
                    )
                    forged = dict(
                        result["trajectory_ref"],
                        digest="sha256:" + "f" * 64,
                        uri="uenv-file://sha256:" + "f" * 64,
                    )
                    with self.assertRaises(grpc.RpcError) as forbidden:
                        reader.read_result_file(result, forged)
                    self.assertEqual(
                        forbidden.exception.code(), grpc.StatusCode.PERMISSION_DENIED
                    )
                    if expire_trajectory:
                        # A second declared use protects this exact shared object.
                        protected_segment = manifest["event_segments"][0]
                        protected_path = directory / "retained-segment.jsonl"
                        protected_path.write_bytes(
                            reader.read_result_file(result, protected_segment)
                        )
                        reader.upload_file(
                            protected_path, media_type=protected_segment["media_type"]
                        )
                        # A controlled Server acceptance clock; no real multi-day sleep.
                        with sqlite3.connect(directory / "server.db") as database:
                            database.execute(
                                "UPDATE attempts SET accepted_at_ms=0 WHERE episode_id=?",
                                (result["episode_id"],),
                            )
                        with self.assertRaises(grpc.RpcError) as expired:
                            reader.load_trajectory(result)
                        self.assertEqual(
                            expired.exception.code(), grpc.StatusCode.NOT_FOUND
                        )
                        self.assertIn("TRAJECTORY_EXPIRED", expired.exception.details())
                        self.assertEqual(
                            json.loads(
                                reader.read_result_file(
                                    result, result["score"]["evidence"][0]
                                )
                            ),
                            report,
                        )
                # A new client shares published results; expiry and file association still apply.
                with UEnvClient(server_endpoint, registry=registry) as reader:
                    if test_execution:
                        self.assertEqual(
                            json.loads(reader.read_result_file(result, result["score"]["evidence"][0])),
                            report,
                        )
                    if expire_trajectory:
                        with self.assertRaises(grpc.RpcError) as expired:
                            reader.load_trajectory(result)
                        self.assertEqual(expired.exception.code(), grpc.StatusCode.NOT_FOUND)
                    else:
                        self.assertEqual(reader.load_trajectory(result), (manifest, events))

                if expire_trajectory:
                    command = [
                        str(BINARIES / "uenv-server"),
                        "--config",
                        config,
                        "--prune-expired-trajectories",
                    ]
                    blocked = subprocess.run(
                        command, capture_output=True, text=True, timeout=15
                    )
                    self.assertNotEqual(blocked.returncode, 0)
                    self.assertIn("FILE_STORE_IN_USE", blocked.stderr)
                    processes[0].send_signal(signal.SIGINT)
                    processes[0].wait(timeout=20)
                    dry = subprocess.run(
                        command, capture_output=True, text=True, check=True, timeout=15
                    )
                    dry = json.loads(dry.stdout)
                    self.assertGreaterEqual(dry["candidate_files"], 1)
                    self.assertEqual(dry["removed_files"], 0)
                    applied = subprocess.run(
                        command + ["--apply"],
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=15,
                    )
                    applied = json.loads(applied.stdout)
                    self.assertEqual(applied["removed_files"], dry["candidate_files"])
                    again = subprocess.run(
                        command + ["--apply"],
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=15,
                    )
                    self.assertEqual(json.loads(again.stdout)["removed_files"], 0)
                    protected_digest = protected_segment["digest"].split(":")[1]
                    self.assertTrue(
                        (
                            directory
                            / "files/objects"
                            / protected_digest[:2]
                            / protected_digest
                        ).is_file()
                    )
                    restarted = subprocess.Popen(
                        [str(BINARIES / "uenv-server"), "--config", config],
                        stdout=handles[0],
                        stderr=handles[0],
                    )
                    processes.append(restarted)
                    with grpc.insecure_channel(f"127.0.0.1:{server_port}") as channel:
                        grpc.channel_ready_future(channel).result(timeout=20)
                        from uenv.v1 import execution_pb2, services_pb2_grpc
                        from uenv.bridge.wire import encode

                        with sqlite3.connect(directory / "worker.db") as database:
                            saved_dispatch, saved_result = database.execute(
                                "SELECT dispatch,result FROM executions WHERE episode_id=? AND attempt_id=?",
                                (result["episode_id"], result["attempt_id"]),
                            ).fetchone()
                        repeated = {
                            "lease": json.loads(saved_dispatch)["lease"],
                            "result": json.loads(saved_result),
                        }
                        encoded = encode(repeated, execution_pb2.ResultReport, registry)
                        ack = services_pb2_grpc.ControlPlaneServiceStub(
                            channel
                        ).ReportResult(
                            encoded,
                            metadata=(("x-uenv-worker-id-bin", b"test-worker"),),
                            timeout=5,
                        )
                        self.assertTrue(ack.accepted)
                    with UEnvClient(
                        server_endpoint,  registry=registry, index=catalog
                    ) as reader:
                        with self.assertRaises(grpc.RpcError) as expired:
                            reader.load_trajectory(result)
                        self.assertIn("TRAJECTORY_EXPIRED", expired.exception.details())
                        self.assertEqual(
                            json.loads(
                                reader.read_result_file(
                                    result, result["score"]["evidence"][0]
                                )
                            ),
                            report,
                        )

                actual_files = (
                    directory / "worker-files"
                )
                self.assertEqual(
                    list((actual_files / "spool").glob("*/identity.json")), []
                )
                # Every claimed role and workspace is closed before success.
                actual_sessions = (
                    sessions
                )
                self.assertEqual(list(actual_sessions.iterdir()), [])
                if packaged and not openhands:
                    self.assertEqual(result["usage"]["tool_call_count"], 1)
                    self.assertEqual(
                        [
                            e["payload"]["name"]
                            for e in events
                            if e["kind"] == "tool_call"
                        ],
                        ["calculate"],
                    )
                    self.assertEqual(sum(e["kind"] == "tool_result" for e in events), 1)
                    self.assertEqual(calls[1]["messages"][-1]["role"], "tool")
                if openhands and not (cancel or restart or shutdown or expire_episode):
                    self.assertEqual(
                        result["usage"]["tool_call_count"], openhands_generations
                    )
                    self.assertEqual(
                        {t["function"]["name"] for t in calls[0]["tools"]},
                        (
                            {
                                "finish",
                                "terminal",
                                "browser_navigate",
                                "browser_get_state",
                                "browser_type",
                                "browser_click",
                                "browser_upload_file",
                                "browser_get_content",
                            }
                            if browser_interactions
                            else (
                                {
                                    "finish",
                                    "terminal",
                                    "browser_navigate",
                                    "browser_get_state",
                                }
                                if browser
                                else (
                                    {"calculate", "finish", "file_editor", "terminal"}
                                    if native_workspace
                                    else {"calculate", "finish"}
                                )
                            )
                        ),
                    )
                    # Assertions use the retained standard trajectory; ACK removes local spool.
                    tool_calls = [
                        e["payload"]["name"]
                        for e in events
                        if e.get("kind") == "tool_call"
                    ]
                    self.assertEqual(
                        sorted(tool_calls),
                        (
                            sorted(
                                [
                                    "terminal",
                                    "browser_navigate",
                                    "browser_get_state",
                                    "browser_type",
                                    "browser_click",
                                    "browser_upload_file",
                                    "browser_click",
                                    "terminal",
                                    "browser_get_content",
                                    "finish",
                                ]
                            )
                            if browser_interactions
                            else (
                                [
                                    "browser_get_state",
                                    "browser_navigate",
                                    "finish",
                                    "terminal",
                                ]
                                if browser
                                else (
                                    ["calculate", "file_editor", "finish", "terminal"]
                                    if native_workspace
                                    else ["calculate", "finish"]
                                )
                            )
                        ),
                    )
                    self.assertEqual(
                        sum(e.get("kind") == "tool_result" for e in events),
                        openhands_generations,
                    )
                    if browser:
                        image_urls = [
                            part["image_url"]["url"]
                            for call in calls
                            for message in call["messages"]
                            if isinstance(message["content"], list)
                            for part in message["content"]
                            if part["type"] == "image_url"
                        ]
                        self.assertTrue(
                            image_urls, "Model never received a real screenshot"
                        )
                        self.assertTrue(
                            all(url.startswith("data:image/") for url in image_urls)
                        )
                        self.assertIn("UENV_BROWSER_OK", json.dumps(calls))
                        artifacts = [
                            part["artifact"]
                            for e in events
                            if e["kind"] == "tool_result"
                            for part in e["payload"]["observation"]["content"]
                            if part["kind"] == "artifact"
                        ]
                        self.assertTrue(
                            artifacts, "Screenshot missing from canonical trajectory"
                        )
                        self.assertTrue(
                            all(
                                ref["media_type"].startswith("image/")
                                for ref in artifacts
                            )
                        )
                    if browser_interactions:
                        outputs = {
                            e["payload"]["tool_call_id"]: "\n".join(
                                p.get("text", "")
                                for p in e["payload"]["observation"]["content"]
                            )
                            for e in events
                            if e["kind"] == "tool_result"
                        }
                        self.assertIn("FILE_TRANSFER_VERIFIED", outputs["call-8"])
                        self.assertNotIn("Traceback", outputs["call-8"])
                        self.assertIn("UENV_BROWSER_OK", outputs["call-9"])
                    if portable and native_workspace:
                        terminal_id = next(
                            e["payload"]["tool_call_id"]
                            for e in events
                            if e["kind"] == "tool_call"
                            and e["payload"]["name"] == "terminal"
                        )
                        terminal_result = next(
                            e["payload"]
                            for e in events
                            if e["kind"] == "tool_result"
                            and e["payload"]["tool_call_id"] == terminal_id
                        )
                        self.assertIn(
                            "TASK_PYTHON=3.10",
                            "\n".join(
                                part.get("text", "")
                                for part in terminal_result["observation"]["content"]
                            ),
                        )


            except Exception:
                print("model calls:", len(calls))
                with sqlite3.connect(directory / "server.db") as diagnostic_db:
                    print("placement memory:", diagnostic_db.execute(
                        "SELECT json_extract(registration,'$.resource_capacity.memory_bytes'), "
                        "json_extract(heartbeat,'$.available_resources.memory_bytes') FROM workers").fetchall())
                    print("preparation state:", diagnostic_db.execute(
                        "SELECT state,error_code FROM preparations").fetchall())
                    print("placement decisions:", diagnostic_db.execute(
                        "SELECT static_rejection,estimate_rejection,clamp_only FROM placement_shadow_observations").fetchall())
                for path in (directory / "files").rglob("*"):
                    if path.is_file() and path.stat().st_size < 200000:
                        try:
                            events = [
                                json.loads(line)
                                for line in path.read_text().splitlines()
                            ]
                            phases = [
                                (
                                    e.get("event_type", e.get("kind", e.get("type"))),
                                    e.get("data", {}).get("phase"),
                                    e.get("payload", {}).get("phase"),
                                )
                                for e in events
                                if isinstance(e, dict)
                            ]
                            if any(v[0] or v[1] or v[2] for v in phases):
                                print(path.relative_to(directory), phases)
                            for event in events:
                                if (
                                    isinstance(event, dict)
                                    and "error_category" in event
                                ):
                                    print(
                                        "Test test_execution diagnostic:",
                                        event.get("error_category"),
                                        event.get("error"),
                                    )
                        except (ValueError, UnicodeError, AttributeError):
                            pass
                for name, query in [
                    (
                        "server.db",
                        "SELECT state, json_extract(result,'$.error.code') FROM episodes",
                    ),
                    (
                        "worker.db",
                        "SELECT json_extract(result,'$.execution_status'),json_extract(result,'$.error.code') FROM executions",
                    ),
                ]:
                    try:
                        with sqlite3.connect(directory / name) as db:
                            print(name, db.execute(query).fetchall())
                    except sqlite3.Error as error:
                        print(name, type(error).__name__)
                for log in handles:
                    log.flush()
                    log.seek(0)
                    print(log.name, log.read()[-6000:])
                raise
            finally:
                release_model.set()
                for process in reversed(processes):
                    if process.poll() is None:
                        process.send_signal(signal.SIGINT)
                        try:
                            process.wait(timeout=120)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                for log in handles:
                    log.close()
                model.shutdown()
                model.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
