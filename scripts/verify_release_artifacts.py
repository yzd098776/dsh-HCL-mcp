"""Install the release artifacts into fresh virtual environments and prove them.

The release pipeline builds the wheel and the sdist once, then runs this
verifier on those exact bytes. For each artifact it creates a throwaway virtual
environment outside the source tree, installs the artifact with a clean
environment (no ``PYTHONPATH`` and no ``MCP_HCL_*`` overrides), and runs
``scripts/artifact_probe.py`` with that environment's interpreter. The probe
proves the import comes from the venv rather than from the checkout, the
distribution metadata and packaged data files are complete, every console
script including ``mcp-hcl-project`` is installed and answers its ``--help``
(plain and per subcommand), ``pip check`` is clean, every direct dependency
lives inside the venv, and a real MCP stdio server started from the installed
console script serves the 55-tool/6-resource contract, completes one offline
planning call and refuses representative live writes by default.

This verifier does not trust the probe's own ``passed`` flag: it re-derives
every required check and every raw field from the probe, and it fails closed
when a required key is absent instead of letting ``None == None`` pass. It also
rejects a receipt whose check set is missing, duplicated or not ``True``. A
failure anywhere keeps the record (including unexpected exceptions) and still
writes the receipt, so the evidence survives the failed run.

``full_live_gate_passed`` is always ``false``: this verifies packaging, not HCL
or device integration. Exit code 0 means every check on every artifact passed.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

PROBE_SOURCE = Path("scripts") / "artifact_probe.py"
DEFAULT_TIMEOUT_SECONDS = 900
PROBE_TIMEOUT_SECONDS = 900
_REQUIRED_CHECK_NAMES = (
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
_REQUIRED_CONSOLE_SCRIPTS = {
    "mcp-hcl": "mcp_hcl.server:main",
    "mcp-hcl-lab": "mcp_hcl.lab_bundle:main",
    "mcp-hcl-project": "mcp_hcl.project_cli:main",
}
_REQUIRED_CONSOLE_SCRIPT_HELP = {
    "mcp-hcl-project": ((), ("preflight",), ("restage",)),
}
_REQUIRED_WRITE_GATE_CALLS = frozenset(
    {"hcl_backend_topology", "hcl_device_power", "hcl_console_exec"}
)
#: Fields the probe must emit; a missing key cannot be compared into a pass.
_REQUIRED_PROBE_KEYS = (
    "python",
    "executable",
    "prefix",
    "base_prefix",
    "import_path",
    "package_root",
    "version",
    "distribution_version",
    "pyvenv_include_system_site_packages",
    "source_tree_shadowed",
    "distribution",
    "console_scripts",
    "console_script_paths",
    "console_script_help",
    "package_files",
    "pip_check",
    "direct_dependencies",
    "dependency_roots",
    "installed_distributions",
    "stdio",
    "checks",
    "full_live_gate_passed",
)
_REQUIRED_PROBE_MAPPING_KEYS = {
    "distribution": ("name", "version", "requires_python", "requires"),
    "package_files": ("count", "expected_count", "missing", "unexpected", "changed"),
    "pip_check": ("returncode", "output"),
    "stdio": (
        "server_info",
        "tool_names",
        "resource_uris",
        "capabilities",
        "backend_capabilities",
        "offline_plan",
        "write_gate",
    ),
    "stdio.server_info": ("name", "version"),
    "stdio.capabilities": ("version", "live_gate"),
    "stdio.backend_capabilities": (
        "write_verbs_enabled",
        "console_exec_enabled",
        "full_live_gate_passed",
    ),
    "stdio.offline_plan": ("valid", "status", "device_count"),
}
_REQUIRED_WRITE_GATE_ROW_KEYS = ("status", "codes", "runtime_verified", "full_live_gate_passed")
_REQUIRED_ARTIFACT_KEYS = (
    "kind",
    "filename",
    "sha256",
    "sha256_before",
    "sha256_after",
    "passed",
    "clean_install",
    "venv_prefix",
    "install",
    "probe",
)


def _lookup(document: dict[str, Any], path: str) -> Any:
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


_MISSING = object()


def _require_keys(
    value: Any, keys: tuple[str, ...], label: str, violations: list[str]
) -> dict[str, Any]:
    """Fail closed when a required raw field is absent instead of comparing None."""
    if not isinstance(value, dict):
        violations.append(f"{label} is missing")
        return {}
    missing = [key for key in keys if key not in value]
    if missing:
        violations.append(f"{label} is missing keys: {', '.join(missing)}")
    return value


class VerificationError(RuntimeError):
    """A verification precondition or step failed."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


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


