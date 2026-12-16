"""Run a scoped suite and preserve a new receipt with each reviewed file manifest."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import importlib.metadata
import json
import os
import platform
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from uuid import uuid4

root = Path(__file__).resolve().parents[1]

#: Directories whose complete contents belong to the reviewed software evidence.
MANIFEST_DIRECTORIES = (
    "src",
    "tests",
    "scripts",
    "docs",
    ".github/workflows",
    "dsh",
    "constraints",
)
#: Packaging and repository metadata that ships with or describes the package.
MANIFEST_FILES = ("pyproject.toml", "package.json", "README.md", "LICENSE")

GITHUB_ENVIRONMENT_KEYS = {
    "workflow": "GITHUB_WORKFLOW",
    "job": "GITHUB_JOB",
    "run_id": "GITHUB_RUN_ID",
    "run_attempt": "GITHUB_RUN_ATTEMPT",
    "actor": "GITHUB_ACTOR",
    "repository": "GITHUB_REPOSITORY",
    "ref": "GITHUB_REF",
    "sha": "GITHUB_SHA",
    "runner_os": "RUNNER_OS",
    "runner_arch": "RUNNER_ARCH",
    "runner_name": "RUNNER_NAME",
    "runner_environment": "RUNNER_ENVIRONMENT",
}

rows: list[dict[str, str]] = []


def collect_manifest(repository_root: Path = root) -> dict[str, str]:
    """Hash every reviewed software, packaging, workflow and docs file.

    Paths are POSIX-style relative to the repository so the manifest is stable
    across the Windows and Linux CI legs. Runtime output, caches and build
    products are outside the reviewed set.
    """
    base = repository_root.resolve()
    candidates = [base / name for name in MANIFEST_FILES]
    for folder in MANIFEST_DIRECTORIES:
        directory = base / folder
        if directory.is_dir():
            candidates.extend(path for path in directory.rglob("*") if path.is_file())
    manifest: dict[str, str] = {}
    for path in sorted(candidates, key=lambda item: item.as_posix()):
        if not path.is_file():
            continue
        relative = path.relative_to(base)
        if "__pycache__" in relative.parts or any(
            part.endswith(".egg-info") for part in relative.parts
        ):
            continue
        if path.suffix in {".pyc", ".pyo"}:
            continue
        manifest[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return manifest


def manifest_matches(repository_root: Path, manifest: dict[str, str]) -> bool:
    """Compare the whole reviewed file set, including additions and deletions."""
    return collect_manifest(repository_root) == manifest


def build_executor(environ: dict[str, str] | None = None) -> dict[str, object]:
    """Describe the machine or CI runner that actually executed the suite.

    The identity is observed, never supplied as a label: host fields come from
    the interpreter's platform APIs and GitHub fields from the runner's own
    environment variables.
    """
    environment = os.environ if environ is None else environ
    github: dict[str, str] | None = None
    if environment.get("GITHUB_ACTIONS", "").lower() == "true":
        github = {
            key: environment[variable]
            for key, variable in GITHUB_ENVIRONMENT_KEYS.items()
            if environment.get(variable)
        }
    return {
        "kind": "github-actions" if github is not None else "local",
        "hostname": socket.gethostname(),
        "user": getpass.getuser() or environment.get("USERNAME") or environment.get("USER"),
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python_executable": sys.executable,
        "github": github,
    }


def _run_git(repository_root: Path, *arguments: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repository_root), *arguments],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def git_metadata(
    repository_root: Path = root,
    environ: dict[str, str] | None = None,
    run_git=_run_git,
) -> dict[str, object]:
    """Record the measured commit, its worktree state and any CI SHA claim."""
    environment = os.environ if environ is None else environ
    head = run_git(repository_root, "rev-parse", "HEAD")
    status = run_git(repository_root, "status", "--porcelain", "--untracked-files=normal")
    branch = run_git(repository_root, "symbolic-ref", "--quiet", "--short", "HEAD")
    ci_sha = environment.get("GITHUB_SHA") or None
    if head:
        source = "git"
    elif ci_sha:
        source = "github-sha"
    else:
        source = "unavailable"
    sha = head or ci_sha
    return {
        "sha": sha,
        "dirty": (status != "") if (head and status is not None) else None,
        "branch": branch or None,
        "source": source,
        "ci_sha": ci_sha,
        "ci_sha_matches": (sha == ci_sha) if sha and ci_sha else None,
    }


class Result(unittest.TextTestResult):
    def startTest(self, test):
        os.environ["MCP_SOFTWARE_CURRENT_TEST_MODULE"] = test.id().split(".")[0]
        super().startTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        rows.append({"test": test.id(), "status": "Passed"})

    def addFailure(self, test, err):
        super().addFailure(test, err)
        rows.append({"test": test.id(), "status": "Failed"})

    def addError(self, test, err):
        super().addError(test, err)
        rows.append({"test": test.id(), "status": "Failed", "kind": "error"})

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        rows.append({"test": test.id(), "status": "Skipped", "reason": reason})

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        rows.append(
            {
                "test": subtest.id(),
                "status": "Passed" if err is None else "Failed",
                "kind": "subtest",
            }
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--receipt-root", required=True)
    parser.add_argument("--package-root")
    parser.add_argument(
        "--suite",
        default="unspecified",
        help="Offline suite selected by check_all.py (windows-full or linux-offline)",
    )
    parser.add_argument(
        "--allow-software-script-tests",
        action="store_true",
        help="Allow the reviewed PowerShell parsing/Plan/ValidateOnly test modules",
    )
    parser.add_argument("modules", nargs="+")
    args = parser.parse_args(argv)
    package_root = Path(args.package_root).resolve() if args.package_root else root / "src"
    os.environ["MCP_HCL_ALLOW_LIVE_WRITE"] = "0"
    os.environ["MCP_SOFTWARE_ALLOW_SCRIPT_TESTS"] = "1" if args.allow_software_script_tests else "0"
    guard = root / "tests/software_native_guard"
    os.environ["PYTHONPATH"] = os.pathsep.join((str(guard), str(package_root), str(root / "tests")))
    sys.path[:0] = [str(package_root), str(root / "tests")]
    import mcp_hcl

    assert Path(mcp_hcl.__file__).resolve().is_relative_to(package_root), mcp_hcl.__file__
    manifest = collect_manifest(root)
    executor = build_executor()
    # Read git state before installing the acceptance subprocess tripwire below.
    commit = git_metadata(root)
    out = Path(args.receipt_root) / uuid4().hex
    out.mkdir(parents=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    os.environ["MCP_SOFTWARE_NATIVE_AUDIT_ROOT"] = str(out)
    # Import the same tripwire now; child interpreters load it at startup.
    sys.path.insert(0, str(guard))
    import sitecustomize  # noqa: F401 - imported for its audit hook

    rows.clear()
    with (
        (out / "tests.log").open("w", encoding="utf-8") as log,
        contextlib.redirect_stdout(log),
        contextlib.redirect_stderr(log),
    ):
        suite = unittest.defaultTestLoader.loadTestsFromNames(args.modules)
        result = unittest.TextTestRunner(stream=log, verbosity=2, resultclass=Result).run(suite)
    receipt = {
        "operation_id": out.name,
        "executor": executor,
        "commit": commit,
        "suite": args.suite,
        "modules": args.modules,
        "python": sys.version,
        "import_path": mcp_hcl.__file__,
        "live_write": "0",
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "success": result.wasSuccessful(),
        "cases": rows,
        "full_live_gate_passed": False,
        "dependencies": sorted(
            d.metadata["Name"] + "==" + d.version for d in importlib.metadata.distributions()
        ),
        "native_process_audit": [
            json.loads(line)
            for p in out.glob("native-*.jsonl")
            for line in p.read_text().splitlines()
        ],
        "manifest_scope": {
            "directories": list(MANIFEST_DIRECTORIES),
            "root_files": list(MANIFEST_FILES),
            "entries": len(manifest),
        },
    }
    receipt["native_process_audit_passed"] = all(
        row["allowed"] for row in receipt["native_process_audit"]
    )
    receipt["manifest_unchanged"] = manifest_matches(root, manifest)
    receipt["success"] = (
        receipt["success"]
        and receipt["native_process_audit_passed"]
        and receipt["manifest_unchanged"]
    )
    (out / "result.json").write_text(
        json.dumps(receipt, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                k: v
                for k, v in receipt.items()
                if k not in ("cases", "dependencies", "native_process_audit")
            },
            ensure_ascii=False,
        )
    )
    print("Evidence:", out)
    return 0 if receipt["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
