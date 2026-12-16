"""Run style checks and the selected offline suite, preserving run receipts."""

import argparse
import os
import platform
import subprocess
import sys
from pathlib import Path

from offline_suite import AUTO, SUITES, resolve_suite, select_modules


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt-root", type=Path, default=root / "work" / "checks")
    parser.add_argument(
        "--suite",
        choices=(AUTO, *SUITES),
        default=AUTO,
        help=(
            "windows-full runs every test module; linux-offline runs only the explicit "
            "POSIX-safe whitelist in scripts/offline_suite.py; auto picks by host OS"
        ),
    )
    args = parser.parse_args()
    environment = dict(os.environ, MCP_HCL_ALLOW_LIVE_WRITE="0", PYTHONIOENCODING="utf-8")
    for operation in ("check", "format"):
        command = [sys.executable, "-m", "ruff", operation]
        if operation == "format":
            command.append("--check")
        command.extend(("src", "tests", "scripts"))
        result = subprocess.run(command, cwd=root, env=environment, check=False)
        if result.returncode:
            return result.returncode
    all_modules = sorted(path.stem for path in (root / "tests").glob("test_*.py"))
    system = platform.system()
    try:
        resolved = resolve_suite(args.suite, system)
        suite = select_modules(all_modules, suite=resolved, system=system)
    except ValueError as error:
        print(f"offline suite selection failed: {error}", file=sys.stderr)
        return 2
    print(f"offline suite {resolved} on {system}: {len(suite)} test modules")
    command = [
        sys.executable,
        str(root / "scripts" / "run_software_verification.py"),
        "--receipt-root",
        str(args.receipt_root.resolve()),
        "--suite",
        resolved,
        "--allow-software-script-tests",
        *suite,
    ]
    return subprocess.run(command, cwd=root, env=environment, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
