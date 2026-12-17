"""Checks for offline CI, evidence metadata, dependency pins and stdio smoke."""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = REPO_ROOT / "scripts"
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
CONSTRAINTS = REPO_ROOT / "constraints" / "software-tested.txt"
ACTION_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(?:\s*#.*)?$", re.MULTILINE)
ACTION_SHA = re.compile(r"^[^@]+@[0-9a-f]{40}$")
PIN_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+!-]*)$")

REVIEWED_PINS = {
    "actions/checkout": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    "actions/setup-python": "actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97",
    "actions/upload-artifact": "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
}


def load_script_module(name: str, filename: str):
    path = SCRIPT_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runner = load_script_module("run_software_verification_under_test", "run_software_verification.py")
stdio_smoke = load_script_module("verify_offline_stdio_under_test", "verify_offline_stdio.py")
dsh_smoke = load_script_module("verify_dsh_bundle_under_test", "verify_dsh_bundle.py")
offline_suite = load_script_module("offline_suite", "offline_suite.py")


class FakeGit:
    def __init__(self, responses=None, error=None):
        self.responses = responses or {}
        self.error = error
        self.calls = []

    def __call__(self, repository_root, *arguments):
        self.calls.append((repository_root, arguments))
        if self.error is not None:
            return None
        return self.responses.get(arguments)


def git_responses(sha: str, status: str = "", branch: str | None = "main") -> dict:
    return {
        ("rev-parse", "HEAD"): sha,
        ("status", "--porcelain", "--untracked-files=normal"): status,
        ("symbolic-ref", "--quiet", "--short", "HEAD"): branch,
    }


class ExecutorIdentityTests(unittest.TestCase):
    def test_github_environment_is_observed_not_hardcoded(self) -> None:
        sha = "a" * 40
        environment = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_WORKFLOW": "Offline stdio CI",
            "GITHUB_JOB": "pinned-constraints",
            "GITHUB_RUN_ID": "12345",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_ACTOR": "octocat",
            "GITHUB_REPOSITORY": "yzd098776/dsh-HCL-mcp",
            "GITHUB_REF": "refs/pull/7/merge",
            "GITHUB_SHA": sha,
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
            "RUNNER_NAME": "GitHub Actions 7",
            "RUNNER_ENVIRONMENT": "github-hosted",
        }
        executor = runner.build_executor(environment)
        self.assertEqual(executor["kind"], "github-actions")
        self.assertEqual(
            executor["github"],
            {
                "workflow": "Offline stdio CI",
                "job": "pinned-constraints",
                "run_id": "12345",
                "run_attempt": "2",
                "actor": "octocat",
                "repository": "yzd098776/dsh-HCL-mcp",
                "ref": "refs/pull/7/merge",
                "sha": sha,
                "runner_os": "Linux",
                "runner_arch": "X64",
                "runner_name": "GitHub Actions 7",
                "runner_environment": "github-hosted",
            },
        )
        self.assertTrue(executor["hostname"])
        self.assertTrue(executor["user"])
        self.assertTrue(executor["platform"])
        self.assertEqual(executor["python_executable"], sys.executable)

    def test_non_ci_environment_is_local(self) -> None:
        for environment in ({}, {"GITHUB_ACTIONS": "false", "RUNNER_OS": "Windows"}):
            with self.subTest(environment=environment):
                executor = runner.build_executor(environment)
                self.assertEqual(executor["kind"], "local")
                self.assertIsNone(executor["github"])

    def test_runner_contains_no_hardcoded_executor_label(self) -> None:
        source = (SCRIPT_DIR / "run_software_verification.py").read_text(encoding="utf-8")
        self.assertNotIn("Codex", source)


