"""Tests for the release-artifact verification entry points.

The static tests always run: they pin artifact discovery, the receipt and probe
validation, and the CI wiring that makes a release publish only after the built
wheel and sdist were installed into fresh virtual environments.

The end-to-end test builds a real wheel from this checkout and installs it with
a non-editable ``pip install`` into a fresh virtual environment. It is skipped
inside the guarded acceptance runner, whose native-audit hook refuses to create
subprocesses; run this module directly (see ``docs/release.md``) to exercise
that path locally. CI exercises the same script in a dedicated job.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIRED_CONSOLE_SCRIPTS = {
    "mcp-hcl": "mcp_hcl.server:main",
    "mcp-hcl-lab": "mcp_hcl.lab_bundle:main",
    "mcp-hcl-project": "mcp_hcl.project_cli:main",
}


def load_script_module(name: str, filename: str):
    path = REPO_ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


probe = load_script_module("artifact_probe_under_test", "artifact_probe.py")
verifier = load_script_module("verify_release_artifacts_under_test", "verify_release_artifacts.py")

SCRIPT_DIR = "Scripts" if os.name == "nt" else "bin"
EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def venv_paths() -> tuple[Path, Path]:
    base = Path(tempfile.gettempdir()) / "verify-venv"
    prefix = base.resolve()
    import_path = (prefix / "Lib" / "site-packages" / "mcp_hcl" / "__init__.py").resolve()
    return prefix, import_path


def probe_document(version: str | None = None) -> dict:
    version = version or verifier.read_project_version(REPO_ROOT)
    contract = verifier.load_contract(REPO_ROOT)
    prefix, import_path = venv_paths()
    package_files = verifier.build_package_manifest(REPO_ROOT / "src" / "mcp_hcl")
    dependencies = {"mcp": "1.28.0", "packaging": "26.4", "pydantic": "2.12.5"}
    site_packages = prefix / "Lib" / "site-packages"
    return {
        "schema_version": 1,
        "passed": True,
        "full_live_gate_passed": False,
        "python": sys.version,
        "executable": sys.executable,
        "prefix": str(prefix),
        "base_prefix": str((prefix.parent / "base").resolve()),
        "import_path": str(import_path),
        "package_root": str(import_path.parent),
        "source_tree_shadowed": False,
        "version": version,
        "distribution_version": version,
        "distribution": {
            "name": "mcp-hcl",
            "version": version,
            "requires_python": ">=3.11",
            "requires": ["mcp<2,>=1.28", "pydantic<3,>=2.11", "packaging<27,>=24"],
        },
        "package_files": {
            "count": len(package_files),
            "expected_count": len(package_files),
            "missing": [],
            "unexpected": [],
            "changed": [],
        },
        "pip_check": {"returncode": 0, "output": ""},
        "console_scripts": dict(REQUIRED_CONSOLE_SCRIPTS),
        "console_script_paths": {
            name: str(prefix / SCRIPT_DIR / f"{name}{EXE_SUFFIX}")
            for name in REQUIRED_CONSOLE_SCRIPTS
        },
        "console_script_help": {
            "mcp-hcl-project": [
                {"command": ["mcp-hcl-project", "--help"], "returncode": 0, "ok": True},
                {
                    "command": ["mcp-hcl-project", "preflight", "--help"],
                    "returncode": 0,
                    "ok": True,
                },
                {"command": ["mcp-hcl-project", "restage", "--help"], "returncode": 0, "ok": True},
            ]
        },
        "direct_dependencies": dependencies,
        "dependency_roots": {name: str(site_packages / name) for name in dependencies},
        "installed_distributions": [f"{name}=={value}" for name, value in dependencies.items()],
        "pyvenv_include_system_site_packages": "false",
        "stdio": {
            "server_info": {"name": "mcp-hcl", "version": version},
            "tool_names": contract["tools"],
            "resource_uris": contract["resources"],
            "capabilities": {
                "version": version,
                "live_gate": {"full_live_gate_passed": False},
            },
            "backend_capabilities": {
                "write_verbs_enabled": False,
                "console_exec_enabled": False,
                "full_live_gate_passed": False,
            },
            "offline_plan": {"valid": True, "status": "verified", "device_count": 3},
            "write_gate": {
                "hcl_backend_topology": {
                    "status": "rejected",
                    "codes": ["writes_disabled"],
                    "runtime_verified": False,
                    "full_live_gate_passed": False,
                },
                "hcl_device_power": {
                    "status": "rejected",
                    "codes": ["writes_disabled"],
                    "runtime_verified": False,
                    "full_live_gate_passed": False,
                },
                "hcl_console_exec": {
                    "status": "rejected",
                    "codes": ["writes_disabled"],
                    "runtime_verified": False,
                    "full_live_gate_passed": False,
                },
            },
        },
        "checks": [{"name": name, "passed": True} for name in verifier._REQUIRED_CHECK_NAMES],
    }


def receipt_document() -> dict:
    contract = verifier.load_contract(REPO_ROOT)
    version = verifier.read_project_version(REPO_ROOT)
    document = probe_document(version)
    artifacts = []
    for kind in ("wheel", "sdist"):
        artifacts.append(
            {
                "kind": kind,
                "filename": f"mcp_hcl-{version}.{kind}",
                "sha256": "b" * 64,
                "sha256_before": "b" * 64,
                "sha256_after": "b" * 64,
                "passed": True,
                "clean_install": True,
                "venv_prefix": document["prefix"],
                "install": {"returncode": 0},
                "probe": copy.deepcopy(document),
            }
        )
    return {
        "schema_version": 1,
        "source_commit": "a" * 40,
        "expected_version": version,
        "contract": contract,
        "clean_install": True,
        "full_live_gate_passed": False,
        "artifacts": artifacts,
    }


class ArtifactProbeTests(unittest.TestCase):
    """Unit tests for the probe that runs inside an artifact installation."""

    def test_console_scripts_pin_the_installed_entry_points(self) -> None:
        self.assertEqual(probe.REQUIRED_CONSOLE_SCRIPTS, REQUIRED_CONSOLE_SCRIPTS)

    def test_console_script_help_smoke_pins_project_cli_help(self) -> None:
        self.assertEqual(
            probe.REQUIRED_CONSOLE_SCRIPT_HELP,
            {"mcp-hcl-project": ((), ("preflight",), ("restage",))},
        )
        results = probe.console_script_help({"mcp-hcl-project": None})
        rows = results["mcp-hcl-project"]
        self.assertEqual(
            [row["command"] for row in rows],
            [
                ["mcp-hcl-project", "--help"],
                ["mcp-hcl-project", "preflight", "--help"],
                ["mcp-hcl-project", "restage", "--help"],
            ],
        )
        self.assertTrue(all(row["ok"] is False for row in rows))
        self.assertTrue(all(row["returncode"] is None for row in rows))

    def test_installed_package_files_hashes_files_and_skips_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            (root / "__init__.py").write_text('__version__ = "0.5.0"\n', encoding="utf-8")
            (root / "data" / "x.json").write_text("{}", encoding="utf-8")
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"cache")
            first = probe.installed_package_files(root)
            self.assertEqual(set(first), {"__init__.py", "data/x.json"})
            (root / "data" / "x.json").write_text('{"changed": true}', encoding="utf-8")
            second = probe.installed_package_files(root)
            self.assertNotEqual(first["data/x.json"], second["data/x.json"])
            self.assertEqual(first["__init__.py"], second["__init__.py"])

    def test_clean_environment_drops_import_paths_and_overrides(self) -> None:
        environment = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": "C:\\checkout\\src",
            "PYTHONHOME": "C:\\python",
            "VIRTUAL_ENV": "C:\\checkout\\.venv",
            "MCP_HCL_ALLOW_LIVE_WRITE": "1",
            "MCP_SOFTWARE_ALLOW_SCRIPT_TESTS": "1",
            "UNRELATED": "kept",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            cleaned = probe.clean_environment()
        self.assertNotIn("PYTHONPATH", cleaned)
        self.assertNotIn("PYTHONHOME", cleaned)
        self.assertNotIn("VIRTUAL_ENV", cleaned)
        self.assertNotIn("MCP_HCL_ALLOW_LIVE_WRITE", cleaned)
        self.assertNotIn("MCP_SOFTWARE_ALLOW_SCRIPT_TESTS", cleaned)
        self.assertEqual(cleaned["UNRELATED"], "kept")
        self.assertEqual(cleaned["PYTHONNOUSERSITE"], "1")

    def test_check_records_every_result(self) -> None:
        rows: list[dict] = []
        self.assertTrue(probe.check(rows, "first", True, detail=1))
        self.assertFalse(probe.check(rows, "second", False))
        self.assertEqual([row["name"] for row in rows], ["first", "second"])
        self.assertEqual(rows[0]["detail"], 1)

    def test_parse_tool_result_prefers_structured_content(self) -> None:
        class Result:
            isError = False
            structuredContent = {"status": "rejected", "errors": [{"code": "writes_disabled"}]}
            content: list = []

        self.assertEqual(probe.parse_tool_result(Result())["status"], "rejected")

    def test_parse_tool_result_reads_json_text_and_rejects_errors(self) -> None:
        class TextResult:
            isError = False
            structuredContent = None
            content = [type("Item", (), {"text": '{"valid": true}'})()]

        self.assertEqual(probe.parse_tool_result(TextResult()), {"valid": True})

        class ErrorResult:
            isError = True
            structuredContent = None
            content = [type("Item", (), {"text": "boom"})()]

        with self.assertRaises(RuntimeError):
            probe.parse_tool_result(ErrorResult())

    def test_synthetic_installation_never_touches_a_real_hcl_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hcl"
            probe.synthetic_installation(root)
            models = sorted(path.name for path in (root / "devicecfgs").glob("*.cfg"))
            self.assertEqual(models, ["MSR36-20.cfg", "PC.cfg", "S5820V2-54QS-GE.cfg"])
            self.assertTrue((root / "version" / "ac.vmdk").is_file())
            self.assertTrue((root / "version" / "ap.vmdk").is_file())
            self.assertIn("[PHY_PORT_VALUE]", (root / "deviceInfo.ini").read_text(encoding="utf-8"))

    @unittest.skipIf(
        os.environ.get("MCP_SOFTWARE_NATIVE_AUDIT_ROOT"),
        "the probe runs pip as a subprocess; run this module directly",
    )
    def test_probe_main_records_failure_instead_of_crashing_on_bad_expectations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            expectations = workspace / "expectations.json"
            expectations.write_text(
                json.dumps(
                    {
                        "version": "0.0.0-not-installed",
                        "tools": [],
                        "resources": [],
                        "package_files": {},
                        "direct_dependencies": [],
                        "forbidden_roots": [str(REPO_ROOT)],
                    }
                ),
                encoding="utf-8",
            )
            result_path = workspace / "result.json"
            exit_code = probe.main(
                ["--expectations", str(expectations), "--result", str(result_path)]
            )
            self.assertEqual(exit_code, 1)
            document = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(document["schema_version"], 1)
            self.assertFalse(document["passed"])
            self.assertFalse(document["full_live_gate_passed"])
            self.assertTrue(document["checks"])
            self.assertTrue(any(not row["passed"] for row in document["checks"]))


class ArtifactVerifierTests(unittest.TestCase):
    """Unit tests for artifact discovery and receipt validation."""

    def test_project_version_matches_package_and_manifests(self) -> None:
        version = verifier.read_project_version(REPO_ROOT)
        self.assertEqual(version, "0.6.0")
        init_source = (REPO_ROOT / "src" / "mcp_hcl" / "__init__.py").read_text(encoding="utf-8")
        package_version = re.search(r'__version__ = "([^"]+)"', init_source)
        self.assertIsNotNone(package_version)
        self.assertEqual(package_version.group(1), version)
        for manifest in ("package.json", "dsh/package.json"):
            data = json.loads((REPO_ROOT / manifest).read_text(encoding="utf-8"))
            self.assertEqual(data["version"], version, manifest)

    def test_contract_is_the_registered_55_tool_6_resource_surface(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        self.assertEqual(len(contract["tools"]), 55)
        self.assertEqual(len(contract["resources"]), 6)
        self.assertIn("hcl_plan_topology", contract["tools"])
        self.assertIn("hcl_backend_topology", contract["tools"])
        self.assertIn("hcl://capabilities", contract["resources"])
        self.assertEqual(contract["tools"], sorted(contract["tools"]))
        self.assertEqual(contract["resources"], sorted(contract["resources"]))

    def test_direct_dependencies_match_pyproject(self) -> None:
        self.assertEqual(
            verifier.project_direct_dependencies(REPO_ROOT),
            ["mcp", "packaging", "pydantic"],
        )

    def test_package_manifest_covers_packaged_data(self) -> None:
        manifest = verifier.build_package_manifest(REPO_ROOT / "src" / "mcp_hcl")
        self.assertIn("__init__.py", manifest)
        self.assertIn("server.py", manifest)
        self.assertIn("data/upstream_contracts.json", manifest)
        self.assertIn("data/hcl_open_gate.ps1", manifest)
        self.assertFalse(any("__pycache__" in name for name in manifest))
        self.assertTrue(all(len(digest) == 64 for digest in manifest.values()))

    def test_locate_artifacts_requires_exactly_one_wheel_and_sdist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            wheel = dist / "mcp_hcl-0.5.0-py3-none-any.whl"
            sdist = dist / "mcp_hcl-0.5.0.tar.gz"
            wheel.write_bytes(b"wheel")
            sdist.write_bytes(b"sdist")
            self.assertEqual(
                verifier.locate_artifacts(dist, "0.5.0"),
                {"wheel": wheel, "sdist": sdist},
            )
            stale = dist / "mcp_hcl-0.5.0-1-py3-none-any.whl"
            stale.write_bytes(b"stale")
            with self.assertRaises(verifier.VerificationError):
                verifier.locate_artifacts(dist, "0.5.0")

    def test_locate_artifacts_rejects_missing_version_and_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            with self.assertRaises(verifier.VerificationError):
                verifier.locate_artifacts(dist, "0.5.0")
            (dist / "mcp_hcl-0.4.0-py3-none-any.whl").write_bytes(b"old")
            (dist / "mcp_hcl-0.4.0.tar.gz").write_bytes(b"old")
            with self.assertRaises(verifier.VerificationError):
                verifier.locate_artifacts(dist, "0.5.0")
            with self.assertRaises(verifier.VerificationError):
                verifier.locate_artifacts(dist / "missing", "0.5.0")

    def test_locate_artifacts_rejects_extra_files_in_distribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            (dist / "mcp_hcl-0.5.0-py3-none-any.whl").write_bytes(b"wheel")
            (dist / "mcp_hcl-0.5.0.tar.gz").write_bytes(b"sdist")
            (dist / "unrelated.txt").write_text("noise", encoding="utf-8")
            with self.assertRaises(verifier.VerificationError):
                verifier.locate_artifacts(dist, "0.5.0")

    @unittest.skipIf(
        os.environ.get("MCP_SOFTWARE_NATIVE_AUDIT_ROOT"),
        "guarded acceptance runs cannot create subprocesses; run this module directly",
    )
    def test_source_state_records_full_commit(self) -> None:
        commit, changes = verifier.source_state(REPO_ROOT)
        self.assertRegex(commit, r"^[0-9a-f]{40}$")
        self.assertIsInstance(changes, list)

    def test_require_clean_source_guard_fails_before_building_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            dist = workspace / "dist"
            dist.mkdir()
            (dist / "mcp_hcl-0.5.0-py3-none-any.whl").write_bytes(b"wheel")
            (dist / "mcp_hcl-0.5.0.tar.gz").write_bytes(b"sdist")
            receipts = workspace / "receipts"
            original = verifier.source_state
            verifier.source_state = lambda root: ("a" * 40, [" M src/mcp_hcl/server.py"])
            try:
                exit_code = verifier.main(
                    [
                        "--dist-dir",
                        str(dist),
                        "--receipt-root",
                        str(receipts),
                        "--require-clean-source",
                    ]
                )
            finally:
                verifier.source_state = original
            self.assertEqual(exit_code, 1)
            written = list(receipts.glob("*/receipt.json"))
            self.assertEqual(len(written), 1)
            self.assertFalse(json.loads(written[0].read_text(encoding="utf-8"))["passed"])

    def test_validate_probe_result_accepts_clean_probe(self) -> None:
        document = probe_document()
        self.assertEqual(
            verifier.validate_probe_result(
                document,
                version=verifier.read_project_version(REPO_ROOT),
                contract=verifier.load_contract(REPO_ROOT),
                venv_prefix=document["prefix"],
            ),
            [],
        )

    def test_validate_probe_result_rejects_source_import_and_fake_pass(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        version = verifier.read_project_version(REPO_ROOT)
        cases = []
        shadowed = copy.deepcopy(probe_document())
        shadowed["import_path"] = str(REPO_ROOT / "src" / "mcp_hcl" / "__init__.py")
        shadowed["source_tree_shadowed"] = True
        cases.append((shadowed, "inside the source tree"))

        fake_pass = copy.deepcopy(probe_document())
        fake_pass["full_live_gate_passed"] = True
        cases.append((fake_pass, "full_live_gate_passed"))

        wrong_version = copy.deepcopy(probe_document())
        wrong_version["distribution_version"] = "9.9.9"
        cases.append((wrong_version, "distribution version"))

        wrong_tools = copy.deepcopy(probe_document())
        wrong_tools["stdio"]["tool_names"] = ["hcl_plan_topology"]
        cases.append((wrong_tools, "tool list"))

        for document, expected in cases:
            with self.subTest(expected=expected):
                violations = verifier.validate_probe_result(
                    document,
                    version=version,
                    contract=contract,
                    venv_prefix=document["prefix"],
                )
                self.assertTrue(
                    any(expected in violation for violation in violations),
                    violations,
                )

    def test_validate_probe_result_rejects_incomplete_check_set(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        version = verifier.read_project_version(REPO_ROOT)
        document = probe_document()

        missing = copy.deepcopy(document)
        missing["checks"] = missing["checks"][:-1]
        violations = verifier.validate_probe_result(
            missing, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any("missing probe checks" in violation for violation in violations), violations
        )

        duplicate = copy.deepcopy(document)
        duplicate["checks"].append(copy.deepcopy(duplicate["checks"][0]))
        violations = verifier.validate_probe_result(
            duplicate, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any("duplicate probe checks" in violation for violation in violations), violations
        )

        failed = copy.deepcopy(document)
        failed["checks"][3]["passed"] = False
        violations = verifier.validate_probe_result(
            failed, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any("failed probe checks" in violation for violation in violations), violations
        )

    def test_validate_probe_result_rejects_inherited_site_packages(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        version = verifier.read_project_version(REPO_ROOT)
        document = probe_document()
        document["pyvenv_include_system_site_packages"] = "true"
        violations = verifier.validate_probe_result(
            document, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any("inherits system site packages" in violation for violation in violations),
            violations,
        )

    def test_validate_probe_result_rejects_incomplete_write_gate(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        version = verifier.read_project_version(REPO_ROOT)
        document = probe_document()
        document["stdio"]["write_gate"].pop("hcl_console_exec")
        violations = verifier.validate_probe_result(
            document, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(any("write gate" in violation for violation in violations), violations)

    def test_validate_probe_result_rejects_missing_project_console_entry_point(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        version = verifier.read_project_version(REPO_ROOT)
        document = probe_document()
        document["console_scripts"].pop("mcp-hcl-project")
        document["console_script_paths"].pop("mcp-hcl-project")
        violations = verifier.validate_probe_result(
            document, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any("console entry point 'mcp-hcl-project'" in violation for violation in violations),
            violations,
        )
        self.assertTrue(
            any(
                "console script 'mcp-hcl-project' is missing" in violation
                for violation in violations
            ),
            violations,
        )

    def test_validate_probe_result_rejects_missing_raw_fields(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        version = verifier.read_project_version(REPO_ROOT)
        document = probe_document()
        cases = []

        missing_package_files = copy.deepcopy(document)
        del missing_package_files["package_files"]
        cases.append((missing_package_files, "probe package_files is missing"))

        missing_counts = copy.deepcopy(document)
        del missing_counts["package_files"]["count"]
        cases.append((missing_counts, "package_files is missing keys: count"))

        missing_status = copy.deepcopy(document)
        del missing_status["stdio"]["offline_plan"]["status"]
        cases.append((missing_status, "stdio.offline_plan is missing keys: status"))

        missing_distribution = copy.deepcopy(document)
        del missing_distribution["distribution"]
        cases.append((missing_distribution, "probe distribution is missing"))

        for candidate, expected in cases:
            with self.subTest(expected=expected):
                violations = verifier.validate_probe_result(
                    candidate, version=version, contract=contract, venv_prefix=document["prefix"]
                )
                self.assertTrue(any(expected in violation for violation in violations), violations)

    def test_validate_probe_result_rejects_incomplete_or_failing_help_smoke(self) -> None:
        contract = verifier.load_contract(REPO_ROOT)
        version = verifier.read_project_version(REPO_ROOT)
        document = probe_document()

        truncated = copy.deepcopy(document)
        truncated["console_script_help"]["mcp-hcl-project"] = truncated["console_script_help"][
            "mcp-hcl-project"
        ][:1]
        violations = verifier.validate_probe_result(
            truncated, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any(
                "help smoke for 'mcp-hcl-project' is incomplete" in violation
                for violation in violations
            ),
            violations,
        )

        missing = copy.deepcopy(document)
        del missing["console_script_help"]
        violations = verifier.validate_probe_result(
            missing, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any(
                "console script help smoke results are missing" in violation
                for violation in violations
            ),
            violations,
        )

        failing = copy.deepcopy(document)
        failing["console_script_help"]["mcp-hcl-project"][1]["returncode"] = 1
        failing["console_script_help"]["mcp-hcl-project"][1]["ok"] = False
        violations = verifier.validate_probe_result(
            failing, version=version, contract=contract, venv_prefix=document["prefix"]
        )
        self.assertTrue(
            any("help smoke for 'mcp-hcl-project' failed" in violation for violation in violations),
            violations,
        )

    def test_validate_receipt_accepts_clean_receipt(self) -> None:
        self.assertEqual(verifier.validate_receipt(receipt_document(), probe_module=probe), [])

    def test_validate_receipt_rejects_unproven_or_incomplete_runs(self) -> None:
        cases = []
        short_commit = copy.deepcopy(receipt_document())
        short_commit["source_commit"] = "abc"
        cases.append((short_commit, "source commit"))

        dirty_install = copy.deepcopy(receipt_document())
        dirty_install["clean_install"] = False
        cases.append((dirty_install, "clean install"))

        live_gate = copy.deepcopy(receipt_document())
        live_gate["full_live_gate_passed"] = True
        cases.append((live_gate, "full_live_gate_passed"))

        single_artifact = copy.deepcopy(receipt_document())
        single_artifact["artifacts"] = single_artifact["artifacts"][:1]
        cases.append((single_artifact, "expected sdist and wheel"))

        bad_sha = copy.deepcopy(receipt_document())
        bad_sha["artifacts"][0]["sha256"] = "xyz"
        cases.append((bad_sha, "sha256"))

        changed_sha = copy.deepcopy(receipt_document())
        changed_sha["artifacts"][0]["sha256_after"] = "c" * 64
        cases.append((changed_sha, "hash changed while it was installed"))

        failed_install = copy.deepcopy(receipt_document())
        failed_install["artifacts"][0]["install"] = {"returncode": 1}
        cases.append((failed_install, "installation failed"))

        for document, expected in cases:
            with self.subTest(expected=expected):
                violations = verifier.validate_receipt(document, probe_module=probe)
                self.assertTrue(
                    any(expected in violation for violation in violations),
                    violations,
                )

    def test_validate_receipt_rejects_missing_raw_artifact_fields(self) -> None:
        document = receipt_document()
        del document["artifacts"][0]["filename"]
        violations = verifier.validate_receipt(document, probe_module=probe)
        self.assertTrue(
            any("missing keys: filename" in violation for violation in violations), violations
        )


class WorkflowWiringTests(unittest.TestCase):
    """Static checks that releases only publish after installed-artifact proof."""

    def read_workflow(self, name: str) -> str:
        return (REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_release_verifies_installed_artifacts_before_publishing(self) -> None:
        release = self.read_workflow("release.yml")
        command = (
            "python scripts/verify_release_artifacts.py --dist-dir dist "
            "--receipt-root work/artifact-verification --require-clean-source"
        )
        self.assertIn(command, release)
        self.assertGreater(
            release.index(command),
            release.index("Build sdist and wheel"),
            "artifact verification must run after the artifacts are built",
        )
        self.assertIn("work/artifact-verification/", release)

    def test_software_ci_runs_artifact_verification_and_uploads_evidence(self) -> None:
        software_ci = self.read_workflow("software-ci.yml")
        self.assertIn("verify_release_artifacts.py", software_ci)
        self.assertIn("work/artifact-verification/", software_ci)
        self.assertNotIn("--inherit-system-site-packages", software_ci)

    def test_every_workflow_uses_action_is_pinned_to_a_commit(self) -> None:
        pattern = re.compile(r"uses:\s*(\S+)")
        for name in ("release.yml", "software-ci.yml"):
            for action in pattern.findall(self.read_workflow(name)):
                self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$", f"{name}: {action}")


@unittest.skipIf(
    os.environ.get("MCP_SOFTWARE_NATIVE_AUDIT_ROOT"),
    "guarded acceptance runs cannot create subprocesses; run this module directly",
)
class BuiltWheelInstallTests(unittest.TestCase):
    """Build a real wheel from this checkout and install it non-editable.

    The install is deliberately allowed to see the base interpreter's packages
    so the test can run on a machine without a pre-populated wheel cache. That
    mode must never be reported as clean evidence, so the verifier has to fail
    the run even though the real install and MCP probe succeeded; the test
    asserts both the real work and that refusal.
    """

    def test_built_wheel_installs_and_non_clean_mode_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            dist = workspace / "dist"
            dist.mkdir()
            build = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-deps",
                    "--no-build-isolation",
                    "--wheel-dir",
                    str(dist),
                    str(REPO_ROOT),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if build.returncode != 0:
                self.skipTest(f"cannot build a wheel here: {build.stderr[-400:]}")
            wheel = next(dist.glob("mcp_hcl-*.whl"))
            version = verifier.read_project_version(REPO_ROOT)
            record = verifier.verify_artifact(
                "wheel",
                wheel,
                root=REPO_ROOT,
                version=version,
                contract=verifier.load_contract(REPO_ROOT),
                package_manifest=verifier.build_package_manifest(REPO_ROOT / "src" / "mcp_hcl"),
                direct_dependencies=verifier.project_direct_dependencies(REPO_ROOT),
                evidence_dir=workspace / "evidence",
                base_python=Path(sys.executable),
                timeout=300,
                inherit_system_site_packages=True,
                keep_workspace=False,
                workspace_parent=workspace,
            )
            # The real install and stdio probe must still have happened; the
            # probe exits non-zero because the inherited site packages make the
            # run unclean, which is exactly the refusal under test.
            self.assertEqual(record["install"]["returncode"], 0, record)
            self.assertEqual(record["probe_returncode"], 1, record)
            document = record["probe"]
            self.assertEqual(document["distribution_version"], version)
            self.assertEqual(
                document["console_scripts"]["mcp-hcl-project"], "mcp_hcl.project_cli:main"
            )
            self.assertTrue(
                all(row["ok"] for row in document["console_script_help"]["mcp-hcl-project"])
            )
            self.assertEqual(len(document["stdio"]["tool_names"]), 55)
            self.assertEqual(len(document["stdio"]["resource_uris"]), 6)
            self.assertTrue(document["stdio"]["offline_plan"]["valid"])
            self.assertEqual(
                {
                    name
                    for name, row in document["stdio"]["write_gate"].items()
                    if row["status"] == "rejected"
                },
                {"hcl_backend_topology", "hcl_device_power", "hcl_console_exec"},
            )
            self.assertFalse(
                document["stdio"]["write_gate"]["hcl_device_power"]["full_live_gate_passed"]
            )
            # ... but a venv that inherits site packages is never clean evidence.
            self.assertIs(record["passed"], False)
            self.assertIs(record["clean_install"], False)
            self.assertTrue(
                any(
                    "inherits system site packages" in violation
                    for violation in record["violations"]
                ),
                record["violations"],
            )


if __name__ == "__main__":
    unittest.main()
