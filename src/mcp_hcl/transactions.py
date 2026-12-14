"""Shared bounded console exchanges and durable operation receipt helpers.

Legacy NAT error codes/messages are preserved for existing callers.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from uuid import uuid4

from mcp_hcl.console import ConsoleError
from mcp_hcl.runtime_binding import unlinked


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
    return {
        "status": "unverified",
        "operation_id": operation,
        "receipt_directory": str(directory),
        "current_state_rechecked": False,
        "configuration_verified": False,
        "persistence_verified": False,
        "full_live_gate_passed": False,
        "errors": [
            {
                "code": "operation_record_incomplete",
                "message": "Prior operation history is missing or invalid; no commands were replayed",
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
        atomic_json(self.path, self.record_data)

    def record(
        self, stage: str, *, status: str = "verified", device=None, required=False, **details
    ):
        event = {"stage": stage, "status": status}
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
    if not isinstance(events, list):
        return incomplete_operation(operation, directory)
    completed_event = any(
        isinstance(event, dict)
        and event.get("stage") == "completed"
        and event.get("status") == "verified"
        for event in events
    )
    persistence_failures = bool(journal.get("write_errors")) or any(
        isinstance(event, dict)
        and event.get("stage") in {"result_write_failed", "transcript_write_failed"}
        for event in events
    )
    # A completed event alone is insufficient: the final consolidation must
    # have made the journal self-describing and point at an atomic result.
    completed = (
        completed_event
        and journal.get("status") == "completed"
        and isinstance(journal.get("result"), dict)
        and not persistence_failures
    )
    unknown = any(
        isinstance(event, dict)
        and event.get("stage") == "command_outcome"
        and event.get("status") == "unknown"
        for event in events
    )
    started = {
        (event.get("device"), event.get("command"))
        for event in events
        if isinstance(event, dict) and event.get("stage") == "command_started"
    }
    outcomes = {
        (event.get("device"), event.get("command"))
        for event in events
        if isinstance(event, dict) and event.get("stage") == "command_outcome"
    }
    unknown = unknown or bool(started - outcomes) or persistence_failures
    status = "verified" if completed else ("unknown" if unknown else "unverified")
    return {
        "status": status,
        "operation_id": operation,
        "receipt_directory": str(directory),
        "journal": journal,
        "recovery_plan": {
            "action": "inspect_only",
            "replay_commands": False,
            "requires_manual_reconciliation": not completed,
        },
        "current_state_rechecked": False,
        "configuration_verified": completed,
        "persistence_verified": completed,
        "full_live_gate_passed": False,
    }
