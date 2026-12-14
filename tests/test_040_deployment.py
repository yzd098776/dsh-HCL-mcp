import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_project_build import configure_fixture, explicit_map, plan_fixture

from mcp_hcl.catalog import HclCatalog
from mcp_hcl.console import ConsoleError
from mcp_hcl.deployment import Deployment, _JournalChannel, verification_commands
from mcp_hcl.project import ProjectStore
from mcp_hcl.project_build import stage_plan
from mcp_hcl.transactions import OperationJournal, atomic_json, inspect_recovery_plan

BASE = "#\nsysname factory\n#\nreturn\n"


class FakeComware:
    def __init__(self, device, fail=False, rollback_fail=False, backup_bad=False):
        self.device = device
        self.fail = fail
        self.rollback_fail = rollback_fail
        self.backup_bad = backup_bad
        self.current = BASE
        self.files = {}
        self.history = []
        self.applied = False
        self.startup = {"current": None, "main": None, "backup": None}
        self.expected = f"#\nsysname {device}\ninterface GigabitEthernet0/{0 if device == 'r1' else 1}\n ip address 10.0.0.{1 if device == 'r1' else 2} 255.255.255.252\n#\nreturn\n"

    def exchange(self, command, **kwargs):
        self.history.append({"command": command})
        if command == "display startup":
            output = (
                "\n".join(
                    f"{label} startup saved-configuration file: {self.startup[key] or 'NULL'}"
                    for label, key in (
                        ("Current", "current"),
                        ("Next main", "main"),
                        ("Next backup", "backup"),
                    )
                )
                + "\n"
            )
            return {"output": command + "\n" + output + "<R1>", "complete": True}
        if command == "display saved-configuration":
            return {
                "output": self.files[self.startup["main"] or self.startup["backup"]],
                "complete": True,
            }
        if command == "undo startup saved-configuration":
            self.startup["main"] = None
            self.startup["backup"] = None
        if command.startswith("startup saved-configuration "):
            self.startup[command.split()[-1]] = command.split()[2]
        if command.startswith("save "):
            self.files[command[5:]] = self.current
        if command.startswith("more "):
            output = "not a configuration" if self.backup_bad else self.files[command[5:]]
        elif command == "display current-configuration":
            output = self.current
        elif command.startswith("configuration replace file "):
            if self.rollback_fail and self.applied:
                raise ConsoleError("native rollback failed")
            self.current = self.files[command.split()[-1]]
            output = "Configuration replaced"
        elif command.startswith("sysname "):
            self.applied = True
            self.current = "#\nsysname " + self.device + "\n#\nreturn\n"
            output = ""
        elif command.startswith("ip address "):
            if self.fail:
                raise ConsoleError("command rejected")
            self.current = self.expected
            output = ""
        elif command.startswith("ping "):
            output = "5 packet(s) transmitted, 5 packet(s) received, 0.0% packet loss"
        else:
            output = ""
        return {"output": command + "\n" + output + "<R1>", "complete": True}

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class RecordingChannel:
    def __init__(self, interrupt_on=None):
        self.interrupt_on = interrupt_on
        self.calls = []

    def exchange(self, command, **kwargs):
        self.calls.append(command)
        if self.interrupt_on is not None and len(self.calls) == self.interrupt_on:
            raise KeyboardInterrupt
        return {"output": command, "complete": True}

    def close(self):
        pass


