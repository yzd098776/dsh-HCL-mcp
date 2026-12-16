# MCP_HCL 当前交接

本仓库是面向 DeepSeek Harness 的 MCP_HCL 适配版本（版本 `0.5.0`，MIT）。当前
公开接口为 **55 工具 / 6 资源**，完整交付仍为 **Incomplete**，
`full_live_gate_passed=false`。使用入口见 [README](README.md)，文档索引见
[docs/README.md](docs/README.md)，发布历史见 [CHANGELOG.md](CHANGELOG.md)。

## 当前状态

- **能力与边界**：离线规划、校验、staging 与配置生成；经 HCL telnet 桥的只读回读；
  受 `MCP_HCL_ALLOW_LIVE_WRITE` 门控、只接受带回执和身份绑定的 staged 工程的设备配置。
  服务不创建虚拟机、不画线缆、不启动 guest，也不声称 `guest_boot_verified` 或
  `full_live_gate_passed`。`hcl_verify_connectivity` 仅在本操作原生、已绑定目标的
  控制台 ping 返回完整统计（发送/接收等于请求数且 0% 丢包）时报告
  `connectivity_verified=true`；该标志只限本次实测 ping，`guest_boot_verified`
  保持 false，`full_live_gate_passed` 是独立的全量验收门结果，单次 ping 或软件
  测试都不能使其通过。
- **工具安全注解**（`src/mcp_hcl/tool_annotations.py`）：55 个工具分为
  **24 只读 / 15 设备破坏性 / 16 其它**。`hcl_backup_config` 归入设备破坏性组：
  它先保存 guest 备份，再执行 `configuration replace file` 做还原预检，实际会改写
  运行配置，因此与 `hcl_restore_config` 一样需要确认并受写开关/ staged 规则约束。
  未分类工具使用保守回退，不变量由契约测试固定。
- **上游对应**：MCP-Packet-Tracer 目标固定为 62 工具 / 5 资源，库存为
  12 implemented / 47 planned / 3 unverified；`pt_*` 不注册占位别名，不声称等价。
- **发布面**：`README.md`、`CHANGELOG.md`、`SECURITY.md`、`dsh/` 插件包、
  `.github/workflows/software-ci.yml` 与 `release.yml`、`pyproject.toml` 的
  `mcp-hcl` / `mcp-hcl-lab` / `mcp-hcl-project` 入口。发布与 tag 动作由维护者在
  明确授权后执行；工作树状态与远端同步以 `git status` 和实际 CI 为准。

## 离线维护 CLI：`mcp-hcl-project`

安装包提供与 MCP 发现面分离的维护入口（`python -m mcp_hcl.project_cli` 等价），
用于重启后 staging 失效的场景。它**不启动** HCL、VirtualBox、guest 或 MCP 服务，
不打开控制台，不连接后端，也不修改用户配置。

```powershell
# 只读静态检查：当前原工程 vs 已有 staged 副本
mcp-hcl-project preflight --project C:\Users\me\HCL\Projects\lab --stage D:\mcp-hcl\staged\demo\lab

# 从当前原工程离线复制出新的 staged 副本（不修改原工程和旧 stage）
mcp-hcl-project restage --source C:\Users\me\HCL\Projects\lab --from-stage D:\mcp-hcl\staged\demo\lab --stage-name demo2
```

两者都支持 `--json`。

### `preflight`

- 只读取文件：原工程、staged 副本及其 `MCPArtifacts/`。结果状态：
  - `static_ready`（退出码 0）：文件证据与当前原工程一致；
  - `stale`（1）：配置盘 VDI UUID 已变化，或设备 name/model/`device_id` 不一致/新增；
  - `invalid`（2）：回执/绑定/文件矛盾、被篡改或使用链接；P0 绑定检查拒绝也归此类；
  - `unknown`（3）：必要文件缺失或不可读（如 `plan.json`、命令文本、VDI 头）。
- 报告固定 `runtime_verified=false`、`verified_scope="offline_static_files_only"`。
  `static_ready` **不表示**运行中的 VM 已挂载该 staged 配置盘；MCP 在真正绑定控制台时
  仍由 P0 `TargetResolver` / `RuntimeBinding` 重新核验运行时身份（VDI UUID、telnet
  桥进程与日志等）。

