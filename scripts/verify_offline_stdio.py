"""Prove the installed checkout serves the offline MCP contract over real stdio.

The script starts the ``mcp-hcl`` console script installed for the running
interpreter as a child process and drives it with the MCP Python client. It
reuses the reviewed stdio probe from ``artifact_probe.py``: a synthetic
HCL-like install tree is created in a temporary directory, live-write variables
are removed from the child environment, one offline planning call is made, and
three representative state-changing tools must be refused with
``writes_disabled``. No real HCL installation, device, serial port or network
peer is involved.

Run it outside the guarded acceptance runner (it starts a subprocess), as its
own CI step:

    python scripts/verify_offline_stdio.py --receipt work/stdio-smoke/receipt.json
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import platform
import shutil
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent


def load_support():
    """Import sibling scripts and the independent contract inventory."""
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    tests_dir = str(REPO_ROOT / "tests")
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    import artifact_probe
    import contract_inventory
    import run_software_verification

    return artifact_probe, contract_inventory, run_software_verification


def find_console_script(probe, name: str = "mcp-hcl") -> Path | None:
    """Locate the console script installed for the running interpreter.

    A virtualenv places it beside the interpreter (Scripts on Windows, bin on
    POSIX). setup-python on Windows keeps a ``Scripts`` subdirectory next to
    python.exe, so that layout is accepted as well. PATH is a last resort.
    """
    parent = Path(sys.executable).resolve().parent
    candidates: list[Path] = []
    found = probe.console_script_path(name)
    if found is not None:
        candidates.append(Path(found))
    candidates.extend(
        parent / folder / f"{name}{suffix}"
        for folder in ("Scripts", "bin")
        for suffix in (".exe", "")
    )
    on_path = shutil.which(name)
    if on_path:
        candidates.append(Path(on_path))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def evaluate_contract(
    contract: dict,
    expected_version: str,
    tools,
    resources,
    write_gate_tools,
) -> list[dict]:
    """Return named pass/fail checks for a raw ``artifact_probe`` stdio contract."""
    checks: list[dict] = []

    def add(name: str, passed: bool, **detail) -> None:
        row: dict = {"name": name, "passed": bool(passed)}
        row.update(detail)
        checks.append(row)

    server_info = contract.get("server_info") or {}
    add(
        "initialize",
        server_info.get("name") == "mcp-hcl" and server_info.get("version") == expected_version,
        server_info=server_info,
    )
    expected_tools = sorted(tools)
    actual_tools = list(contract.get("tool_names") or [])
    add(
        "tool_contract",
        actual_tools == expected_tools,
        expected_count=len(expected_tools),
        actual_count=len(actual_tools),
        missing=sorted(set(expected_tools) - set(actual_tools)),
        unexpected=sorted(set(actual_tools) - set(expected_tools)),
    )
    expected_resources = sorted(resources)
    actual_resources = list(contract.get("resource_uris") or [])
    add(
        "resource_contract",
        actual_resources == expected_resources,
        expected_count=len(expected_resources),
        actual_count=len(actual_resources),
        actual=actual_resources,
    )
    capabilities = contract.get("capabilities") or {}
    backend = contract.get("backend_capabilities") or {}
    add(
        "capabilities_resource",
        capabilities.get("version") == expected_version
        and capabilities.get("live_gate", {}).get("full_live_gate_passed") is False
        and backend.get("write_verbs_enabled") is False
        and backend.get("console_exec_enabled") is False
        and backend.get("full_live_gate_passed") is False,
        version=capabilities.get("version"),
        live_gate=capabilities.get("live_gate"),
        write_verbs_enabled=backend.get("write_verbs_enabled"),
        console_exec_enabled=backend.get("console_exec_enabled"),
    )
    offline_plan = contract.get("offline_plan") or {}
    add(
        "offline_planning_call",
        offline_plan.get("valid") is True and (offline_plan.get("device_count") or 0) > 0,
        offline_plan=offline_plan,
    )
    write_gate = contract.get("write_gate") or {}
    refused = {
        tool_name: row
        for tool_name, row in write_gate.items()
        if row.get("status") == "rejected"
        and "writes_disabled" in (row.get("codes") or [])
        and row.get("full_live_gate_passed") is False
    }
    add(
        "default_write_gate_refused",
        set(write_gate) == set(write_gate_tools) and len(refused) == len(write_gate),
        write_gate=write_gate,
        expected_tools=sorted(write_gate_tools),
    )
    return checks


def build_receipt() -> dict:
    """Run the installed console-script smoke and return its full receipt."""
    import mcp_hcl

    artifact_probe, contract_inventory, runner = load_support()
    checks: list[dict] = []

    def add(name: str, passed: bool, **detail) -> None:
        row: dict = {"name": name, "passed": bool(passed)}
        row.update(detail)
        checks.append(row)

    expected_version = mcp_hcl.__version__
    import_path = str(Path(mcp_hcl.__file__).resolve())
    dist_version = importlib.metadata.version("mcp-hcl")
    add(
        "distribution_version_matches",
        dist_version == expected_version,
        distribution_version=dist_version,
        module_version=expected_version,
    )
    add(
        "import_from_checkout",
        Path(import_path).is_relative_to((REPO_ROOT / "src").resolve()),
        import_path=import_path,
        expected_root=str((REPO_ROOT / "src").resolve()),
    )
    script = find_console_script(artifact_probe)
    add("console_script_installed", script is not None, expected_console_script="mcp-hcl")
    contract = None
    if script is not None:
        try:
            with tempfile.TemporaryDirectory(prefix="mcp-hcl-stdio-") as temporary:
                contract = asyncio.run(artifact_probe.stdio_contract(Path(temporary), script))
        except Exception as error:  # noqa: BLE001 - record any probe failure as evidence
            add("stdio_contract", False, error=f"{type(error).__name__}: {error}")
        else:
            add("stdio_contract", True, command=str(script))
            checks.extend(
                evaluate_contract(
                    contract,
                    expected_version,
                    contract_inventory.TOOLS,
                    contract_inventory.RESOURCES,
                    artifact_probe.REQUIRED_WRITE_GATE_CALLS,
                )
            )
    receipt = {
        "schema_version": 1,
        "probe": "offline_stdio_smoke",
        "python": sys.version,
        "executable": sys.executable,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "repo_root": str(REPO_ROOT),
        "import_path": import_path,
        "mcp_hcl_version": expected_version,
        "distribution_version": dist_version,
        "console_script": str(script) if script is not None else None,
        "executor": runner.build_executor(),
        "commit": runner.git_metadata(REPO_ROOT),
        "environment": {
            "MCP_HCL_ALLOW_LIVE_WRITE": os.environ.get("MCP_HCL_ALLOW_LIVE_WRITE"),
            "child_environment": "MCP_HCL_*, MCP_SOFTWARE_* and PYTHONPATH removed by artifact_probe.clean_environment()",
            "hcl_install_tree": "synthetic temporary directory",
            "backend_port": 16666,
            "note": "backend port is not listening; only offline calls are made",
        },
        "contract": contract,
        "checks": checks,
        "passed": bool(checks) and all(row["passed"] for row in checks),
        "full_live_gate_passed": False,
    }
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--receipt",
        type=Path,
        default=REPO_ROOT / "work" / "stdio-smoke" / "receipt.json",
        help="where to write the JSON receipt",
    )
    args = parser.parse_args(argv)
    os.environ["MCP_HCL_ALLOW_LIVE_WRITE"] = "0"
    receipt = build_receipt()
    args.receipt.parent.mkdir(parents=True, exist_ok=True)
    args.receipt.write_text(json.dumps(receipt, indent=2, ensure_ascii=False), encoding="utf-8")
    failed = [row["name"] for row in receipt["checks"] if not row["passed"]]
    print(
        json.dumps(
            {
                "probe": receipt["probe"],
                "passed": receipt["passed"],
                "checks": len(receipt["checks"]),
                "failed": failed,
                "console_script": receipt["console_script"],
                "import_path": receipt["import_path"],
                "commit": receipt["commit"],
                "receipt": str(args.receipt.resolve()),
            },
            ensure_ascii=False,
        )
    )
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
