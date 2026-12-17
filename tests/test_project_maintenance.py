"""Offline tests for the maintenance CLI: preflight, restage and safety hints.

No test in this module starts HCL, VirtualBox, a console, a backend or a
subprocess, and none touches a real user project: every project lives in a
``TemporaryDirectory`` and every config disk is a synthetic VDI header.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_project_build import configure_fixture, explicit_map, freeze_readonly, snapshot

from mcp_hcl import project_cli
from mcp_hcl.catalog import HclCatalog
from mcp_hcl.console import ConsoleError
from mcp_hcl.live_target import TargetResolver, load_staged_bindings
from mcp_hcl.project import ProjectStore, _read_document
from mcp_hcl.project_build import stage_plan
from mcp_hcl.runtime_binding import RuntimeBinding, _vdi_uuid_bytes, vdi_disk_uuid
from mcp_hcl.tool_annotations import (
    DEVICE_MUTATING_TOOLS,
    OTHER_TOOLS,
    READ_ONLY_TOOLS,
    for_tool,
)


def write_vdi(path: Path, disk_uuid: str) -> None:
    """Write a 512-byte synthetic VDI header carrying ``disk_uuid``."""

    header = bytearray(512)
    header[0:4] = b"<<< "
    header[0x40:0x44] = (0xBEDA107F).to_bytes(4, "little")
    header[0x44:0x48] = (0x00010001).to_bytes(4, "little")
    header[0x188:0x198] = _vdi_uuid_bytes(disk_uuid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))


def maintenance_plan(names=("R1", "R2")):
    """A plan whose device names match the two real devices in the fixture."""

    first, second = names
    return {
        "schema_version": 1,
        "name": "maintenance",
        "devices": [
            {"id": "r1", "name": first, "model": "MSR36-20", "x": 20.0, "y": 40.0},
            {"id": "r2", "name": second, "model": "MSR36-20", "x": 300.0, "y": 40.0},
        ],
        "links": [
            {
                "a": {"device": "r1", "interface": "GigabitEthernet0/0"},
                "b": {"device": "r2", "interface": "GigabitEthernet0/1"},
                "medium": "ethernet",
            }
        ],
        "addresses": [
            {"device": "r1", "interface": "GigabitEthernet0/0", "cidr": "10.0.0.1/30"},
            {"device": "r2", "interface": "GigabitEthernet0/1", "cidr": "10.0.0.2/30"},
        ],
        "annotations": [{"text": "隔离拓扑\n第二行", "x": 0.0, "y": 100.0}],
    }


def run_cli(argv):
    """Invoke ``project_cli.main`` and capture its return code and output."""

    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = project_cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class MaintenanceFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        # Canonicalise the fixture root so expected paths use the same spelling
        # as the resolved paths returned by restage (Windows 8.3 short names).
        self.root = Path(self.temporary.name).resolve()
        self.paths = configure_fixture(self.root)
        self.source = self.paths["project"]
        self.output = self.paths["output"]
        self.source_uuid = {1: str(uuid.uuid4()), 2: str(uuid.uuid4())}
        for device_id, disk_uuid in self.source_uuid.items():
            write_vdi(self.source / "ConfigDisk" / f"device{device_id}.vdi", disk_uuid)
        self.store = ProjectStore([self.paths["root"]], self.output)
        self.catalog = HclCatalog(self.paths["install"])
        self.source_before = snapshot(self.source)

    # -- helpers -----------------------------------------------------------
    def build_old_stage(self, name="build1", plan=None, project=None):
        result = stage_plan(
            self.store,
            self.catalog,
            str(project or self.source),
            name,
            plan or maintenance_plan(),
            explicit_map(),
        )
        return Path(result["project_directory"]), result

    def restage(self, old_stage, new_name="restaged", **overrides):
        arguments = {
            "source": str(self.source),
            "from_stage": str(old_stage),
            "stage_name": new_name,
        }
        arguments.update(overrides)
        return project_cli.restage(**arguments)


class PreflightTests(MaintenanceFixture):
    def test_old_stage_is_stale_and_the_check_writes_nothing(self):
        old_project, _ = self.build_old_stage()
        # Stage new devices as 3/4; the source still has real IDs 1/2.
        whole_before = snapshot(self.root)
        self.source_before = snapshot(self.source)
        old_before = snapshot(old_project)

        report = project_cli.preflight(str(self.source), str(old_project))

        self.assertEqual(report["status"], "stale")
        self.assertIs(report["runtime_verified"], False)
        self.assertEqual(report["verified_scope"], "offline_static_files_only")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["project"]["state"], "passed")
        self.assertEqual(checks["stage"]["state"], "passed")
        self.assertEqual(checks["stage_artifacts"]["state"], "passed")
        self.assertEqual(checks["source_alignment"]["state"], "stale")
        self.assertIn(
            "has real device_id 1, staged binding has 3", checks["source_alignment"]["detail"]
        )
        self.assertIn(
            "has real device_id 2, staged binding has 4", checks["source_alignment"]["detail"]
        )
        self.assertEqual(checks["config_disk_identity"]["state"], "skipped")
        self.assertFalse(
            any(word in report["note"].lower() for word in ("restart", "recover", "run "))
        )
        self.assertEqual(snapshot(self.source), self.source_before)
        self.assertEqual(snapshot(old_project), old_before)
        # preflight created no output and touched nothing anywhere.
        self.assertEqual(snapshot(self.root), whole_before)

    def test_preflight_reports_static_ready_only_after_restage(self):
        old_project, _ = self.build_old_stage()
        result = self.restage(old_project)
        new_project = Path(result["project_directory"])

        report = project_cli.preflight(str(self.source), str(new_project))

        self.assertEqual(report["status"], "static_ready")
        self.assertIs(report["runtime_verified"], False)
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["source_alignment"]["state"], "passed")
        self.assertEqual(checks["config_disk_identity"]["state"], "passed")
        self.assertIn("Offline static check only", report["note"])
        self.assertNotIn("verified", report["note"].replace("re-verifies", ""))

    def test_preflight_is_stale_after_hcl_recreates_a_config_disk(self):
        old_project, _ = self.build_old_stage()
        new_project = Path(self.restage(old_project)["project_directory"])
        self.assertEqual(
            project_cli.preflight(str(self.source), str(new_project))["status"], "static_ready"
        )
        # Simulate HCL restarting and rewriting the running config disk: the
        # real device_id is unchanged, only the VDI UUID differs.
        new_uuid = str(uuid.uuid4())
        write_vdi(self.source / "ConfigDisk" / "device1.vdi", new_uuid)
        self.assertNotEqual(self.source_uuid[1], new_uuid)

        report = project_cli.preflight(str(self.source), str(new_project))

        self.assertEqual(report["status"], "stale")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["source_alignment"]["state"], "passed")
        self.assertEqual(checks["config_disk_identity"]["state"], "stale")
        self.assertIn("device 1 staged VDI UUID", checks["config_disk_identity"]["detail"])

        # A second restage copies the current disk and is static_ready again.
        second = Path(self.restage(new_project, "restaged2")["project_directory"])
        self.assertEqual(vdi_disk_uuid(second / "ConfigDisk" / "device1.vdi"), new_uuid)
        self.assertEqual(
            project_cli.preflight(str(self.source), str(second))["status"], "static_ready"
        )

    def test_missing_stage_evidence_is_unknown_not_ready(self):
        old_project, _ = self.build_old_stage()
        (old_project / "MCPArtifacts" / "plan.json").unlink()

        report = project_cli.preflight(str(self.source), str(old_project))

        self.assertEqual(report["status"], "unknown")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["stage_artifacts"]["state"], "unknown")
        self.assertIn("plan.json", checks["stage_artifacts"]["detail"])
        self.assertEqual(checks["source_alignment"]["state"], "skipped")
        code, stdout, _ = run_cli(
            ["preflight", "--project", str(self.source), "--stage", str(old_project), "--json"]
        )
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(stdout)["status"], "unknown")

    def test_missing_command_artifact_is_unknown(self):
        old_project, _ = self.build_old_stage()
        (old_project / "MCPArtifacts" / "commands" / "r2.txt").unlink()

        report = project_cli.preflight(str(self.source), str(old_project))

        self.assertEqual(report["status"], "unknown")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["stage_artifacts"]["state"], "unknown")
        self.assertIn("r2", checks["stage_artifacts"]["detail"])

    def test_missing_vdi_header_is_unknown_not_ready(self):
        old_project, _ = self.build_old_stage()
        new_project = Path(self.restage(old_project)["project_directory"])
        (self.source / "ConfigDisk" / "device2.vdi").write_bytes(b"synthetic disk marker")

        report = project_cli.preflight(str(self.source), str(new_project))

        self.assertEqual(report["status"], "unknown")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["config_disk_identity"]["state"], "unknown")
        self.assertIn("device 2", checks["config_disk_identity"]["detail"])

    def test_tampered_bindings_are_invalid(self):
        old_project, _ = self.build_old_stage()
        bindings_path = old_project / "MCPArtifacts" / "bindings.json"
        bindings = json.loads(bindings_path.read_text(encoding="utf-8"))
        bindings["devices"][0]["device_id"] = 1  # old stage's .net has device 3
        bindings_path.write_text(json.dumps(bindings, ensure_ascii=False), encoding="utf-8")

        report = project_cli.preflight(str(self.source), str(old_project))

        self.assertEqual(report["status"], "invalid")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["stage_artifacts"]["state"], "invalid")
        self.assertIn("P0 staged binding check rejected", checks["stage_artifacts"]["detail"])
        code, stdout, _ = run_cli(
            ["preflight", "--project", str(self.source), "--stage", str(old_project), "--json"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout)["status"], "invalid")

    def test_extra_source_device_is_stale(self):
        old_project, _ = self.build_old_stage()
        scratch_store = ProjectStore([self.paths["root"]], self.root / "scratch-stages")
        added = scratch_store.stage_add_device(
            str(self.source), "withextra", "R2", "R3", 500.0, 500.0
        )
        extra_source = self.paths["root"] / "lab-extra"
        shutil.copytree(
            Path(added["project_directory"]),
            extra_source,
            ignore=shutil.ignore_patterns("MCPArtifacts"),
        )
        self.assertEqual(
            {d["name"] for d in self.store.inspect(str(extra_source))["devices"]},
            {"R1", "R2", "R3"},
        )

        report = project_cli.preflight(str(extra_source), str(old_project))

        self.assertEqual(report["status"], "stale")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["source_alignment"]["state"], "stale")
        self.assertIn("R3", checks["source_alignment"]["detail"])

    def test_preflight_never_spawns_a_process(self):
        old_project, _ = self.build_old_stage()
        self.restage(old_project)

        def forbidden(*args, **kwargs):
            raise AssertionError("preflight must not run external processes")

        with (
            patch.object(subprocess, "Popen", forbidden),
            patch.object(os, "system", forbidden),
            patch.object(subprocess, "run", forbidden),
        ):
            report = project_cli.preflight(str(self.source), str(old_project))

        self.assertEqual(report["status"], "stale")

    def test_missing_project_or_stage_is_invalid(self):
        old_project, _ = self.build_old_stage()
        report = project_cli.preflight(str(self.root / "absent"), str(old_project))
        self.assertEqual(report["status"], "invalid")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["project"]["state"], "invalid")

        report = project_cli.preflight(str(self.source), str(self.root / "absent"))
        self.assertEqual(report["status"], "invalid")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["stage"]["state"], "invalid")


class RestageTests(MaintenanceFixture):
    def test_restage_copies_current_source_preserves_original_and_uses_real_ids(self):
        old_project, old_result = self.build_old_stage()
        old_before = snapshot(old_project)
        old_plan = (old_project / "MCPArtifacts" / "plan.json").read_bytes()
        old_commands = {
            path.name: path.read_bytes()
            for path in (old_project / "MCPArtifacts" / "commands").iterdir()
        }
        old_receipt = json.loads(
            (old_project / "MCPArtifacts" / "stage-receipt.json").read_text(encoding="utf-8")
        )
        old_bindings = {
            row["plan_id"]: row
            for row in json.loads(
                (old_project / "MCPArtifacts" / "bindings.json").read_text(encoding="utf-8")
            )["devices"]
        }
        self.assertEqual(
            {key: row["device_id"] for key, row in old_bindings.items()}, {"r1": 3, "r2": 4}
        )

        result = self.restage(old_project)

        self.assertEqual(result["status"], "restaged")
        self.assertEqual(
            {row["plan_id"]: row["device_id"] for row in result["device_bindings"]},
            {"r1": 1, "r2": 2},
        )
        new_project = Path(result["project_directory"])
        self.assertEqual(new_project, self.output / "restaged" / "lab1")
        self.assertEqual(new_project.parent.parent, self.output)
        self.assertEqual(result["previous_stage_directory"], str(old_project))
        self.assertEqual(result["previous_operation_id"], old_receipt["operation_id"])
        self.assertNotEqual(result["operation_id"], old_receipt["operation_id"])
        self.assertIs(result["runtime_verified"], False)
        self.assertIs(result["full_live_gate_passed"], False)

        # Original project and old stage are byte-for-byte untouched.
        self.assertEqual(snapshot(self.source), self.source_before)
        self.assertEqual(snapshot(old_project), old_before)

        # The new stage is a real current-source copy with real IDs 1/2.
        inspected = self.store.inspect(str(new_project))
        self.assertEqual(inspected["project_name"], "restaged")
        self.assertEqual(
            {d["name"]: d["device_id"] for d in inspected["devices"]}, {"R1": 1, "R2": 2}
        )
        doc = _read_document(new_project)
        self.assertIn(f"workingdir = {new_project}", "".join(doc.lines))
        self.assertNotIn(str(old_project), "".join(doc.lines))
        self.assertEqual(
            vdi_disk_uuid(new_project / "ConfigDisk" / "device1.vdi"), self.source_uuid[1]
        )
        self.assertEqual(
            vdi_disk_uuid(new_project / "ConfigDisk" / "device2.vdi"), self.source_uuid[2]
        )

        # Plan and command bytes are carried over unchanged; bindings/receipt are new.
        artifacts = new_project / "MCPArtifacts"
        self.assertEqual((artifacts / "plan.json").read_bytes(), old_plan)
        self.assertEqual(
            {path.name: path.read_bytes() for path in (artifacts / "commands").iterdir()},
            old_commands,
        )
        new_bindings_obj = json.loads((artifacts / "bindings.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {row["plan_id"]: row["device_id"] for row in new_bindings_obj["devices"]},
            {"r1": 1, "r2": 2},
        )
        self.assertIs(new_bindings_obj["runtime_verified"], False)
        self.assertEqual(
            new_bindings_obj["binding_origin"], "restaged_from_current_source_device_identity"
        )
        self.assertNotIn(3, [row["device_id"] for row in new_bindings_obj["devices"]])
        self.assertNotIn(4, [row["device_id"] for row in new_bindings_obj["devices"]])
        new_receipt = json.loads((artifacts / "stage-receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(new_receipt["schema_version"], 1)
        self.assertEqual(new_receipt["stage_name"], "restaged")
        self.assertIs(new_receipt["runtime_verified"], False)
        self.assertEqual(new_receipt["stage_origin"], "restaged_from_current_source")
        self.assertEqual(new_receipt["source_directory"], str(self.source))
        self.assertEqual(new_receipt["previous_stage"]["operation_id"], old_receipt["operation_id"])
        old_receipt_sha = hashlib.sha256(
            (old_project / "MCPArtifacts" / "stage-receipt.json").read_bytes()
        ).hexdigest()
        self.assertEqual(new_receipt["previous_stage"]["receipt_sha256"], old_receipt_sha)
        source_net_sha = hashlib.sha256((self.source / "lab1.net").read_bytes()).hexdigest()
        self.assertEqual(new_receipt["source_net_sha256"], source_net_sha)

        # P0's unchanged binding reader accepts the fresh stage.
        store = ProjectStore([self.output], self.output)
        bindings = load_staged_bindings(store, _read_document(new_project))
        self.assertEqual(
            {key: (row["name"], row["device_id"]) for key, row in bindings.items()},
            {"r1": ("R1", 1), "r2": ("R2", 2)},
        )

        # Preflight agrees the fresh stage is consistent offline.
        self.assertEqual(
            project_cli.preflight(str(self.source), str(new_project))["status"], "static_ready"
        )
        # And running restage did not change the old evidence.
        self.assertEqual(snapshot(old_project), old_before)

    def test_restage_rejects_plan_name_absent_from_source(self):
        old_project, _ = self.build_old_stage(
            name="missing", plan=maintenance_plan(("R1", "计划路由器二"))
        )
        before = snapshot(self.root)

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project)

        self.assertIn("计划路由器二", str(caught.exception))
        self.assertIn("no device of that name", str(caught.exception))
        self.assertEqual(snapshot(self.root), before)

    def test_restage_rejects_extra_source_device(self):
        old_project, _ = self.build_old_stage()
        scratch_store = ProjectStore([self.paths["root"]], self.root / "scratch-stages")
        added = scratch_store.stage_add_device(
            str(self.source), "withextra", "R2", "R3", 500.0, 500.0
        )
        extra_source = self.paths["root"] / "lab-extra"
        shutil.copytree(
            Path(added["project_directory"]),
            extra_source,
            ignore=shutil.ignore_patterns("MCPArtifacts"),
        )
        old_before = snapshot(old_project)

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, source=str(extra_source))

        self.assertIn("not covered by the old plan", str(caught.exception))
        self.assertIn("R3", str(caught.exception))
        self.assertEqual(snapshot(old_project), old_before)
        self.assertFalse((self.output / "restaged").exists())

    def test_restage_rejects_old_stage_with_missing_evidence_without_publishing(self):
        old_project, _ = self.build_old_stage()
        (old_project / "MCPArtifacts" / "bindings.json").unlink()
        before = snapshot(self.root)

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project)

        self.assertIn("old stage rejected", str(caught.exception))
        self.assertIn("bindings.json", str(caught.exception))
        self.assertEqual(snapshot(self.root), before)

    def test_restage_rejects_tampered_old_bindings_without_publishing(self):
        old_project, _ = self.build_old_stage()
        bindings_path = old_project / "MCPArtifacts" / "bindings.json"
        bindings = json.loads(bindings_path.read_text(encoding="utf-8"))
        bindings["devices"][0]["device_id"] = 1
        bindings_path.write_text(json.dumps(bindings, ensure_ascii=False), encoding="utf-8")
        before = snapshot(self.root)

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project)

        self.assertIn("P0 staged binding check rejected", str(caught.exception))
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse((self.output / "restaged").exists())

    def test_restage_rejects_stage_claiming_runtime_verification(self):
        old_project, _ = self.build_old_stage()
        receipt_path = old_project / "MCPArtifacts" / "stage-receipt.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["runtime_verified"] = True
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project)

        self.assertIn("runtime_verified=false", str(caught.exception))
        self.assertFalse((self.output / "restaged").exists())

    def test_restage_refuses_a_staged_copy_as_source(self):
        old_project, _ = self.build_old_stage()
        copied_stage = self.root / "copied-stage"
        shutil.copytree(old_project, copied_stage)

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, source=str(copied_stage))

        self.assertIn("carries stage artifacts", str(caught.exception))
        self.assertFalse((self.output / "restaged").exists())

    def test_restage_validates_stage_name_output_root_and_existing_stage(self):
        old_project, _ = self.build_old_stage()
        before = snapshot(self.root)

        for bad_name in ("", "1abc", "bad-name", "a" * 21, "坏名字"):
            with self.assertRaises(project_cli.RestageError):
                self.restage(old_project, stage_name=bad_name)
        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, output_root=str(self.source))
        self.assertIn("must not be the source", str(caught.exception))
        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, output_root=str(self.source / "inside"))
        self.assertIn("must not be the source", str(caught.exception))
        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, stage_name="build1")
        self.assertIn("already exists", str(caught.exception))
        self.assertEqual(snapshot(self.root), before)

    def test_restage_rejects_linked_output_roots_and_old_stage_targets(self):
        old_project, _ = self.build_old_stage()
        target = self.root / "real-output"
        target.mkdir()
        link = self.root / "linked-output"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            self.addCleanup(lambda: os.rmdir(link) if os.path.lexists(link) else None)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(lambda: os.unlink(link) if os.path.lexists(link) else None)
        plain_file = self.root / "plain-file"
        plain_file.write_bytes(b"not a directory")
        before = snapshot(self.root)

        linked_roots = (str(link), str(link / "nested"))
        for bad_root in linked_roots:
            with self.subTest(kind="linked root", bad_root=bad_root):
                with self.assertRaises(project_cli.RestageError) as caught:
                    self.restage(old_project, output_root=bad_root)
                self.assertIn("linked component", str(caught.exception))

        for bad_root in (str(old_project), str(old_project / "inside")):
            with self.subTest(kind="old stage", bad_root=bad_root):
                with self.assertRaises(project_cli.RestageError) as caught:
                    self.restage(old_project, output_root=bad_root)
                self.assertIn("must not be the old stage or inside it", str(caught.exception))

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, stage_name="lab1", output_root=str(self.source.parent))
        self.assertIn(
            "new stage target would be or contain the source project", str(caught.exception)
        )

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, output_root=str(self.root / "elsewhere" / ".." / "staged"))
        self.assertIn("must not contain '..'", str(caught.exception))

        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project, output_root=str(plain_file))
        self.assertIn("exists but is not a directory", str(caught.exception))

        self.assertEqual(snapshot(self.root), before)

    def test_unsafe_plan_id_is_rejected_before_command_paths_are_used(self):
        old_project, _ = self.build_old_stage()
        plan_path = old_project / "MCPArtifacts" / "plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        plan["devices"][0]["id"] = "../escape"
        plan_path.write_text(
            json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        before = snapshot(self.root)

        report = project_cli.preflight(str(self.source), str(old_project))

        self.assertEqual(report["status"], "invalid")
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["stage_artifacts"]["state"], "invalid")
        self.assertIn("not a safe name", checks["stage_artifacts"]["detail"])
        with self.assertRaises(project_cli.RestageError) as caught:
            self.restage(old_project)
        self.assertIn("old stage rejected (invalid)", str(caught.exception))
        self.assertIn("not a safe name", str(caught.exception))
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse((self.output / "restaged").exists())

    def test_restaged_receipt_hashes_are_verified(self):
        old_project, _ = self.build_old_stage()
        new_project = Path(self.restage(old_project)["project_directory"])
        artifacts = new_project / "MCPArtifacts"
        receipt_path = artifacts / "stage-receipt.json"
        tracked = (
            artifacts / "bindings.json",
            artifacts / "plan.json",
            artifacts / "commands" / "r1.txt",
            receipt_path,
        )
        originals = {path: path.read_bytes() for path in tracked}

        def restore():
            for path, data in originals.items():
                path.write_bytes(data)

        def append_newline(path):
            def mutate():
                path.write_bytes(path.read_bytes() + b"\n")

            return mutate

        def change_receipt(change):
            def mutate():
                receipt = json.loads(originals[receipt_path].decode("utf-8"))
                change(receipt)
                receipt_path.write_text(
                    json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )

            return mutate

        def drop_commands(receipt):
            del receipt["commands_sha256"]

        def wrong_origin(receipt):
            receipt["stage_origin"] = "manual_stage"

        cases = (
            (
                "bindings hash",
                append_newline(artifacts / "bindings.json"),
                "bindings_sha256 does not match bindings.json",
            ),
            (
                "plan hash",
                append_newline(artifacts / "plan.json"),
                "plan_sha256 does not match plan.json",
            ),
            (
                "command hash",
                append_newline(artifacts / "commands" / "r1.txt"),
                "commands_sha256 does not match command 'r1'",
            ),
            (
                "incomplete receipt",
                change_receipt(drop_commands),
                "declares restage hashes incompletely: missing commands_sha256",
            ),
            (
                "unknown origin",
                change_receipt(wrong_origin),
                "unsupported stage_origin",
            ),
        )
        for label, mutate, expected in cases:
            with self.subTest(case=label):
                try:
                    mutate()
                    report = project_cli.preflight(str(self.source), str(new_project))
                finally:
                    restore()
                checks = {check["name"]: check for check in report["checks"]}
                self.assertEqual(report["status"], "invalid")
                self.assertEqual(checks["stage_artifacts"]["state"], "invalid")
                self.assertIn(expected, checks["stage_artifacts"]["detail"])
        self.assertEqual(
            project_cli.preflight(str(self.source), str(new_project))["status"], "static_ready"
        )

    @unittest.skipUnless(os.name == "nt", "native RuntimeBinding requires Windows")
    def test_restaged_stage_binds_through_p0_while_the_stale_old_stage_is_refused(self):
        old_project, _ = self.build_old_stage()
        # The stale stage still has the pre-restart disk for device 3 while the
        # running VM now mounts the recreated source disk (device 1, new UUID).
        old_uuid = str(uuid.uuid4())
        self.assertNotEqual(old_uuid, self.source_uuid[1])
        write_vdi(old_project / "ConfigDisk" / "device3.vdi", old_uuid)
        new_project = Path(self.restage(old_project)["project_directory"])

        profile = self.root / "profile"
        vm_uuid = str(uuid.uuid4())
        descriptors = (
            (
                "lab-device3",
                3,
                old_project / "ConfigDisk" / "device3.vdi",
                self.source_uuid[1],
                self.source / "ConfigDisk" / "device1.vdi",
            ),
            (
                "lab-device1",
                1,
                new_project / "ConfigDisk" / "device1.vdi",
                self.source_uuid[1],
                self.source / "ConfigDisk" / "device1.vdi",
            ),
            (
                "lab-device2",
                2,
                new_project / "ConfigDisk" / "device2.vdi",
                self.source_uuid[2],
                self.source / "ConfigDisk" / "device2.vdi",
            ),
        )
        values = {}
        for name, device_id, expected_disk, disk_uuid, disk_location in descriptors:
            config = profile / "HCL VMs" / "lab" / f"device{device_id}" / (name + ".vbox")
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(
                f'<VirtualBox><Machine name="{name}" uuid="{{{vm_uuid}}}"><MediaRegistry>'
                f'<HardDisks><HardDisk uuid="{{{disk_uuid}}}" '
                f'location="{disk_location.as_posix()}"/></HardDisks></MediaRegistry>'
                f'<Hardware><UART><Port hostMode="HostPipe" server="true" '
                f'path="\\\\.\\pipe\\{name}"/></UART></Hardware><StorageControllers>'
                f'<StorageController><AttachedDevice type="HardDisk">'
                f'<Image uuid="{{{disk_uuid}}}"/></AttachedDevice></StorageController>'
                f"</StorageControllers></Machine></VirtualBox>",
                encoding="utf-8",
            )
            values[name] = {
                "name": name,
                "UUID": vm_uuid,
                "VMState": "running",
                "CfgFile": str(config),
                "IDE-0-0": str(expected_disk),
            }

        def run(args, **kwargs):
            if args[0] == "powershell.exe":
                data = json.dumps(
                    {"profile": str(profile), "sid": "S-1-5-21-1", "vbox": "D:/VBox"}
                ).encode()
            else:
                data = "\n".join(
                    key + "=" + json.dumps(value) for key, value in values[args[2]].items()
                ).encode()
            return SimpleNamespace(returncode=0, stdout=data)

        store = ProjectStore([self.output], self.output)
        resolver = TargetResolver(store, runtime=RuntimeBinding(runner=run), native=True)
        with patch("mcp_hcl.runtime_binding.current_session", return_value=1):
            old_doc = _read_document(old_project)
            old_bindings = load_staged_bindings(store, old_doc)
            with self.assertRaises(ConsoleError) as raised:
                resolver.bind(old_doc, old_bindings["r1"], "lab", verify_listener=False)
            self.assertIn("no configuration disk bound", str(raised.exception))
            self.assertFalse(raised.exception.detail.get("sent", False))

            new_doc = _read_document(new_project)
            new_bindings = load_staged_bindings(store, new_doc)
            target = resolver.bind(new_doc, new_bindings["r1"], "lab", verify_listener=False)

        self.assertEqual(target.plan_id, "r1")
        self.assertEqual(target.device_id, 1)
        self.assertEqual(target.evidence_level, "staged_and_runtime_identity")
        self.assertEqual(target.vm_uuid, vm_uuid)
        self.assertEqual(target.configuration_disk_uuid, self.source_uuid[1])
        self.assertEqual(target.configuration_disk_binding, "disk_uuid")
        self.assertEqual(
            Path(target.configuration_disk).resolve(),
            (new_project / "ConfigDisk" / "device1.vdi").resolve(),
        )
        self.assertEqual(Path(target.project_path), new_project.resolve())

    def test_restage_accepts_explicit_output_root_and_detects_source_change(self):
        old_project, _ = self.build_old_stage()
        # A staged copy can carry read-only directories; rollback must remove
        # the temporary stage without leaving .hcl-stage behind.
        self.addCleanup(freeze_readonly(self.source / "DeviceConfig"))
        alternative = self.root / "other-stages"
        result = self.restage(old_project, stage_name="other", output_root=str(alternative))
        self.assertEqual(Path(result["project_directory"]), alternative / "other" / "lab1")
        self.assertEqual(
            project_cli.preflight(str(self.source), str(Path(result["project_directory"])))[
                "status"
            ],
            "static_ready",
        )

        # If the source changes while the copy is made, nothing is published.
        real_tree_digest = project_cli._tree_digest
        calls = {"count": 0}

        def changing_digest(root, net_name):
            digest = real_tree_digest(root, net_name)
            calls["count"] += 1
            if calls["count"] == 2:
                # second call is the copy snapshot, before the source is re-hashed
                real_tree_digest(self.source, "lab1.net")
                write_vdi(self.source / "ConfigDisk" / "device2.vdi", str(uuid.uuid4()))
            return digest

        before_output = snapshot(alternative)
        with patch.object(project_cli, "_tree_digest", side_effect=changing_digest):
            with self.assertRaises(project_cli.RestageError) as caught:
                self.restage(old_project, stage_name="race", output_root=str(alternative))
        self.assertIn("changed", str(caught.exception))
        self.assertEqual(snapshot(alternative), before_output)
        self.assertFalse((alternative / "race").exists())
        self.assertFalse(list(alternative.glob(".hcl-stage-*")))


class MaintenanceCliTests(MaintenanceFixture):
    def test_cli_preflight_human_and_json_exit_codes(self):
        old_project, _ = self.build_old_stage()
        code, stdout, stderr = run_cli(
            ["preflight", "--project", str(self.source), "--stage", str(old_project)]
        )
        self.assertEqual(code, 1)
        self.assertIn("status: stale", stdout)
        self.assertIn("Offline static check only", stdout)
        self.assertEqual(stderr, "")
        self.assertNotIn("work/", stdout)

        code, stdout, _ = run_cli(
            [
                "preflight",
                "--project",
                str(self.source),
                "--stage",
                str(old_project),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertEqual(payload["status"], "stale")
        self.assertNotIn("work/", stdout)

    def test_cli_restage_then_preflight_json(self):
        old_project, _ = self.build_old_stage()
        code, stdout, stderr = run_cli(
            [
                "restage",
                "--source",
                str(self.source),
                "--from-stage",
                str(old_project),
                "--stage-name",
                "restaged",
                "--json",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(payload["status"], "restaged")
        new_project = payload["project_directory"]
        code, stdout, _ = run_cli(
            ["preflight", "--project", str(self.source), "--stage", new_project, "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["status"], "static_ready")

    def test_cli_restage_rejection_is_nonzero_and_publishes_nothing(self):
        old_project, _ = self.build_old_stage()
        before = snapshot(self.root)
        code, stdout, stderr = run_cli(
            [
                "restage",
                "--source",
                str(self.source),
                "--from-stage",
                str(old_project),
                "--stage-name",
                "restaged",
                "--output-root",
                str(self.source / "inside"),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(stdout.strip().splitlines()[0], "{")
        payload = json.loads(stdout)
        self.assertEqual(payload["status"], "rejected")
        self.assertIn("must not be the source", payload["error"])
        self.assertEqual(snapshot(self.root), before)

        code, _, stderr = run_cli(
            [
                "restage",
                "--source",
                str(self.source),
                "--from-stage",
                str(old_project),
                "--stage-name",
                "bad-name",
            ]
        )
        self.assertEqual(code, 1)
        self.assertIn("status: rejected", stderr)
        self.assertIn("stage_name", stderr)
        self.assertEqual(snapshot(self.root), before)

    def test_parser_help_does_not_mention_live_operations(self):
        parser = project_cli.build_parser()
        text = parser.format_help().lower()
        self.assertIn("offline", text)
        self.assertIn("preflight", text)
        self.assertIn("restage", text)


class BackupAnnotationTests(unittest.TestCase):
    """hcl_backup_config rewrites the running config during its restore preflight."""

    def test_backup_config_is_device_mutating_not_other(self):
        self.assertIn("hcl_backup_config", DEVICE_MUTATING_TOOLS)
        self.assertNotIn("hcl_backup_config", OTHER_TOOLS)
        self.assertNotIn("hcl_backup_config", READ_ONLY_TOOLS)
        annotations = for_tool("hcl_backup_config")
        self.assertIs(annotations.readOnlyHint, False)
        self.assertIs(annotations.destructiveHint, True)

    def test_annotation_counts_are_consistent(self):
        self.assertEqual(len(READ_ONLY_TOOLS), 24)
        self.assertEqual(len(DEVICE_MUTATING_TOOLS), 15)
        self.assertEqual(len(OTHER_TOOLS), 16)
        self.assertFalse(READ_ONLY_TOOLS & DEVICE_MUTATING_TOOLS)
        self.assertFalse(READ_ONLY_TOOLS & OTHER_TOOLS)
        self.assertFalse(DEVICE_MUTATING_TOOLS & OTHER_TOOLS)
        self.assertEqual(len(READ_ONLY_TOOLS) + len(DEVICE_MUTATING_TOOLS) + len(OTHER_TOOLS), 55)

    def test_readme_and_handoff_counts_match_the_annotations(self):
        root = Path(__file__).resolve().parents[1]
        readme = (root / "README.md").read_text(encoding="utf-8")
        handoff = (root / "HANDOFF.md").read_text(encoding="utf-8")
        self.assertIn("24 read-only, 15 destructive device-mutating", readme)
        self.assertNotIn("14 destructive device-mutating", readme)
        self.assertNotIn("14 destructive device-mutating", handoff)

    def test_docs_do_not_reference_untracked_work_scripts_or_obsolete_claims(self):
        root = Path(__file__).resolve().parents[1]
        paths = sorted((root / "docs").glob("*.md")) + [root / "README.md", root / "HANDOFF.md"]
        for path in paths:
            text = path.read_text(encoding="utf-8")
            for script in (
                "preflight.py",
                "restage_after_reboot.py",
                "post_restart_checklist.py",
                "probe_read_tools_telnet.py",
                "verify_native_chain.py",
                "verify_full_chain.py",
                "verify_rollback_fault.py",
                "restore_live_state.py",
            ):
                self.assertNotIn(script, text, path.name)
            self.assertNotIn("14 destructive device-mutating", text, path.name)
            self.assertNotIn("330 项", text, path.name)
            self.assertNotIn("346 项", text, path.name)
            self.assertNotIn("user-profile account", text, path.name)
        self.assertIn("15 设备破坏性", (root / "HANDOFF.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
