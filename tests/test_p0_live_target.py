"""P0: every live entrypoint must resolve and re-verify one LiveTarget."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from mcp_hcl.cli_session import response_interleaved
from mcp_hcl.console import ConsoleError, HclConsole, endpoint, telnet_endpoint
from mcp_hcl.deployment import Deployment
from mcp_hcl.live_target import TargetGuard, TargetResolver, target_summary
from mcp_hcl.runtime_binding import select_bridge_record


class FakeRuntime:
    """Minimal runtime observations; no VirtualBox or HCL process is touched."""

    def __init__(self):
        self.vm_uuid = str(uuid4())
        self.disk_uuid = uuid4().hex
        self.listener_pid = 4321
        self.listener_start = "2026-01-01T00:00:00+00:00"
        self.external_client_count = 0
        self.changes = {}
        self.calls = []

    def resolve(self, document, binding, topology, *, verify_listener=False):
        self.calls.append(("resolve", topology, binding["device_id"]))
        if topology != "lab":
            raise ConsoleError(
                "Declared topology does not match the staged VM",
                code="target_topology_mismatch",
                detail={"command_outcome": "not_sent"},
            )
        device_id = int(binding["device_id"])
        return {
            "vm_uuid": self.vm_uuid,
            "vm_name": f"lab-device{device_id}",
            "configuration_disk": str(Path(document.directory) / "config.vdi"),
            "configuration_disk_uuid": self.disk_uuid,
            "owner_sid": "S-1-5-21-1",
            "windows_session": 1,
            "listener_pid": self.listener_pid,
            "listener_start_time": self.listener_start,
            "listener_port": 30000 + device_id,
            "endpoint": telnet_endpoint(topology, device_id),
            "pipe": endpoint(topology, device_id),
            "external_client_count": self.external_client_count,
            "verified_scope": "synthetic_runtime_identity_only",
        }

    def verify_pipe(self, channel, target):
        return {
            **target,
            **self.changes,
            "console_server_pid": target.get("listener_pid"),
            "verified_scope": "synthetic_runtime_identity_only",
        }


class BridgeRecordTests(unittest.TestCase):
    """Port reuse and stale bridge logs are never accepted as this listener."""

    pipe = r"\\.\pipe\HCL_A"

    def record(self, pipe, mtime):
        return {
            "pipe": pipe,
            "port": 30001,
            "log": "HCL.log",
            "log_mtime": mtime,
            "offset": 1,
            "line_sha256": "x",
        }

    def test_port_reuse_to_a_newer_device_pipe_is_refused(self):
        records = [self.record(self.pipe, 100.0), self.record(r"\\.\pipe\HCL_B", 200.0)]
        with self.assertRaises(ConsoleError) as raised:
            select_bridge_record(records, self.pipe)
        self.assertEqual(raised.exception.code, "runtime_binding_unverified")

    def test_a_bridge_log_older_than_the_listener_is_refused(self):
        start = datetime.fromtimestamp(200, timezone.utc).isoformat()
        with self.assertRaises(ConsoleError):
            select_bridge_record([self.record(self.pipe, 100.0)], self.pipe, start)

    def test_current_listener_log_is_accepted(self):
        start = datetime.fromtimestamp(100, timezone.utc).isoformat()
        selected = select_bridge_record([self.record(self.pipe, 150.0)], self.pipe, start)
        self.assertEqual(selected["pipe"], self.pipe)

    def test_missing_log_record_is_reported_as_unknown_not_exclusive(self):
        self.assertIsNone(select_bridge_record([], self.pipe))

def staged_project(root: Path):
    root = root / "staged"
    directory = root / "lab"
    artifacts = directory / "MCPArtifacts"
    artifacts.mkdir(parents=True)
    net = directory / "lab.net"
    net.write_text("{}", encoding="utf-8")
    (artifacts / "bindings.json").write_text(
        json.dumps(
            {
                "devices": [
                    {
                        "plan_id": "r1",
                        "name": "R1",
                        "model": "MSR36-20",
                        "device_id": 1,
                        "template_device": "MSR36-20",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (artifacts / "stage-receipt.json").write_text(
        json.dumps({"operation_id": "stage-1", "project_file": str(net)}),
        encoding="utf-8",
    )
    document = SimpleNamespace(
        directory=directory,
        net_path=net,
        summary=lambda: {"devices": [{"name": "R1", "device_id": 1}]},
    )
    store = SimpleNamespace(output_root=root, _open=lambda path: document)
    return store, document


class LiveTargetResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store, self.document = staged_project(Path(self.temporary.name))
        self.runtime = FakeRuntime()
        self.resolver = TargetResolver(self.store, runtime=self.runtime, native=True)

    def tearDown(self):
        self.temporary.cleanup()

    def target(self):
        document, bindings = self.resolver.bindings(str(self.document.directory))
        return self.resolver.bind(document, bindings["r1"], "lab")

    def test_pipe_telnet_and_staged_binding_resolve_to_the_same_target(self):
        canonical = self.target()
        by_pipe = self.resolver.from_endpoint(
            canonical.pipe, str(self.document.directory)
        )
        by_telnet = self.resolver.from_endpoint(
            canonical.endpoint, str(self.document.directory), topology="lab"
        )
        document, bindings = self.resolver.bindings(str(self.document.directory))
        by_device = self.resolver.bind(document, bindings["r1"], "lab")

        self.assertEqual(by_pipe.identity_key(), canonical.identity_key())
        self.assertEqual(by_telnet.identity_key(), canonical.identity_key())
        self.assertEqual(by_device.identity_key(), canonical.identity_key())
        for target in (by_pipe, by_telnet, by_device):
            self.assertEqual(target.source, "staged_project_binding")
            self.assertEqual(target.evidence_level, "staged_and_runtime_identity")
            self.assertEqual(target.vm_uuid, self.runtime.vm_uuid)
            self.assertEqual(target.configuration_disk_uuid, self.runtime.disk_uuid)
            self.assertFalse(target.exclusive_consumer_verified)
            self.assertEqual(target.external_client_count, 0)

    def test_topology_or_binding_mismatch_is_refused_before_send(self):
        with self.assertRaises(ConsoleError) as raised:
            self.resolver.from_endpoint(
                endpoint("other", 1), str(self.document.directory)
            )
        self.assertEqual(raised.exception.code, "target_topology_mismatch")
        self.assertEqual(raised.exception.detail["command_outcome"], "not_sent")

        with self.assertRaises(ValueError):
            self.resolver.from_endpoint(
                endpoint("lab", 2), str(self.document.directory)
            )
        self.assertEqual(self.runtime.calls[0][0], "resolve")

    def test_changed_vm_disk_pid_or_start_time_is_not_sent(self):
        cases = (
            {"vm_uuid": str(uuid4())},
            {"configuration_disk_uuid": uuid4().hex},
            {"listener_pid": 9999},
            {"listener_start_time": "2026-01-01T00:00:01+00:00"},
            {"owner_sid": "S-1-5-21-2"},
        )
        for change in cases:
            with self.subTest(change=sorted(change)):
                self.runtime.changes = change
                target = self.target()
                guard = TargetGuard(self.resolver, target, native=True)
                channel = SimpleNamespace(external_client_count=0)
                with self.assertRaises(ConsoleError) as raised:
                    guard.before_command(channel)
                self.assertEqual(raised.exception.code, "target_identity_changed")
                self.assertEqual(raised.exception.detail["command_outcome"], "not_sent")
                self.assertFalse(raised.exception.detail.get("sent", False))

    def test_changed_identity_at_connect_fails_before_the_first_send(self):
        self.runtime.changes = {"listener_pid": 9999}
        target = self.target()
        guard = TargetGuard(self.resolver, target, native=True)
        channel = SimpleNamespace(external_client_count=0)
        with self.assertRaises(ConsoleError) as raised:
            guard.connected(channel)
        self.assertEqual(raised.exception.code, "target_identity_changed")
        self.assertEqual(raised.exception.detail["command_outcome"], "not_sent")

    def test_external_clients_are_reported_and_never_called_exclusive(self):
        self.runtime.external_client_count = 2
        target = self.target()
        guard = TargetGuard(self.resolver, target, native=True)
        channel = SimpleNamespace(external_client_count=0)
        guard.before_command(channel)
        self.assertTrue(channel.console_shared)
        self.assertEqual(channel.external_client_count, 2)
        self.assertFalse(channel.exclusive_consumer_verified)
        self.assertFalse(target_summary(target)["exclusive_consumer_verified"])


class ConsoleAttributionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store, self.document = staged_project(Path(self.temporary.name))
        self.runtime = FakeRuntime()
        self.resolver = TargetResolver(self.store, runtime=self.runtime, native=True)
        document, bindings = self.resolver.bindings(str(self.document.directory))
        self.target = self.resolver.bind(document, bindings["r1"], "lab")

    def tearDown(self):
        self.temporary.cleanup()

    def test_prompt_interleaving_is_unknown_not_success(self):
        guard = TargetGuard(self.resolver, self.target, native=False)
        channel = SimpleNamespace(external_client_count=2)
        with self.assertRaises(ConsoleError) as raised:
            guard.after_command(
                channel,
                "display version",
                b"<R1>display version\r\nH3C Comware\r\n<R1>\r\n",
            )
        self.assertEqual(raised.exception.code, "console_output_interleaved")
        self.assertEqual(raised.exception.detail["command_outcome"], "unknown")
        self.assertTrue(
            response_interleaved(
                "<R1>display version\r\nH3C\r\n<R1>display clock\r\n<R1>",
                "display version",
            )
        )
        self.assertFalse(
            response_interleaved("display version\r\nH3C Comware\r\n<R1>", "display version")
        )

    def test_unbound_write_is_refused_without_contacting_a_console(self):
        console = HclConsole(
            writes_enabled=True, lease_root=Path(self.temporary.name) / "leases"
        )
        result = console.run(endpoint("lab", 1), "system-view")
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["errors"][0]["code"], "console_target_unbound")
        self.assertEqual(result["command_outcome"], "not_sent")

    def test_mismatched_endpoint_is_refused_before_the_channel_opens(self):
        console = HclConsole(
            writes_enabled=True, lease_root=Path(self.temporary.name) / "leases"
        )
        result = console.run(
            endpoint("lab", 2),
            "display version",
            target=self.target,
            guard=object(),
        )
        self.assertEqual(result["errors"][0]["code"], "target_identity_conflict")
        self.assertEqual(result["command_outcome"], "not_sent")

    def test_console_guard_errors_become_unknown_outcome(self):
        from unittest.mock import patch

        class FailingChannel:
            def __init__(self, *args, **kwargs):
                self.target_identity = None
                self.partial_output = b"<R1>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def exchange(self, command):
                raise ConsoleError(
                    "interleaved",
                    code="console_output_interleaved",
                    detail={"command_outcome": "unknown"},
                )

        console = HclConsole(
            writes_enabled=True, lease_root=Path(self.temporary.name) / "leases"
        )
        with patch("mcp_hcl.cli_session.PersistentConsole", FailingChannel):
            result = console.run(
                self.target.endpoint,
                "display version",
                target=self.target,
                guard=object(),
            )
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["command_outcome"], "unknown")
        self.assertEqual(result["live_target"]["vm_uuid"], self.runtime.vm_uuid)


class DeploymentBoundaryTests(unittest.TestCase):
    def test_target_failure_never_opens_a_channel(self):
        with tempfile.TemporaryDirectory() as temporary:
            store, document = staged_project(Path(temporary))
            opened = []

            class RefusingResolver:
                def bind(self, *args, **kwargs):
                    raise ConsoleError(
                        "VM identity changed",
                        code="target_identity_changed",
                        detail={"command_outcome": "not_sent"},
                    )

            deployment = Deployment(
                store, session_factory=lambda pipe: opened.append(pipe)
            )
            deployment.native_mode = True
            deployment.resolver = RefusingResolver()
            with self.assertRaises(ConsoleError) as raised:
                deployment.open_channel(
                    document,
                    {"plan_id": "r1", "name": "R1", "device_id": 1},
                    "lab",
                )
            self.assertEqual(raised.exception.detail["command_outcome"], "not_sent")
            self.assertEqual(opened, [])


if __name__ == "__main__":
    unittest.main()
