"""Shared bounded console exchanges and durable operation receipt helpers.

Legacy NAT error codes/messages are preserved for existing callers.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from mcp_hcl.console import ConsoleError
from mcp_hcl.runtime_binding import unlinked

_COMMAND_STAGES = frozenset({"command_started", "command_outcome"})
_COMMAND_OUTCOMES = frozenset({"accepted", "rejected", "unknown", "not_sent"})
_RECEIPT_FAILURE_STAGES = frozenset({"result_write_failed", "transcript_write_failed"})


def command_digest(command: str) -> str:
    """Bind one journaled outcome to the exact command intent that was sent."""
    return hashlib.sha256(command.encode("utf-8")).hexdigest()


def _valid_command_digest(value, command) -> bool:
    """A new-format digest must be 64 lowercase hex characters of this command."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
        and isinstance(command, str)
        and value == command_digest(command)
    )


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class BudgetConsole:
    """Limit each native exchange to the remaining operation time; never replay."""

    def __init__(self, channel, deadline):
        self.channel = channel
        self.deadline = deadline

    def __getattr__(self, name):
        return getattr(self.channel, name)

    def exchange(self, command, **kwargs):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ConsoleError("NAT operation deadline reached", code="nat_deadline_exceeded")
        previous = getattr(self.channel, "timeout", None)
        if previous is not None:
            self.channel.timeout = min(previous, remaining)
        try:
            result = self.channel.exchange(command, **kwargs)
        finally:
            if previous is not None:
                self.channel.timeout = previous
        if time.monotonic() >= self.deadline:
            raise ConsoleError(
                "NAT exchange completed after its deadline", code="nat_deadline_exceeded"
            )
        return result


def atomic_json(path, data):
    unlinked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".new")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def unique_json(path):
    unlinked(path)
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("NAT identity metadata exceeds its read budget")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate NAT identity metadata key")
            result[key] = value
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs)


def operation_json(path):
    """Unreadable history is an incomplete record, never replay authority."""
    try:
        record = unique_json(path)
    except (OSError, ValueError, ConsoleError):
        return None
    return record if isinstance(record, dict) else None


def incomplete_operation(operation, directory):
    message = "Prior operation history is missing or invalid; no commands were replayed"
    return {
        "status": "unverified",
        "operation_id": operation,
        "receipt_directory": str(directory),
        "recorded_status": None,
        "evidence_level": "incomplete_record",
        "recorded_native_verified": False,
        "native_verified": False,
        "recorded_configuration_verified": False,
        "recorded_persistence_verified": False,
        "problems": [message],
        "recovery_plan": {
            "action": "inspect_only",
            "replay_commands": False,
            "requires_manual_reconciliation": True,
        },
        "current_state_rechecked": False,
        "configuration_verified": False,
        "persistence_verified": False,
        "full_live_gate_passed": False,
        "errors": [
            {
                "code": "operation_record_incomplete",
                "message": message,
            }
        ],
    }


class OperationJournal:
    """Small append-only operation journal backed by atomic JSON replacement."""

    def __init__(self, path: Path, operation: str, *, metadata=None):
        self.path = path
        self.record_data = {
            "schema_version": 1,
            "operation_id": operation,
            "events": [],
        }
        if metadata:
            self.record_data.update(metadata)
        self._sequence = 0
        atomic_json(self.path, self.record_data)

    def record(
        self, stage: str, *, status: str = "verified", device=None, required=False, **details
    ):
        # Every event is addressable on its own. Sequence numbers, occurrence
        # times and hashes for command events keep repeated commands and their
        # outcomes from being collapsed by set comparison during inspection.
        self._sequence += 1
        event = {
            "stage": stage,
            "status": status,
            "seq": self._sequence,
            "event_id": uuid4().hex,
            "occurred_at": utc_now(),
        }
        if device is not None:
            event["device"] = device
        event.update(details)
        self.record_data["events"].append(event)
        try:
            atomic_json(self.path, self.record_data)
        except Exception as exc:
            # A receipt failure must not change the transport's command outcome:
            # the in-memory event remains available to the caller and a later
            # append may repair the durable record.
            self.record_data.setdefault("write_errors", []).append(str(exc))
            if required:
                raise
        return event