class CommitMetadataTests(unittest.TestCase):
    def test_clean_checked_out_commit_records_sha_branch_and_ci_match(self) -> None:
        sha = "b" * 40
        fake = FakeGit(git_responses(sha))
        commit = runner.git_metadata(REPO_ROOT, {"GITHUB_SHA": sha}, run_git=fake)
        self.assertEqual(
            commit,
            {
                "sha": sha,
                "dirty": False,
                "branch": "main",
                "source": "git",
                "ci_sha": sha,
                "ci_sha_matches": True,
            },
        )
        self.assertEqual(
            [call[1] for call in fake.calls],
            [
                ("rev-parse", "HEAD"),
                ("status", "--porcelain", "--untracked-files=normal"),
                ("symbolic-ref", "--quiet", "--short", "HEAD"),
            ],
        )

    def test_dirty_tree_and_detached_head_are_recorded(self) -> None:
        sha = "c" * 40
        fake = FakeGit(git_responses(sha, status=" M src/x.py\n?? new.txt\n", branch=None))
        commit = runner.git_metadata(REPO_ROOT, {}, run_git=fake)
        self.assertTrue(commit["dirty"])
        self.assertIsNone(commit["branch"])
        self.assertEqual(commit["source"], "git")
        self.assertIsNone(commit["ci_sha"])
        self.assertIsNone(commit["ci_sha_matches"])

    def test_ci_sha_mismatch_is_flagged_but_measured_head_is_kept(self) -> None:
        head, claimed = "d" * 40, "e" * 40
        fake = FakeGit(git_responses(head))
        commit = runner.git_metadata(REPO_ROOT, {"GITHUB_SHA": claimed}, run_git=fake)
        self.assertEqual(commit["sha"], head)
        self.assertEqual(commit["ci_sha"], claimed)
        self.assertIs(commit["ci_sha_matches"], False)

    def test_failed_git_falls_back_to_ci_sha_then_unavailable(self) -> None:
        sha = "f" * 40
        fallback = runner.git_metadata(
            REPO_ROOT, {"GITHUB_SHA": sha}, run_git=FakeGit(error=OSError("git missing"))
        )
        self.assertEqual(fallback["sha"], sha)
        self.assertEqual(fallback["source"], "github-sha")
        self.assertIsNone(fallback["dirty"])
        self.assertIs(fallback["ci_sha_matches"], True)
        missing = runner.git_metadata(REPO_ROOT, {}, run_git=FakeGit(error=OSError("git missing")))
        self.assertIsNone(missing["sha"])
        self.assertEqual(missing["source"], "unavailable")
        self.assertIsNone(missing["dirty"])
        self.assertIsNone(missing["ci_sha_matches"])


class ManifestTests(unittest.TestCase):
    def test_manifest_covers_packaging_workflows_docs_and_sources(self) -> None:
        manifest = runner.collect_manifest(REPO_ROOT)
        required = {
            ".github/workflows/offline-stdio-ci.yml",
            ".github/workflows/release.yml",
            ".github/workflows/software-ci.yml",
            "LICENSE",
            "README.md",
            "constraints/software-tested.txt",
            "docs/deepseek-harness.md",
            "dsh/cordis.patch.yml",
            "dsh/package.json",
            "dsh/README.md",
            "package.json",
            "pyproject.toml",
            "scripts/run_software_verification.py",
            "scripts/verify_offline_stdio.py",
            "src/mcp_hcl/server.py",
            "tests/test_ci_evidence.py",
        }
        self.assertTrue(required <= set(manifest), sorted(required - set(manifest)))
        for path, digest in manifest.items():
            self.assertNotIn("\\", path)
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
            self.assertFalse(path.startswith(("work/", "build/", "dist/", ".ruff_cache/")))
            self.assertNotIn("__pycache__", path)
            self.assertNotIn(".egg-info", path)
        self.assertTrue(runner.manifest_matches(REPO_ROOT, manifest))

    def test_manifest_change_detects_modify_add_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "docs").mkdir()
            (base / "src" / "pkg").mkdir(parents=True)
            (base / "work").mkdir()
            guide = base / "docs" / "guide.md"
            guide.write_text("one", encoding="utf-8")
            (base / "README.md").write_text("root", encoding="utf-8")
            (base / "src" / "pkg" / "mod.py").write_text("x = 1", encoding="utf-8")
            (base / "work" / "result.json").write_text("{}", encoding="utf-8")
            cache = base / "src" / "pkg" / "__pycache__"
            cache.mkdir()
            (cache / "mod.cpython-312.pyc").write_bytes(b"cache")
            baseline = runner.collect_manifest(base)
            self.assertEqual(set(baseline), {"README.md", "docs/guide.md", "src/pkg/mod.py"})
            self.assertTrue(runner.manifest_matches(base, baseline))
            guide.write_text("two", encoding="utf-8")
            self.assertFalse(runner.manifest_matches(base, baseline))
            guide.write_text("one", encoding="utf-8")
            self.assertTrue(runner.manifest_matches(base, baseline))
            added = base / "docs" / "new.md"
            added.write_text("new", encoding="utf-8")
            self.assertFalse(runner.manifest_matches(base, baseline))
            added.unlink()
            self.assertTrue(runner.manifest_matches(base, baseline))
            guide.unlink()
            self.assertFalse(runner.manifest_matches(base, baseline))


class ConstraintsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = CONSTRAINTS.read_text(encoding="utf-8")
        self.lines = [
            line.strip()
            for line in self.text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    def test_pins_are_exact_and_unique(self) -> None:
        pins: dict[str, Version] = {}
        for line in self.lines:
            match = PIN_LINE.match(line)
            self.assertIsNotNone(match, line)
            name, version = match.groups()
            canonical = canonicalize_name(name)
            self.assertNotIn(canonical, pins, f"duplicate pin for {canonical}")
            pins[canonical] = Version(version)
        self.assertGreaterEqual(len(pins), 25)
        for name in ("mcp", "pydantic", "packaging", "ruff", "jsonschema", "anyio", "starlette"):
            self.assertIn(name, pins)
        for option in ("-e", "--index-url", "git+", "http://", "https://"):
            self.assertNotIn(option, "\n".join(self.lines))

    def test_pins_satisfy_declared_runtime_and_dev_dependencies(self) -> None:
        import tomllib

        project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        requirements = list(project["project"]["dependencies"])
        requirements.extend(project["project"]["optional-dependencies"]["dev"])
        pins: dict[str, Version] = {}
        for line in self.lines:
            match = PIN_LINE.match(line)
            assert match is not None
            pins[canonicalize_name(match.group(1))] = Version(match.group(2))
        for raw in requirements:
            requirement = Requirement(raw)
            name = canonicalize_name(requirement.name)
            with self.subTest(requirement=raw):
                self.assertIn(name, pins)
                self.assertIn(pins[name], requirement.specifier)

    def test_header_records_honest_provenance_and_usage(self) -> None:
        for fragment in (
            "CPython 3.12.10",
            "Windows 11 x64",
            "Python 3.11",
            "Linux",
            "64cb36d",
            "offline-stdio-ci.yml",
            'pip install -c constraints/software-tested.txt -e ".[dev]"',
        ):
            self.assertIn(fragment, self.text)
        for forbidden in ("PSExecutionPolicyPreference", "Bypass"):
            self.assertNotIn(forbidden, self.text)


class OfflineCiWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = (WORKFLOW_DIR / "offline-stdio-ci.yml").read_text(encoding="utf-8")
        self.pinned, self.fresh = self.workflow.split("\n  fresh-dependencies:\n", 1)
        self.pinned = self.pinned.split("\njobs:\n", 1)[1]
        self.pinned_matrix = self.pinned.split("\n    steps:\n", 1)[0]

    def test_matrix_runs_windows_and_linux_on_311_and_312(self) -> None:
        entries = re.findall(
            r'- os: (\S+)\n\s+python-version: "([^"]+)"\n\s+suite: (\S+)',
            self.pinned_matrix,
        )
        self.assertEqual(
            entries,
            [
                ("windows-latest", "3.11", "windows-full"),
                ("windows-latest", "3.12", "windows-full"),
                ("ubuntu-latest", "3.11", "linux-offline"),
                ("ubuntu-latest", "3.12", "linux-offline"),
            ],
        )
        self.assertIn("fail-fast: false", self.pinned)
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertIn("pull_request:", self.workflow)

    def test_linux_lanes_use_the_offline_whitelist_and_windows_runs_everything(self) -> None:
        self.assertIn(
            "python scripts/check_all.py --suite ${{ matrix.suite }} --receipt-root work/ci-checks",
            self.pinned,
        )
        self.assertIn(
            "python scripts/check_all.py --suite linux-offline --receipt-root work/ci-checks",
            self.fresh,
        )
        self.assertNotIn("windows-full", self.fresh)
        for platform, suite in (
            ("windows-latest", "windows-full"),
            ("ubuntu-latest", "linux-offline"),
        ):
            self.assertIn(f"- os: {platform}\n", self.pinned_matrix)
            self.assertIn(f"suite: {suite}\n", self.pinned_matrix)

    def test_workflow_does_not_override_the_runner_powershell_policy(self) -> None:
        for forbidden in (
            "PSExecutionPolicyPreference",
            "ExecutionPolicy",
            "Bypass",
            "Set-ExecutionPolicy",
        ):
            self.assertNotIn(forbidden, self.workflow)

    def test_published_actions_are_pinned_to_reviewed_commits(self) -> None:
        for path in sorted(WORKFLOW_DIR.glob("*.yml")):
            actions = ACTION_LINE.findall(path.read_text(encoding="utf-8"))
            self.assertTrue(actions, path.name)
            for action in actions:
                self.assertRegex(action, ACTION_SHA, f"{path.name}: {action}")
        actions = set(ACTION_LINE.findall(self.workflow))
        self.assertEqual(actions, set(REVIEWED_PINS.values()))

    def test_workflow_is_read_only_and_never_publishes(self) -> None:
        self.assertIn("permissions:\n  contents: read\n", self.workflow)
        self.assertIn('MCP_HCL_ALLOW_LIVE_WRITE: "0"', self.workflow)
        for forbidden in (
            "contents: write",
            "pull-requests: write",
            "packages: write",
            "id-token: write",
            "pypi-publish",
            "twine",
            "gh release",
            "action-gh-release",
            "git push",
            "gh pr create",
            "softprops",
        ):
            self.assertNotIn(forbidden, self.workflow)

    def test_pinned_lane_uses_tested_constraints_and_fresh_lane_does_not(self) -> None:
        self.assertIn('-c constraints/software-tested.txt -e ".[dev]"', self.pinned)
        self.assertIn("python -m pip check", self.pinned)
        self.assertNotIn("constraints/software-tested.txt", self.fresh)
        self.assertIn('--disable-pip-version-check -e ".[dev]"', self.fresh)
        self.assertIn("python -m pip check", self.fresh)

    def test_both_lanes_run_suite_and_installed_stdio_smoke_with_upload(self) -> None:
        for name, lane, check_command in (
            (
                "pinned",
                self.pinned,
                "python scripts/check_all.py --suite ${{ matrix.suite }} "
                "--receipt-root work/ci-checks",
            ),
            (
                "fresh",
                self.fresh,
                "python scripts/check_all.py --suite linux-offline --receipt-root work/ci-checks",
            ),
        ):
            with self.subTest(lane=name):
                self.assertIn(check_command, lane)
                self.assertIn(
                    "python scripts/verify_offline_stdio.py --receipt work/stdio-smoke/receipt.json",
                    lane,
                )
                self.assertIn("if: always()", lane)
                self.assertIn(
                    "actions/upload-artifact@"
                    + REVIEWED_PINS["actions/upload-artifact"].split("@")[1],
                    lane,
                )
                self.assertIn("work/ci-checks/", lane)
                self.assertIn("work/stdio-smoke/", lane)


class OfflineSuiteSelectionTests(unittest.TestCase):
    WINDOWS_IMPORTS = frozenset(
        {
            "msvcrt",
            "win32api",
            "win32con",
            "win32pipe",
            "win32file",
            "win32security",
            "pywintypes",
            "_winapi",
        }
    )
    WINDOWS_HOSTILE = {
        "test_console",
        "test_console_diagnostics",
        "test_console_ownership",
        "test_inspection",
        "test_050_environment",
        "test_lab_account_plan",
        "test_live_gate_script",
        "test_p0",
        "test_gui_identity",
        "test_gui_relay",
    }
    REASON_KEYWORDS = {
        "test_console": ("msvcrt", "WinDLL", "named pipe"),
        "test_console_diagnostics": ("test_console", "WinDLL"),
        "test_console_ownership": ("NamedPipeServer", "named pipe"),
        "test_inspection": ("NamedPipeServer", "named-pipe"),
        "test_050_environment": ("powershell.exe",),
        "test_lab_account_plan": ("powershell.exe", "WinDLL"),
        "test_live_gate_script": ("PowerShell",),
        "test_p0": ("powershell.exe",),
        "test_gui_identity": ("msvcrt", "native_windows_required", "WinDLL"),
        "test_gui_relay": ("GuiProfileLease", "PowerShell"),
    }

    def setUp(self) -> None:
        self.modules = sorted(path.stem for path in (REPO_ROOT / "tests").glob("test_*.py"))

    def test_every_module_is_in_exactly_one_explicit_collection(self) -> None:
        whitelist = list(offline_suite.LINUX_OFFLINE_MODULES)
        windows_only = offline_suite.WINDOWS_ONLY_MODULES
        self.assertEqual(whitelist, sorted(whitelist))
        self.assertEqual(len(whitelist), len(set(whitelist)))
        self.assertFalse(set(whitelist) & set(windows_only), "collections must be disjoint")
        self.assertEqual(set(self.modules), set(whitelist) | set(windows_only))
        for name, reason in windows_only.items():
            with self.subTest(module=name):
                self.assertTrue(reason.strip(), f"{name} needs a concrete exclusion reason")

    def test_known_windows_requirements_are_explained_and_excluded(self) -> None:
        self.assertEqual(set(offline_suite.WINDOWS_ONLY_MODULES), self.WINDOWS_HOSTILE)
        for name, fragments in self.REASON_KEYWORDS.items():
            with self.subTest(module=name):
                self.assertNotIn(name, offline_suite.LINUX_OFFLINE_MODULES)
                reason = offline_suite.WINDOWS_ONLY_MODULES[name]
                for fragment in fragments:
                    self.assertIn(fragment, reason)
        for name in (
            "test_040_console",
            "test_050_evidence",
            "test_artifact_verification",
            "test_ci_evidence",
            "test_mcp_contract",
            "test_path_safety",
            "test_project_maintenance",
        ):
            with self.subTest(module=name):
                self.assertIn(name, offline_suite.LINUX_OFFLINE_MODULES)

    def test_whitelisted_modules_have_no_top_level_windows_only_imports(self) -> None:
        for name in offline_suite.LINUX_OFFLINE_MODULES:
            tree = ast.parse((REPO_ROOT / "tests" / f"{name}.py").read_text(encoding="utf-8"))
            roots: set[str] = set()
            for node in tree.body:
                if isinstance(node, ast.Import):
                    roots.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    roots.add((node.module or "").split(".")[0])
            with self.subTest(module=name):
                self.assertFalse(
                    roots & self.WINDOWS_IMPORTS,
                    f"{name} imports Windows-only modules at import time: "
                    f"{sorted(roots & self.WINDOWS_IMPORTS)}",
                )

    def test_selection_honours_explicit_suites_and_host_platform(self) -> None:
        linux = offline_suite.select_modules(self.modules, suite="linux-offline", system="Linux")
        self.assertEqual(linux, sorted(offline_suite.LINUX_OFFLINE_MODULES))
        self.assertTrue(set(linux).isdisjoint(offline_suite.WINDOWS_ONLY_MODULES))
        windows = offline_suite.select_modules(self.modules, suite="windows-full", system="Windows")
        self.assertEqual(windows, self.modules)
        self.assertEqual(offline_suite.resolve_suite("auto", "Windows"), "windows-full")
        self.assertEqual(offline_suite.resolve_suite("auto", "Linux"), "linux-offline")
        with self.assertRaisesRegex(ValueError, "requires Linux"):
            offline_suite.select_modules(self.modules, suite="linux-offline", system="Windows")
        with self.assertRaisesRegex(ValueError, "requires Windows"):
            offline_suite.select_modules(self.modules, suite="windows-full", system="Linux")
        with self.assertRaisesRegex(ValueError, "no offline test suite"):
            offline_suite.resolve_suite("auto", "Darwin")
        with self.assertRaisesRegex(ValueError, "unknown offline suite"):
            offline_suite.resolve_suite("everything", "Linux")

    def test_new_or_missing_modules_fail_loudly_instead_of_changing_scope(self) -> None:
        surprise = [*self.modules, "test_surprise"]
        for suite, system in (("linux-offline", "Linux"), ("windows-full", "Windows")):
            with (
                self.subTest(suite=suite),
                self.assertRaisesRegex(ValueError, "unclassified test modules.*test_surprise"),
            ):
                offline_suite.select_modules(surprise, suite=suite, system=system)
        missing = [name for name in self.modules if name != "test_ci_evidence"]
        with self.assertRaisesRegex(ValueError, "missing from tests/.*test_ci_evidence"):
            offline_suite.select_modules(missing, suite="linux-offline", system="Linux")

    def test_check_all_forwards_the_explicit_suite_and_whitelist(self) -> None:
        check_all = load_script_module("check_all_under_test", "check_all.py")
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            return mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as temporary:
            for argv, system, suite, expected in (
                (
                    ["check_all.py", "--suite", "linux-offline", "--receipt-root", temporary],
                    "Linux",
                    "linux-offline",
                    sorted(offline_suite.LINUX_OFFLINE_MODULES),
                ),
                (
                    ["check_all.py", "--suite", "auto", "--receipt-root", temporary],
                    "Windows",
                    "windows-full",
                    self.modules,
                ),
            ):
                calls.clear()
                with (
                    self.subTest(system=system, suite=suite),
                    mock.patch.object(check_all.platform, "system", return_value=system),
                    mock.patch.object(check_all.subprocess, "run", side_effect=fake_run),
                    mock.patch.object(sys, "argv", argv),
                ):
                    self.assertEqual(check_all.main(), 0)
                runner_command = calls[-1]
                self.assertEqual(runner_command[0], sys.executable)
                self.assertEqual(
                    runner_command[runner_command.index("--suite") + 1],
                    suite,
                )
                self.assertEqual(
                    runner_command[runner_command.index("--allow-software-script-tests") + 1 :],
                    expected,
                )


class SoftwareFixturePortabilityTests(unittest.TestCase):
    def test_synthetic_fixture_runs_without_ctypes_windll(self) -> None:
        """A POSIX ctypes has no WinDLL; the fixture must still install its sentinel."""
        script = "\n".join(
            [
                "import ctypes, sys, unittest",
                "tests, src = sys.argv[1:3]",
                "sys.path[:0] = [src, tests]",
                "del ctypes.WinDLL",
                "from software_fixtures import SoftwareCase",
                "class Guarded(SoftwareCase):",
                "    def test_native_identity_stays_blocked(self):",
                "        with self.assertRaisesRegex(",
                "            AssertionError, 'Unexpected native identity/pipe API'",
                "        ):",
                "            ctypes.WinDLL('kernel32')",
                "result = unittest.TextTestRunner(verbosity=0).run(",
                "    unittest.TestLoader().loadTestsFromTestCase(Guarded)",
                ")",
                "print('windll_after_cleanup=%r' % hasattr(ctypes, 'WinDLL'))",
                "raise SystemExit(0 if result.wasSuccessful() else 1)",
            ]
        )
        completed = subprocess.run(
            [sys.executable, "-c", script, str(REPO_ROOT / "tests"), str(REPO_ROOT / "src")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("windll_after_cleanup=False", completed.stdout)


class StdioContractEvaluationTests(unittest.TestCase):
    TOOLS = frozenset(
        {
            "hcl_backend_capabilities",
            "hcl_backend_topology",
            "hcl_console_exec",
            "hcl_device_power",
            "hcl_plan_topology",
        }
    )
    RESOURCES = frozenset({"hcl://capabilities"})
    WRITE_TOOLS = ("hcl_backend_topology", "hcl_device_power", "hcl_console_exec")
    EXPECTED_CHECKS = [
        "initialize",
        "tool_contract",
        "resource_contract",
        "capabilities_resource",
        "offline_planning_call",
        "default_write_gate_refused",
    ]

    def good_contract(self) -> dict:
        return {
            "server_info": {"name": "mcp-hcl", "version": "0.5.0"},
            "tool_names": sorted(self.TOOLS),
            "resource_uris": sorted(self.RESOURCES),
            "capabilities": {
                "version": "0.5.0",
                "live_gate": {"full_live_gate_passed": False},
            },
            "backend_capabilities": {
                "write_verbs_enabled": False,
                "console_exec_enabled": False,
                "full_live_gate_passed": False,
            },
            "offline_plan": {"valid": True, "device_count": 2},
            "write_gate": {
                tool: {
                    "status": "rejected",
                    "codes": ["writes_disabled"],
                    "full_live_gate_passed": False,
                }
                for tool in self.WRITE_TOOLS
            },
        }

    def evaluate(self, contract: dict) -> list[dict]:
        return stdio_smoke.evaluate_contract(
            contract, "0.5.0", self.TOOLS, self.RESOURCES, self.WRITE_TOOLS
        )

    def test_complete_contract_passes_every_check(self) -> None:
        checks = self.evaluate(self.good_contract())
        self.assertEqual([row["name"] for row in checks], self.EXPECTED_CHECKS)
        self.assertTrue(all(row["passed"] for row in checks), checks)

    def test_each_contract_regression_fails_its_own_check(self) -> None:
        mutations = [
            (
                "wrong server version",
                lambda doc: doc["server_info"].update(version="0.4.0"),
                "initialize",
            ),
            (
                "missing tool",
                lambda doc: doc["tool_names"].remove("hcl_plan_topology"),
                "tool_contract",
            ),
            (
                "unexpected tool",
                lambda doc: doc["tool_names"].append("hcl_surprise"),
                "tool_contract",
            ),
            ("missing resource", lambda doc: doc["resource_uris"].clear(), "resource_contract"),
            (
                "write verbs reported enabled",
                lambda doc: doc["backend_capabilities"].update(write_verbs_enabled=True),
                "capabilities_resource",
            ),
            (
                "live gate reported passed",
                lambda doc: doc["capabilities"]["live_gate"].update(full_live_gate_passed=True),
                "capabilities_resource",
            ),
            (
                "offline plan invalid",
                lambda doc: doc["offline_plan"].update(valid=False),
                "offline_planning_call",
            ),
            (
                "write tool accepted",
                lambda doc: doc["write_gate"]["hcl_device_power"].update(status="accepted"),
                "default_write_gate_refused",
            ),
            (
                "write refusal missing code",
                lambda doc: doc["write_gate"]["hcl_console_exec"].update(codes=["other"]),
                "default_write_gate_refused",
            ),
            (
                "write gate call omitted",
                lambda doc: doc["write_gate"].pop("hcl_backend_topology"),
                "default_write_gate_refused",
            ),
            (
                "extra write gate call",
                lambda doc: doc["write_gate"].update(
                    hcl_live_deploy={"status": "rejected", "codes": ["writes_disabled"]}
                ),
                "default_write_gate_refused",
            ),
        ]
        for label, mutate, expected_failure in mutations:
            with self.subTest(label=label):
                document = copy.deepcopy(self.good_contract())
                mutate(document)
                checks = self.evaluate(document)
                failed = [row["name"] for row in checks if not row["passed"]]
                self.assertEqual(failed, [expected_failure])


class DshBundleCompatibilityTests(unittest.TestCase):
    EVIDENCE = REPO_ROOT / "docs" / "evidence" / "dsh-bundle-0.3.0-rc.2.json"

    def good_probe(self) -> dict:
        config = {
            "serverName": "hcl",
            "transport": "stdio",
            "command": "mcp-hcl",
            "args": [],
            "failOnStartupError": False,
            "toolCallTimeoutMs": 120000,
            "env": {"MCP_HCL_SCHEMA_MODE": "dsh", "MCP_HCL_ALLOW_LIVE_WRITE": "0"},
        }
        return {
            "probe": "dsh_mcp_client_host_probe",
            "runtime": {
                "package": "@deepseek-ai/dsh",
                "version": "0.3.0-rc.2",
                "node": "v24.22.3",
                "mcp_client_version": "0.3.0-rc.2",
            },
            "bundle_section_present": True,
            "row": {"id": "mcp-hcl", "name": "@deepseek-ai/dsh-mcp-client", "config": config},
            "resolved": {
                "serverName": "hcl",
                "transport": "stdio",
                "command": "mcp-hcl",
                "args": [],
                "cwd": "",
                "env": dict(config["env"]),
                "toolLoading": "eager",
                "expandTemplates": False,
            },
            "ok": True,
            "result": {
                "ok": True,
                "serverInfo": {"name": "mcp-hcl", "version": "0.5.0"},
                "toolNames": [f"hcl_fixture_tool_{index:02d}" for index in range(55)],
                "truncated": False,
                "durationMs": 1200,
                "closeConfirmed": True,
            },
            "elapsedMs": 1300,
        }

    def test_both_manifests_declare_the_running_runtime_as_lower_bound(self) -> None:
        for manifest in ("package.json", "dsh/package.json"):
            with self.subTest(manifest=manifest):
                data = json.loads((REPO_ROOT / manifest).read_text(encoding="utf-8"))
                self.assertEqual(data.get("engines", {}).get("dsh"), "^0.3.0-rc.2")
        self.assertEqual(dsh_smoke.EXPECTED_TOOLS, 55)
        self.assertEqual(dsh_smoke.EXPECTED_ENV["MCP_HCL_ALLOW_LIVE_WRITE"], "0")

    def test_docs_state_verified_range_and_drop_old_rc_claims(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        dsh_readme = (REPO_ROOT / "dsh" / "README.md").read_text(encoding="utf-8")
        harness_doc = (REPO_ROOT / "docs" / "deepseek-harness.md").read_text(encoding="utf-8")
        self.assertIn("`^0.3.0-rc.2`", readme)
        self.assertNotIn("0.1.0-rc.7+", readme)
        self.assertNotIn("0.2.1-rc.2 desktop app", readme)
        self.assertIn("`^0.3.0-rc.2`", dsh_readme)
        self.assertNotIn("0.1.0-rc.7 or newer", dsh_readme)
        self.assertIn("engines.dsh", harness_doc)
        self.assertIn("0.3.0-rc.2", harness_doc)
        self.assertIn("docs/evidence/dsh-bundle-0.3.0-rc.2.json", harness_doc)
        self.assertIn("measured_ping_statistics_only", harness_doc)
        self.assertIn("guest_boot_verified", harness_doc)
        self.assertIn("full_live_gate_passed", harness_doc)
        self.assertNotIn(
            "`connectivity_verified`、`guest_boot_verified`、`full_live_gate_passed` 恒为",
            harness_doc,
        )

    def test_isolation_guard_rejects_user_profile_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            protected = [home / ".dsh", home / "profiles" / "desktop"]
            with self.assertRaises(ValueError):
                dsh_smoke.ensure_isolated_home(home / ".dsh", protected)
            with self.assertRaises(ValueError):
                dsh_smoke.ensure_isolated_home(home / ".dsh" / "profiles" / "hcl-smoke", protected)
            with self.assertRaises(ValueError):
                dsh_smoke.ensure_isolated_home(home / "profiles" / "desktop" / "nested", protected)
            dsh_smoke.ensure_isolated_home(home / "dsh-hcl-bundle-isolated", protected)
            dsh_smoke.ensure_isolated_home(home / ".dsh-other", protected)
            paths = dsh_smoke.protected_profile_paths(
                {
                    "DSH_HOME": str(home / "custom-home"),
                    "DSH_PROFILE_DIR": str(home / "profiles" / "desktop"),
                }
            )
            self.assertIn(Path.home() / ".dsh", paths)
            self.assertIn(home / "custom-home", paths)
            self.assertIn(home / "profiles" / "desktop", paths)

    def test_console_script_is_found_beside_the_selected_interpreter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            windows_scripts = home / "Scripts"
            windows_scripts.mkdir()
            (windows_scripts / "mcp-hcl.exe").write_bytes(b"fixture")
            self.assertEqual(
                dsh_smoke.find_console_script(str(windows_scripts / "python.exe")),
                windows_scripts / "mcp-hcl.exe",
            )
            posix_bin = home / "bin"
            posix_bin.mkdir()
            (posix_bin / "mcp-hcl").write_bytes(b"fixture")
            self.assertEqual(
                dsh_smoke.find_console_script(str(posix_bin / "python")), posix_bin / "mcp-hcl"
            )

    def test_complete_probe_passes_and_each_regression_is_reported(self) -> None:
        dump = "# == dsh-mcp-hcl\n- id: mcp-hcl\n"
        good = self.good_probe()
        self.assertEqual(dsh_smoke.evaluate_probe(good, dump, package_version="0.5.0"), [])
        mutations = [
            (
                "live write enabled",
                lambda doc: doc["row"]["config"]["env"].update(MCP_HCL_ALLOW_LIVE_WRITE="1"),
                "env['MCP_HCL_ALLOW_LIVE_WRITE']",
            ),
            (
                "templates expanded",
                lambda doc: doc["resolved"].update(expandTemplates=True),
                "expandTemplates",
            ),
            ("truncated list", lambda doc: doc["result"].update(truncated=True), "truncated"),
            (
                "unclean close",
                lambda doc: doc["result"].update(closeConfirmed=False),
                "closed cleanly",
            ),
            (
                "wrong server version",
                lambda doc: doc["result"]["serverInfo"].update(version="0.4.0"),
                "serverInfo.version",
            ),
            ("missing tool", lambda doc: doc["result"]["toolNames"].pop(), "expected 55"),
            ("probe failed", lambda doc: doc.update(ok=False), "DSH probe failed"),
            ("missing bundle section", lambda doc: None, "bundle section"),
        ]
        for label, mutate, expected_failure in mutations:
            with self.subTest(label=label):
                document = copy.deepcopy(good)
                mutate(document)
                text = "# == other\n- id: other\n" if label == "missing bundle section" else dump
                failures = dsh_smoke.evaluate_probe(document, text, package_version="0.5.0")
                self.assertTrue(
                    any(expected_failure in failure for failure in failures),
                    (label, failures),
                )

    def test_dsh_scripts_are_offline_read_only_and_never_use_the_user_profile(self) -> None:
        mjs = (SCRIPT_DIR / "dsh_stdio_probe.mjs").read_text(encoding="utf-8")
        orchestrator = (SCRIPT_DIR / "verify_dsh_bundle.py").read_text(encoding="utf-8")
        for marker in ("McpClientHost", "host.validate", "host.probe", "dsh-mcp-hcl"):
            self.assertIn(marker, mjs)
        self.assertNotIn("callTool", mjs)
        self.assertNotIn("request(", mjs)
        self.assertNotIn("mcp__hcl__", mjs)
        for marker in (
            '"plugin"',
            '"--offline"',
            '"--from-default-profile"',
            '"--dump-config"',
            "ensure_isolated_home",
            "protected_profile_paths",
            "DSH_HOME",
            "ELECTRON_RUN_AS_NODE",
            "MCP_HCL_ALLOW_LIVE_WRITE",
        ):
            self.assertIn(marker, orchestrator)
        self.assertIn('"MCP_HCL_ALLOW_LIVE_WRITE": "0"', orchestrator)

    def test_committed_evidence_receipt_matches_the_verified_runtime(self) -> None:
        if not self.EVIDENCE.exists():
            self.skipTest("evidence receipt is added by the follow-up evidence commit")
        receipt = json.loads(self.EVIDENCE.read_text(encoding="utf-8"))
        self.assertEqual(receipt["probe"], "dsh_bundle_compose_stdio_smoke")
        self.assertIs(receipt["passed"], True)
        self.assertEqual(receipt["commit"]["dirty"], False)
        self.assertRegex(receipt["commit"]["sha"], r"^[0-9a-f]{40}$")
        self.assertEqual(receipt["runtime"]["dsh_version"], "0.3.0-rc.2")
        self.assertEqual(receipt["stdio"]["tool_count"], 55)
        self.assertIs(receipt["stdio"]["ok"], True)
        self.assertIs(receipt["stdio"]["closeConfirmed"], True)
        self.assertIs(receipt["stdio"]["truncated"], False)
        self.assertEqual(receipt["checks"]["failures"], [])
        self.assertEqual(receipt["engines"]["root"], "^0.3.0-rc.2")
        self.assertEqual(receipt["engines"]["dsh_package"], "^0.3.0-rc.2")
        row = receipt["compose"]["row"]
        self.assertEqual(row["id"], "mcp-hcl")
        self.assertEqual(row["name"], "@deepseek-ai/dsh-mcp-client")
        self.assertEqual(row["config"]["serverName"], "hcl")
        self.assertEqual(row["config"]["transport"], "stdio")
        self.assertEqual(row["config"]["command"], "mcp-hcl")
        self.assertEqual(row["config"]["env"]["MCP_HCL_ALLOW_LIVE_WRITE"], "0")


if __name__ == "__main__":
    unittest.main()
