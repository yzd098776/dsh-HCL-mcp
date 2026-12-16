"""Explicit test selection for the offline software suites.

Windows runs the complete suite. The Ubuntu lanes deliberately run only the
whitelisted POSIX-safe modules below: several Windows modules import
``msvcrt``/``ctypes.WinDLL`` named-pipe helpers at import time or invoke
``powershell.exe`` and Win32 process identity checks unconditionally.

Every ``tests/test_*.py`` module must be classified in exactly one of the two
collections. Adding an unclassified module is an error rather than silently
dropping it from (or leaking it into) the Linux suite. The regression tests in
``tests/test_ci_evidence.py`` enforce that partition and the workflow wiring.
"""

from __future__ import annotations

import platform
from collections.abc import Iterable

WINDOWS_FULL = "windows-full"
LINUX_OFFLINE = "linux-offline"
SUITES = (WINDOWS_FULL, LINUX_OFFLINE)
AUTO = "auto"

# Explicit Linux whitelist: offline, synthetic-fixture tests whose code paths
# use only POSIX-safe filesystem, process and stdio behaviour. Tests with
# in-module ``skipUnless(os.name == "nt")`` guards (test_path_safety,
# test_050_evidence, test_project_maintenance) are included because their
# native-only cases skip cleanly; their remaining cases are portable.
LINUX_OFFLINE_MODULES: tuple[str, ...] = (
    "test_040_console",
    "test_040_deployment",
    "test_040_evidence",
    "test_040_offline",
    "test_050_bundle",
    "test_050_evidence",
    "test_050_wireless",
    "test_acl_extended",
    "test_acl_named",
    "test_acl_persistence",
    "test_acl_removal",
    "test_address_observation",
    "test_api_compatibility",
    "test_artifact_verification",
    "test_backend",
    "test_backend_verbs",
    "test_basic_console_probe",
    "test_build_pipeline",
    "test_catalog",
    "test_ci_evidence",
    "test_generation",
    "test_geometry",
    "test_interface_tuning",
    "test_mcp_contract",
    "test_nat_modes",
    "test_nat_transactions",
    "test_netstream_transactions",
    "test_new_sdk",
    "test_offline",
    "test_p0_live_target",
    "test_parity",
    "test_path_safety",
    "test_planning",
    "test_planning_fidelity",
    "test_policy",
    "test_project",
    "test_project_build",
    "test_project_maintenance",
    "test_reconciliation",
    "test_release_gate",
    "test_reproduction_goals",
    "test_runtime",
    "test_security_audit",
    "test_stdio",
    "test_switch_security",
    "test_topology",
    "test_topology_graph",
    "test_transaction_failures",
    "test_vlan_network",
)

# Windows-only modules, with the concrete reason each is excluded from Linux.
WINDOWS_ONLY_MODULES: dict[str, str] = {
    "test_console": (
        "imports msvcrt and calls ctypes.WinDLL(kernel32) at module import; "
        "real Win32 named pipes are required"
    ),
    "test_console_diagnostics": (
        "imports test_console's msvcrt/WinDLL named-pipe helpers at module import"
    ),
    "test_console_ownership": (
        "imports test_console's NamedPipeServer and exercises Win32 named pipes/WinDLL"
    ),
    "test_inspection": (
        "imports test_console's NamedPipeServer; named-pipe inspection requires Win32 pipes"
    ),
    "test_050_environment": (
        "invokes powershell.exe unchanged; environment inspection uses Windows PowerShell"
    ),
    "test_lab_account_plan": (
        "invokes powershell.exe and ctypes.WinDLL(kernel32) unconditionally for "
        "Windows account/process planning"
    ),
    "test_live_gate_script": (
        "Windows PowerShell gate-script preflight; the module is skipped unless "
        "os.name == 'nt' and powershell.exe exists"
    ),
    "test_p0": (
        "LabVerdictTests invokes powershell.exe unconditionally to run Windows PowerShell scripts"
    ),
    "test_gui_identity": (
        "GuiProfileLease takes an msvcrt lock on Windows and raises native_windows_required "
        "on other systems; identity probing uses ctypes.WinDLL/Windows PowerShell"
    ),
    "test_gui_relay": (
        "HclGuiRelay acquires GuiProfileLease and invokes Windows PowerShell; the native "
        "isolated-project relay is Windows-only"
    ),
}

_LINUX_SET = frozenset(LINUX_OFFLINE_MODULES)
_WINDOWS_ONLY_SET = frozenset(WINDOWS_ONLY_MODULES)


def resolve_suite(suite: str, system: str | None = None) -> str:
    """Resolve ``auto`` and reject a suite that does not match the host."""

    current = platform.system() if system is None else system
    if suite == AUTO:
        if current == "Windows":
            return WINDOWS_FULL
        if current == "Linux":
            return LINUX_OFFLINE
        raise ValueError(f"no offline test suite is defined for {current!r}")
    if suite not in SUITES:
        raise ValueError(f"unknown offline suite {suite!r}; expected one of {(*SUITES, AUTO)}")
    expected = "Windows" if suite == WINDOWS_FULL else "Linux"
    if current != expected:
        raise ValueError(f"suite {suite!r} requires {expected}, not {current!r}")
    return suite


def select_modules(modules: Iterable[str], *, suite: str, system: str | None = None) -> list[str]:
    """Return the ordered modules for ``suite`` and verify the full partition."""

    available = sorted(set(modules))
    selected_suite = resolve_suite(suite, system)
    classified = _LINUX_SET | _WINDOWS_ONLY_SET
    unclassified = sorted(set(available) - classified)
    if unclassified:
        raise ValueError(
            "unclassified test modules (add each to LINUX_OFFLINE_MODULES or "
            "WINDOWS_ONLY_MODULES in scripts/offline_suite.py): " + ", ".join(unclassified)
        )
    if selected_suite == LINUX_OFFLINE:
        missing = sorted(_LINUX_SET - set(available))
        if missing:
            raise ValueError(
                "whitelisted Linux test modules are missing from tests/: " + ", ".join(missing)
            )
        return [name for name in available if name in _LINUX_SET]
    return available


def suite_summary(system: str | None = None) -> dict[str, object]:
    """Return the static suite definition for receipts and diagnostic output."""

    current = platform.system() if system is None else system
    return {
        "system": current,
        "windows_full": len(_LINUX_SET | _WINDOWS_ONLY_SET),
        "linux_offline": len(LINUX_OFFLINE_MODULES),
        "windows_only": sorted(WINDOWS_ONLY_MODULES),
    }
