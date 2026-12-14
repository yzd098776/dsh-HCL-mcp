"""Static checks for the release gate, plus the tag/version gate script itself.

These tests never publish: they inspect the workflow text, the reviewed action
pins, and the offline version gate. A deliberate action upgrade must change the
reviewed pin map below together with the workflow.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
WORKFLOW_TEXT = WORKFLOW.read_text(encoding="utf-8")

# Reviewed full commit pins. The comment on each `uses:` line records the
# release the commit belongs to and why the floating ref was replaced.
REVIEWED_PINS = {
    "softprops/action-gh-release": ("3bb12739c298aeb8a4eeaf626c5b8d85266b0e65", "v2.6.2"),
    "actions/setup-node": ("49933ea5288caeca8642d1e84afbd3f7d6820020", "v4.4.0"),
    "actions/download-artifact": ("d3f86a106a0bac45b974a628896c90dbdf5c8093", "v4.3.0"),
    "pypa/gh-action-pypi-publish": (
        "7245906fb61fa33a13554f9d5fb856fe61758086",
        "release/v1",
    ),
}

ACTION_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)\s*(?:#\s*(.*))?$")
SHA = re.compile(r"^[0-9a-f]{40}$")


def load_gate_module():
    spec = importlib.util.spec_from_file_location(
        "verify_release_version", ROOT / "scripts" / "verify_release_version.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


GATE = load_gate_module()


def action_uses() -> list[tuple[str, str, str]]:
    rows = []
    for line in WORKFLOW_TEXT.splitlines():
        match = ACTION_LINE.match(line)
        if match is not None:
            rows.append((match.group(1), match.group(2) or "", line))
    return rows


def write_manifests(root: Path, *, pyproject: str, package: str, bundle: str) -> None:
    (root / "dsh").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=77"]\n'
        "\n"
        "[project]\n"
        'name = "mcp-hcl"\n'
        f'version = "{pyproject}"\n',
        encoding="utf-8",
    )
    (root / "package.json").write_text(json.dumps({"version": package}) + "\n", encoding="utf-8")
    (root / "dsh" / "package.json").write_text(
        json.dumps({"version": bundle}) + "\n", encoding="utf-8"
    )


class ReleaseWorkflowStaticTests(unittest.TestCase):
    def test_every_action_is_pinned_to_a_full_commit_sha_with_a_version_comment(self) -> None:
        rows = action_uses()
        self.assertGreaterEqual(len(rows), 8)
        for action, comment, line in rows:
            repository, _, ref = action.partition("@")
            self.assertEqual(repository.count("/"), 1, line)
            self.assertRegex(ref, SHA, f"unpinned action reference: {line.strip()}")
            self.assertTrue(comment.startswith("v") or "/" in comment, line)
            self.assertRegex(comment, r"(v\d|release/)", f"missing version comment: {line}")

    def test_the_four_previously_floating_actions_keep_their_reviewed_pins(self) -> None:
        pinned = {
            action.partition("@")[0]: (action.partition("@")[2], comment)
            for action, comment, _ in action_uses()
        }
        for repository, (sha, label) in REVIEWED_PINS.items():
            self.assertIn(repository, pinned, repository)
            self.assertEqual(pinned[repository][0], sha, repository)
            self.assertIn(label, pinned[repository][1], repository)

    def test_push_trigger_accepts_only_bare_semantic_version_tags(self) -> None:
        self.assertIn("workflow_dispatch:", WORKFLOW_TEXT)
        match = re.search(r"^\s*tags:\s*\[(?P<patterns>.+?)\]\s*$", WORKFLOW_TEXT, re.MULTILINE)
        self.assertIsNotNone(match)
        patterns = [item.strip().strip("\"'") for item in match.group("patterns").split(",")]
        self.assertEqual(patterns, ["v[0-9]+.[0-9]+.[0-9]+"])

    def test_gate_job_runs_first_and_feeds_the_version_outputs(self) -> None:
        self.assertIn("\n  gate:\n", WORKFLOW_TEXT)
        self.assertIn("\n  build:\n", WORKFLOW_TEXT)
        self.assertLess(WORKFLOW_TEXT.index("\n  gate:\n"), WORKFLOW_TEXT.index("\n  build:\n"))
        self.assertIn("scripts/verify_release_version.py", WORKFLOW_TEXT)
        self.assertIn("version: ${{ steps.release.outputs.version }}", WORKFLOW_TEXT)
        self.assertIn("publish: ${{ steps.release.outputs.publish }}", WORKFLOW_TEXT)
        self.assertIn("\n    needs: gate\n", WORKFLOW_TEXT)

    def test_publish_jobs_need_the_gate_release_and_the_opt_in_variable(self) -> None:
        self.assertIn(
            "if: ${{ needs.gate.outputs.publish == 'true' && vars.NPM_PUBLISH == 'true' }}",
            WORKFLOW_TEXT,
        )
        self.assertIn(
            "if: ${{ needs.gate.outputs.publish == 'true' && vars.PYPI_PUBLISH == 'true' }}",
            WORKFLOW_TEXT,
        )
        self.assertEqual(WORKFLOW_TEXT.count("needs: [gate, build]"), 2)
        self.assertEqual(WORKFLOW_TEXT.count("needs.gate.outputs.publish == 'true'"), 3)

    def test_github_release_creation_is_gated_but_artifacts_always_upload(self) -> None:
        self.assertIn(
            "if: needs.gate.outputs.publish == 'true'\n"
            "        uses: softprops/action-gh-release@3bb12739c298aeb8a4eeaf626c5b8d85266b0e65",
            WORKFLOW_TEXT,
        )
        self.assertIn("name: Preserve release evidence", WORKFLOW_TEXT)
        self.assertIn("if: always()", WORKFLOW_TEXT)


class ReleaseVersionGateTests(unittest.TestCase):
    def current_version(self) -> str:
        return GATE.read_manifest_versions(ROOT)["pyproject.toml"]

    def test_current_repository_tag_matches_all_three_manifests(self) -> None:
        version = self.current_version()
        self.assertEqual(GATE.verify_release(ROOT, "tag", f"v{version}"), (version, True))

    def test_non_tag_refs_never_enable_publishing(self) -> None:
        version = self.current_version()
        self.assertEqual(GATE.verify_release(ROOT, "branch", "main"), (version, False))
        self.assertEqual(GATE.verify_release(ROOT, "unknown", f"v{version}"), (version, False))
        self.assertEqual(GATE.verify_release(ROOT, "branch", f"v{version}"), (version, False))

    def test_rejects_tags_outside_the_bare_vx_y_z_shape(self) -> None:
        for tag in (
            "0.5.0",
            "v0.5",
            "v0.5.0.1",
            "v0.5.0-rc1",
            "V0.5.0",
            "v00.5.0",
            "v0.5.0+build",
            "release-v0.5.0",
            "v0.5.0 ",
        ):
            with self.subTest(tag=tag):
                with self.assertRaises(GATE.ReleaseGateError):
                    GATE.verify_release(ROOT, "tag", tag)

    def test_rejects_a_tag_that_names_a_different_version(self) -> None:
        version = self.current_version()
        with self.assertRaises(GATE.ReleaseGateError) as caught:
            GATE.verify_release(ROOT, "tag", "v99.0.0")
        self.assertIn(f"v99.0.0", str(caught.exception))
        self.assertIn(version, str(caught.exception))

    def test_rejects_manifests_that_disagree_even_without_a_tag(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            write_manifests(Path(temporary), pyproject="1.2.3", package="1.2.3", bundle="1.2.4")
            with self.assertRaises(GATE.ReleaseGateError) as caught:
                GATE.verify_release(Path(temporary), "branch", "main")
        message = str(caught.exception)
        self.assertIn("dsh/package.json=1.2.4", message)

    def test_rejects_a_tag_that_disagrees_with_consistent_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            write_manifests(Path(temporary), pyproject="1.2.3", package="1.2.3", bundle="1.2.3")
            with self.assertRaises(GATE.ReleaseGateError):
                GATE.verify_release(Path(temporary), "tag", "v1.2.4")
            self.assertEqual(GATE.verify_release(Path(temporary), "tag", "v1.2.3"), ("1.2.3", True))

    def test_reports_a_missing_manifest_instead_of_a_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "mcp-hcl"\nversion = "1.2.3"\n', encoding="utf-8"
            )
            with self.assertRaises(GATE.ReleaseGateError) as caught:
                GATE.verify_release(root, "tag", "v1.2.3")
        self.assertIn("cannot read release manifests", str(caught.exception))

    def test_main_writes_step_outputs_for_a_valid_tag_release(self) -> None:
        version = self.current_version()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "github-output"
            code = GATE.main(
                [
                    "--root",
                    str(ROOT),
                    "--ref-type",
                    "tag",
                    "--ref-name",
                    f"v{version}",
                    "--github-output",
                    str(output),
                ]
            )
            self.assertEqual(code, 0)
            self.assertEqual(
                output.read_text(encoding="utf-8").splitlines(),
                [f"version={version}", "publish=true"],
            )

    def test_main_fails_closed_without_writing_publish_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "github-output"
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = GATE.main(
                    [
                        "--root",
                        str(ROOT),
                        "--ref-type",
                        "tag",
                        "--ref-name",
                        "v99.0.0",
                        "--github-output",
                        str(output),
                    ]
                )
            self.assertEqual(code, 1)
            self.assertIn("::error::", buffer.getvalue())
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
