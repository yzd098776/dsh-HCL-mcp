"""Offline preflight and restage for staged HCL projects.

This module is deliberately *outside* the MCP discovery surface: it registers
no tool and changes neither the 55-tool/6-resource inventory nor the existing
``mcp-hcl`` / ``mcp-hcl-lab`` entry points.  It is a small maintenance CLI for
one recurring problem: HCL recreates a workspace's configuration disk after a
restart, so an older staged copy still carries the previous VDI UUID and the
P0 runtime binding refuses it.  Re-staging used to be a manual copy plus a
hand-edited ``device_id``; both are unsafe.

Commands
--------
``mcp-hcl-project preflight --project <original> --stage <staged project>``
    Read-only, offline static check.  It opens only files: the original
    project, the staged project and its MCPArtifacts.  It never starts HCL,
    VirtualBox or any other process, never opens a console, never writes and
    never contacts a backend.  The result is one of:

    ``static_ready``  all offline evidence is consistent with the current
                      original project
    ``stale``         the staged copy no longer matches the current original
                      project (for example its config-disk VDI UUID changed
                      after a restart, or the device IDs/names/models changed)
    ``invalid``       contradictory, linked or tampered evidence
    ``unknown``       required evidence is missing or unreadable

    ``static_ready`` is *not* a statement about a running VM.  Runtime
    identity is still verified by the P0 ``TargetResolver`` / ``RuntimeBinding``
    when the MCP server actually binds a console.

``mcp-hcl-project restage --source <original> --from-stage <staged project> \\
    --stage-name <name> [--output-root <dir>]``
    Offline, file-only restage.  It copies the *current original project*,
    verifies the copied snapshot byte-for-byte, then writes a fresh stage
    receipt and fresh bindings that map the existing plan's IDs/names/models
    to the real ``device_id`` values found in the current original project.
    Old device IDs are never copied and no ID is guessed, generated or
    computed as ``max + 1``.  The original project is not modified; no old
    stage receipt or bindings is reused as new proof; no VM/console is
    touched.  If the old plan cannot be matched one-to-one to the current
    original project, the command fails closed and publishes nothing.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

from mcp_hcl.live_target import load_staged_bindings
from mcp_hcl.project import (
    _STAGE_NAME,
    ProjectDocument,
    ProjectError,
    ProjectStore,
    _discard,
    _read_document,
)
from mcp_hcl.runtime_binding import vdi_disk_uuid

STATUS_STATIC_READY = "static_ready"
STATUS_STALE = "stale"
STATUS_INVALID = "invalid"
STATUS_UNKNOWN = "unknown"

#: ``0`` ready, ``1`` stale, ``2`` invalid/tampered, ``3`` unknown/missing.
PREFLIGHT_EXIT_CODES = {
    STATUS_STATIC_READY: 0,
    STATUS_STALE: 1,
    STATUS_INVALID: 2,
    STATUS_UNKNOWN: 3,
}

_RECEIPT_LIMIT = 1024 * 1024
_BINDINGS_LIMIT = 1024 * 1024
_PLAN_LIMIT = 8 * 1024 * 1024
_COMMAND_LIMIT = 4 * 1024 * 1024
_TREE_CHUNK = 1024 * 1024
_OPERATION_ID = re.compile(r"[0-9a-f]{32}")
_PLAN_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_WORKINGDIR = re.compile(r"(?m)^    workingdir = [^\r\n]*")
_TRACKED_FILES = ("project.json", "deviceversion.txt")
_TRACKED_DIRS = ("ConfigDisk", "DeviceConfig", "SerialFile")
_RECEIPT_HASH_KEYS = ("bindings_sha256", "plan_sha256", "commands_sha256")
_RESTAGE_STAGE_ORIGIN = "restaged_from_current_source"

_RUNTIME_NOTE = (
    "Offline static check only: no HCL/VirtualBox/MCP process was started or "
    "contacted, no console was opened and no running VM was observed. The MCP "
    "server re-verifies runtime identity when it binds a console."
)


class RestageError(ValueError):
    """The restage request was refused; nothing was published."""


class StageIssue(Exception):
    """A staged artifact is missing (``unknown``) or contradictory (``invalid``)."""

    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state = state
        self.message = message


def _unlinked(path: Path) -> bool:
    return not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()


def _plain_dir(path: Path) -> bool:
    return path.is_dir() and _unlinked(path)


def _read_limited(path: Path, label: str, limit: int) -> bytes:
    try:
        if not path.is_file() or not _unlinked(path):
            raise StageIssue("invalid", f"{label} is linked or not a regular file")
        size = path.stat().st_size
        if size > limit:
            raise StageIssue("invalid", f"{label} is unreasonably large ({size} bytes)")
        return path.read_bytes()
    except StageIssue:
        raise
    except OSError as exc:
        raise StageIssue("unknown", f"cannot read {label}: {exc}") from exc


def _read_json(path: Path, label: str, limit: int) -> tuple[dict[str, Any], bytes]:
    data = _read_limited(path, label, limit)
    try:
        value = json.loads(data.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise StageIssue("invalid", f"{label} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise StageIssue("invalid", f"{label} must be a JSON object")
    return value, data


def _tree_digest(root: Path, net_name: str) -> dict[str, Any]:
    """Digest exactly the files ``ProjectStore._stage`` copies, by content.

    The digest covers ``project.json``, ``deviceversion.txt``, the ``.net``
    file and every file under ``ConfigDisk`` / ``DeviceConfig`` / optional
    ``SerialFile``.  ``MCPArtifacts`` is intentionally excluded: a restage
    never carries the old stage's identity artifacts.
    """

    entries: list[tuple[str, Path]] = []
    for relative in (*_TRACKED_FILES, net_name):
        path = root / relative
        if not path.is_file() or not _unlinked(path):
            raise ProjectError(f"Missing or linked project file: {relative}")
        entries.append((relative, path))
    for dirname in _TRACKED_DIRS:
        base = root / dirname
        if not base.exists():
            if dirname == "SerialFile":
                continue
            raise ProjectError(f"Missing project directory: {dirname}")
        if not _plain_dir(base):
            raise ProjectError(f"Linked or invalid project directory: {dirname}")
        for path in sorted(base.rglob("*"), key=lambda item: item.as_posix()):
            relative = path.relative_to(root).as_posix()
            if not _unlinked(path):
                raise ProjectError(f"Linked files are not accepted: {relative}")
            if path.is_dir():
                continue
            if not path.is_file():
                raise ProjectError(f"Unsupported project entry: {relative}")
            entries.append((relative, path))
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256(b"hcl-restage-tree-v1\0")
    for relative, path in entries:
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(path.stat().st_size).encode("ascii"))
        digest.update(b"\0")
        try:
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(_TREE_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
        except OSError as exc:
            raise ProjectError(f"Cannot read {relative}: {exc}") from exc
        digest.update(b"\0")
    return {"sha256": digest.hexdigest(), "file_count": len(entries)}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _identity(document: ProjectDocument) -> dict[str, tuple[str, int]]:
    return {
        name: (section.model, int(section.fields["device_id"]))
        for name, section in document.sections.items()
    }


def _verify_receipt_hashes(receipt: dict[str, Any], computed: dict[str, Any]) -> None:
    """Check declared artifact hashes on a new restage receipt.

    Legacy receipts written by ``stage_plan`` / ``stage_copy`` never declared
    artifact hashes; they remain accepted as provenance and their bytes are
    still hashed from disk for the fingerprint.  A receipt carrying
    ``stage_origin=restaged_from_current_source`` (or any one of the hash
    fields) must declare all three and match the bytes just read, so a second
    restage cannot mistake modified commands or plan for inspected history.
    """

    origin = receipt.get("stage_origin")
    declared = [key for key in _RECEIPT_HASH_KEYS if key in receipt]
    if origin is not None and origin != _RESTAGE_STAGE_ORIGIN:
        raise StageIssue("invalid", f"stage-receipt.json has unsupported stage_origin {origin!r}")
    if origin != _RESTAGE_STAGE_ORIGIN and not declared:
        return
    missing = [key for key in _RECEIPT_HASH_KEYS if key not in receipt]
    if missing:
        raise StageIssue(
            "invalid",
            "stage-receipt.json declares restage hashes incompletely: missing "
            + ", ".join(missing),
        )
    if receipt["bindings_sha256"] != computed["bindings_sha256"]:
        raise StageIssue(
            "invalid", "stage-receipt.json bindings_sha256 does not match bindings.json"
        )
    if receipt["plan_sha256"] != computed["plan_sha256"]:
        raise StageIssue("invalid", "stage-receipt.json plan_sha256 does not match plan.json")
    declared_commands = receipt["commands_sha256"]
    expected_commands = computed["commands_sha256"]
    if not isinstance(declared_commands, dict):
        raise StageIssue("invalid", "stage-receipt.json commands_sha256 must be an object")
    if set(declared_commands) != set(expected_commands):
        raise StageIssue(
            "invalid",
            "stage-receipt.json commands_sha256 does not cover the plan's command artifacts",
        )
    for key in sorted(expected_commands):
        if declared_commands.get(key) != expected_commands[key]:
            raise StageIssue(
                "invalid", f"stage-receipt.json commands_sha256 does not match command {key!r}"
            )


def _inspect_stage_artifacts(stage_dir: Path, stage_doc: ProjectDocument) -> dict[str, Any]:
    """Validate staged MCPArtifacts with the P0 binding reader plus provenance.

    ``load_staged_bindings`` is called unchanged; this adds the checks restage
    needs (plan coverage, receipt shape, command artifacts) without relaxing
    any rule P0 already enforces.
    """

    artifacts = stage_dir / "MCPArtifacts"
    receipt_path = artifacts / "stage-receipt.json"
    bindings_path = artifacts / "bindings.json"
    plan_path = artifacts / "plan.json"
    for path, label in (
        (receipt_path, "MCPArtifacts/stage-receipt.json"),
        (bindings_path, "MCPArtifacts/bindings.json"),
        (plan_path, "MCPArtifacts/plan.json"),
    ):
        if not path.exists():
            raise StageIssue("unknown", f"missing {label}")
    if not _plain_dir(artifacts):
        raise StageIssue("invalid", "MCPArtifacts is linked or not a directory")

    # P0's reader is the acceptance gate for old evidence; do not widen it.
    try:
        store = ProjectStore([stage_dir], stage_dir)
        bindings_map = load_staged_bindings(store, stage_doc)
    except Exception as exc:  # noqa: BLE001 - any P0 refusal is a hard reject
        raise StageIssue("invalid", f"P0 staged binding check rejected the stage: {exc}") from exc

    receipt, receipt_bytes = _read_json(
        receipt_path, "MCPArtifacts/stage-receipt.json", _RECEIPT_LIMIT
    )
    bindings_obj, bindings_bytes = _read_json(
        bindings_path, "MCPArtifacts/bindings.json", _BINDINGS_LIMIT
    )
    plan_obj, plan_bytes = _read_json(plan_path, "MCPArtifacts/plan.json", _PLAN_LIMIT)

    if receipt.get("schema_version") != 1:
        raise StageIssue("invalid", "stage-receipt.json has an unsupported schema_version")
    operation_id = receipt.get("operation_id")
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise StageIssue("invalid", "stage-receipt.json has no valid operation_id")
    if not isinstance(receipt.get("stage_name"), str) or not receipt["stage_name"]:
        raise StageIssue("invalid", "stage-receipt.json has no stage_name")
    try:
        bound_net = Path(str(receipt.get("project_file", ""))).resolve()
    except OSError as exc:
        raise StageIssue(
            "invalid", f"stage-receipt.json project_file is unreadable: {exc}"
        ) from exc
    if bound_net != stage_doc.net_path.resolve():
        raise StageIssue("invalid", "stage-receipt.json names a different .net file")
    # A receipt from the stage_copy/stage_plan helpers declares runtime_verified
    # false.  A stage claiming runtime verification is not accepted as offline
    # evidence and is never copied into the new receipt.
    if receipt.get("runtime_verified") is not False:
        raise StageIssue("invalid", "stage-receipt.json must declare runtime_verified=false")
    if not isinstance(receipt.get("source_directory"), str):
        raise StageIssue("invalid", "stage-receipt.json has no source_directory")

    if bindings_obj.get("runtime_verified") is not False:
        raise StageIssue("invalid", "bindings.json must declare runtime_verified=false")
    rows = bindings_obj.get("devices")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise StageIssue("invalid", "bindings.json devices must be a list of objects")
    if not isinstance(bindings_obj.get("port_map", {}), dict):
        raise StageIssue("invalid", "bindings.json port_map must be an object")
    if not isinstance(bindings_obj.get("port_mapping_provenance", ""), str):
        raise StageIssue("invalid", "bindings.json port_mapping_provenance must be a string")
    names = [row.get("name") for row in rows]
    if len(set(names)) != len(rows):
        raise StageIssue("invalid", "bindings.json binds one name more than once")
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or name not in stage_doc.sections:
            raise StageIssue("invalid", f"binding names unknown staged device {name!r}")
        if row.get("model") != stage_doc.sections[name].model:
            raise StageIssue("invalid", f"binding model disagrees with staged device {name!r}")
        if row.get("template_device") is not None and not isinstance(
            row.get("template_device"), str
        ):
            raise StageIssue("invalid", f"binding template_device is invalid for {name!r}")

    plan_devices = plan_obj.get("devices")
    if not isinstance(plan_devices, list) or not all(isinstance(row, dict) for row in plan_devices):
        raise StageIssue("invalid", "plan.json devices must be a list of objects")
    plan_order: list[tuple[str, str, str]] = []
    seen_plan_ids: set[str] = set()
    for device in plan_devices:
        plan_id, name, model = device.get("id"), device.get("name"), device.get("model")
        if not all(isinstance(value, str) for value in (plan_id, name, model)):
            raise StageIssue("invalid", "plan.json device lacks string id/name/model")
        if not _PLAN_ID.fullmatch(plan_id):
            # P0's load_staged_bindings already enforces this; repeat it here
            # because plan_id becomes a command file name under commands/.
            raise StageIssue("invalid", f"plan.json device id is not a safe name: {plan_id!r}")
        if plan_id in seen_plan_ids:
            raise StageIssue("invalid", f"plan.json repeats device id {plan_id!r}")
        seen_plan_ids.add(plan_id)
        binding = bindings_map.get(plan_id)
        if binding is None:
            raise StageIssue("invalid", f"plan device {plan_id!r} has no stage binding")
        if binding.get("name") != name or binding.get("model") != model:
            raise StageIssue("invalid", f"plan and binding disagree for device {plan_id!r}")
        section = stage_doc.sections.get(name)
        if section is None or section.model != model:
            raise StageIssue("invalid", f"plan device {plan_id!r} is not in the staged .net")
        plan_order.append((plan_id, name, model))
    if seen_plan_ids != set(bindings_map):
        raise StageIssue("invalid", "plan.json and bindings.json cover different device sets")

    commands_dir = artifacts / "commands"
    if not commands_dir.exists():
        raise StageIssue("unknown", "missing MCPArtifacts/commands directory")
    if not _plain_dir(commands_dir):
        raise StageIssue("invalid", "MCPArtifacts/commands is linked or not a directory")
    commands: dict[str, bytes] = {}
    for plan_id, _, _ in plan_order:
        path = commands_dir / f"{plan_id}.txt"
        if not path.exists():
            raise StageIssue("unknown", f"missing command artifact for plan device {plan_id!r}")
        commands[plan_id] = _read_limited(
            path, f"MCPArtifacts/commands/{plan_id}.txt", _COMMAND_LIMIT
        )

    computed = {
        "bindings_sha256": _sha256(bindings_bytes),
        "plan_sha256": _sha256(plan_bytes),
        "commands_sha256": {key: _sha256(value) for key, value in commands.items()},
    }
    _verify_receipt_hashes(receipt, computed)

    return {
        "bindings_map": bindings_map,
        "bindings": bindings_obj,
        "plan": plan_obj,
        "plan_order": plan_order,
        "plan_bytes": plan_bytes,
        "plan_sha256": computed["plan_sha256"],
        "commands": commands,
        "commands_sha256": computed["commands_sha256"],
        "receipt": receipt,
        "receipt_bytes": receipt_bytes,
        "receipt_sha256": _sha256(receipt_bytes),
        "bindings_bytes": bindings_bytes,
        "bindings_sha256": computed["bindings_sha256"],
    }


def _artifact_fingerprint(bundle: dict[str, Any]) -> str:
    rows = [
        ("receipt", bundle["receipt_sha256"]),
        ("bindings", bundle["bindings_sha256"]),
        ("plan", bundle["plan_sha256"]),
        *((f"command:{key}", value) for key, value in sorted(bundle["commands_sha256"].items())),
    ]
    return _sha256("\n".join(f"{key}={value}" for key, value in rows).encode("utf-8"))


def _check_update(checks: list[dict[str, str]], name: str, state: str, detail: str) -> None:
    checks.append({"name": name, "state": state, "detail": detail})


def preflight(project: str, stage: str) -> dict[str, Any]:
    """Return an offline, read-only report for one original/staged project pair."""

    project_arg, stage_arg = Path(project), Path(stage)
    checks: list[dict[str, str]] = []
    result: dict[str, Any] = {
        "status": STATUS_UNKNOWN,
        "project_directory": str(project_arg.resolve()),
        "stage_directory": str(stage_arg.resolve()),
        "checks": checks,
        "runtime_verified": False,
        "verified_scope": "offline_static_files_only",
        "note": _RUNTIME_NOTE,
    }

    source_doc: ProjectDocument | None = None
    stage_doc: ProjectDocument | None = None
    try:
        if project_arg.is_symlink() or not _plain_dir(project_arg):
            raise ProjectError("original project directory is missing, linked or not a directory")
        project_root = project_arg.resolve()
        source_doc = ProjectStore([project_root], project_root)._open(str(project_root))
        _check_update(
            checks,
            "project",
            "passed",
            f"original project parses; {len(source_doc.sections)} real device(s)",
        )
    except Exception as exc:  # noqa: BLE001 - report, never raise from preflight
        _check_update(checks, "project", STATUS_INVALID, f"original project unreadable: {exc}")

    try:
        if stage_arg.is_symlink() or not _plain_dir(stage_arg):
            raise ProjectError("staged project directory is missing, linked or not a directory")
        stage_root = stage_arg.resolve()
        stage_doc = ProjectStore([stage_root], stage_root)._open(str(stage_root))
        _check_update(
            checks,
            "stage",
            "passed",
            f"staged project parses; {len(stage_doc.sections)} staged device(s)",
        )
    except Exception as exc:  # noqa: BLE001
        _check_update(checks, "stage", STATUS_INVALID, f"staged project unreadable: {exc}")

    bundle: dict[str, Any] | None = None
    if stage_doc is not None:
        try:
            bundle = _inspect_stage_artifacts(stage_arg.resolve(), stage_doc)
            _check_update(
                checks,
                "stage_artifacts",
                "passed",
                "receipt, bindings, plan and command artifacts are present and consistent "
                "with the staged .net (P0 binding reader accepted the stage)",
            )
        except StageIssue as exc:
            _check_update(checks, "stage_artifacts", exc.state, exc.message)
        except Exception as exc:  # noqa: BLE001
            _check_update(
                checks, "stage_artifacts", STATUS_INVALID, f"stage artifacts rejected: {exc}"
            )

    if source_doc is None or stage_doc is None or bundle is None:
        _check_update(
            checks,
            "source_alignment",
            "skipped",
            "not evaluated because project, stage or stage artifacts failed",
        )
        _check_update(
            checks,
            "config_disk_identity",
            "skipped",
            "not evaluated because project, stage or stage artifacts failed",
        )
    else:
        source_identity = _identity(source_doc)
        stage_identity = _identity(stage_doc)
        stale_reasons: list[str] = []
        aligned_ids: list[tuple[str, str, int, int]] = []
        plan_names = {name for _, name, _ in bundle["plan_order"]}
        for plan_id, name, model in bundle["plan_order"]:
            source_entry = source_identity.get(name)
            stage_entry = stage_identity.get(name)
            binding = bundle["bindings_map"][plan_id]
            if source_entry is None:
                stale_reasons.append(
                    f"source project has no device named {name!r} for plan device {plan_id!r}"
                )
                continue
            if source_entry[0] != model:
                stale_reasons.append(
                    f"source device {name!r} is model {source_entry[0]!r}, plan expects {model!r}"
                )
                continue
            if stage_entry is None or stage_entry[0] != model:
                stale_reasons.append(f"staged .net no longer matches plan device {plan_id!r}")
                continue
            source_id = source_entry[1]
            staged_id = int(binding["device_id"])
            if stage_entry[1] != staged_id:
                stale_reasons.append(f"staged .net device {name!r} no longer matches its binding")
                continue
            if source_id != staged_id:
                stale_reasons.append(
                    f"source device {name!r} has real device_id {source_id}, "
                    f"staged binding has {staged_id}"
                )
                continue
            aligned_ids.append((name, plan_id, source_id, staged_id))
        extra = sorted(set(source_identity) - plan_names)
        if extra:
            stale_reasons.append(
                "source project has devices not covered by the staged plan: " + ", ".join(extra)
            )
        if stale_reasons:
            _check_update(checks, "source_alignment", STATUS_STALE, "; ".join(stale_reasons))
            _check_update(
                checks,
                "config_disk_identity",
                "skipped",
                "not evaluated because source/device alignment is already stale",
            )
        else:
            _check_update(
                checks,
                "source_alignment",
                "passed",
                f"all {len(aligned_ids)} plan device(s) match the current source by unique "
                "name/model and real device_id",
            )
            stage_root = stage_arg.resolve()
            mismatches: list[str] = []
            unreadable: list[str] = []
            for name, _, source_id, _ in aligned_ids:
                stage_disk = stage_root / "ConfigDisk" / f"device{source_id}.vdi"
                source_disk = project_arg.resolve() / "ConfigDisk" / f"device{source_id}.vdi"
                for label, disk in (("staged", stage_disk), ("source", source_disk)):
                    if not disk.is_file() or not _unlinked(disk):
                        unreadable.append(
                            f"{label} config disk for device {source_id} is missing or linked"
                        )
                if not stage_disk.is_file() or not source_disk.is_file():
                    continue
                staged_uuid = vdi_disk_uuid(stage_disk) if _unlinked(stage_disk) else None
                source_uuid = vdi_disk_uuid(source_disk) if _unlinked(source_disk) else None
                if staged_uuid is None or source_uuid is None:
                    unreadable.append(
                        f"config disk for device {source_id} has no readable VDI UUID"
                    )
                    continue
                if staged_uuid != source_uuid:
                    mismatches.append(
                        f"device {source_id} staged VDI UUID {staged_uuid} != current source "
                        f"VDI UUID {source_uuid}"
                    )
            if mismatches:
                _check_update(checks, "config_disk_identity", STATUS_STALE, "; ".join(mismatches))
            elif unreadable:
                _check_update(checks, "config_disk_identity", STATUS_UNKNOWN, "; ".join(unreadable))
            else:
                _check_update(
                    checks,
                    "config_disk_identity",
                    "passed",
                    f"staged config-disk VDI UUIDs equal the current source UUIDs for all "
                    f"{len(aligned_ids)} device(s)",
                )

    states = {check["state"] for check in checks}
    if STATUS_INVALID in states:
        status = STATUS_INVALID
    elif STATUS_STALE in states:
        status = STATUS_STALE
    elif STATUS_UNKNOWN in states:
        status = STATUS_UNKNOWN
    else:
        status = STATUS_STATIC_READY
    result["status"] = status
    return result


def restage(
    *,
    source: str,
    from_stage: str,
    stage_name: str,
    output_root: str | None = None,
) -> dict[str, Any]:
    """Copy the current original project into a fresh stage with real device IDs.

    Raises :class:`RestageError` without publishing anything when any identity
    check fails.  Never opens a console, never starts a VM and never edits the
    original project or the old stage.
    """

    if not isinstance(stage_name, str) or not _STAGE_NAME.fullmatch(stage_name):
        raise RestageError(
            "stage_name must be 1-20 ASCII letters, digits or underscores, starting with a letter"
        )
    source_arg, old_arg = Path(source), Path(from_stage)
    if (
        source_arg.is_symlink()
        or getattr(source_arg, "is_junction", lambda: False)()
        or not _plain_dir(source_arg)
    ):
        raise RestageError("source must be the current original project directory (unlinked)")
    if (
        old_arg.is_symlink()
        or getattr(old_arg, "is_junction", lambda: False)()
        or not _plain_dir(old_arg)
    ):
        raise RestageError("--from-stage must be an existing staged project directory (unlinked)")
    source_root = source_arg.resolve()
    old_root = old_arg.resolve()
    if source_root == old_root:
        raise RestageError("source and --from-stage are the same directory")
    if old_root.is_relative_to(source_root) or source_root.is_relative_to(old_root):
        raise RestageError("source and old stage must not contain one another")

    try:
        old_doc = ProjectStore([old_root], old_root)._open(str(old_root))
        old_tree_before = _tree_digest(old_root, old_doc.net_path.name)
        bundle = _inspect_stage_artifacts(old_root, old_doc)
    except StageIssue as exc:
        raise RestageError(f"old stage rejected ({exc.state}): {exc.message}") from exc
    except Exception as exc:  # noqa: BLE001
        raise RestageError(f"old stage rejected: {exc}") from exc
    old_fingerprint = _stage_fingerprint(old_tree_before, bundle)

    old_project_name = old_doc.metadata.get("projectInfo", {}).get("name")
    environment_root = os.environ.get("MCP_HCL_OUTPUT_ROOT")
    if output_root is not None:
        raw_out_root = Path(output_root)
    elif environment_root:
        raw_out_root = Path(environment_root)
    elif old_root.parent.name == old_project_name:
        # Conventional layout: <output-root>/<stage-name>/<project-dir>.
        raw_out_root = old_root.parent.parent
    else:
        raise RestageError(
            "cannot infer the stage output root from the old stage path; pass --output-root"
        )
    out_root = _safe_output_root(
        raw_out_root, source_root=source_root, old_root=old_root, stage_name=stage_name
    )

    try:
        source_store = ProjectStore([source_root], out_root)
        source_doc = source_store._open(str(source_root))
    except Exception as exc:  # noqa: BLE001
        raise RestageError(f"source project rejected: {exc}") from exc
    for marker in ("MCPArtifacts/stage-receipt.json", "MCPArtifacts/bindings.json"):
        if (source_root / marker).exists() or (source_root / marker).is_symlink():
            raise RestageError(
                "source project carries stage artifacts; pass the current original project, "
                "not a staged copy"
            )
    try:
        source_snapshot = _tree_digest(source_root, source_doc.net_path.name)
    except Exception as exc:  # noqa: BLE001
        raise RestageError(f"source project snapshot rejected: {exc}") from exc
    source_identity = _identity(source_doc)

    # Match every plan device to exactly one real source device by name+model,
    # and require the plan to cover every source device.  No guessing.
    assigned: dict[str, int] = {}
    for plan_id, name, model in bundle["plan_order"]:
        entry = source_identity.get(name)
        if entry is None:
            raise RestageError(
                f"plan device {plan_id!r} ({name!r}) has no device of that name in the current source"
            )
        source_model, source_device_id = entry
        if source_model != model:
            raise RestageError(
                f"source device {name!r} is model {source_model!r}, plan expects {model!r}"
            )
        if name in assigned:
            raise RestageError(f"plan matches source device {name!r} more than once")
        assigned[name] = source_device_id
    extra = sorted(set(source_identity) - set(assigned))
    if extra:
        raise RestageError(
            "current source has devices not covered by the old plan: " + ", ".join(extra)
        )

    source_net_bytes = source_doc.net_path.read_bytes()
    source_net_sha256 = _sha256(source_net_bytes)
    temp_root: Path | None = None
    try:
        temp_root, final_root = source_store._stage(source_doc, stage_name)
        temp_project = temp_root / source_doc.directory.name
        final_project = final_root / source_doc.directory.name
        temp_snapshot = _tree_digest(temp_project, source_doc.net_path.name)
        if (
            temp_snapshot["sha256"] != source_snapshot["sha256"]
            or temp_snapshot["file_count"] != source_snapshot["file_count"]
        ):
            raise RestageError(
                "the source project changed while it was being copied; nothing was published"
            )
        copied_artifacts = temp_project / "MCPArtifacts"
        if copied_artifacts.exists() or copied_artifacts.is_symlink():
            _discard(copied_artifacts)
        if copied_artifacts.exists():
            raise RestageError("could not clear copied artifacts from the temporary stage")

        text = "".join(source_doc.lines)
        if len(_WORKINGDIR.findall(text)) != 1:
            raise RestageError("source .net must contain exactly one workingdir field")
        text = _WORKINGDIR.sub(lambda _: f"    workingdir = {final_project}", text, count=1)
        (temp_project / source_doc.net_path.name).write_bytes(text.encode("utf-8"))
        metadata = copy.deepcopy(source_doc.metadata)
        metadata["projectInfo"]["name"] = stage_name
        (temp_project / "project.json").write_text(
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )

        new_rows: list[dict[str, Any]] = []
        for plan_id, name, model in bundle["plan_order"]:
            old_binding = bundle["bindings_map"][plan_id]
            row: dict[str, Any] = {
                "plan_id": plan_id,
                "name": name,
                "model": model,
                "device_id": assigned[name],
            }
            if old_binding.get("template_device") is not None:
                row["template_device"] = old_binding["template_device"]
            new_rows.append(row)
        new_bindings = {
            "devices": new_rows,
            "port_map": copy.deepcopy(bundle["bindings"].get("port_map") or {}),
            "port_mapping_provenance": bundle["bindings"].get(
                "port_mapping_provenance", "caller_supplied"
            ),
            "runtime_verified": False,
            "binding_origin": "restaged_from_current_source_device_identity",
        }
        new_bindings_bytes = (json.dumps(new_bindings, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
        operation_id = uuid4().hex
        new_receipt = {
            "schema_version": 1,
            "operation_id": operation_id,
            "source_directory": str(source_root),
            "project_file": str(final_project / source_doc.net_path.name),
            "stage_name": stage_name,
            "runtime_verified": False,
            "stage_origin": "restaged_from_current_source",
            "source_net_sha256": source_net_sha256,
            "source_tree_sha256": source_snapshot["sha256"],
            "source_tree_file_count": source_snapshot["file_count"],
            "plan_sha256": bundle["plan_sha256"],
            "commands_sha256": dict(sorted(bundle["commands_sha256"].items())),
            "bindings_sha256": _sha256(new_bindings_bytes),
            "previous_stage": {
                "directory": str(old_root),
                "operation_id": bundle["receipt"]["operation_id"],
                "receipt_sha256": bundle["receipt_sha256"],
                "bindings_sha256": bundle["bindings_sha256"],
                "plan_sha256": bundle["plan_sha256"],
                "tree_sha256": old_tree_before["sha256"],
            },
        }
        new_receipt_bytes = (json.dumps(new_receipt, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
        target_artifacts = temp_project / "MCPArtifacts"
        (target_artifacts / "commands").mkdir(parents=True, exist_ok=True)
        (target_artifacts / "plan.json").write_bytes(bundle["plan_bytes"])
        for plan_id, _, _ in bundle["plan_order"]:
            (target_artifacts / "commands" / f"{plan_id}.txt").write_bytes(
                bundle["commands"][plan_id]
            )
        (target_artifacts / "bindings.json").write_bytes(new_bindings_bytes)
        (target_artifacts / "stage-receipt.json").write_bytes(new_receipt_bytes)

        # Validate the whole temporary stage before it becomes visible.
        try:
            checked = _read_document(temp_project)
            checked.summary()
        except Exception as exc:  # noqa: BLE001
            raise RestageError(f"staged copy failed project validation: {exc}") from exc
        if _identity(checked) != source_identity:
            raise RestageError("staged copy identities differ from the source snapshot")
        checked_rows = {}
        for row in new_rows:
            name = row["name"]
            section = checked.sections.get(name)
            if section is None or section.model != row["model"]:
                raise RestageError(f"staged copy lost plan device {name!r}")
            if int(section.fields["device_id"]) != row["device_id"]:
                raise RestageError(f"staged copy device_id differs from binding for {name!r}")
            if row["device_id"] != source_identity[name][1]:
                raise RestageError(f"binding device_id is not the real source id for {name!r}")
            checked_rows[row["plan_id"]] = row
        if set(checked_rows) != set(bundle["bindings_map"]):
            raise RestageError("new bindings do not cover the plan device set exactly")
        for name, source_device_id in assigned.items():
            source_disk = source_root / "ConfigDisk" / f"device{source_device_id}.vdi"
            staged_disk = temp_project / "ConfigDisk" / f"device{source_device_id}.vdi"
            source_uuid = vdi_disk_uuid(source_disk)
            staged_uuid = vdi_disk_uuid(staged_disk)
            if (
                source_uuid is None
                or staged_uuid is None
                or source_uuid != staged_uuid
                or not _unlinked(source_disk)
                or not _unlinked(staged_disk)
            ):
                raise RestageError(
                    f"configuration disk for device {source_device_id} is missing, linked or "
                    "its VDI UUID could not be confirmed in the staged copy"
                )

        # The original project must be unchanged before anything is published.
        try:
            source_after = _tree_digest(source_root, source_doc.net_path.name)
        except Exception as exc:  # noqa: BLE001
            raise RestageError(
                f"source project changed during restage ({exc}); nothing was published"
            ) from exc
        if source_after != source_snapshot or source_doc.net_path.read_bytes() != source_net_bytes:
            raise RestageError("source project changed during restage; nothing was published")
        # The old stage is provenance only; it must not change underneath us.
        try:
            old_doc_after = ProjectStore([old_root], old_root)._open(str(old_root))
            old_tree_after = _tree_digest(old_root, old_doc_after.net_path.name)
            bundle_after = _inspect_stage_artifacts(old_root, old_doc_after)
        except Exception as exc:  # noqa: BLE001
            raise RestageError(
                f"old stage changed during restage ({exc}); nothing was published"
            ) from exc
        if _stage_fingerprint(old_tree_after, bundle_after) != old_fingerprint:
            raise RestageError("old stage changed during restage; nothing was published")

        if not _plain_dir(out_root):
            raise RestageError(
                "stage output root became linked or missing during restage; nothing was published"
            )
        if os.path.lexists(final_root):
            raise RestageError(
                "another stage appeared at the target directory; nothing was published"
            )
        os.rename(temp_root, final_root)
        temp_root = None
        try:
            final_doc = _read_document(final_project)
            final_doc.summary()
            if _identity(final_doc) != source_identity:
                raise RestageError("published stage identity differs from the source snapshot")
            final_store = ProjectStore([final_root], out_root)
            final_map = load_staged_bindings(final_store, final_doc)
            if set(final_map) != set(bundle["bindings_map"]):
                raise RestageError("published stage binds a different plan device set")
            final_bundle = _inspect_stage_artifacts(final_project, final_doc)
            if set(final_bundle["bindings_map"]) != set(bundle["bindings_map"]):
                raise RestageError("published stage artifacts cover a different plan device set")
            for plan_id, row in checked_rows.items():
                bound = final_map[plan_id]
                if (
                    bound.get("name") != row["name"]
                    or bound.get("model") != row["model"]
                    or int(bound["device_id"]) != assigned[row["name"]]
                ):
                    raise RestageError(f"published stage binding for {plan_id!r} is inconsistent")
            receipt_path = final_project / "MCPArtifacts/stage-receipt.json"
            bindings_path = final_project / "MCPArtifacts/bindings.json"
            if receipt_path.read_bytes() != new_receipt_bytes:
                raise RestageError("published stage receipt bytes changed")
            if bindings_path.read_bytes() != new_bindings_bytes:
                raise RestageError("published stage bindings bytes changed")
        except Exception:
            _discard(final_root)
            raise

        return {
            "status": "restaged",
            "operation_id": operation_id,
            "source_project_directory": str(source_root),
            "source_net_sha256": source_net_sha256,
            "source_tree_sha256": source_snapshot["sha256"],
            "previous_stage_directory": str(old_root),
            "previous_operation_id": bundle["receipt"]["operation_id"],
            "project_directory": str(final_project),
            "project_file": str(final_project / final_doc.net_path.name),
            "stage_receipt": str(receipt_path),
            "bindings_file": str(bindings_path),
            "device_bindings": new_rows,
            "runtime_verified": False,
            "verified_scope": "offline_file_restage_and_current_source_identity_only",
            "full_live_gate_passed": False,
            "note": "Files only: no console was opened, no VM was started or observed. "
            "Runtime binding still happens through the P0 resolver.",
        }
    except RestageError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RestageError(f"restage failed: {exc}") from exc
    finally:
        if temp_root is not None and Path(temp_root).exists():
            _discard(Path(temp_root))


def _stage_fingerprint(tree: dict[str, Any], bundle: dict[str, Any]) -> str:
    return _sha256(f"{tree['sha256']}\n{_artifact_fingerprint(bundle)}".encode("ascii"))


def _safe_output_root(raw: Path, *, source_root: Path, old_root: Path, stage_name: str) -> Path:
    """Validate the requested output root as written, before resolving links.

    The raw path and every existing ancestor must be unlinked directories; a
    junction or symlink is never followed silently.  The resolved root may be
    the parent of the old stage (the conventional layout), but neither it nor
    the new stage directory may enter the old stage or source, equal them, or
    contain either of them.
    """

    if ".." in raw.parts:
        raise RestageError("stage output root must not contain '..' path components")
    raw_path = raw if raw.is_absolute() else Path.cwd() / raw
    if not raw_path.anchor:
        raise RestageError(f"invalid output root: {raw}")
    probe = Path(raw_path.anchor)
    for part in raw_path.parts[1:]:
        probe = probe / part
        if not os.path.lexists(probe):
            break
        if not _unlinked(probe):
            raise RestageError(f"stage output root path has a linked component: {probe}")
        if not probe.is_dir():
            if probe == raw_path:
                raise RestageError("stage output root exists but is not a directory")
            raise RestageError(f"stage output root ancestor is not a directory: {probe}")
    try:
        out_root = raw_path.resolve()
    except OSError as exc:
        raise RestageError(f"invalid output root: {exc}") from exc
    if out_root == source_root or out_root.is_relative_to(source_root):
        raise RestageError("stage output root must not be the source project or inside it")
    if out_root == old_root or out_root.is_relative_to(old_root):
        raise RestageError("stage output root must not be the old stage or inside it")
    final_root = out_root / stage_name
    if final_root == source_root or source_root.is_relative_to(final_root):
        raise RestageError(f"new stage target would be or contain the source project: {final_root}")
    if final_root == old_root or old_root.is_relative_to(final_root):
        raise RestageError(f"stage already exists or would contain the old stage: {final_root}")
    if os.path.lexists(final_root):
        raise RestageError(f"Stage already exists: {final_root}")
    return out_root


def _print_preflight(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return
    print(f"status: {report['status']}")
    print(f"project: {report['project_directory']}")
    print(f"stage: {report['stage_directory']}")
    for check in report["checks"]:
        print(f"  [{check['state']}] {check['name']}: {check['detail']}")
    print("note: " + report["note"])


def _print_restage(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return
    print(f"status: {report['status']}")
    print(f"operation_id: {report['operation_id']}")
    print(f"project_directory: {report['project_directory']}")
    print(f"project_file: {report['project_file']}")
    print(f"source: {report['source_project_directory']}")
    print(f"previous_stage: {report['previous_stage_directory']}")
    for row in report["device_bindings"]:
        print(
            f"  binding: {row['plan_id']} -> {row['name']} ({row['model']}) "
            f"device_id={row['device_id']}"
        )
    print("note: " + report["note"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-hcl-project",
        description="Offline preflight and restage for staged HCL projects. "
        "No HCL/VirtualBox/MCP process is started and no console is opened.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    check = subparsers.add_parser(
        "preflight",
        help="read-only offline static check of an original project and one staged copy",
    )
    check.add_argument("--project", required=True, help="current original project directory")
    check.add_argument(
        "--stage", required=True, help="staged project directory (contains project.json and .net)"
    )
    check.add_argument("--json", action="store_true", dest="as_json", help="emit JSON only")
    restage_parser = subparsers.add_parser(
        "restage",
        help="offline copy of the current original project into a fresh stage with real device IDs",
    )
    restage_parser.add_argument(
        "--source", required=True, help="current original project directory"
    )
    restage_parser.add_argument(
        "--from-stage",
        required=True,
        dest="from_stage",
        help="old staged project directory (its plan/bindings are provenance only)",
    )
    restage_parser.add_argument(
        "--stage-name", required=True, dest="stage_name", help="new stage name (1-20 ASCII chars)"
    )
    restage_parser.add_argument(
        "--output-root",
        default=None,
        help="stage output root (default: $MCP_HCL_OUTPUT_ROOT, else the old stage's root)",
    )
    restage_parser.add_argument(
        "--json", action="store_true", dest="as_json", help="emit JSON only"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "preflight":
        report = preflight(args.project, args.stage)
        _print_preflight(report, args.as_json)
        return PREFLIGHT_EXIT_CODES[report["status"]]
    try:
        report = restage(
            source=args.source,
            from_stage=args.from_stage,
            stage_name=args.stage_name,
            output_root=args.output_root,
        )
    except RestageError as exc:
        error = {"status": "rejected", "error": str(exc)}
        if args.as_json:
            print(json.dumps(error, ensure_ascii=True, indent=2))
        else:
            print("status: rejected", file=sys.stderr)
            print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_restage(report, args.as_json)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the console script
    raise SystemExit(main())
