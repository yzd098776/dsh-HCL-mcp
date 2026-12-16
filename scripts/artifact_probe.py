"""Prove an installed mcp-hcl distribution is complete and serves the contract.

``scripts/verify_release_artifacts.py`` copies this file into a throwaway
workspace outside the source tree and runs it with the interpreter of a fresh
virtual environment that installed the wheel or the sdist under test. The probe
therefore checks what a user actually receives from pip, not what an editable
checkout can import:

* ``mcp_hcl`` resolves from the venv's site-packages and the source tree is not
  on ``sys.path``;
* every installed package file matches the reviewed source manifest byte for
  byte, including the packaged data files;
* ``importlib.metadata`` reports the expected version and console entry points,
  every console script is installed and answers ``--help`` (plain and per
  subcommand for ``mcp-hcl-project``), ``pip check`` is clean and every direct
  dependency lives inside the venv;
* a real MCP stdio server started from the installed console script performs
  the initialize handshake, lists the 55-tool/6-resource contract, completes
  one offline planning call and refuses representative live writes while
  ``MCP_HCL_ALLOW_LIVE_WRITE`` is unset.

No HCL installation, device or network peer is contacted: the catalog is built
from a synthetic install tree and only offline calls are made. The result is a
JSON document; the exit code is 0 only when every check passed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

CALL_TIMEOUT_SECONDS = 60
REQUIRED_CONSOLE_SCRIPTS = {
    "mcp-hcl": "mcp_hcl.server:main",
    "mcp-hcl-lab": "mcp_hcl.lab_bundle:main",
    "mcp-hcl-project": "mcp_hcl.project_cli:main",
}
#: Help invocations every installed console script must answer without a project.
REQUIRED_CONSOLE_SCRIPT_HELP: dict[str, tuple[tuple[str, ...], ...]] = {
    "mcp-hcl-project": ((), ("preflight",), ("restage",)),
}
#: Representative state-changing verbs that must refuse to run by default.
REQUIRED_WRITE_GATE_CALLS = {
    "hcl_backend_topology": {
        "action": "open",
        "topology": "probe",
        "working_directory": "probe-workspace",
    },
    "hcl_device_power": {"device": 1},
    "hcl_console_exec": {"command": "display version", "device": 1},
}
#: Every check a passing probe must record exactly once and as ``True``.
REQUIRED_CHECKS: tuple[str, ...] = (
    "running_inside_virtual_environment",
    "import_path_inside_venv",
    "import_path_not_from_source_tree",
    "source_tree_not_on_sys_path",
    "distribution_version_matches_manifest",
    "module_version_matches_manifest",
    "console_entry_points_present",
    "console_scripts_installed",
    "console_script_help_smoke",
    "installed_package_matches_source_manifest",
    "pip_check_clean",
    "declared_dependencies_installed",
    "dependencies_snapshot_recorded",
    "venv_does_not_inherit_system_site_packages",
    "direct_dependencies_inside_venv",
    "stdio_contract",
    "stdio_initialize",
    "stdio_tool_contract",
    "stdio_resource_contract",
    "stdio_capabilities_resource",
    "stdio_offline_planning_call",
    "stdio_default_write_gate_refused",
    "required_checks_complete",
)
SYNTHETIC_DEVICE_CONFIG = (
    " version 7.1.064\n"
    "interface GigabitEthernet0/0\n"
    "interface GigabitEthernet0/1\n"
    "interface GigabitEthernet0/2\n"
    "interface Serial1/0\n"
    "interface NULL0\n"
)
SYNTHETIC_DEVICE_MODELS = ("MSR36-20", "S5820V2-54QS-GE", "PC")
SYNTHETIC_DEVICE_INFO = (
    "[PHY_PORT_VALUE]\n PHY_ETH_GE = 3\n PHY_SYNC = 56\n PHY_RADIO = 114\n"
    + "".join(
        f"[{name}]\n [[0]]\n  GE = PHY_ETH_GE\n [[1]]\n  GE = PHY_ETH_GE\n"
        " [[2]]\n  GE = PHY_ETH_GE\n"
        for name in ("MSR36", "S5800", "PC", "AC", "AP")
    )
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def check(rows: list[dict[str, Any]], name: str, passed: bool, **detail: Any) -> bool:
    row: dict[str, Any] = {"name": name, "passed": bool(passed)}
    row.update(detail)
    rows.append(row)
    return bool(passed)


def installed_package_files(package_root: Path) -> dict[str, str]:
    """Hash every installed package file, skipping interpreter cache artefacts."""
    files: dict[str, str] = {}
    for path in sorted(package_root.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        files[path.relative_to(package_root).as_posix()] = sha256_file(path)
    return files


def clean_environment() -> dict[str, str]:
    """Return an environment with no inherited import path or MCP_HCL overrides."""
    environment = dict(os.environ)
    for key in (
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONNOUSERSITE",
        "VIRTUAL_ENV",
    ):
        environment.pop(key, None)
    for key in [key for key in environment if key.startswith(("MCP_SOFTWARE_", "MCP_HCL_"))]:
        environment.pop(key, None)
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def venv_configuration(prefix: Path) -> dict[str, str]:
    """Read ``pyvenv.cfg`` so the receipt proves how the venv was created."""
    configuration: dict[str, str] = {}
    config_path = prefix / "pyvenv.cfg"
    if not config_path.is_file():
        return configuration
    for line in config_path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            configuration[key.strip()] = value.strip()
    return configuration


def synthetic_installation(root: Path) -> None:
    """Create the minimal HCL-like tree the catalog needs; never a real install."""
    (root / "devicecfgs").mkdir(parents=True)
    for model in SYNTHETIC_DEVICE_MODELS:
        (root / "devicecfgs" / f"{model}.cfg").write_text(SYNTHETIC_DEVICE_CONFIG, encoding="utf-8")
    (root / "version").mkdir()
    for image in ("ac", "ap"):
        (root / "version" / f"{image}.vmdk").write_bytes(b"synthetic image marker")
    (root / "deviceInfo.ini").write_text(SYNTHETIC_DEVICE_INFO, encoding="utf-8")


def console_script_path(name: str) -> Path | None:
    scripts = Path(sys.executable).parent
    for candidate in (scripts / f"{name}.exe", scripts / name):
        if candidate.is_file():
            return candidate
    return None


def console_script_help(scripts: dict[str, str | None]) -> dict[str, list[dict[str, Any]]]:
    """Run each installed console script's help so packaging mistakes show up."""
    results: dict[str, list[dict[str, Any]]] = {}
    for name, invocations in REQUIRED_CONSOLE_SCRIPT_HELP.items():
        rows: list[dict[str, Any]] = []
        executable = scripts.get(name)
        for arguments in invocations:
            command = [name, *arguments, "--help"]
            row: dict[str, Any] = {"command": command, "returncode": None, "ok": False}
            if not executable:
                row["error"] = "console script is not installed"
            else:
                try:
                    completed = subprocess.run(
                        [executable, *arguments, "--help"],
                        cwd=Path.cwd(),
                        env=clean_environment(),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=CALL_TIMEOUT_SECONDS,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as error:
                    row["error"] = f"{type(error).__name__}: {error}"
                else:
                    output = (completed.stdout + completed.stderr).strip()
                    row["returncode"] = completed.returncode
                    row["usage"] = "usage" in output.lower()
                    row["output"] = output[-300:]
                    row["ok"] = completed.returncode == 0 and row["usage"]
            rows.append(row)
        results[name] = rows
    return results


def parse_tool_result(result: Any) -> dict[str, Any]:
    """Return the JSON body of a tool result, preferring structured content."""
    if getattr(result, "isError", False):
        text = result.content[0].text if result.content else "<no content>"
        raise RuntimeError(f"tool call failed: {text}")
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    if result.content:
        return json.loads(result.content[0].text)
    return {}


async def stdio_contract(workspace: Path, command: Path) -> dict[str, Any]:
    """Start the installed console script over stdio and exercise the contract."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    install_root = workspace / "hcl-install"
    synthetic_installation(install_root)
    projects = workspace / "projects"
    projects.mkdir()
    staged = workspace / "staged"
    staged.mkdir()
    environment = clean_environment()
    environment.update(
        {
            "MCP_HCL_INSTALL_ROOT": str(install_root),
            "MCP_HCL_PROJECT_ROOTS": str(projects),
            "MCP_HCL_OUTPUT_ROOT": str(staged),
            # Nothing listens here; the probe only makes calls that never connect.
            "MCP_HCL_BACKEND_PORT": "16666",
            "MCP_HCL_LOG_LEVEL": "WARNING",
        }
    )
    parameters = StdioServerParameters(
        command=str(command),
        args=[],
        env=environment,
        cwd=str(workspace),
    )
    async with stdio_client(parameters) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            initialized = await asyncio.wait_for(session.initialize(), timeout=CALL_TIMEOUT_SECONDS)
            listed_tools = await asyncio.wait_for(
                session.list_tools(), timeout=CALL_TIMEOUT_SECONDS
            )
            listed_resources = await asyncio.wait_for(
                session.list_resources(), timeout=CALL_TIMEOUT_SECONDS
            )
            capabilities_resource = await asyncio.wait_for(
                session.read_resource("hcl://capabilities"), timeout=CALL_TIMEOUT_SECONDS
            )
            capabilities = json.loads(capabilities_resource.contents[0].text)
            backend_capabilities = parse_tool_result(
                await asyncio.wait_for(
                    session.call_tool("hcl_backend_capabilities", {}),
                    timeout=CALL_TIMEOUT_SECONDS,
                )
            )
            planned = parse_tool_result(
                await asyncio.wait_for(
                    session.call_tool("hcl_plan_topology", {"request": {}}),
                    timeout=CALL_TIMEOUT_SECONDS,
                )
            )
            write_gate: dict[str, dict[str, Any]] = {}
            for tool_name, arguments in REQUIRED_WRITE_GATE_CALLS.items():
                refusal = parse_tool_result(
                    await asyncio.wait_for(
                        session.call_tool(tool_name, arguments),
                        timeout=CALL_TIMEOUT_SECONDS,
                    )
                )
                write_gate[tool_name] = {
                    "status": refusal.get("status"),
                    "codes": [row.get("code") for row in refusal.get("errors") or []],
                    "runtime_verified": refusal.get("runtime_verified"),
                    "full_live_gate_passed": refusal.get("full_live_gate_passed"),
                }
    return {
        "command": str(command),
        "server_info": {
            "name": getattr(initialized.serverInfo, "name", None),
            "version": getattr(initialized.serverInfo, "version", None),
        },
        "tool_names": sorted(tool.name for tool in listed_tools.tools),
        "resource_uris": sorted(str(resource.uri) for resource in listed_resources.resources),
        "capabilities": capabilities,
        "backend_capabilities": {
            "write_verbs_enabled": backend_capabilities.get("write_verbs_enabled"),
            "console_exec_enabled": backend_capabilities.get("console_exec_enabled"),
            "full_live_gate_passed": backend_capabilities.get("full_live_gate_passed"),
        },
        "offline_plan": {
            "valid": planned.get("valid"),
            "status": planned.get("status"),
            "device_count": len((planned.get("plan") or {}).get("devices") or []),
        },
        "write_gate": write_gate,
    }


def collect_checks(
    result: dict[str, Any], checks: list[dict[str, Any]], expectations: dict[str, Any]
) -> None:
    expected_version = expectations["version"]
    import mcp_hcl

    import_path = Path(mcp_hcl.__file__).resolve()
    prefix = Path(sys.prefix).resolve()
    base_prefix = Path(sys.base_prefix).resolve()
    forbidden = [Path(root).resolve() for root in expectations["forbidden_roots"]]

    result["python"] = sys.version
    result["executable"] = sys.executable
    result["prefix"] = str(prefix)
    result["base_prefix"] = str(base_prefix)
    result["import_path"] = str(import_path)
    result["package_root"] = str(import_path.parent)
    result["version"] = mcp_hcl.__version__
    result["sys_path"] = list(sys.path)

    check(
        checks,
        "running_inside_virtual_environment",
        sys.prefix != sys.base_prefix,
        prefix=str(prefix),
        base_prefix=str(base_prefix),
    )
    check(
        checks,
        "import_path_inside_venv",
        import_path.is_relative_to(prefix),
        import_path=str(import_path),
        prefix=str(prefix),
    )
    shadowed = any(import_path.is_relative_to(root) for root in forbidden)
    result["source_tree_shadowed"] = shadowed
    check(
        checks,
        "import_path_not_from_source_tree",
        not shadowed,
        forbidden_roots=[str(root) for root in forbidden],
    )
    sys_path_hits = []
    for entry in sys.path:
        if not entry:
            continue
        resolved = Path(entry).resolve()
        if any(resolved == root or resolved.is_relative_to(root) for root in forbidden):
            sys_path_hits.append(str(resolved))
    check(
        checks,
        "source_tree_not_on_sys_path",
        not sys_path_hits,
        entries=sys_path_hits,
    )

    configuration = venv_configuration(prefix)
    include_system_site_packages = configuration.get("include-system-site-packages")
    result["pyvenv_cfg"] = configuration
    result["pyvenv_include_system_site_packages"] = include_system_site_packages
    check(
        checks,
        "venv_does_not_inherit_system_site_packages",
        include_system_site_packages == "false",
        include_system_site_packages=include_system_site_packages,
    )

    distribution = importlib.metadata.distribution("mcp-hcl")
    metadata = distribution.metadata
    result["distribution_version"] = distribution.version
    result["distribution"] = {
        "name": metadata["Name"],
        "version": metadata["Version"],
        "requires_python": metadata.get("Requires-Python"),
        "requires": list(distribution.requires or []),
    }
    check(
        checks,
        "distribution_version_matches_manifest",
        distribution.version == expected_version,
        expected=expected_version,
        actual=distribution.version,
    )
    check(
        checks,
        "module_version_matches_manifest",
        mcp_hcl.__version__ == expected_version,
        expected=expected_version,
        actual=mcp_hcl.__version__,
    )

    entry_points = {
        entry_point.name: entry_point.value
        for entry_point in distribution.entry_points
        if entry_point.group == "console_scripts"
    }
    result["console_scripts"] = entry_points
    check(
        checks,
        "console_entry_points_present",
        all(entry_points.get(name) == value for name, value in REQUIRED_CONSOLE_SCRIPTS.items()),
        expected=REQUIRED_CONSOLE_SCRIPTS,
        actual=entry_points,
    )
    resolved_scripts = {}
    for name in REQUIRED_CONSOLE_SCRIPTS:
        path = console_script_path(name)
        resolved_scripts[name] = str(path) if path else None
    result["console_script_paths"] = resolved_scripts
    check(
        checks,
        "console_scripts_installed",
        all(resolved_scripts.values()),
        scripts=resolved_scripts,
    )
    help_smoke = console_script_help(resolved_scripts)
    result["console_script_help"] = help_smoke
    check(
        checks,
        "console_script_help_smoke",
        all(row["ok"] for rows in help_smoke.values() for row in rows),
        scripts=help_smoke,
    )

    actual_files = installed_package_files(import_path.parent)
    expected_files = expectations["package_files"]
    missing = sorted(set(expected_files) - set(actual_files))
    unexpected = sorted(set(actual_files) - set(expected_files))
    changed = sorted(
        name for name, digest in expected_files.items() if actual_files.get(name) != digest
    )
    result["package_files"] = {
        "count": len(actual_files),
        "expected_count": len(expected_files),
        "missing": missing,
        "unexpected": unexpected,
        "changed": changed,
    }
    check(
        checks,
        "installed_package_matches_source_manifest",
        not missing and not unexpected and not changed,
        missing=missing[:20],
        unexpected=unexpected[:20],
        changed=changed[:20],
    )

    pip_check = subprocess.run(
        [sys.executable, "-m", "pip", "check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        env=clean_environment(),
        check=False,
    )
    pip_output = (pip_check.stdout + pip_check.stderr).strip()
    result["pip_check"] = {"returncode": pip_check.returncode, "output": pip_output}
    check(
        checks,
        "pip_check_clean",
        pip_check.returncode == 0,
        returncode=pip_check.returncode,
        output=pip_output,
    )

    direct_dependencies = {}
    dependency_roots = {}
    for name in expectations["direct_dependencies"]:
        try:
            direct_dependencies[name] = importlib.metadata.version(name)
            dependency_roots[name] = str(importlib.metadata.distribution(name).locate_file(""))
        except importlib.metadata.PackageNotFoundError:
            direct_dependencies[name] = None
            dependency_roots[name] = None
    result["direct_dependencies"] = direct_dependencies
    result["dependency_roots"] = dependency_roots
    check(
        checks,
        "declared_dependencies_installed",
        all(version is not None for version in direct_dependencies.values()),
        dependencies=direct_dependencies,
    )
    roots_inside_venv = bool(dependency_roots) and all(
        root is not None and Path(root).resolve().is_relative_to(prefix)
        for root in dependency_roots.values()
    )
    check(
        checks,
        "direct_dependencies_inside_venv",
        roots_inside_venv,
        dependency_roots=dependency_roots,
    )
    installed = []
    for distribution_row in importlib.metadata.distributions():
        name = distribution_row.metadata["Name"]
        if name:
            installed.append(f"{name}=={distribution_row.version}")
    result["installed_distributions"] = sorted(installed)
    check(checks, "dependencies_snapshot_recorded", bool(installed), count=len(installed))

    script = console_script_path("mcp-hcl")
    if script is None:
        check(checks, "stdio_contract", False, error="mcp-hcl console script is missing")
        return
    try:
        contract = asyncio.run(stdio_contract(Path.cwd(), script))
    except Exception as error:  # noqa: BLE001 - the probe must record any failure
        result["stdio_error"] = f"{type(error).__name__}: {error}"
        check(checks, "stdio_contract", False, error=result["stdio_error"])
        return
    result["stdio"] = contract
    check(checks, "stdio_contract", True)
    server_info = contract["server_info"]
    check(
        checks,
        "stdio_initialize",
        server_info.get("version") == expected_version and server_info.get("name") == "mcp-hcl",
        server_info=server_info,
    )
    expected_tools = sorted(expectations["tools"])
    expected_resources = sorted(expectations["resources"])
    check(
        checks,
        "stdio_tool_contract",
        contract["tool_names"] == expected_tools,
        expected_count=len(expected_tools),
        actual_count=len(contract["tool_names"]),
        missing=sorted(set(expected_tools) - set(contract["tool_names"])),
        unexpected=sorted(set(contract["tool_names"]) - set(expected_tools)),
    )
    check(
        checks,
        "stdio_resource_contract",
        contract["resource_uris"] == expected_resources,
        expected_count=len(expected_resources),
        actual_count=len(contract["resource_uris"]),
        actual=contract["resource_uris"],
    )
    capabilities = contract["capabilities"]
    backend_capabilities = contract["backend_capabilities"]
    check(
        checks,
        "stdio_capabilities_resource",
        capabilities.get("version") == expected_version
        and capabilities.get("live_gate", {}).get("full_live_gate_passed") is False
        and backend_capabilities.get("write_verbs_enabled") is False
        and backend_capabilities.get("console_exec_enabled") is False
        and backend_capabilities.get("full_live_gate_passed") is False,
        version=capabilities.get("version"),
        live_gate=capabilities.get("live_gate"),
        write_verbs_enabled=backend_capabilities.get("write_verbs_enabled"),
        console_exec_enabled=backend_capabilities.get("console_exec_enabled"),
    )
    offline_plan = contract["offline_plan"]
    check(
        checks,
        "stdio_offline_planning_call",
        offline_plan["valid"] is True and offline_plan["device_count"] > 0,
        offline_plan=offline_plan,
    )
    write_gate = contract["write_gate"]
    refused = {
        tool_name: row
        for tool_name, row in write_gate.items()
        if row.get("status") == "rejected"
        and "writes_disabled" in (row.get("codes") or [])
        and row.get("full_live_gate_passed") is False
    }
    check(
        checks,
        "stdio_default_write_gate_refused",
        set(write_gate) == set(REQUIRED_WRITE_GATE_CALLS) and len(refused) == len(write_gate),
        write_gate=write_gate,
    )


def finish_checks(checks: list[dict[str, Any]], result: dict[str, Any]) -> None:
    """Record completeness of the required check set as the final check."""
    names = [row["name"] for row in checks]
    required = set(REQUIRED_CHECKS) - {"required_checks_complete"}
    duplicates = sorted({name for name in names if names.count(name) > 1})
    missing = sorted(required - set(names))
    result["required_checks_missing"] = missing
    result["required_checks_duplicate"] = duplicates
    check(
        checks,
        "required_checks_complete",
        not missing and not duplicates,
        missing_required=missing,
        duplicate_checks=duplicates,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expectations", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args(argv)
    expectations = json.loads(args.expectations.read_text(encoding="utf-8"))
    checks: list[dict[str, Any]] = []
    result: dict[str, Any] = {"schema_version": 1, "probe": "artifact_probe"}
    try:
        collect_checks(result, checks, expectations)
    except Exception as error:  # noqa: BLE001 - any crash is a failed verification
        result["error"] = f"{type(error).__name__}: {error}"
    finish_checks(checks, result)
    result["checks"] = checks
    result["passed"] = all(row["passed"] for row in checks)
    result["full_live_gate_passed"] = False
    args.result.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        json.dumps(
            {
                "probe_passed": result["passed"],
                "checks": len(checks),
                "failed": [row["name"] for row in checks if not row["passed"]],
                "import_path": result.get("import_path"),
                "version": result.get("distribution_version"),
            },
            ensure_ascii=False,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