### `restage`

- 仅离线复制**当前原工程**，对副本做逐字节快照校验；不修改原工程，不覆盖已有目标
  stage，目标输出根不得等于或位于原工程内。
- 旧 stage 必须通过 P0 `load_staged_bindings` 与自身 artifacts 检查（回执
  `runtime_verified` 必须为 false、计划/命令/回执/绑定哈希一致、设备名/型号与
  staged `.net` 一致）。
- 旧计划中的每台设备必须按**唯一** name + model 对应到当前原工程中真实存在的
  设备，且计划必须覆盖原工程全部设备；否则拒绝。新绑定直接使用原工程实际的
  `device_id`，不复制旧编号、不猜编号、不生成 `max+1`，也不复用旧回执或旧绑定作为
  新凭证。
- 新副本写入新的 `bindings.json` 和 `stage-receipt.json`（新 `operation_id`，记录
  旧 stage 的 operation/receipt/bindings/plan 哈希及源工程 tree/net 哈希），工作目录
  `workingdir` 更新为新 stage，计划与命令文本保持原字节。发布前重新核对源工程与旧
  stage 未变，先写临时目录再原子改名；任何失败都清理临时目录，不留下半成品。
- 返回 `runtime_verified=false`、`verified_scope="offline_file_restage_and_current_source_identity_only"`、
  `full_live_gate_passed=false`，并给出新 `project_directory`、`stage_receipt`、
  `bindings_file` 与设备绑定列表；下一次运行时绑定仍由 P0 完成。
- 原工程重启后设备配置可能已回到保存时的状态，旧观测不能当现状；CLI 不读取设备配置。

## 验证与证据

- **本地软件检查**：`scripts/check_all.py` 运行 Ruff lint/format 与完整离线测试，
  回执写入调用方指定的输出根（仓库内默认目录已被 `.gitignore` 忽略，不入库）。本轮变更的
  针对性测试为 `tests/test_project_maintenance.py`，覆盖：只读 preflight 不写文件、
  各状态/退出码与篡改拒绝、restage 的完整复制语义与真实 `device_id` 绑定、名称/
  型号不匹配或原工程新增设备时拒绝、旧绑定/回执被篡改或声称已验证时拒绝、输出根与
  stage 名校验、源工程竞态、备份注解与文档计数一致、文档不引用仓库外脚本。
- **真实 HCL 观测**：[docs/hcl-live-findings.md](docs/hcl-live-findings.md) 记录了
  2026-10-21 的真实 HCL 验证（telnet 桥、VDI disk UUID 绑定、native `verified` 的
  备份/部署/回滚、只读工具复验、重启后重新 stage 的背景）。这些是历史观测，不是
  本轮离线变更重新执行的结果；本轮未启动 HCL/VirtualBox/guest，未做设备写操作。
- **CI 与发布**：`.github/workflows/software-ci.yml` 在 Windows/Python 3.12 上执行
  Ruff 与完整离线测试，并在独立 runner 上构建、安装 wheel 与 sdist 验证 55 工具/6
  资源契约；`.github/workflows/offline-stdio-ci.yml` 在 Windows（Python 3.11/3.12，
  完整套件）和 Ubuntu（Python 3.11/3.12，显式 POSIX 离线白名单）上执行离线套件与
  已安装入口的 stdio smoke，另有一条 Ubuntu 3.12 无约束依赖兼容 lane。发布与环境
  验证以对应提交的 Actions 结果和实际授权为准。本文件不引用仓库外未纳入仓库的脚本
  或回执作为交付依赖；历史原始日志保留在仓库历史与私有证据目录中。

## 下一步

1. 提交本轮变更后运行 `scripts/check_all.py` 与 CI，按实际结果更新交接；如需发布
   新版本，由维护者单独打 tag 并走 `release.yml`。
2. 需要真实设备结论时，按 [docs/live-acceptance.md](docs/live-acceptance.md) 在获得
   明确授权后执行；`mcp-hcl-project restage` 只解决离线副本重建，不替代原生验收。
3. 原生方向继续补齐 CLI 独占身份、完整设备/线缆库存、配置行为等价、安全无线闭环
   等目标；软件测试不提升 `full_live_gate_passed`。