def command_pairing_problems(events: list[dict]) -> tuple[list[str], bool]:
    """Pair each command intent with its own outcome, never with an older one.

    Malformed event fields are reported instead of being coerced or hashed: an
    unhashable stage/device/command or an unrecognized outcome status keeps the
    receipt conservative. New journals link the outcome to its intent by event
    identifier. Legacy journals get a conservative LIFO fallback per
    device/command pair: an older outcome never closes a newer, still-open
    intent.
    """
    problems: list[str] = []
    ambiguous = False
    command_events: list[dict] = []
    for index, event in enumerate(events):
        stage = event.get("stage")
        if not isinstance(stage, str):
            problems.append(f"journal event {index} has no valid stage")
            continue
        if stage not in _COMMAND_STAGES:
            continue
        device = event.get("device")
        command = event.get("command")
        if not isinstance(device, str) or not device:
            problems.append(f"command event {index} has no valid device")
        if not isinstance(command, str) or not command:
            problems.append(f"command event {index} has no valid command")
        if "command_sha256" in event and not _valid_command_digest(
            event["command_sha256"], command
        ):
            problems.append(f"command event {index} has an invalid digest")
        if stage == "command_outcome":
            status = event.get("status")
            if not isinstance(status, str) or status not in _COMMAND_OUTCOMES:
                problems.append(f"command outcome {index} has an unrecognized status")
                ambiguous = True
            elif status == "unknown":
                ambiguous = True
        command_events.append(event)
    identified = bool(command_events) and all(
        isinstance(event.get("event_id"), str) for event in command_events
    )
    if identified:
        starts: dict[str, dict] = {}
        closed: set[str] = set()
        for event in command_events:
            if not _valid_command_digest(event.get("command_sha256"), event.get("command")):
                problems.append("command event has no valid digest")
        for event in command_events:
            if event["stage"] == "command_started":
                event_id = event["event_id"]
                if event_id in starts:
                    problems.append("command intent has no unique identifier")
                    continue
                starts[event_id] = event
                continue
            start_id = event.get("started_event_id")
            start = starts.get(start_id) if isinstance(start_id, str) else None
            if start is None:
                problems.append("command outcome has no matching intent")
                continue
            if start_id in closed:
                problems.append("command intent has more than one outcome")
            closed.add(start_id)
            if event.get("device") != start.get("device") or event.get(
                "command_sha256"
            ) != start.get("command_sha256"):
                problems.append("command outcome differs from its intent")
        for event_id, event in starts.items():
            if event_id not in closed:
                problems.append(
                    "command intent without its own outcome: "
                    + str(event.get("command", "<unknown>"))
                )
        return problems, ambiguous

    if any(event.get("event_id") for event in command_events):
        problems.append("journal mixes identified and unidentified command events")
    pending: dict[tuple[str, str], list[dict]] = {}
    for event in command_events:
        device = event.get("device")
        command = event.get("command")
        # The key must stay hashable; malformed fields were already reported.
        if not isinstance(device, str) or not isinstance(command, str):
            continue
        key = (device, command)
        if event["stage"] == "command_started":
            pending.setdefault(key, []).append(event)
            continue
        queue = pending.get(key)
        if not queue:
            problems.append("command outcome has no matching intent")
            continue
        # The newest open intent owns this outcome; an older outcome must not
        # hide a newer start that never received its own outcome.
        started = queue.pop()
        if (
            isinstance(event.get("command_sha256"), str)
            and isinstance(started.get("command_sha256"), str)
            and event["command_sha256"] != started["command_sha256"]
        ):
            problems.append("command outcome differs from its intent")
    if any(pending.values()):
        problems.append("command intent without its own outcome")
    return problems, ambiguous


