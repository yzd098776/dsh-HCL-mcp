"""Verify the DSH config-only bundle in an isolated, disposable DSH profile.

The script never reads or writes the user's DSH profile: it creates a brand-new
temporary DSH_HOME and an empty workspace, packs the current checkout, installs
the tarball into that temporary profile with ``dsh plugin add --offline``,
dumps the composed configuration, and lets the installed DSH runtime's own
``McpClientHost.probe`` connect over real stdio. Only initialize and tools/list
are exercised; no tool is called, no HCL instance is touched and
``MCP_HCL_ALLOW_LIVE_WRITE`` stays ``0``.

A local DSH installation is required (this is not a GitHub-hosted CI job):

* ``--dsh-install-dir`` or ``DSH_INSTALL_DIR``: the installed
  ``@deepseek-ai/dsh`` package directory (for the desktop app this resolves
  inside ``app.asar`` when invoked through the Electron executable).
* ``--dsh-node`` or ``DSH_NODE_EXECUTABLE``: the runtime's Node executable
  (the desktop app's executable with ``ELECTRON_RUN_AS_NODE=1``).
* ``--python``: an interpreter whose console script directory contains
  ``mcp-hcl`` (defaults to the interpreter running this script).
* ``--pnpm-dir`` or ``DSH_HCL_SMOKE_PNPM_DIR``: directory containing ``pnpm``
  (the CLI forwards ``plugin add`` to pnpm).
* ``--npm`` or ``DSH_HCL_SMOKE_NPM``: npm used only to pack the tarball.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import run_software_verification as software  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PROBE_SCRIPT = SCRIPT_DIR / "dsh_stdio_probe.mjs"
PROFILE_NAME = "hcl-smoke"
BUNDLE_SECTION = "# == dsh-mcp-hcl"
EXPECTED_TOOLS = 55
EXPECTED_ENV = {"MCP_HCL_SCHEMA_MODE": "dsh", "MCP_HCL_ALLOW_LIVE_WRITE": "0"}
PATCH_STYLE = {
    "id": "mcp-hcl",
    "name": "@deepseek-ai/dsh-mcp-client",
    "serverName": "hcl",
    "transport": "stdio",
    "command": "mcp-hcl",
    "failOnStartupError": False,
    "toolCallTimeoutMs": 120000,
}
PROFILE_ENV_VARIABLES = (
    "DSH_PROFILE",
    "DSH_PROFILE_DIR",
    "DSH_SESSION_ID",
    "DSH_WEB_URL",
    "DSH_SHELL",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def protected_profile_paths(environ: Mapping[str, str]) -> list[Path]:
    """Paths of DSH state that an isolated run must never use as its home."""
    protected = [Path.home() / ".dsh"]
    for variable in ("DSH_HOME", "DSH_PROFILE_DIR"):
        value = environ.get(variable)
        if value:
            protected.append(Path(value))
    return protected


def ensure_isolated_home(home: Path, protected: Iterable[Path]) -> None:
    """Refuse a DSH_HOME that is, or lives inside, a protected profile path."""
    resolved = Path(home).resolve()
    for item in protected:
        guarded = Path(item).resolve()
        if resolved == guarded or guarded in resolved.parents:
            raise ValueError(
                f"refusing to use {resolved} as an isolated DSH_HOME (protected: {guarded})"
            )


def find_console_script(python_executable: str) -> Path:
    """Locate the ``mcp-hcl`` console script next to the selected interpreter."""
    executable = Path(python_executable)
    directories = [executable.parent]
    try:
        directories.append(executable.resolve().parent)
    except OSError:
        pass
    for directory in list(directories):
        directories.extend((directory / "Scripts", directory / "bin"))
    for directory in directories:
        for name in ("mcp-hcl", "mcp-hcl.exe", "mcp-hcl.cmd", "mcp-hcl.bat"):
            candidate = directory / name
            if candidate.is_file():
                return candidate
    found = shutil.which("mcp-hcl")
    if found:
        return Path(found)
    raise RuntimeError(
        f"mcp-hcl console script not found for {python_executable}; "
        "install the project into that interpreter first"
    )


def _resolve_executable(candidate: str) -> Path:
    located = shutil.which(candidate)
    path = Path(located or candidate)
    if not path.is_file():
        raise RuntimeError(f"executable not found: {candidate}")
    return path.resolve()


def evaluate_probe(
    receipt: Any, dump_text: str, *, package_version: str, expected_tools: int = EXPECTED_TOOLS
) -> list[str]:
    """Return human-readable failures for a composed dump and probe receipt."""
    if not isinstance(receipt, dict):
        return ["probe receipt is not a JSON object"]
    failures: list[str] = []
    if BUNDLE_SECTION not in dump_text:
        failures.append(f"composed dump lacks the {BUNDLE_SECTION} bundle section")
    row = receipt.get("row") if isinstance(receipt.get("row"), dict) else {}
    config = row.get("config") if isinstance(row.get("config"), dict) else {}
    for key in (
        "id",
        "name",
        "serverName",
        "transport",
        "command",
        "failOnStartupError",
        "toolCallTimeoutMs",
    ):
        if row.get(key, config.get(key)) != PATCH_STYLE[key]:
            failures.append(
                f"composed row {key!r} is {row.get(key, config.get(key))!r}, expected {PATCH_STYLE[key]!r}"
            )
    if config.get("args") != []:
        failures.append(f"composed row args are {config.get('args')!r}, expected []")
    env = config.get("env") if isinstance(config.get("env"), dict) else {}
    for key, expected in EXPECTED_ENV.items():
        if env.get(key) != expected:
            failures.append(f"composed row env[{key!r}] is {env.get(key)!r}, expected {expected!r}")
    if not receipt.get("bundle_section_present"):
        failures.append("DSH probe did not observe the dsh-mcp-hcl bundle section")
    runtime = receipt.get("runtime") if isinstance(receipt.get("runtime"), dict) else {}
    if not isinstance(runtime.get("version"), str) or not runtime.get("version"):
        failures.append("DSH runtime version is missing from the probe receipt")
    resolved = receipt.get("resolved") if isinstance(receipt.get("resolved"), dict) else {}
    for key, expected in (
        ("serverName", PATCH_STYLE["serverName"]),
        ("transport", PATCH_STYLE["transport"]),
        ("command", PATCH_STYLE["command"]),
    ):
        if resolved.get(key) != expected:
            failures.append(
                f"resolved config {key!r} is {resolved.get(key)!r}, expected {expected!r}"
            )
    if resolved.get("args") != []:
        failures.append(f"resolved config args are {resolved.get('args')!r}, expected []")
    if resolved.get("expandTemplates") is not False:
        failures.append("resolved config must keep expandTemplates false for the static stdio row")
    if receipt.get("ok") is not True:
        failures.append(
            f"DSH probe failed: {receipt.get('stage') or ''} {receipt.get('message') or ''}".strip()
        )
    result = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
    if result.get("ok") is not True:
        failures.append("DSH probe result is not ok")
    server_info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
    if server_info.get("name") != "mcp-hcl":
        failures.append(f"probe serverInfo.name is {server_info.get('name')!r}, expected 'mcp-hcl'")
    if server_info.get("version") != package_version:
        failures.append(
            f"probe serverInfo.version is {server_info.get('version')!r}, expected {package_version!r}"
        )
    tool_names = result.get("toolNames") if isinstance(result.get("toolNames"), list) else []
    if len(tool_names) != expected_tools:
        failures.append(f"probe listed {len(tool_names)} tools, expected {expected_tools}")
    if len(set(tool_names)) != len(tool_names):
        failures.append("probe listed duplicate tool names")
    if result.get("truncated") is not False:
        failures.append("probe tool listing was truncated or truncated flag is missing")
    if result.get("closeConfirmed") is not True:
        failures.append("probe did not confirm the MCP stdio session closed cleanly")
    return failures


def _run(
    command: list[str], *, cwd: Path, env: Mapping[str, str], timeout: int, label: str
) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"{label}: could not start {command[0]}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{label}: timed out after {timeout}s") from exc
    if completed.returncode != 0:
        stdout = completed.stdout[-3000:].strip()
        stderr = completed.stderr[-3000:].strip()
        raise RuntimeError(
            f"{label} failed with exit code {completed.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}"
        )
    return completed


def _write_json(path: Path, document: Any) -> None:
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out-dir", type=Path, default=ROOT / "work" / "dsh-bundle")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--dsh-install-dir", default=os.environ.get("DSH_INSTALL_DIR"))
    parser.add_argument("--dsh-node", default=os.environ.get("DSH_NODE_EXECUTABLE"))
    parser.add_argument("--pnpm-dir", default=os.environ.get("DSH_HCL_SMOKE_PNPM_DIR"))
    parser.add_argument("--npm", default=os.environ.get("DSH_HCL_SMOKE_NPM"))
    parser.add_argument("--keep-temp", action="store_true")
    parser.add_argument(
        "--allow-dirty", action="store_true", help="label a dirty worktree instead of failing"
    )
    args = parser.parse_args(argv)

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    commit = software.git_metadata(ROOT)
    receipt: dict[str, Any] = {
        "probe": "dsh_bundle_compose_stdio_smoke",
        "passed": False,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": commit,
        "expected": {
            "profile": PROFILE_NAME,
            "server": "mcp-hcl",
            "tool_count": EXPECTED_TOOLS,
            "patch_env": EXPECTED_ENV,
            "bundle_section": BUNDLE_SECTION,
        },
        "checks": {"failures": []},
    }
    if commit.get("dirty") and not args.allow_dirty:
        message = "worktree is dirty; commit the measured tree first (or pass --allow-dirty for a dev run)"
        receipt["checks"]["failures"] = [message]
        _write_json(out_dir / "receipt.json", receipt)
        print(message, file=sys.stderr)
        return 2

    protected = protected_profile_paths(os.environ)
    temp_root: Path | None = None
    try:
        if not args.dsh_install_dir:
            raise RuntimeError(
                "set DSH_INSTALL_DIR or pass --dsh-install-dir (installed @deepseek-ai/dsh package)"
            )
        install_dir = Path(args.dsh_install_dir).resolve()
        # DSH may be installed inside Electron's app.asar, which Python cannot
        # read directly. Paths are handed to the runtime's Node executable,
        # which resolves asar archives and validates the package itself.
        dsh_bin = install_dir / "lib" / "bin.js"
        if not args.dsh_node:
            raise RuntimeError(
                "set DSH_NODE_EXECUTABLE or pass --dsh-node (the runtime's Node executable)"
            )
        node_exe = _resolve_executable(args.dsh_node)
        npm = args.npm or shutil.which("npm") or shutil.which("npm.cmd")
        if not npm:
            raise RuntimeError("npm not found; pass --npm or set DSH_HCL_SMOKE_NPM")
        if args.pnpm_dir:
            pnpm_path = Path(args.pnpm_dir).resolve()
            pnpm_dir = pnpm_path.parent if pnpm_path.is_file() else pnpm_path
        else:
            pnpm = shutil.which("pnpm") or shutil.which("pnpm.cmd")
            if not pnpm:
                raise RuntimeError("pnpm not found; pass --pnpm-dir or set DSH_HCL_SMOKE_PNPM_DIR")
            pnpm_dir = Path(pnpm).resolve().parent
        if not (pnpm_dir / "pnpm.cmd").is_file() and not (pnpm_dir / "pnpm").is_file():
            raise RuntimeError(f"pnpm executable not found in {pnpm_dir}")
        console_script = find_console_script(args.python)
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        dsh_manifest = json.loads((ROOT / "dsh" / "package.json").read_text(encoding="utf-8"))
        package_version = str(package["version"])

        temp_root = Path(tempfile.mkdtemp(prefix="dsh-hcl-bundle-")).resolve()
        ensure_isolated_home(temp_root, protected)
        home = temp_root / "home"
        workspace = temp_root / "workspace"
        cache = temp_root / "cache"
        pack_dir = temp_root / "pack"
        for directory in (home, workspace, cache, pack_dir):
            directory.mkdir(parents=True, exist_ok=True)

        env = {key: value for key, value in os.environ.items() if key not in PROFILE_ENV_VARIABLES}
        env.update(
            {
                "DSH_HOME": str(home),
                "ELECTRON_RUN_AS_NODE": "1",
                "MCP_HCL_ALLOW_LIVE_WRITE": "0",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        npm_env = dict(env)
        npm_env.update(
            {
                "npm_config_cache": str(cache / "npm"),
                "npm_config_update_notifier": "false",
                "npm_config_fund": "false",
                "npm_config_audit": "false",
            }
        )
        packed = _run(
            [npm, "pack", "--json", "--pack-destination", str(pack_dir)],
            cwd=ROOT,
            env=npm_env,
            timeout=180,
            label="npm pack",
        )
        pack_info = json.loads(packed.stdout)[0]
        tarball = pack_dir / pack_info["filename"]
        tarball_sha256 = sha256_file(tarball)
        receipt["package"] = {
            "name": package["name"],
            "version": package_version,
            "engines": package.get("engines"),
        }
        receipt["engines"] = {
            "root": (package.get("engines") or {}).get("dsh"),
            "dsh_package": (dsh_manifest.get("engines") or {}).get("dsh"),
        }
        receipt["bundle"] = {
            "tarball": pack_info["filename"],
            "sha256": tarball_sha256,
            "shasum": pack_info.get("shasum"),
            "integrity": pack_info.get("integrity"),
            "size": tarball.stat().st_size,
            "files": [entry["path"] for entry in pack_info.get("files", [])],
        }
        receipt["isolation"] = {
            "fresh_temp_home": str(home),
            "workspace": str(workspace),
            "protected_paths": [str(path) for path in protected],
            "user_profile_used": False,
        }

        cli = [str(node_exe), str(dsh_bin)]
        initial = _run(
            [
                *cli,
                "--profile",
                PROFILE_NAME,
                "--from-default-profile",
                "headless",
                "--dump-config",
            ],
            cwd=workspace,
            env=env,
            timeout=180,
            label="dsh profile initialization",
        )
        (temp_root / "initial-dump.yml").write_text(initial.stdout, encoding="utf-8")

        plugin_env = dict(env)
        plugin_env["PATH"] = str(pnpm_dir) + os.pathsep + env.get("PATH", "")
        plugin_env.update(
            {
                "PNPM_HOME": str(cache / "pnpm-home"),
                "npm_config_store_dir": str(cache / "pnpm-store"),
                "npm_config_cache": str(cache / "npm-pnpm"),
            }
        )
        _run(
            [*cli, "plugin", "--profile", PROFILE_NAME, "add", "--offline", str(tarball)],
            cwd=workspace,
            env=plugin_env,
            timeout=240,
            label="dsh plugin add --offline",
        )

        composed = _run(
            [*cli, "--profile", PROFILE_NAME, "--dump-config"],
            cwd=workspace,
            env=env,
            timeout=180,
            label="dsh --dump-config",
        )
        dump_text = composed.stdout
        composed_path = out_dir / "composed-dump.yml"
        composed_path.write_text(dump_text, encoding="utf-8", newline="\n")

        probe_path = out_dir / "probe-receipt.json"
        if probe_path.exists():
            probe_path.unlink()
        probe_env = dict(env)
        probe_env["PATH"] = str(console_script.parent) + os.pathsep + env.get("PATH", "")
        _run(
            [
                str(node_exe),
                str(PROBE_SCRIPT),
                str(composed_path),
                str(install_dir),
                str(probe_path),
            ],
            cwd=workspace,
            env=probe_env,
            timeout=180,
            label="DSH MCP stdio probe",
        )
        probe_receipt = json.loads(probe_path.read_text(encoding="utf-8"))
        failures = evaluate_probe(probe_receipt, dump_text, package_version=package_version)
        result = (
            probe_receipt.get("result") if isinstance(probe_receipt.get("result"), dict) else {}
        )
        runtime = (
            probe_receipt.get("runtime") if isinstance(probe_receipt.get("runtime"), dict) else {}
        )
        receipt.update(
            {
                "passed": not failures,
                "runtime": {
                    "dsh_version": runtime.get("version"),
                    "mcp_client_version": runtime.get("mcp_client_version"),
                    "node": runtime.get("node"),
                    "dsh_install_dir": str(install_dir),
                    "dsh_node_executable": str(node_exe),
                    "console_script": str(console_script),
                },
                "compose": {
                    "profile": PROFILE_NAME,
                    "bundle_section_present": probe_receipt.get("bundle_section_present"),
                    "dump_sha256": sha256_text(dump_text),
                    "row": probe_receipt.get("row"),
                    "resolved": probe_receipt.get("resolved"),
                },
                "stdio": {
                    "probe": probe_receipt.get("probe"),
                    "ok": probe_receipt.get("ok"),
                    "serverInfo": result.get("serverInfo"),
                    "tool_count": len(result.get("toolNames") or []),
                    "truncated": result.get("truncated"),
                    "closeConfirmed": result.get("closeConfirmed"),
                    "durationMs": result.get("durationMs"),
                },
                "checks": {"failures": failures},
                "artifacts": {
                    "composed_dump_sha256": sha256_text(dump_text),
                    "probe_receipt": probe_path.name,
                },
            }
        )
        receipt["isolation"]["temp_retained"] = bool(args.keep_temp or failures)
        _write_json(out_dir / "receipt.json", receipt)
        print(
            json.dumps(
                {
                    "probe": receipt["probe"],
                    "passed": receipt["passed"],
                    "commit": commit.get("sha"),
                    "dirty": commit.get("dirty"),
                    "dsh_version": receipt["runtime"]["dsh_version"],
                    "tool_count": receipt["stdio"]["tool_count"],
                    "serverInfo": receipt["stdio"]["serverInfo"],
                    "tarball_sha256": tarball_sha256,
                    "receipt": str(out_dir / "receipt.json"),
                    "failures": failures,
                },
                ensure_ascii=False,
            )
        )
        return 0 if not failures else 1
    except Exception as exc:  # noqa: BLE001 - report any local setup failure as evidence
        receipt["checks"]["failures"] = [str(exc)]
        if temp_root is not None:
            receipt.setdefault("isolation", {})["fresh_temp_home"] = str(temp_root / "home")
            receipt["isolation"]["workspace"] = str(temp_root / "workspace")
            receipt["isolation"]["temp_retained"] = True
        _write_json(out_dir / "receipt.json", receipt)
        print(f"DSH bundle smoke failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if temp_root is not None:
            keep = args.keep_temp or not receipt.get("passed")
            if keep:
                print(f"temporary DSH home retained for inspection: {temp_root}", file=sys.stderr)
            else:
                shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
