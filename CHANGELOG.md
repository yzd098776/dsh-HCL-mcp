# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0] - 2026-12-18

### Added

- **Offline maintenance CLI** `mcp-hcl-project` (`preflight` / `restage`): a
  non-MCP entry point that compares the current original project with a
  staged copy read-only, or restages a fresh offline copy from the current
  original project with fresh bindings to the real source `device_id`s. It
  never rewrites the original project or an existing stage, never reuses old
  receipts/bindings as credentials, keeps `runtime_verified=false`, and leaves
  runtime identity binding to the existing P0 `RuntimeBinding` on console
  attach. See `docs/offline-api.md`.
- Added a durable deployment journal and recovery inspection. Incomplete
  command outcomes remain unknown until an operator reconciles current state.
- Added verified wheel and sdist installation checks before release, plus
  cross-platform offline CI for Windows and Linux on Python 3.11 and 3.12.
  Each release artifact is installed non-editable into a fresh virtual
  environment outside the source tree and must serve the 55-tool / 6-resource
  contract, complete an offline planning call, refuse the three live-write
  tools under the default gate and pass `pip check` before publishing.
- Added tested dependency constraints, reproducible CI evidence, and an isolated
  DeepSeek Harness 0.3.0-rc.2 bundle/stdio compatibility check.

### Changed

- Unified live-target identity checks across the console and deployment paths.
- Added Python 3.11 compatibility for Windows named-pipe I/O and junction
  detection.
- Hardened release publishing so a matching bare `vX.Y.Z` tag and one
  consistent package version are required before publishing.
- Declared the tested DeepSeek Harness range explicitly as `engines.dsh`
  `^0.3.0-rc.2` in both bundle manifests.

### Fixed

- Corrected the safety annotation for `hcl_backup_config`: its restore
  preflight runs `configuration replace file` and rewrites the running
  configuration, so it is classified as device-mutating/destructive.
  Counts are now **24 read-only / 15 destructive device-mutating / 16 other**
  (the 0.5.0 release note recorded 14/17 before this correction).
- Fixed POSIX cleanup of read-only staged trees, with symlinks removed without
  traversing their targets.
- Removed documentation dependencies on untracked scratch scripts and stale
  dated counts; docs now describe the repository-tracked verification entry
  points and clearly separate historical live-HCL observations from the
  offline checks run for this change.

### Upgrading from 0.5.0

- Upgrade the Python package with `pip install --upgrade mcp-hcl==0.6.0` (or
  `pipx upgrade mcp-hcl`). The wheel, sdist and both bundle manifests report
  `0.6.0`; install the matching `dsh-mcp-hcl@0.6.0` bundle from this
  repository (or its packed tarball) for Harness, since `dsh/` is not part of
  the PyPI distribution.
- The public MCP surface is unchanged at **55 tools / 6 resources**, and live
  writes remain disabled by default (`MCP_HCL_ALLOW_LIVE_WRITE`). No tool was
  added, removed or renamed.
- Permission prompts, allowlists and audit rules that depend on tool safety
  annotations must adopt the corrected split: `hcl_backup_config` is now
  device-mutating/destructive, so the counts are **24 read-only / 15
  destructive device-mutating / 16 other**.
- The new optional `mcp-hcl-project` CLI provides read-only `preflight` and
  identity-preserving `restage` after an HCL restart. It never rewrites the
  original project or an existing stage and never marks a stage as
  runtime-verified; live runtime identity binding on console attach is
  unchanged.
- `full_live_gate_passed` remains false. This release adds offline software and
  artifact evidence only; no new real HCL, VM or device verification is
  claimed, and the real-machine observations in the 0.5.0 notes remain
  historical.

## [0.5.0] - 2026-10-21

First public release: the packaging, Harness plugin bundle and tool safety
metadata are new; the behaviour below was developed and verified against a real
Windows HCL installation before the repository was published.

Published as `mcp-hcl==0.5.0` on PyPI (wheel and sdist) with a matching
`v0.5.0` GitHub Release; `pipx install mcp-hcl` installs the `mcp-hcl` server,
and the bundle in `dsh/` is installed from the repository checkout.

### Added

- **DeepSeek Harness plugin bundle**: root `package.json` plus
  `dsh/cordis.patch.yml` registering `@deepseek-ai/dsh-mcp-client` as the `hcl`
  server (`dsh/package.json` keeps the same bundle installable when only the
  subdirectory is shipped). Config-only: no Host module, no lifecycle script, no Harness core
  patch.
- **Tool safety annotations**: all 55 tools now advertise
  `readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`
  (24 read-only, 14 destructive device-mutating, 17 other), validated against
  the advertised inventory by `tests/test_mcp_contract.py`.
  (Superseded by the 0.6.0 annotation correction: the counts are now
  24 read-only / 15 destructive device-mutating / 16 other.)
- **Harness schema projection** (`MCP_HCL_SCHEMA_MODE=dsh`): tools/list is
  projected to the schema keywords the Harness validator accepts (254 KB →
  61 KB, 55/55 accepted), with the unprojected schemas still available from the
  `hcl://schema/tools` resource.
- Release automation (`.github/workflows/release.yml`): tag → wheel/sdist,
  SHA-256 checksums, GitHub Release, PyPI trusted publishing.
- **npm bundle** `dsh-mcp-hcl@0.5.0`, published through npm staged
  publishing and installable with
  `dsh plugin --profile desktop add dsh-mcp-hcl`. The packed tarball is
  7.2 KB and contains only `package.json`, `LICENSE`, `README.md` and `dsh/`.
  The release workflow stages future versions over OIDC trusted publishing
  (`NPM_PUBLISH=true`); a maintainer approves each staged version on npmjs.com.

### Fixed

Real-machine bugs found only by running against HCL, not by the offline suite:

- Read-only tools opened the HCL named pipe directly, which always fails on a
  live host (`pipe_access_denied`/`WinError 5`); they now resolve the telnet
  bridge like the write path.
- Pager pages leaked into console output (`---- More ----` glued to the final
  prompt), corrupting VLAN port parsing; pager noise is now stripped and a
  pending page is detected *before* stripping.
- `_PolledSession.send` used CRLF, so the device answered with one extra
  prompt that landed in the next read; it now sends a bare `\r`.
- A device with no user-defined QoS prints no header at all;
  `qos_definitions` treated that as a missing result and failed. Empty bodies
  are now an empty database, and the header is still required for non-empty
  output.
- Long commands wrapped at 80 columns were misread as a missing echo; the echo
  check now tolerates wrapping.
- A blind `return` after configuration was sent before the device had finished
  rendering the previous prompt; the session now re-enters the user view
  explicitly.
- `machine_values` mixed JSON and raw escaping, producing unparsable values for
  some displays.

### Documentation

- New live-lab evidence document (`docs/hcl-live-findings.md`) covering the
  telnet-vs-pipe channel, VDI config-disk UUID binding, the restage-after-reboot
  procedure, the identity evidence chain and the six real-machine bugs.
- Harness adaptation guide (`docs/deepseek-harness.md`) with the projection
  rationale, environment table and bundle install steps.

### Known limitations

- Windows is required for live-lab tools; a restart of HCL invalidates a staged
  copy and the copy must be re-staged.
- `connectivity_verified`, `guest_boot_verified` and `full_live_gate_passed`
  stay false: the server does not claim what it cannot prove.
- Upstream MCP-Packet-Tracer parity remains incomplete (12 implemented / 47
  planned / 3 unverified tools).
- Some tests execute signed PowerShell helpers and therefore need an execution
  policy that permits them.
