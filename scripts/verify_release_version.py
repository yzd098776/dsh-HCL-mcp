"""Gate a release on a vX.Y.Z tag and one consistent published version.

The release workflow runs on semantic-version tags and on manual dispatch.
Before any registry publish it must prove that a tag names exactly one version
and that pyproject.toml, package.json and dsh/package.json all declare that
same version. The gate fails closed: a non-tag ref never enables publishing,
and a tag that is not a bare `vX.Y.Z` is rejected.
"""

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

TAG_PATTERN = re.compile(r"^v(?P<version>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))$")
MANIFESTS = ("pyproject.toml", "package.json", "dsh/package.json")


class ReleaseGateError(RuntimeError):
    """The release gate rejected the current ref or the manifest versions."""


def read_manifest_versions(root: Path) -> dict[str, str]:
    """Return the published version declared by each release manifest."""
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    bundle = json.loads((root / "dsh" / "package.json").read_text(encoding="utf-8"))
    return {
        "pyproject.toml": str(pyproject["project"]["version"]),
        "package.json": str(package["version"]),
        "dsh/package.json": str(bundle["version"]),
    }


def _describe(versions: dict[str, str]) -> str:
    return ", ".join(f"{name}={versions[name]}" for name in MANIFESTS)


def verify_release(root: Path, ref_type: str, ref_name: str) -> tuple[str, bool]:
    """Return ``(version, publish)`` or raise :class:`ReleaseGateError`."""
    try:
        versions = read_manifest_versions(root)
    except (OSError, KeyError, ValueError) as error:
        raise ReleaseGateError(f"cannot read release manifests under {root}: {error}") from error
    declared = set(versions.values())
    if len(declared) != 1:
        raise ReleaseGateError(f"release manifests disagree: {_describe(versions)}")
    version = versions["pyproject.toml"]
    if ref_type != "tag":
        return version, False
    match = TAG_PATTERN.fullmatch(ref_name)
    if match is None:
        raise ReleaseGateError(
            f"release tag {ref_name!r} must be a bare vX.Y.Z tag (digits only, no suffix)"
        )
    tagged = match.group("version")
    if tagged != version:
        raise ReleaseGateError(
            f"release tag {ref_name!r} names version {tagged}, but the manifests declare "
            f"{_describe(versions)}"
        )
    return version, True


def write_github_output(path: Path, version: str, publish: bool) -> None:
    """Append the step outputs consumed by the release workflow jobs."""
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"version={version}\n")
        stream.write(f"publish={'true' if publish else 'false'}\n")


def main(argv: Sequence[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=root, help="repository root")
    parser.add_argument("--ref-type", default="branch", help="github.ref_type (tag or branch)")
    parser.add_argument("--ref-name", default="", help="github.ref_name")
    parser.add_argument(
        "--github-output", type=Path, help="file that receives the version and publish outputs"
    )
    args = parser.parse_args(argv)
    try:
        version, publish = verify_release(args.root, args.ref_type, args.ref_name)
    except ReleaseGateError as error:
        print(f"::error::{error}")
        return 1
    if args.github_output is not None:
        write_github_output(args.github_output, version, publish)
    ref = args.ref_name or "<none>"
    print(f"release gate: {args.ref_type} ref {ref} verified at version {version}")
    print(f"registry publishing {'enabled' if publish else 'disabled'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
