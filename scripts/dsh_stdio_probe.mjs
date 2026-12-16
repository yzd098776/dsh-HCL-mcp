// Isolated DSH compose/stdio probe for the dsh-mcp-hcl config-only bundle.
//
// Run with the installed DSH runtime's Node executable (ELECTRON_RUN_AS_NODE=1
// when that executable is the Desktop application), passing a composed profile
// dump produced by `dsh --profile <name> --dump-config`, the installed
// `@deepseek-ai/dsh` package directory, and an output path.
//
// This uses DSH's own exported McpClientHost.validate/probe and the real MCP
// stdio transport. It only connects, lists tools, and closes; it never calls a
// tool. Nothing here touches a user profile.
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

const [dumpPath, installDir, outPath] = process.argv.slice(2)
if (!dumpPath || !installDir || !outPath) {
  console.error('usage: dsh_stdio_probe.mjs <composed-dump.yml> <dsh-install-dir> <out.json>')
  process.exitCode = 2
} else {
  try {
    const dshRequire = createRequire(path.join(installDir, 'package.json'))
    const YAML = dshRequire('yaml')
    const dumpText = fs.readFileSync(dumpPath, 'utf8')
    // `--dump-config` marks loader JS expressions with `!!js`; the MCP row has
    // none, and stripping the tag keeps the rest of the dump parseable.
    const tree = YAML.parse(dumpText.replace(/!!js\s+/g, ''))
    if (!Array.isArray(tree)) throw new Error('composed dump is not an entry list')
    const row = tree.find((entry) => entry && entry.id === 'mcp-hcl')
    if (!row) throw new Error('mcp-hcl row missing from composed dump')

    const mcpClientEntry = dshRequire.resolve('@deepseek-ai/dsh-mcp-client')
    const mcpClientVersion = JSON.parse(
      fs.readFileSync(dshRequire.resolve('@deepseek-ai/dsh-mcp-client/package.json'), 'utf8'),
    ).version
    const { McpClientHost } = await import(pathToFileURL(mcpClientEntry).href)
    const cordis = await import(pathToFileURL(dshRequire.resolve('@deepseek-ai/cordis')).href)
    const version = JSON.parse(fs.readFileSync(path.join(installDir, 'package.json'), 'utf8')).version

    const ctx = new cordis.Context()
    const host = new McpClientHost(ctx)
    const config = host.validate(row.config, ['mcp-hcl'])
    const started = Date.now()
    const probe = await host.probe(config, { timeoutMs: 30000 })
    const receipt = {
      probe: 'dsh_mcp_client_host_probe',
      runtime: {
        package: '@deepseek-ai/dsh',
        version,
        node: process.version,
        mcp_client_version: mcpClientVersion,
      },
      bundle_section_present: dumpText.includes('# == dsh-mcp-hcl'),
      row: { id: row.id, name: row.name, config: row.config },
      resolved: {
        serverName: config.serverName,
        transport: config.transport,
        command: config.command,
        args: config.args,
        cwd: config.cwd,
        env: config.env,
        toolLoading: config.toolLoading,
        expandTemplates: config.expandTemplates,
      },
      ok: probe.ok === true,
      result: probe,
      elapsedMs: Date.now() - started,
    }
    fs.writeFileSync(outPath, JSON.stringify(receipt, null, 2))
    process.stdout.write(
      JSON.stringify({
        ok: receipt.ok,
        version,
        tools: probe.toolNames?.length,
        serverInfo: probe.serverInfo,
        stage: probe.stage,
        message: probe.message,
      }) + '\n',
    )
    process.exitCode = receipt.ok ? 0 : 1
  } catch (error) {
    console.error(error && error.stack ? error.stack : String(error))
    process.exitCode = 1
  }
}
