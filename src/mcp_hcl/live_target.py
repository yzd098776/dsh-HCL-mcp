"""Canonical identity for one staged HCL device and its live console.

Every live entrypoint -- the raw console tool, read-only inspection, batch
deployment, policy/feature apply and restore -- resolves the same
:class:`LiveTarget` here.  A caller-supplied pipe, telnet URL or topology/device
pair is only an address *hint*: it is matched against the staged project
bindings before any byte is written, and the connected channel is re-checked
immediately before every command.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_RECEIPTS = (
    "MCPArtifacts/bindings.json",
    "MCPArtifacts/stage-receipt.json",
)

# Fields whose change makes the old target unusable.  ``lease_epoch`` is an
# operation marker (it changes on every new channel), not target identity.
_IDENTITY_FIELDS = (
    "project_path",
    "project_fingerprint",
    "project_file",
    "project_sha256",
    "topology",
    "plan_id",
    "device_id",
    "stage_receipt_id",
    "stage_receipt_sha256",
    "vm_uuid",
    "configuration_disk_uuid",
    "endpoint",
    "pipe",
    "owner_sid",
    "windows_session",
    "listener_pid",
    "listener_start_time",
    "listener_port",
)

EVIDENCE_KEYS = (
    "console_server_pid",
    "console_transport",
    "telnet_port",
    "listener_image",
    "listener_session",
    "listener_owner_sid",
    "bridge_pipe",
    "bridge_log",
    "bridge_log_mtime",
    "bridge_log_sha256",
    "bridge_evidence",
    "stage_receipt_path",
    "runtime_identity_complete",
)


@dataclass(frozen=True)
class LiveTarget(Mapping[str, Any]):
    """Immutable, mapping-compatible identity snapshot shared by live entrypoints.

    ``extra`` preserves compatibility with evidence fields added by a verifier,
    while identity-bearing fields remain explicit and typed here.
    """

    project_path: str
    project_fingerprint: str
    project_file: str
    project_sha256: str
    topology: str
    plan_id: str
    device_id: int
    stage_receipt_id: str
    stage_receipt_sha256: str
    vm_name: str
    vm_uuid: str
    vm_descriptor: str
    descriptor_sha256: str
    configuration_disk: str
    configuration_disk_uuid: str
    configuration_disk_binding: str
    endpoint: str
    pipe: str
    owner_sid: str
    windows_session: int | None = None
    listener_pid: int | None = None
    listener_start_time: str | None = None
    listener_port: int | None = None
    lease_epoch: str | None = None
    source: str = "staged_project_binding"
    evidence_level: str = "staged_and_runtime_identity"
    external_client_count: int | None = None
    exclusive_consumer_verified: bool = False
    runtime_isolation_verified: bool = False
    verified_scope: str = "running_vm_descriptor_and_staged_config_disk_only"
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False)

    def as_dict(self) -> dict[str, Any]:
        value = {item.name: getattr(self, item.name) for item in fields(self) if item.name != "extra"}
        value.update(self.extra)
        return value

    def __getitem__(self, key: str) -> Any:
        if key in self.extra:
            return self.extra[key]
        if key in {item.name for item in fields(self) if item.name != "extra"}:
            return getattr(self, key)
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self.as_dict())

    def __len__(self) -> int:
        return len(self.as_dict())

    def with_updates(self, **updates: Any) -> "LiveTarget":
        known = {item.name for item in fields(self) if item.name != "extra"}
        direct = {key: value for key, value in updates.items() if key in known}
        extra = {**self.extra, **{key: value for key, value in updates.items() if key not in known}}
        return replace(self, **direct, extra=extra)

    def identity_key(self) -> tuple[Any, ...]:
        """Stable fields that must not change over a connection/command."""
        return tuple(getattr(self, name) for name in _IDENTITY_FIELDS)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def project_fingerprint(document) -> str:
    """Hash the staged .net plus every receipt that authorises its bindings."""

    digest = hashlib.sha256()
    entries = [("project", Path(document.net_path))]
    for relative in PROJECT_RECEIPTS:
        path = Path(document.directory) / relative
        if path.is_file() and not path.is_symlink():
            entries.append((relative, path))
    for label, path in entries:
        digest.update(label.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(path.read_bytes())
        digest.update(b"\x00")
    return digest.hexdigest()


def stage_evidence(document) -> tuple[str, str]:
    path = Path(document.directory) / "MCPArtifacts/stage-receipt.json"
    if not path.is_file() or path.is_symlink():
        return "", ""
    data = path.read_bytes()
    try:
        metadata = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "", ""
    return str(metadata.get("operation_id", "")), _sha256(data)


def load_staged_bindings(store, document) -> dict[str, dict[str, Any]]:
    """Read and validate ``MCPArtifacts/bindings.json`` for a staged project."""

    if not Path(document.directory).is_relative_to(store.output_root):
        raise ValueError("Only staged projects may be used for live operation")
    path = Path(document.directory) / "MCPArtifacts/bindings.json"
    stage = Path(document.directory) / "MCPArtifacts/stage-receipt.json"
    for item in (path, stage):
        if not item.is_file() or item.is_symlink():
            raise ValueError("Fresh stage/bindings receipts are required")
    metadata = json.loads(stage.read_text(encoding="utf-8"))
    if Path(metadata["project_file"]).resolve() != Path(document.net_path).resolve():
        raise ValueError("Stage identity mismatch")
    rows = json.loads(path.read_text(encoding="utf-8"))["devices"]
    actual = {item["name"]: item for item in document.summary()["devices"]}
    if len({item["plan_id"] for item in rows}) != len(rows):
        raise ValueError("Duplicate staged device binding")
    for binding in rows:
        if actual.get(binding["name"], {}).get("device_id") != binding["device_id"]:
            raise ValueError("Device binding does not match the staged .net")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", binding["plan_id"]):
            raise ValueError("Invalid plan ID")
    return {item["plan_id"]: item for item in rows}


def _party(topology: str, device_id: int) -> tuple[str, str]:
    """Return the canonical (pipe, telnet endpoint) for one topology device."""

    from mcp_hcl.console import endpoint, telnet_endpoint

    return endpoint(topology, device_id), telnet_endpoint(topology, device_id)


def _endpoint_hint(endpoint_value: str, target: LiveTarget) -> str:
    """Match one caller address against the canonical target, or raise."""

    from mcp_hcl.console import describe

    location = describe(endpoint_value)
    if location["transport"] == "telnet":
        if location.get("port") != target.listener_port and target.listener_port is not None:
            _conflict("endpoint", endpoint_value, target.endpoint)
        canonical = describe(target.endpoint)
        if canonical["transport"] == "telnet" and location.get("port") != canonical.get("port"):
            _conflict("endpoint", endpoint_value, target.endpoint)
        return target.endpoint
    if str(endpoint_value).casefold() != target.pipe.casefold():
        _conflict("pipe", endpoint_value, target.pipe)
    return target.pipe


def _conflict(field_name: str, observed: Any, expected: Any) -> None:
    from mcp_hcl.console import ConsoleError

    raise ConsoleError(
        "Live target address does not match the staged binding",
        code="target_identity_conflict",
        detail={
            "stage": "target_resolution",
            "field": field_name,
            "observed": str(observed),
            "expected": str(expected),
            "command_outcome": "not_sent",
        },
    )


def _differences(expected: Mapping[str, Any], observed: Mapping[str, Any]) -> dict[str, Any]:
    changed = {}
    for name in _IDENTITY_FIELDS:
        if name not in observed:
            continue
        before, after = expected.get(name), observed.get(name)
        if before is None or after is None:
            if before != after:
                changed[name] = (before, after)
            continue
        if str(before).casefold() != str(after).casefold():
            changed[name] = (before, after)
    return changed


class TargetResolver:
    """Single staged-project resolver shared by every live entrypoint."""

    def __init__(self, store, *, runtime=None, native: bool = True):
        self.store = store
        self.runtime = runtime
        self.native = native

    # -- project / binding -------------------------------------------------
    def bindings(self, project_path: str):
        document = self.store._open(project_path)
        return document, load_staged_bindings(self.store, document)

    def find_binding(self, bindings, device: str | None, device_id: int | None = None):
        if device is not None:
            rows = [
                (identifier, binding)
                for identifier, binding in bindings.items()
                if identifier == device or binding.get("name") == device
            ]
        elif device_id is not None:
            rows = [
                (identifier, binding)
                for identifier, binding in bindings.items()
                if int(binding["device_id"]) == int(device_id)
            ]
        else:
            rows = []
        if len(rows) != 1:
            raise ValueError("Select one exact staged plan ID, device name or device id")
        return rows[0]

    def bind(
        self,
        document,
        binding,
        topology: str,
        *,
        expected_uuid: str | None = None,
        verify_listener: bool = True,
    ) -> LiveTarget:
        device_id = int(binding["device_id"])
        pipe, telnet = _party(topology, device_id)
        if self.runtime is None:
            facts: dict[str, Any] = {}
            evidence = "staged_binding_only"
        elif self.native:
            facts = dict(
                self.runtime.resolve(
                    document, binding, topology, verify_listener=verify_listener
                )
            )
            evidence = str(
                facts.get("evidence_level")
                or ("staged_and_runtime_identity" if facts.get("vm_uuid") else "staged_binding_only")
            )
        else:
            facts = dict(self.runtime.resolve(document, binding, topology))
            evidence = str(facts.get("evidence_level") or "synthetic_binding_only")
        if expected_uuid is not None and str(facts.get("vm_uuid", "")) != expected_uuid:
            from mcp_hcl.console import ConsoleError

            raise ConsoleError(
                "Recovery target VM identity changed",
                code="recovery_target_changed",
                detail={"command_outcome": "not_sent"},
            )
        stage_id, stage_sha = stage_evidence(document)
        target = LiveTarget(
            project_path=str(Path(document.directory).resolve()),
            project_fingerprint=project_fingerprint(document),
            project_file=str(Path(document.net_path).resolve()),
            project_sha256=_sha256(Path(document.net_path).read_bytes()),
            topology=str(topology),
            plan_id=str(binding.get("plan_id") or ""),
            device_id=device_id,
            stage_receipt_id=str(facts.get("stage_receipt_id") or stage_id),
            stage_receipt_sha256=str(facts.get("stage_receipt_sha256") or stage_sha),
            vm_name=str(facts.get("vm_name") or f"{topology}-device{device_id}"),
            vm_uuid=str(facts.get("vm_uuid") or ""),
            vm_descriptor=str(facts.get("vm_descriptor") or ""),
            descriptor_sha256=str(facts.get("descriptor_sha256") or ""),
            configuration_disk=str(facts.get("configuration_disk") or ""),
            configuration_disk_uuid=str(facts.get("configuration_disk_uuid") or ""),
            configuration_disk_binding=str(facts.get("configuration_disk_binding") or "staged"),
            endpoint=str(facts.get("endpoint") or facts.get("console_endpoint") or telnet),
            pipe=str(facts.get("pipe") or pipe),
            owner_sid=str(facts.get("owner_sid") or ""),
            windows_session=facts.get("windows_session"),
            listener_pid=facts.get("listener_pid", facts.get("console_server_pid")),
            listener_start_time=facts.get("listener_start_time"),
            listener_port=facts.get("listener_port", facts.get("telnet_port")),
            lease_epoch=facts.get("lease_epoch"),
            source="staged_project_binding",
            evidence_level=evidence,
            external_client_count=facts.get("external_client_count"),
            exclusive_consumer_verified=False,
            runtime_isolation_verified=bool(facts.get("runtime_isolation_verified", False)),
            verified_scope=str(
                facts.get("verified_scope") or "running_vm_descriptor_and_staged_config_disk_only"
            ),
            extra={
                key: facts[key]
                for key in EVIDENCE_KEYS
                if key in facts and facts[key] is not None
            },
        )
        return target

    def from_device(
        self, project_path: str, topology: str, device: str, *, expected_uuid=None
    ) -> LiveTarget:
        document, bindings = self.bindings(project_path)
        binding = self._one(bindings, device)
        return self.bind(document, binding, topology, expected_uuid=expected_uuid)

    def from_endpoint(
        self,
        endpoint_value: str,
        project_path: str,
        *,
        topology: str | None = None,
        device: str | None = None,
        expected_uuid: str | None = None,
    ) -> LiveTarget:
        """Resolve a pipe/telnet/topology address to the one staged target.

        The endpoint is never trusted as authority. Its topology (for a pipe) or
        device id (for either transport) only selects a staged binding; the
        canonical target fields are then compared back to the address.
        """

        from mcp_hcl.console import describe

        location = describe(endpoint_value)
        document, bindings = self.bindings(project_path)
        if device is None:
            if location.get("device") is None:
                raise ValueError("A topology/device hint is required for a bare telnet endpoint")
            binding = self.find_binding(bindings, None, location["device"])[1]
        else:
            binding = self._one(bindings, device)
        target_topology = topology or str(location.get("topology") or "")
        if not target_topology:
            raise ValueError("A topology is required to resolve this endpoint")
        target = self.bind(document, binding, target_topology, expected_uuid=expected_uuid)
        observed_topology = str(location.get("topology") or "")
        if observed_topology and observed_topology.casefold() != target.topology.casefold():
            _conflict("topology", observed_topology, target.topology)
        _endpoint_hint(endpoint_value, target)
        return target

    def _one(self, bindings, device: str):
        try:
            return self.find_binding(bindings, device)[1]
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    # -- verification ------------------------------------------------------
    def verify_channel(self, channel, target: LiveTarget | Mapping[str, Any]) -> dict[str, Any]:
        """Verify the connected console and return wire-safe identity evidence."""

        if self.runtime is None:
            raise ValueError("A runtime binding is required to verify a console channel")
        identity = dict(self.runtime.verify_pipe(channel, dict(target)))
        lease = getattr(channel, "lease", None)
        if lease is not None and getattr(lease, "epoch", None):
            identity["lease_epoch"] = lease.epoch
            channel.lease_epoch = lease.epoch
        identity["exclusive_consumer_verified"] = False
        identity["runtime_isolation_verified"] = False
        return identity

    def reverify(self, target: Mapping[str, Any]) -> dict[str, Any]:
        """Cheap re-check performed immediately before each command.

        This re-reads the staged receipts, the VM descriptor hash and the live
        listener identity, but deliberately does not run ``VBoxManage`` again
        (that full registered-VM observation happens once, at connect).
        """

        if self.runtime is None:
            return dict(target)
        observed = dict(target)
        document = self.store._open(target["project_path"])
        if Path(document.net_path).resolve() != Path(target["project_file"]).resolve():
            _conflict("project_file", document.net_path, target["project_file"])
        fingerprint = project_fingerprint(document)
        if fingerprint != target.get("project_fingerprint"):
            from mcp_hcl.console import ConsoleError

            raise ConsoleError(
                "Staged project identity changed before the command",
                code="target_identity_changed",
                detail={
                    "stage": "project_identity",
                    "field": "project_fingerprint",
                    "command_outcome": "not_sent",
                },
            )
        observed["project_fingerprint"] = fingerprint
        refresh = getattr(self.runtime, "reverify", None)
        if refresh is not None:
            observed.update(dict(refresh(dict(target))))
        changed = _differences(target, observed)
        if changed:
            from mcp_hcl.console import ConsoleError

            raise ConsoleError(
                "Live target identity changed before the command",
                code="target_identity_changed",
                detail={
                    "stage": "runtime_identity",
                    "fields": sorted(changed),
                    "command_outcome": "not_sent",
                },
            )
        return observed


class TargetGuard:
    """Per-command target revalidation and response-attribution guard.

    Attached to a persistent console after connect.  ``before_command`` runs
    after stale output is drained and before the command bytes are sent, so a
    failed check is provably ``not_sent``.  ``after_command`` detects a response
    stream shared with another telnet client and downgrades the outcome to
    ``unknown`` instead of reporting success.
    """

    def __init__(self, resolver: TargetResolver, target: Mapping[str, Any], *, native: bool = True):
        self.resolver = resolver
        self.target = dict(target)
        self.native = native
        self.shared = False

    def connected(self, channel) -> dict[str, Any]:
        """Prove the freshly opened channel serves this exact target.

        This is the connect-time half of the two checks: the command-time
        check in ``before_command`` runs again immediately before each send.
        """

        identity = self.resolver.verify_channel(channel, self.target)
        changed = _differences(self.target, identity)
        if changed:
            from mcp_hcl.console import ConsoleError

            raise ConsoleError(
                "Live target changed while the console was being opened",
                code="target_identity_changed",
                detail={
                    "stage": "connect_identity",
                    "fields": sorted(changed),
                    "command_outcome": "not_sent",
                },
            )
        self.target.update(identity)
        channel.target_identity = dict(self.target)
        return identity

    def before_command(self, channel) -> None:
        if not self.native:
            return
        # Re-bind the connected channel as well: the bridge can be recreated
        # between connect and this command.  A mismatch raises before send.
        channel_identity = self.resolver.verify_channel(channel, self.target)
        changed = _differences(self.target, channel_identity)
        if changed:
            from mcp_hcl.console import ConsoleError

            raise ConsoleError(
                "Live target changed before the command could be sent",
                code="target_identity_changed",
                detail={
                    "stage": "channel_identity",
                    "fields": sorted(changed),
                    "command_outcome": "not_sent",
                },
            )
        self.target.update(channel_identity)
        observed = self.resolver.reverify(self.target)
        self.target.update(observed)
        channel.target_identity = dict(self.target)
        count = self.target.get("external_client_count")
        channel.external_client_count = count
        if count:
            self.shared = True
            channel.console_shared = True
        channel.exclusive_consumer_verified = False

    def after_command(self, channel, command: str, raw: bytes) -> None:
        from mcp_hcl.cli_session import clean_text, response_interleaved

        count = getattr(channel, "external_client_count", None)
        if response_interleaved(clean_text(raw), command):
            from mcp_hcl.console import ConsoleError

            raise ConsoleError(
                "Console response is interleaved with another client; attribution is unknown",
                code="console_output_interleaved",
                detail={
                    "stage": "attribution",
                    "external_client_count": count,
                    "command_outcome": "unknown",
                },
            )
        channel.exclusive_consumer_verified = False


def make_guard(
    resolver: TargetResolver, target: Mapping[str, Any], *, native: bool = True
) -> TargetGuard:
    return TargetGuard(resolver, target, native=native)


def target_summary(target: Mapping[str, Any]) -> dict[str, Any]:
    """Return the non-secret evidence subset included in tool receipts."""

    keys = (
        "project_path",
        "project_file",
        "project_fingerprint",
        "topology",
        "plan_id",
        "device_id",
        "stage_receipt_id",
        "vm_name",
        "vm_uuid",
        "configuration_disk",
        "configuration_disk_uuid",
        "configuration_disk_binding",
        "endpoint",
        "pipe",
        "owner_sid",
        "windows_session",
        "listener_pid",
        "listener_start_time",
        "listener_port",
        "lease_epoch",
        "source",
        "evidence_level",
        "external_client_count",
        "exclusive_consumer_verified",
        "runtime_isolation_verified",
        "verified_scope",
    )
    summary = {key: target.get(key) for key in keys}
    summary.update(
        {
            key: target[key]
            for key in EVIDENCE_KEYS
            if key in target and target[key] is not None
        }
    )
    return summary


def utc_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, tz=__import__("datetime").timezone.utc).isoformat()