class Deployment040Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        paths = configure_fixture(Path(self.temporary.name))
        self.store = ProjectStore([paths["root"]], paths["output"])
        self.catalog = HclCatalog(paths["install"])
        self.project = stage_plan(
            self.store,
            self.catalog,
            str(paths["project"]),
            "Deploy",
            plan_fixture(),
            explicit_map(),
        )["project_directory"]

    def engine(self, channels):
        return Deployment(
            self.store,
            catalog=self.catalog,
            writes_enabled=True,
            # The live console is the telnet bridge (30000 + device number), so
            # the fixture maps devices by the port it is asked to open.
            session_factory=lambda pipe: channels["r1" if pipe.endswith(":30003") else "r2"],
        )

    def native_engine(self, channels, opened=None):
        """Bind each fixture channel as a native target without any real runtime."""
        engine = self.engine(channels)
        engine.native_mode = True
        device_names = {3: "r1", 4: "r2"}

        def open_native(document, binding, topology, expected_uuid=None):
            name = device_names[binding["device_id"]]
            channel = channels[name]
            channel.native_channel = True
            channel.target_identity = {
                "vm_uuid": "vm-" + name,
                "configuration_disk_uuid": "disk-" + name,
            }
            if opened is not None:
                opened.append(expected_uuid)
            return channel

        engine.open_channel = open_native
        return engine

    def completed_native_journal(self, root, operation, *, configuration=True, persistence=True):
        directory = root / ".deployment-receipts" / operation
        directory.mkdir(parents=True)
        journal = OperationJournal(
            directory / "journal.json",
            operation,
            metadata={"status": "in_progress", "devices": ["r1"], "targets": {}, "backups": {}},
        )
        journal.record("operation_created", status="created")
        journal.record_data["targets"]["r1"] = {"vm_uuid": "vm-r1"}
        journal.record("target_verified", status="verified", device="r1", vm_uuid="vm-r1")
        _JournalChannel(RecordingChannel(), journal, "r1").exchange("sysname r1")
        result = {
            "status": "verified",
            "operation_id": operation,
            "configuration_verified": configuration,
            "persistence_verified": persistence,
        }
        journal.record(
            "completed",
            status="verified",
            native=True,
            configuration_verified=configuration,
            persistence_verified=persistence,
        )
        journal.record_data["status"] = "completed"
        journal.record_data["result"] = result
        atomic_json(directory / "result.json", result)
        atomic_json(directory / "r1-transcript.json", [{"command": "sysname r1"}])
        atomic_json(directory / "journal.json", journal.record_data)
        return directory

    def test_all_backups_before_configuration_and_actual_readback(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        result = self.engine(channels).run(self.project, "lab")
        self.assertEqual(result["status"], "output_received", result.get("errors"))
        self.assertTrue(result["protocol_configuration_verified"])
        self.assertFalse(result["configuration_verified"])
        self.assertFalse(result["full_live_gate_passed"])
        self.assertEqual(
            [step["stage"] for step in result["steps"][:2]], ["backup_and_restore_preflight"] * 2
        )
        self.assertTrue(all(b["protocol_restore_test_verified"] for b in result["backups"]))
        self.assertFalse(any(b["restore_test_verified"] for b in result["backups"]))
        self.assertTrue(Path(result["receipt_directory"], "r1-transcript.json").is_file())

    def test_second_device_failure_restores_every_modified_device(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2", fail=True)}
        result = self.engine(channels).run(self.project, "lab")
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["protocol_rollback_verified"])
        self.assertFalse(result["rollback_verified"])
        self.assertEqual(channels["r1"].current, BASE)
        self.assertEqual(channels["r2"].current, BASE)
        self.assertEqual([r["device"] for r in result["rollback"]], ["r2", "r1"])

    def test_rollback_failure_is_not_reported_as_recovered(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2", fail=True, rollback_fail=True)}
        result = self.engine(channels).run(self.project, "lab")
        self.assertFalse(result["rollback_verified"])
        self.assertIn("manual_restore_command", result["rollback"][0])

    def test_unusable_backup_stops_before_any_configuration(self):
        channels = {"r1": FakeComware("r1", backup_bad=True), "r2": FakeComware("r2")}
        result = self.engine(channels).run(self.project, "lab")
        self.assertEqual(result["status"], "partial")
        self.assertFalse(any(c.applied for c in channels.values()))
        self.assertFalse(result["configuration_verified"])

    def test_ping_statistics_and_gate_not_exit_status(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        result = self.engine(channels).connectivity(self.project, "lab", "r1", "10.0.0.2")
        self.assertTrue(result["protocol_ping_verified"])
        self.assertFalse(result["connectivity_verified"])
        self.assertEqual(result["statistics"]["received"], 5)
        self.assertEqual(
            Deployment(self.store).run("missing", "lab")["errors"][0]["code"], "writes_disabled"
        )

    def test_injected_channel_native_flag_cannot_claim_hardware_configuration(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        for channel in channels.values():
            channel.native_channel = True
            channel.target_identity = {"vm_uuid": "unverified"}
        result = self.engine(channels).run(self.project, "lab")
        self.assertTrue(result["protocol_configuration_verified"])
        self.assertFalse(result["configuration_verified"])
        self.assertFalse(result["native_channels"])

    def test_synthetic_backup_restore_and_ping_cannot_gain_native_verification(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        for channel in channels.values():
            channel.native_channel = True
            channel.target_identity = {"vm_uuid": "unverified"}
        engine = self.engine(channels)
        backup = engine.backup(self.project, "lab", "r1")
        self.assertTrue(backup["protocol_backup_verified"])
        self.assertFalse(backup["backup_verified"])
        self.assertFalse(backup["backup"]["restore_test_verified"])
        restored = engine.restore(self.project, "lab", backup["backup_id"])
        self.assertTrue(restored["protocol_rollback_verified"])
        self.assertFalse(restored["rollback_verified"])
        ping = engine.connectivity(self.project, "lab", "r1", "10.0.0.2")
        self.assertTrue(ping["protocol_ping_verified"])
        self.assertFalse(ping["connectivity_verified"])

    def test_readback_cannot_match_a_command_in_the_wrong_interface(self):
        self.assertFalse(
            verification_commands(
                [
                    "system-view",
                    "interface GigabitEthernet0/0",
                    "ip address 10.0.0.1 255.255.255.0",
                    "quit",
                    "return",
                ],
                "#\ninterface GigabitEthernet0/1\n ip address 10.0.0.1 255.255.255.0\nreturn\n",
            )
        )

    def test_journal_records_stages_and_atomic_receipt(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        result = self.engine(channels).run(self.project, "lab")
        journal_path = Path(result["receipt_directory"], "journal.json")
        journal = __import__("json").loads(journal_path.read_text(encoding="utf-8"))
        stages = {event["stage"] for event in journal["events"]}
        self.assertTrue(
            {
                "operation_created",
                "target_verified",
                "backup_started",
                "backup_verified",
                "command_started",
                "command_outcome",
                "readback_verified",
                "persistence_started",
                "persistence_verified",
                "completed",
            }
            <= stages
        )
        self.assertTrue(journal_path.is_file())

    def test_command_send_exception_is_unknown_even_if_journal_write_fails(self):
        class BrokenChannel:
            def exchange(self, command, **kwargs):
                raise ConsoleError("transport interrupted", detail={"command_outcome": "unknown"})

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temporary:
            journal = OperationJournal(Path(temporary) / "journal.json", "a" * 32)
            original = __import__("mcp_hcl.transactions", fromlist=["atomic_json"]).atomic_json
            calls = 0

            def fail_outcome(path, data):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return original(path, data)
                raise OSError("receipt full")

            with patch("mcp_hcl.transactions.atomic_json", side_effect=fail_outcome):
                from mcp_hcl.deployment import _JournalChannel

                wrapped = _JournalChannel(BrokenChannel(), journal, "r1")
                with self.assertRaises(ConsoleError):
                    wrapped.exchange("interface GigabitEthernet0/0")
            events = journal.record_data["events"]
            self.assertEqual(events[0]["stage"], "command_started")
            self.assertEqual(events[-1]["status"], "unknown")

    def test_recovery_inspection_never_replays_and_reports_unknown(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".deployment-receipts" / ("b" * 32)
            directory.mkdir(parents=True)
            OperationJournal(directory / "journal.json", "b" * 32).record(
                "command_outcome", status="unknown", device="r1", command="sysname x"
            )
            report = inspect_recovery_plan(root, "b" * 32)
            self.assertEqual(report["status"], "unknown")
            self.assertFalse(report["recovery_plan"]["replay_commands"])

    def test_recovery_inspection_treats_pending_command_as_unknown(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".deployment-receipts" / ("c" * 32)
            directory.mkdir(parents=True)
            OperationJournal(directory / "journal.json", "c" * 32).record(
                "command_started", status="pending", device="r1", command="sysname x"
            )
            report = inspect_recovery_plan(root, "c" * 32)
            self.assertEqual(report["status"], "unknown")

    def test_recovery_inspection_does_not_verify_failed_final_receipts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for operation, failed_stage in (
                ("d" * 32, "result_write_failed"),
                ("e" * 32, "transcript_write_failed"),
            ):
                directory = root / ".deployment-receipts" / operation
                directory.mkdir(parents=True)
                journal = OperationJournal(directory / "journal.json", operation)
                journal.record("completed", status="verified")
                journal.record(failed_stage, status="unknown", error="receipt failure")
                journal.record_data.update(
                    {"status": "completed", "result": {"status": "verified"}}
                )
                from mcp_hcl.transactions import atomic_json

                atomic_json(directory / "journal.json", journal.record_data)
                report = inspect_recovery_plan(root, operation)
                self.assertIn(report["status"], {"unknown", "unverified"})

    def test_journal_commands_carry_unique_identity_and_their_own_outcome(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        result = self.engine(channels).run(self.project, "lab")
        journal = json.loads(
            Path(result["receipt_directory"], "journal.json").read_text(encoding="utf-8")
        )
        events = journal["events"]
        self.assertEqual([event["seq"] for event in events], list(range(1, len(events) + 1)))
        self.assertEqual(len({event["event_id"] for event in events}), len(events))
        self.assertTrue(all(event["occurred_at"] for event in events))
        starts = {
            event["event_id"]: event for event in events if event["stage"] == "command_started"
        }
        outcomes = [event for event in events if event["stage"] == "command_outcome"]
        self.assertEqual(len(outcomes), len(starts))
        for outcome in outcomes:
            start = starts[outcome["started_event_id"]]
            self.assertEqual(outcome["command_sha256"], start["command_sha256"])
            self.assertEqual(outcome["device"], start["device"])
            self.assertGreater(outcome["seq"], start["seq"])
        repeated = [
            event
            for event in starts.values()
            if event["command"] == "display current-configuration"
        ]
        self.assertGreater(len(repeated), 1)
        self.assertEqual(len({event["event_id"] for event in repeated}), len(repeated))

    def test_repeated_command_interruption_closes_only_its_own_intent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            operation = "1" * 32
            directory = root / ".deployment-receipts" / operation
            directory.mkdir(parents=True)
            journal = OperationJournal(
                directory / "journal.json",
                operation,
                metadata={"status": "in_progress", "devices": ["r1"], "targets": {}, "backups": {}},
            )
            wrapped = _JournalChannel(RecordingChannel(interrupt_on=2), journal, "r1")
            wrapped.exchange("display current-configuration")
            with self.assertRaises(KeyboardInterrupt):
                wrapped.exchange("display current-configuration")
            events = journal.record_data["events"]
            starts = [event for event in events if event["stage"] == "command_started"]
            outcomes = [event for event in events if event["stage"] == "command_outcome"]
            self.assertEqual(len(starts), 2)
            self.assertNotEqual(starts[0]["event_id"], starts[1]["event_id"])
            self.assertEqual(starts[0]["command_sha256"], starts[1]["command_sha256"])
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0]["started_event_id"], starts[0]["event_id"])
            report = inspect_recovery_plan(root, operation)
            self.assertEqual(report["status"], "unknown")
            self.assertTrue(report["problems"])
            self.assertFalse(report["recovery_plan"]["replay_commands"])

    def test_completed_receipt_does_not_mask_an_unclosed_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            operation = "2" * 32
            directory = root / ".deployment-receipts" / operation
            directory.mkdir(parents=True)
            journal = OperationJournal(
                directory / "journal.json",
                operation,
                metadata={
                    "status": "in_progress",
                    "devices": ["r1"],
                    "targets": {"r1": {"vm_uuid": "vm-r1"}},
                    "backups": {},
                },
            )
            journal.record("operation_created", status="created")
            journal.record("target_verified", status="verified", device="r1", vm_uuid="vm-r1")
            command = "display current-configuration"
            journal.record("command_started", status="pending", device="r1", command=command)
            journal.record("command_outcome", status="accepted", device="r1", command=command)
            journal.record("command_started", status="pending", device="r1", command=command)
            result = {
                "status": "verified",
                "operation_id": operation,
                "configuration_verified": True,
                "persistence_verified": True,
            }
            journal.record("completed", status="verified", native=True, configuration_verified=True)
            journal.record_data.update({"status": "completed", "result": result})
            atomic_json(directory / "result.json", result)
            atomic_json(directory / "r1-transcript.json", [{"command": command}])
            atomic_json(directory / "journal.json", journal.record_data)
            report = inspect_recovery_plan(root, operation)
            self.assertEqual(report["recorded_status"], "verified")
            self.assertEqual(report["status"], "unknown")
            self.assertFalse(report["native_verified"])
            self.assertFalse(report["recorded_native_verified"])
            self.assertFalse(report["recorded_configuration_verified"])
            self.assertFalse(report["recorded_persistence_verified"])
            self.assertFalse(report["configuration_verified"])
            self.assertTrue(report["problems"])

    def test_recovery_inspection_never_promotes_a_synthetic_completed_run(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        result = self.engine(channels).run(self.project, "lab")
        report = inspect_recovery_plan(
            Path(result["receipt_directory"]).parent.parent, result["operation_id"]
        )
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["recorded_status"], "output_received")
        self.assertEqual(report["evidence_level"], "recorded_receipt_only")
        self.assertFalse(report["native_verified"])
        self.assertFalse(report["recorded_native_verified"])
        self.assertFalse(report["recorded_configuration_verified"])
        self.assertFalse(report["recorded_persistence_verified"])
        self.assertFalse(report["configuration_verified"])
        self.assertFalse(report["persistence_verified"])
        self.assertTrue(report["recovery_plan"]["requires_manual_reconciliation"])
        self.assertFalse(report["recovery_plan"]["replay_commands"])
        self.assertFalse(report["current_state_rechecked"])

    def test_recovery_inspection_requires_matching_final_receipts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for case in ("result", "missing_transcript", "invalid_transcript"):
                with self.subTest(case=case):
                    operation = {
                        "result": "3" * 32,
                        "missing_transcript": "4" * 32,
                        "invalid_transcript": "5" * 32,
                    }[case]
                    directory = self.completed_native_journal(root, operation)
                    intact = inspect_recovery_plan(root, operation)
                    self.assertEqual(intact["status"], "verified")
                    self.assertTrue(intact["recorded_native_verified"])
                    self.assertTrue(intact["recorded_configuration_verified"])
                    self.assertTrue(intact["recorded_persistence_verified"])
                    self.assertFalse(intact["native_verified"])
                    self.assertFalse(intact["configuration_verified"])
                    self.assertFalse(intact["persistence_verified"])
                    self.assertTrue(intact["recovery_plan"]["requires_manual_reconciliation"])
                    if case == "result":
                        atomic_json(directory / "result.json", {"tampered": True})
                    elif case == "missing_transcript":
                        (directory / "r1-transcript.json").unlink()
                    else:
                        atomic_json(directory / "r1-transcript.json", {"not": "a list"})
                    report = inspect_recovery_plan(root, operation)
                    self.assertEqual(report["status"], "unknown")
                    self.assertFalse(report["recorded_native_verified"])
                    self.assertFalse(report["recorded_configuration_verified"])
                    self.assertFalse(report["recorded_persistence_verified"])
                    self.assertFalse(report["configuration_verified"])
                    self.assertFalse(report["persistence_verified"])

    def test_recovery_inspection_reports_missing_journal_as_unverified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            operation = "6" * 32
            directory = root / ".deployment-receipts" / operation
            directory.mkdir(parents=True)
            atomic_json(directory / "result.json", {"status": "verified"})
            report = inspect_recovery_plan(root, operation)
            self.assertEqual(report["status"], "unverified")
            self.assertFalse(report["recorded_native_verified"])
            self.assertFalse(report["recorded_configuration_verified"])
            self.assertFalse(report["recorded_persistence_verified"])
            self.assertFalse(report["configuration_verified"])
            self.assertFalse(report["recovery_plan"]["replay_commands"])

    def test_recovery_inspection_rejects_malformed_events_without_type_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cases = (
                {},
                {"events": None},
                {"events": "not-a-list"},
                {"events": [None]},
                {"events": [{"stage": "completed"}]},
                {"events": [{"stage": ["command_started"]}]},
                {"events": [{"stage": {"command_started": True}}]},
                {"events": [{"stage": "command_started", "device": ["r1"], "command": "x"}]},
                {"events": [{"stage": "command_started", "device": "r1", "command": {"x": 1}}]},
                {
                    "events": [
                        {
                            "stage": "target_verified",
                            "status": "verified",
                            "device": {"r1": True},
                            "vm_uuid": "vm-r1",
                        }
                    ]
                },
                {
                    "events": [
                        {
                            "stage": "command_outcome",
                            "status": "mystery",
                            "device": "r1",
                            "command": "x",
                        }
                    ]
                },
                {
                    "events": [
                        {
                            "stage": "command_outcome",
                            "status": [],
                            "device": "r1",
                            "command": "x",
                        }
                    ]
                },
                {
                    "events": [
                        {
                            "stage": "command_outcome",
                            "status": {},
                            "device": "r1",
                            "command": "x",
                        }
                    ]
                },
            )
            for index, metadata in enumerate(cases):
                with self.subTest(index=index):
                    operation = f"{index + 7:032x}"
                    directory = root / ".deployment-receipts" / operation
                    directory.mkdir(parents=True)
                    atomic_json(
                        directory / "journal.json",
                        {"schema_version": 1, "operation_id": operation, **metadata},
                    )
                    report = inspect_recovery_plan(root, operation)
                    self.assertIn(report["status"], {"unknown", "unverified"})
                    self.assertFalse(report["recorded_native_verified"])
                    self.assertFalse(report["recorded_configuration_verified"])
                    self.assertFalse(report["recorded_persistence_verified"])
                    self.assertFalse(report["configuration_verified"])
                    self.assertFalse(report["persistence_verified"])

    def test_recovery_inspection_rejects_identified_commands_without_matching_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for case, mutate in {
                "missing": lambda event: event.pop("command_sha256", None),
                "arbitrary": lambda event: event.__setitem__("command_sha256", "0" * 64),
                "invalid": lambda event: event.__setitem__("command_sha256", "zz" * 32),
            }.items():
                with self.subTest(case=case):
                    operation = {"missing": "d" * 32, "arbitrary": "e" * 32, "invalid": "f" * 32}[
                        case
                    ]
                    directory = self.completed_native_journal(root, operation)
                    record = json.loads((directory / "journal.json").read_text(encoding="utf-8"))
                    for event in record["events"]:
                        if event["stage"] in {"command_started", "command_outcome"}:
                            mutate(event)
                    atomic_json(directory / "journal.json", record)
                    report = inspect_recovery_plan(root, operation)
                    self.assertEqual(report["status"], "unknown")
                    self.assertFalse(report["recorded_native_verified"])
                    self.assertFalse(report["configuration_verified"])
                    self.assertTrue(report["problems"])

    def test_recovery_inspection_rejects_invalid_or_duplicate_device_identities(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for case, devices in {
                "non_string": ["r1", {"r2": True}],
                "duplicate": ["r1", "r1"],
                "not_a_list": {"r1": True},
            }.items():
                with self.subTest(case=case):
                    operation = {
                        "non_string": "1" * 32,
                        "duplicate": "2" * 32,
                        "not_a_list": "3" * 32,
                    }[case]
                    directory = self.completed_native_journal(root, operation)
                    record = json.loads((directory / "journal.json").read_text(encoding="utf-8"))
                    record["devices"] = devices
                    atomic_json(directory / "journal.json", record)
                    report = inspect_recovery_plan(root, operation)
                    self.assertEqual(report["status"], "unknown")
                    self.assertFalse(report["recorded_native_verified"])
                    self.assertFalse(report["configuration_verified"])
                    self.assertTrue(report["problems"])

    def test_command_intent_write_failure_fails_closed_before_send(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = OperationJournal(Path(temporary) / "journal.json", "8" * 32)
            channel = RecordingChannel()
            wrapped = _JournalChannel(channel, journal, "r1")
            with patch("mcp_hcl.transactions.atomic_json", side_effect=OSError("receipt full")):
                with self.assertRaises(OSError):
                    wrapped.exchange("sysname r1")
            self.assertEqual(channel.calls, [])
            events = journal.record_data["events"]
            self.assertEqual(events[0]["stage"], "command_started")
            self.assertEqual(events[0]["status"], "pending")
            self.assertNotIn("command_outcome", [event["stage"] for event in events])
            self.assertTrue(journal.record_data["write_errors"])

    def test_recovery_inspection_reports_explicit_false_outcomes_without_promotion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, (configuration, persistence) in enumerate(
                ((True, False), (False, True), (False, False))
            ):
                with self.subTest(configuration=configuration, persistence=persistence):
                    operation = f"{index + 16:032x}"
                    self.completed_native_journal(
                        root,
                        operation,
                        configuration=configuration,
                        persistence=persistence,
                    )
                    report = inspect_recovery_plan(root, operation)
                    self.assertEqual(report["status"], "verified")
                    self.assertTrue(report["recorded_native_verified"])
                    self.assertEqual(report["recorded_configuration_verified"], configuration)
                    self.assertEqual(report["recorded_persistence_verified"], persistence)
                    self.assertFalse(report["native_verified"])
                    self.assertFalse(report["configuration_verified"])
                    self.assertFalse(report["persistence_verified"])
                    self.assertTrue(report["recovery_plan"]["requires_manual_reconciliation"])

    def test_recovery_inspection_rejects_identity_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for case, operation in (
                ("journal", "9" * 32),
                ("result", "a" * 32),
            ):
                with self.subTest(case=case):
                    directory = self.completed_native_journal(root, operation)
                    record = json.loads((directory / "journal.json").read_text(encoding="utf-8"))
                    if case == "journal":
                        record["operation_id"] = "d" * 32
                    else:
                        record["result"]["operation_id"] = "e" * 32
                        atomic_json(directory / "result.json", record["result"])
                    atomic_json(directory / "journal.json", record)
                    report = inspect_recovery_plan(root, operation)
                    self.assertEqual(report["status"], "unknown")
                    self.assertFalse(report["recorded_native_verified"])
                    self.assertFalse(report["recorded_configuration_verified"])
                    self.assertFalse(report["recorded_persistence_verified"])
                    self.assertFalse(report["configuration_verified"])
                    self.assertTrue(report["problems"])

    def test_recovery_inspection_rejects_target_identity_conflict(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            operation = "b" * 32
            directory = self.completed_native_journal(root, operation)
            record = json.loads((directory / "journal.json").read_text(encoding="utf-8"))
            record["targets"]["r1"]["vm_uuid"] = "vm-other"
            atomic_json(directory / "journal.json", record)
            report = inspect_recovery_plan(root, operation)
            self.assertEqual(report["status"], "unknown")
            self.assertFalse(report["recorded_native_verified"])
            self.assertFalse(report["configuration_verified"])
            self.assertTrue(report["problems"])

    def test_recovery_inspection_does_not_accept_unrecognized_outcome_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            operation = "c" * 32
            directory = self.completed_native_journal(root, operation)
            record = json.loads((directory / "journal.json").read_text(encoding="utf-8"))
            for event in record["events"]:
                if event["stage"] == "command_outcome":
                    event["status"] = "mystery"
            atomic_json(directory / "journal.json", record)
            report = inspect_recovery_plan(root, operation)
            self.assertEqual(report["status"], "unknown")
            self.assertFalse(report["recorded_native_verified"])
            self.assertFalse(report["configuration_verified"])
            self.assertTrue(report["problems"])

    def test_native_run_persists_target_identity_and_backup_references(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        result = self.native_engine(channels).run(self.project, "lab")
        self.assertEqual(result["status"], "verified")
        journal = json.loads(
            Path(result["receipt_directory"], "journal.json").read_text(encoding="utf-8")
        )
        for name in ("r1", "r2"):
            self.assertEqual(journal["targets"][name]["vm_uuid"], "vm-" + name)
            reference = journal["backups"][name]
            self.assertTrue(reference["guest_file"].startswith("flash:/mcp_"))
            self.assertEqual(len(reference["sha256"]), 64)
            self.assertTrue(reference["local_file"])
            backup_event = [
                event
                for event in journal["events"]
                if event["stage"] == "backup_verified" and event["device"] == name
            ][0]
            self.assertEqual(backup_event["backup"], reference)
            target_event = [
                event
                for event in journal["events"]
                if event["stage"] == "target_verified" and event["device"] == name
            ][0]
            self.assertEqual(target_event["vm_uuid"], "vm-" + name)
        report = inspect_recovery_plan(
            Path(result["receipt_directory"]).parent.parent, result["operation_id"]
        )
        self.assertEqual(report["status"], "verified")
        self.assertTrue(report["recorded_native_verified"])
        self.assertTrue(report["recorded_configuration_verified"])
        self.assertTrue(report["recorded_persistence_verified"])
        self.assertFalse(report["native_verified"])
        self.assertFalse(report["configuration_verified"])
        self.assertFalse(report["persistence_verified"])
        self.assertFalse(report["current_state_rechecked"])
        self.assertEqual(report["evidence_level"], "native_receipt_recorded")
        self.assertTrue(report["recovery_plan"]["requires_manual_reconciliation"])
        self.assertFalse(report["problems"])

    def test_restore_keeps_same_vm_uuid_binding_and_never_replays_commands(self):
        channels = {"r1": FakeComware("r1"), "r2": FakeComware("r2")}
        opened = []
        engine = self.native_engine(channels, opened)
        backup = engine.backup(self.project, "lab", "r1")
        self.assertTrue(backup["backup_verified"])
        self.assertEqual(backup["backup"]["vm_uuid"], "vm-r1")
        before = len(channels["r1"].history)
        restored = engine.restore(self.project, "lab", backup["backup_id"])
        self.assertTrue(restored["rollback_verified"])
        self.assertEqual(opened, [None, "vm-r1"])
        replayed = [
            entry["command"]
            for entry in channels["r1"].history[before:]
            if entry["command"].startswith(("sysname ", "ip address ", "interface "))
        ]
        self.assertEqual(replayed, [])