def inspect_recovery_plan(output_root: Path, operation: str | None = None):
    """Read an incomplete journal and describe inspection-only recovery.

    This function deliberately never opens a console or replays a command. A
    missing, malformed, or unfinished record is reported as unverified/unknown.
    """
    if operation is None:
        directory = Path(output_root)
        if directory.name == "journal.json":
            directory = directory.parent
        operation = directory.name
    else:
        directory = Path(output_root) / ".deployment-receipts" / operation
    journal = operation_json(directory / "journal.json")
    if not isinstance(journal, dict):
        return incomplete_operation(operation, directory)
    events = journal.get("events")
    if not isinstance(events, list) or not all(isinstance(event, dict) for event in events):
        return incomplete_operation(operation, directory)
    problems, ambiguous = command_pairing_problems(events)
    journal_operation = journal.get("operation_id")
    if not isinstance(journal_operation, str) or journal_operation != operation:
        problems.append("journal identity is missing or differs from the inspected operation")
    completed_events = [event for event in events if event.get("stage") == "completed"]
    completed_event = completed_events[0] if len(completed_events) == 1 else None
    if len(completed_events) > 1:
        problems.append("journal has more than one completed event")
    persistence_failures = bool(journal.get("write_errors")) or any(
        isinstance(event.get("stage"), str) and event["stage"] in _RECEIPT_FAILURE_STAGES
        for event in events
    )
    if persistence_failures:
        problems.append("a journal, result or transcript write failed")
    result = journal.get("result")
    if completed_event is not None and isinstance(result, dict):
        result_operation = result.get("operation_id")
        if not isinstance(result_operation, str) or result_operation != operation:
            problems.append("result identity is missing or differs from the inspected operation")
    # A completed event alone is insufficient: the final consolidation must
    # have made the journal self-describing and point at an atomic result.
    completed = (
        completed_event is not None
        and completed_event.get("status") == "verified"
        and journal.get("status") == "completed"
        and isinstance(result, dict)
        and not persistence_failures
    )
    recorded_devices = journal.get("devices")
    devices: list[str] = []
    if isinstance(recorded_devices, list):
        for device in recorded_devices:
            if not isinstance(device, str) or not device:
                problems.append("journal device identity is invalid")
                continue
            if device in devices:
                problems.append("journal device identity is duplicated: " + device)
                continue
            devices.append(device)
    elif recorded_devices is not None:
        problems.append("journal device identities are invalid")
    if completed_event is not None:
        try:
            durable_result = unique_json(directory / "result.json")
        except (OSError, ValueError, ConsoleError):
            problems.append("result receipt is missing or unreadable")
        else:
            if durable_result != result:
                problems.append("result receipt differs from the journal record")
        for device in devices:
            try:
                transcript = unique_json(directory / (device + "-transcript.json"))
            except (OSError, ValueError, ConsoleError):
                problems.append("transcript receipt is missing or unreadable: " + device)
            else:
                if not isinstance(transcript, list):
                    problems.append("transcript receipt is invalid: " + device)
    targets = journal.get("targets")
    if not isinstance(targets, dict):
        targets = {}
    target_identities: dict[str, set[str]] = {}
    for event in events:
        if event.get("stage") != "target_verified":
            continue
        target_status = event.get("status")
        target_device = event.get("device")
        if not isinstance(target_status, str):
            problems.append("target event has no valid status")
            continue
        if not isinstance(target_device, str) or not target_device:
            problems.append("target event has no valid device")
            continue
        if target_status != "verified":
            continue
        vm_uuid = event.get("vm_uuid")
        if not isinstance(vm_uuid, str) or not vm_uuid:
            problems.append("verified target event has no valid vm_uuid")
            continue
        target_identities.setdefault(target_device, set()).add(vm_uuid)
    for target_device, identities in target_identities.items():
        if len(identities) > 1:
            problems.append("target identity conflicts with another event: " + target_device)
            continue
        recorded_target = targets.get(target_device)
        if recorded_target is None:
            continue
        if not isinstance(recorded_target, dict):
            problems.append("journal target identity is invalid: " + target_device)
            continue
        recorded_uuid = recorded_target.get("vm_uuid")
        if recorded_uuid is not None and (
            not isinstance(recorded_uuid, str) or recorded_uuid not in identities
        ):
            problems.append("journal target identity differs from its event: " + target_device)
    verified_targets = set(target_identities)
    # Recorded native evidence needs a completed native receipt and an identity
    # for every device. A synthetic fixture, prior history, or a bare completed
    # event is never promoted to current native verification.
    recorded_native = bool(
        completed
        and completed_event.get("native") is True
        and devices
        and all(device in verified_targets for device in devices)
        and all(
            isinstance(targets.get(device), dict)
            and isinstance(targets[device].get("vm_uuid"), str)
            and targets[device]["vm_uuid"]
            for device in devices
        )
    )
    receipt_intact = recorded_native and not problems and not ambiguous
    # Configuration and persistence are independent recorded outcomes: an
    # explicit false stays false, and a native receipt never implies current
    # confirmation because no live state is rechecked here.
    recorded_configuration_verified = bool(
        receipt_intact
        and completed_event.get("configuration_verified") is True
        and result.get("configuration_verified") is True
    )
    recorded_persistence_verified = bool(
        receipt_intact
        and completed_event.get("persistence_verified") is True
        and result.get("persistence_verified") is True
    )
    status = (
        "unknown" if problems or ambiguous else ("verified" if receipt_intact else "unverified")
    )
    return {
        "status": status,
        "operation_id": operation,
        "receipt_directory": str(directory),
        "journal": journal,
        "recorded_status": completed_event.get("status") if completed_event else None,
        "evidence_level": (
            "native_receipt_recorded" if receipt_intact else "recorded_receipt_only"
        ),
        # Verification now requires a current identity/state check; history only
        # records what the earlier receipt claimed.
        "native_verified": False,
        "recorded_native_verified": receipt_intact,
        "recorded_configuration_verified": recorded_configuration_verified,
        "recorded_persistence_verified": recorded_persistence_verified,
        "problems": problems,
        "recovery_plan": {
            "action": "inspect_only",
            "replay_commands": False,
            "requires_manual_reconciliation": True,
        },
        "current_state_rechecked": False,
        "configuration_verified": False,
        "persistence_verified": False,
        "full_live_gate_passed": False,
    }