def run_command(
    command: list[str],
    *,
    cwd: Path,
    log_path: Path,
    timeout: int,
    description: str,
) -> dict[str, Any]:
    """Run one step, keep its complete log, and record its exit status."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            env=clean_environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout or ""
        stderr = error.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        log_path.write_text(
            f"$ {' '.join(command)}\nTIMEOUT after {timeout}s\n{stdout}\n{stderr}",
            encoding="utf-8",
            errors="replace",
        )
        raise VerificationError(f"{description} timed out after {timeout}s") from error
    duration = time.monotonic() - started
    log_path.write_text(
        "$ " + " ".join(command) + "\n" + (completed.stdout or "") + (completed.stderr or ""),
        encoding="utf-8",
        errors="replace",
    )
    return {
        "command": command,
        "returncode": completed.returncode,
        "duration_seconds": round(duration, 3),
        "log": str(log_path),
    }


def read_project_version(root: Path) -> str:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    if not isinstance(version, str) or not re.fullmatch(
        r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", version
    ):
        raise VerificationError(f"pyproject.toml has an unexpected version: {version!r}")
    return version


def project_direct_dependencies(root: Path) -> list[str]:
    from packaging.requirements import Requirement

    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return sorted(
        Requirement(requirement).name for requirement in pyproject["project"]["dependencies"]
    )


def load_probe_module(root: Path) -> ModuleType:
    """Import the probe source so its required check set is the single source."""
    probe_path = root / PROBE_SOURCE
    spec = importlib.util.spec_from_file_location("_artifact_probe_contract", probe_path)
    if spec is None or spec.loader is None:
        raise VerificationError(f"cannot load the artifact probe contract from {probe_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_contract(root: Path) -> dict[str, list[str]]:
    """Read the registered MCP tool and resource contract from the test inventory."""
    tests_dir = str(root / "tests")
    sys.path.insert(0, tests_dir)
    try:
        import contract_inventory  # noqa: PLC0415 - import after sys.path adjustment
    finally:
        sys.path.remove(tests_dir)
    return {
        "tools": sorted(contract_inventory.TOOLS),
        "resources": sorted(contract_inventory.RESOURCES),
    }


def build_package_manifest(package_root: Path) -> dict[str, str]:
    """Hash every source package file that must appear in an installation."""
    manifest: dict[str, str] = {}
    for path in sorted(package_root.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        manifest[path.relative_to(package_root).as_posix()] = sha256_file(path)
    if not manifest:
        raise VerificationError(f"no package files found under {package_root}")
    return manifest


def locate_artifacts(dist_dir: Path, version: str) -> dict[str, Path]:
    """Select exactly one wheel and one sdist, and nothing else in ``dist``."""
    if not dist_dir.is_dir():
        raise VerificationError(f"artifact directory does not exist: {dist_dir}")
    wheels = [path for path in sorted(dist_dir.glob(f"mcp_hcl-{version}-*.whl")) if path.is_file()]
    sdists = [path for path in sorted(dist_dir.glob(f"mcp_hcl-{version}.tar.gz")) if path.is_file()]
    for kind, candidates in (("wheel", wheels), ("sdist", sdists)):
        if not candidates:
            raise VerificationError(
                f"no {kind} for version {version} found in {dist_dir}; build first"
            )
        if len(candidates) > 1:
            names = ", ".join(path.name for path in candidates)
            raise VerificationError(f"multiple {kind} artifacts found in {dist_dir}: {names}")
    selected = {"wheel": wheels[0], "sdist": sdists[0]}
    unexpected = sorted(
        entry.name
        for entry in dist_dir.iterdir()
        if entry.name not in {path.name for path in selected.values()}
    )
    if unexpected:
        raise VerificationError(
            f"unexpected files in {dist_dir}; the release publishes exactly one wheel and one sdist: "
            + ", ".join(unexpected)
        )
    return selected


def source_state(root: Path) -> tuple[str, list[str]]:
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        raise VerificationError(f"cannot determine source state: {error}") from error
    return commit, [line for line in status.splitlines() if line.strip()]


def validate_probe_result(
    probe: dict[str, Any],
    *,
    version: str,
    contract: dict[str, list[str]],
    venv_prefix: str,
    required_checks: set[str] | None = None,
) -> list[str]:
    """Re-validate the probe document instead of trusting its ``passed`` flag."""
    violations: list[str] = []
    _require_keys(probe, _REQUIRED_PROBE_KEYS, "probe document", violations)
    for path, keys in _REQUIRED_PROBE_MAPPING_KEYS.items():
        _require_keys(_lookup(probe, path), keys, f"probe {path}", violations)
    installed_distributions = probe.get("installed_distributions")
    if not isinstance(installed_distributions, list) or not installed_distributions:
        violations.append("probe did not record the installed distributions")
    required = set(required_checks if required_checks is not None else _REQUIRED_CHECK_NAMES)
    rows = probe.get("checks")
    if not isinstance(rows, list):
        rows = []
        violations.append("probe did not record any checks")
    malformed = [
        index
        for index, row in enumerate(rows)
        if not isinstance(row, dict) or "name" not in row or "passed" not in row
    ]
    if malformed:
        violations.append(f"malformed probe check rows: {malformed}")
    names = [row.get("name") for row in rows if isinstance(row, dict)]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    missing = sorted(required - set(names))
    unexpected = sorted(set(names) - required)
    if duplicates:
        violations.append(f"duplicate probe checks: {', '.join(duplicates)}")
    if missing:
        violations.append(f"missing probe checks: {', '.join(missing)}")
    if unexpected:
        violations.append(f"unexpected probe checks: {', '.join(unexpected)}")
    failed = [
        row.get("name") for row in rows if isinstance(row, dict) and row.get("passed") is not True
    ]
    if failed:
        violations.append(f"failed probe checks: {', '.join(failed)}")
    if probe.get("error"):
        violations.append(f"probe error: {probe['error']}")
    if probe.get("passed") is not True:
        violations.append("probe did not report passed")
    if probe.get("full_live_gate_passed") is not False:
        violations.append("probe must record full_live_gate_passed=false")

    prefix = Path(str(probe.get("prefix", "")))
    base_prefix = Path(str(probe.get("base_prefix", "")))
    import_path = Path(str(probe.get("import_path", "")))
    if not str(prefix) or prefix != Path(venv_prefix):
        violations.append(f"probe ran with prefix {prefix} instead of venv {venv_prefix}")
    if not str(base_prefix) or prefix == base_prefix:
        violations.append("probe did not run inside a virtual environment")
    if not str(import_path) or not import_path.is_relative_to(prefix):
        violations.append(f"import path {import_path} is not inside venv {prefix}")
    if probe.get("source_tree_shadowed"):
        violations.append("import path is inside the source tree")
    if probe.get("version") != version:
        violations.append(f"module version {probe.get('version')!r} != {version!r}")
    if probe.get("distribution_version") != version:
        violations.append(
            f"distribution version {probe.get('distribution_version')!r} != {version!r}"
        )

    package_files = probe.get("package_files") or {}
    for key in ("missing", "unexpected", "changed"):
        if package_files.get(key):
            violations.append(f"installed package files {key}: {package_files[key]}")
    if not isinstance(package_files.get("count"), int) or not isinstance(
        package_files.get("expected_count"), int
    ):
        violations.append("installed package file counts are not recorded as integers")
    if package_files.get("count") != package_files.get("expected_count"):
        violations.append(
            f"installed package file count {package_files.get('count')} != "
            f"source manifest {package_files.get('expected_count')}"
        )

    pip_check = probe.get("pip_check") or {}
    if pip_check.get("returncode") != 0:
        violations.append(f"pip check failed: {pip_check.get('output')!r}")

    console_scripts = probe.get("console_scripts") or {}
    for name, value in _REQUIRED_CONSOLE_SCRIPTS.items():
        if console_scripts.get(name) != value:
            violations.append(f"console entry point {name!r} is {console_scripts.get(name)!r}")
    console_script_paths = probe.get("console_script_paths") or {}
    for name in _REQUIRED_CONSOLE_SCRIPTS:
        path = console_script_paths.get(name)
        if not path:
            violations.append(f"console script {name!r} is missing")
        elif not Path(path).resolve().is_relative_to(prefix):
            violations.append(f"console script {name!r} at {path} is outside venv")

    help_smoke = probe.get("console_script_help")
    if not isinstance(help_smoke, dict):
        violations.append("console script help smoke results are missing")
    else:
        for name, invocations in _REQUIRED_CONSOLE_SCRIPT_HELP.items():
            help_rows = help_smoke.get(name)
            if not isinstance(help_rows, list) or len(help_rows) != len(invocations):
                violations.append(f"console script help smoke for {name!r} is incomplete")
                continue
            for help_row, arguments in zip(help_rows, invocations):
                expected_command = [name, *arguments, "--help"]
                if not isinstance(help_row, dict):
                    violations.append(f"console script help smoke for {name!r} is malformed")
                    continue
                if help_row.get("command") != expected_command:
                    violations.append(
                        f"console script help smoke for {name!r} ran {help_row.get('command')!r}"
                    )
                if help_row.get("returncode") != 0 or help_row.get("ok") is not True:
                    violations.append(
                        f"console script help smoke for {name!r} failed: "
                        f"returncode {help_row.get('returncode')!r}"
                    )

    direct_dependencies = probe.get("direct_dependencies") or {}
    if not direct_dependencies:
        violations.append("probe did not record direct dependencies")
    for name, dependency_version in direct_dependencies.items():
        if dependency_version is None:
            violations.append(f"direct dependency {name!r} is not installed")
    dependency_roots = probe.get("dependency_roots") or {}
    for name in direct_dependencies:
        root = dependency_roots.get(name)
        if not root or not Path(root).resolve().is_relative_to(prefix):
            violations.append(f"direct dependency {name!r} is not installed inside the venv")
    if probe.get("pyvenv_include_system_site_packages") != "false":
        violations.append("venv inherits system site packages; not a clean install")

    stdio = probe.get("stdio") or {}
    server_info = stdio.get("server_info") or {}
    if server_info.get("version") != version or server_info.get("name") != "mcp-hcl":
        violations.append(f"unexpected stdio server info: {server_info}")
    if stdio.get("tool_names") != contract["tools"]:
        violations.append("stdio tool list does not match the registered 55-tool contract")
    if stdio.get("resource_uris") != contract["resources"]:
        violations.append("stdio resource list does not match the registered 6-resource contract")
    capabilities = stdio.get("capabilities") or {}
    if capabilities.get("version") != version:
        violations.append("capabilities resource reports a different version")
    if (capabilities.get("live_gate") or {}).get("full_live_gate_passed") is not False:
        violations.append("capabilities resource does not report full_live_gate_passed=false")
    backend_capabilities = stdio.get("backend_capabilities") or {}
    if backend_capabilities.get("write_verbs_enabled") is not False:
        violations.append("backend capabilities do not report write_verbs_enabled=false")
    if backend_capabilities.get("console_exec_enabled") is not False:
        violations.append("backend capabilities do not report console_exec_enabled=false")
    if backend_capabilities.get("full_live_gate_passed") is not False:
        violations.append("backend capabilities do not report full_live_gate_passed=false")
    offline_plan = stdio.get("offline_plan") or {}
    if offline_plan.get("valid") is not True or not offline_plan.get("device_count"):
        violations.append(f"offline planning call did not succeed: {offline_plan}")
    write_gate = stdio.get("write_gate") or {}
    if set(write_gate) != set(_REQUIRED_WRITE_GATE_CALLS):
        violations.append(
            f"write gate covers {sorted(write_gate)}, expected {sorted(_REQUIRED_WRITE_GATE_CALLS)}"
        )
    for tool_name, row in write_gate.items():
        row = _require_keys(
            row, _REQUIRED_WRITE_GATE_ROW_KEYS, f"write gate row {tool_name}", violations
        )
        if row.get("status") != "rejected" or "writes_disabled" not in (row.get("codes") or []):
            violations.append(f"{tool_name} was not refused by the default write gate: {row}")
        if row.get("full_live_gate_passed") is not False:
            violations.append(f"{tool_name} refusal does not report full_live_gate_passed=false")
    return violations


def validate_receipt(
    receipt: dict[str, Any], *, probe_module: ModuleType | None = None
) -> list[str]:
    """Check the receipt a verifier just wrote, including artifact hashes."""
    violations: list[str] = []
    required_checks = set(
        probe_module.REQUIRED_CHECKS if probe_module is not None else _REQUIRED_CHECK_NAMES
    )
    if receipt.get("schema_version") != 1:
        violations.append("unexpected receipt schema")
    if receipt.get("full_live_gate_passed") is not False:
        violations.append("receipt must record full_live_gate_passed=false")
    if receipt.get("clean_install") is not True:
        violations.append(
            "receipt does not prove a clean install; "
            "--inherit-system-site-packages cannot be a passing run"
        )
    if not re.fullmatch(r"[0-9a-f]{40}", str(receipt.get("source_commit", ""))):
        violations.append("receipt does not record a full source commit")
    version = receipt.get("expected_version")
    contract = {
        "tools": list(receipt.get("contract", {}).get("tools") or []),
        "resources": list(receipt.get("contract", {}).get("resources") or []),
    }
    if len(contract["tools"]) != 55 or len(contract["resources"]) != 6:
        violations.append("receipt contract is not the 55-tool/6-resource contract")
    artifacts = receipt.get("artifacts") or []
    kinds = sorted(artifact.get("kind") for artifact in artifacts)
    if kinds != ["sdist", "wheel"]:
        violations.append(f"receipt covers artifacts {kinds}, expected sdist and wheel")
    for artifact in artifacts:
        kind = artifact.get("kind")
        artifact = _require_keys(
            artifact, _REQUIRED_ARTIFACT_KEYS, f"artifact {kind!r}", violations
        )
        if artifact.get("passed") is not True:
            violations.append(f"{kind}: artifact verification did not pass")
        if not re.fullmatch(r"[0-9a-f]{64}", str(artifact.get("sha256", ""))):
            violations.append(f"{kind}: artifact sha256 is missing")
        if artifact.get("sha256") != artifact.get("sha256_before"):
            violations.append(f"{kind}: artifact hash changed before installation")
        if artifact.get("sha256") != artifact.get("sha256_after"):
            violations.append(f"{kind}: artifact hash changed while it was installed")
        install = artifact.get("install") or {}
        if install.get("returncode") != 0:
            violations.append(f"{kind}: installation failed with {install.get('returncode')}")
        if artifact.get("clean_install") is not True:
            violations.append(f"{kind}: verification did not use a clean install")
        expected_prefix = str(artifact.get("venv_prefix", ""))
        if not expected_prefix:
            violations.append(f"{kind}: receipt does not record the verification venv")
        violations.extend(
            f"{kind}: {violation}"
            for violation in validate_probe_result(
                artifact.get("probe") or {},
                version=str(version),
                contract=contract,
                venv_prefix=expected_prefix,
                required_checks=required_checks,
            )
        )
    return violations


def write_receipt(evidence_dir: Path, receipt: dict[str, Any]) -> Path:
    """Write the receipt atomically so a crashed run still leaves evidence."""
    receipt_path = evidence_dir / "receipt.json"
    temporary = evidence_dir / f".receipt-{uuid.uuid4().hex}.json"
    temporary.write_text(json.dumps(receipt, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, receipt_path)
    return receipt_path


def verify_artifact(
    kind: str,
    artifact: Path,
    *,
    root: Path,
    version: str,
    contract: dict[str, list[str]],
    package_manifest: dict[str, str],
    direct_dependencies: list[str],
    evidence_dir: Path,
    base_python: Path,
    timeout: int,
    inherit_system_site_packages: bool,
    keep_workspace: bool,
    workspace_parent: Path | None,
) -> dict[str, Any]:
    """Create a fresh venv, install one artifact, run the probe, record the result."""
    record: dict[str, Any] = {
        "kind": kind,
        "filename": artifact.name,
        "base_python": str(base_python),
        "clean_install": not inherit_system_site_packages,
        "violations": [],
        "passed": False,
    }
    workspace: Path | None = None
    try:
        workspace = Path(
            tempfile.mkdtemp(
                prefix=f"mcp-hcl-{kind}-",
                dir=str(workspace_parent) if workspace_parent is not None else None,
            )
        ).resolve()
        record["workspace"] = str(workspace)
        if workspace.is_relative_to(root):
            raise VerificationError("verification workspace must live outside the source tree")
        artifact_evidence = evidence_dir / kind
        artifact_evidence.mkdir(parents=True, exist_ok=True)
        venv_dir = (workspace / "venv").resolve()
        record["venv_prefix"] = str(venv_dir)
        record["sha256_before"] = sha256_file(artifact)
        command = [str(base_python), "-m", "venv"]
        if inherit_system_site_packages:
            command.append("--system-site-packages")
        command.append(str(venv_dir))
        venv_step = run_command(
            command,
            cwd=workspace,
            log_path=artifact_evidence / "venv.log",
            timeout=timeout,
            description=f"create {kind} venv",
        )
        if venv_step["returncode"] != 0:
            raise VerificationError(f"venv creation failed for {kind}")
        venv_python = (
            venv_dir / "Scripts" / "python.exe" if os.name == "nt" else venv_dir / "bin" / "python"
        )
        install_step = run_command(
            [
                str(venv_python),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--progress-bar",
                "off",
                "--retries",
                "10",
                "--timeout",
                "120",
                str(artifact),
            ],
            cwd=workspace,
            log_path=artifact_evidence / "install.log",
            timeout=timeout,
            description=f"install {kind}",
        )
        record["install"] = {
            "returncode": install_step["returncode"],
            "duration_seconds": install_step["duration_seconds"],
            "log": install_step["log"],
        }
        if install_step["returncode"] != 0:
            raise VerificationError(f"pip install failed for {kind}")

        probe_copy = workspace / "artifact_probe.py"
        shutil.copyfile(root / PROBE_SOURCE, probe_copy)
        expectations = {
            "version": version,
            "tools": contract["tools"],
            "resources": contract["resources"],
            "package_files": package_manifest,
            "direct_dependencies": direct_dependencies,
            "forbidden_roots": [str(root)],
        }
        expectations_path = workspace / "expectations.json"
        expectations_path.write_text(
            json.dumps(expectations, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        result_path = workspace / "probe-result.json"
        probe_step = run_command(
            [
                str(venv_python),
                str(probe_copy),
                "--expectations",
                str(expectations_path),
                "--result",
                str(result_path),
            ],
            cwd=workspace,
            log_path=artifact_evidence / "probe.log",
            timeout=PROBE_TIMEOUT_SECONDS,
            description=f"{kind} probe",
        )
        record["probe_returncode"] = probe_step["returncode"]
        record["probe_duration_seconds"] = probe_step["duration_seconds"]
        if not result_path.is_file():
            raise VerificationError(f"probe produced no result for {kind}")
        probe_result = json.loads(result_path.read_text(encoding="utf-8"))
        record["probe"] = probe_result
        shutil.copyfile(result_path, artifact_evidence / "probe-result.json")
        shutil.copyfile(expectations_path, artifact_evidence / "expectations.json")
        record["violations"].extend(
            validate_probe_result(
                probe_result,
                version=version,
                contract=contract,
                venv_prefix=str(venv_dir),
            )
        )
        if probe_step["returncode"] != 0:
            record["violations"].append(f"probe exited with {probe_step['returncode']}")
        record["sha256_after"] = sha256_file(artifact)
        record["sha256"] = record["sha256_before"]
        if record["sha256_before"] != record["sha256_after"]:
            record["violations"].append("artifact changed while it was installed")
    except VerificationError as error:
        record["violations"].append(str(error))
        record["error"] = str(error)
    except Exception as error:  # noqa: BLE001 - fail closed and keep the record
        record["violations"].append(f"{type(error).__name__}: {error}")
        record["error"] = f"{type(error).__name__}: {error}"
    finally:
        if not keep_workspace and workspace is not None:
            shutil.rmtree(workspace, ignore_errors=True)
    record["passed"] = bool(record.get("sha256")) and not record["violations"]
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="directory holding exactly one mcp_hcl-<version> wheel and sdist",
    )
    parser.add_argument(
        "--receipt-root",
        type=Path,
        default=None,
        help="ignored directory receiving one receipt per run (default: work/artifact-verification)",
    )
    parser.add_argument(
        "--base-python",
        type=Path,
        default=None,
        help="interpreter used to create the verification venvs (default: this interpreter)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="per-step timeout in seconds for venv creation and installation",
    )
    parser.add_argument(
        "--inherit-system-site-packages",
        action="store_true",
        help="let the venv see base packages (local fast runs; never use in CI)",
    )
    parser.add_argument(
        "--require-clean-source",
        action="store_true",
        help="refuse to verify when the source checkout has uncommitted changes",
    )
    parser.add_argument(
        "--keep-workspace",
        action="store_true",
        help="keep the throwaway workspaces for debugging (default: remove)",
    )
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parents[1]
    dist_dir = (args.dist_dir or root / "dist").resolve()
    receipt_root = (args.receipt_root or root / "work" / "artifact-verification").resolve()
    base_python = (args.base_python or Path(sys.executable)).resolve()

    operation_id = uuid.uuid4().hex
    evidence_dir = receipt_root / operation_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema_version": 1,
        "tool": "verify_release_artifacts",
        "operation_id": operation_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_commit": None,
        "source_dirty": None,
        "source_changes": [],
        "expected_version": None,
        "contract": None,
        "direct_dependencies": [],
        "package_files": {},
        "artifacts": [],
        "clean_install": None,
        "full_live_gate_passed": False,
        "violations": [],
        "passed": False,
    }
    try:
        probe_module = load_probe_module(root)
        version = read_project_version(root)
        contract = load_contract(root)
        artifacts = locate_artifacts(dist_dir, version)
        commit, dirty = source_state(root)
        if args.require_clean_source and dirty:
            raise VerificationError(
                "source checkout has uncommitted changes; commit or stash before verifying artifacts: "
                + "; ".join(dirty)
            )
        package_manifest = build_package_manifest(root / "src" / "mcp_hcl")
        direct_dependencies = project_direct_dependencies(root)
    except VerificationError as error:
        receipt["error"] = str(error)
        receipt["violations"] = [str(error)]
        write_receipt(evidence_dir, receipt)
        print(f"::error::{error}")
        return 1
    except Exception as error:  # noqa: BLE001 - a precheck crash is still a failed run
        receipt["error"] = f"{type(error).__name__}: {error}"
        receipt["violations"] = [receipt["error"]]
        write_receipt(evidence_dir, receipt)
        print(f"::error::{receipt['error']}")
        return 1

    receipt.update(
        source_commit=commit,
        source_dirty=bool(dirty),
        source_changes=dirty,
        expected_version=version,
        contract=contract,
        direct_dependencies=direct_dependencies,
        package_files={
            "count": len(package_manifest),
            "names": sorted(package_manifest),
        },
    )
    for kind, artifact in (("wheel", artifacts["wheel"]), ("sdist", artifacts["sdist"])):
        print(f"verifying {kind}: {artifact}", flush=True)
        record = verify_artifact(
            kind,
            artifact,
            root=root,
            version=version,
            contract=contract,
            package_manifest=package_manifest,
            direct_dependencies=direct_dependencies,
            evidence_dir=evidence_dir,
            base_python=base_python,
            timeout=args.timeout,
            inherit_system_site_packages=args.inherit_system_site_packages,
            keep_workspace=args.keep_workspace,
            workspace_parent=None,
        )
        receipt["artifacts"].append(record)
        write_receipt(evidence_dir, receipt)
        print(f"  {kind}: {'passed' if record['passed'] else 'FAILED'}", flush=True)

    receipt["clean_install"] = bool(receipt["artifacts"]) and all(
        artifact.get("clean_install") is True for artifact in receipt["artifacts"]
    )
    violations = validate_receipt(receipt, probe_module=probe_module)
    receipt["violations"] = violations
    receipt["passed"] = (
        bool(receipt["artifacts"])
        and all(artifact.get("passed") for artifact in receipt["artifacts"])
        and not violations
    )
    receipt_path = write_receipt(evidence_dir, receipt)
    print(
        json.dumps(
            {
                "passed": receipt["passed"],
                "source_commit": commit,
                "expected_version": version,
                "artifacts": [
                    {
                        "kind": artifact.get("kind"),
                        "sha256": artifact.get("sha256"),
                        "passed": artifact.get("passed"),
                    }
                    for artifact in receipt["artifacts"]
                ],
                "violations": violations,
                "receipt": str(receipt_path),
            },
            ensure_ascii=False,
        )
    )
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
