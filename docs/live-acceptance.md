# 测试与原生验收指南

## 软件检查

本仓库的完整离线软件回归通过统一入口执行（强制真实写开关为 0，核对实际导入路径并保存独立回执）：

```powershell
python scripts\check_all.py
```

当前通过数量与回执位置以本次运行输出为准，不写死在文档中。源码或候选变化时先固定 SHA 与依赖，不能混用旧 editable 工作区；结果绑定其 manifest，不能推广到以后变化的代码。完整 SDK 声明保持 **55 工具 / 6 资源**；类型/Schema、默认门控、模拟来源、身份、幂等、保存/回执失败和原 UUID 恢复均须保持合同。新代码或未决问题只做受影响测试，复用范围匹配的有效证据，不无理由重跑完整旧回归。

离线维护 CLI 的检查不属于原生验收：`mcp-hcl-project preflight` 只读比较原工程与 staged 副本的文件证据；`mcp-hcl-project restage` 只从当前原工程离线复制新副本并绑定原工程实际 `device_id`。两者都固定 `runtime_verified=false`，不连接或启动 HCL/VirtualBox/guest，不替代 P0 运行时身份绑定和真机结论。新候选与当前证据定位见 [HANDOFF](../HANDOFF.md)，支持和拒绝范围见 [合同](contract-v2.md)。

## 原生接手前提

临时测试账号与相关进程已按历史授权清理，不能假设旧账号、旧 SID、旧 VM UUID 仍存在；最新现场状态必须只读复核，不自动重建账号或启动 guest。用户授权的范围仅限当时明确同意的测试，不自动扩展到配置、重启、流量或新的宿主动作。

接手先核对真实 SID/CIM profile、profile/AppData/Temp、Client/Wrapper/VBoxSVC/guest 所有者、监听者、运行时根/注册、原账号资产以及工程可读性。不得覆盖用户环境根、搬入原账号 VM/注册、修改镜像 UUID，或把单独 `.net`/`workingdir` 当成运行时隔离。

SimwareClient 是已有普通入口，身份可能因 UAC 变化；出现提权/身份变化时停止，不输入管理员凭据，不修改 manifest、BCD、安全功能或二进制，不自动重启。不得终止他人的 PuTTY/MultiCC 或绕过独占保护。未来账号或宿主动作需对应授权、可审阅身份与回退步骤；账号清理不授权删除 profile、工程、VM、磁盘、日志或证据。

## 必要执行顺序

1. 固定实际候选与源码，完成相关软件检查和身份/资产只读复核。若用离线 restage 重建 staged 副本，先运行 `mcp-hcl-project preflight` 和针对性测试；运行时是否已挂载新配置盘仍由 P0 在打开控制台时重新核验。
2. 复用有效成功生命周期；只有新变化或未决隔离要求才安排新的单设备范围，不重复启动证明同一事实。
3. 确认实际传输通道、保留原生错误并验证执行身份后，仅做必要 CLI 回显、完整字节和提示符归因。默认 telnet 桥以协作式租约（共享同一租约根的 MCP 进程间互斥）、单一监听进程/端口与 HCL 桥记录归属、VM UUID/配置盘核对作为边界；`exclusive_consumer_verified=false` 只表示未证明外部独占，不等于拒绝或通过。只有直连命名管道传输要求 `GetNamedPipeInfo` 确认单实例字节流，多/无限实例或观察失败则拒绝。拒绝、占用、截断、超时保留，不重放或模拟通过。
4. CLI 与隔离前提满足后，明确相关功能支持范围；先备份并验证恢复入口，再做必要配置及网络验证。失败恢复同一 UUID，分别报告 running、startup、流量与重启。

原生完整库存、未接受 IOS/Comware 映射、命名 exporter/monitor、完整审计规则及安全 Phone 等软件缺口不能靠重复测试闭合，按 NotImplemented/Unverified 记录。

## 完整交付门槛

有线：3 MSR36-20、3 S5820V2-54QS-GE，每 LAN 2 PC DHCP；三路由器线性 /30，LAN /24，OSPF 1/area 0；4 条方向 FULL 邻居、远端 LAN 路由、6 唯一租约/网关，LAN 两两双向各 5 包零丢包。

无线：1 AC、1 AP、1 交换机、2 Phone，管理 VLAN 1/业务 VLAN 10；真实 WPA2-PSK、2 唯一租约和双向各 5 包零丢包。安全 Phone 原生关联/持久化/恢复未完成时停止于该门槛，不以开放 Wi-Fi、有线或 AP CLI 替代。这些完整门槛不自动扩大当前必要测试任务。

## 回执与收尾

每组回执记录源码/候选 SHA、环境/执行方、operation_id、具名用例及 Passed/Failed/Unverified/NotImplemented/Skipped、证据路径、修改与恢复、未决项和原资产前后状态。声明/Schema、协议、原生配置、隔离和流量分层；没有证据保持 false/unknown，`full_live_gate_passed=false` 直至完整门槛实际满足。

新操作用新目录，保留失败。配置、PSK、截图、原始控制台和恢复备份私有保存，不入 Git/wheel。工程缺失、权限拒绝或观察器期限不能补写为通过。

## 原生 CLI 计划与单次探针

真实 CLI 专项在新候选上仍为 Unverified，必须用当前 SID、当次真实 VM UUID 与配置盘绑定重新验证，不能照抄历史回执。先用本次创建回执、已审阅的实际 profile 和观察器 SHA 准备只读启动计划，以下命令在原账号 Windows PowerShell 5.1 中执行，`-PlanOnly` 不询问密码或启动子进程：

```powershell
$observerSha = (Get-FileHash scripts\hcl_lab_environment_identity.ps1).Hash.ToLowerInvariant()
scripts\hcl_lab_observation_launch.ps1 -CreationRecord '本次创建回执.json' -ExpectedProfile '本次实际profile路径' -ObserverSha256 $observerSha -OutputRoot '已审阅的私有回执目录' -PlanOnly
```

输出包含 14 项检查及明确字段；环境匹配返回 0，拒绝或未知返回 2。通过只表示当前身份及路径字符串匹配，不证明路径无链接、VM 隔离、HCL/guest 或 CLI 可用，也不授权启动。不要用修改 USERPROFILE/AppData/Temp 或降低检查来制造通过。脚本仅选择已知路径/token 字段，不导出完整环境；回执留在本地私有证据目录。

确认计划后，去掉 `-PlanOnly` 才会在原账号进程中读取 SecureString 密码并请求目标账号子进程。目标账号必须已有与创建 SID 匹配的 CIM profile；未初始化时在凭据输入/启动之前拒绝。工作目录固定为该 profile，不能使用 SystemRoot 或回执目录替代；跨账号实测曾发现后者会进入 HOMEDRIVE/HOMEPATH。新账号的执行策略可能拒绝 `-File`，启动器按 SHA 读取同一缓冲区后使用 Command 模式运行固定观察器，不更改执行策略，不使用 ExecutionPolicy Bypass；读取固定系统模块也不改写 PSModulePath。等待超时返回 3，保留该 PID，先观察同一子进程，不能因为观察超时重新创建账号或重放启动。日志区分 `profile_load_requested` 与 `profile_loaded_for_child`，后者不凭启动请求写为 true。

历史单次探针记录过真实拒绝回执：`runtime_binding/not_sent`，原因是 HCL 描述文件的 `DmiBoardSerial` 含 XML 1.0 禁止的控制字符。当前候选对这一已观察到的非身份元数据作内存解析兼容，原文件、原始哈希和所有 UUID/存储/管道约束保留；未知控制字符和 DTD/实体仍拒绝。捕获样本的离线重读不等于真实运行绑定或 CLI 通过；历史账号已清理，不能重用旧 SID。

后续单次 CLI 使用 `scripts/hcl_lab_console_once.py --spec 本次spec.json --output-root 新私有目录`，必须在已经通过环境观察的目标普通账号中运行。spec 只含 `candidate`、`candidate_sha256`、`project_file`（绝对 `.net` 路径）、`topology`、严格整数 `device_id`、`owner_sid` 与 `vm_uuid`，分别取自本次候选和原生观察；不接受额外命令字段。默认不开通真实输入；显式写开关为 1 后也只发送一次 `display version`。候选 SHA/实际导入路径、原生当前用户 VM/配置盘/服务器身份由现有生产绑定器核对，多个辅助 VM 的存在不代替或推翻目标 VM 的精确绑定。

探针每次创建独立目录，校验失败也写明 stage 和 command_outcome；只在完整归因回显/提示符后记录 output_received，原生总门槛仍 false。unexpected 异常不在公开摘要输出原始消息，原始响应仅留私有回执。回执落盘失败必须保留已知命令结果，不能写成未发送或自动重放。该探针的软件用例通过不等于其原生调用已通过。

真实 CLI 兼容仍需证明后台进程存在不直接代表目标占用；默认 telnet 桥的当前边界是协作式租约（共享同一租约根的 MCP 进程间互斥）、单一监听进程/端口与 HCL 桥记录归属、VM UUID/配置盘核对，`exclusive_consumer_verified=false` 表示未证明外部独占，不表示已排除外部客户端。命名管道的单实例字节流（`GetNamedPipeInfo`，多/无限实例、忙或观察失败拒绝）只是直连命名管道传输的对应限制，不再作为 telnet 桥的必要前提；选择直连时若管道声明多个/无限实例，仍需可验证的实际消费者归属方案，不降低标准。确有必要补测时，探针脚本、spec、Python 和新候选须处于目标普通账号可读且已核对哈希的目录，不引用原账号私有 checkout/venv，并重新绑定当次真实 VM UUID。仍不自动扩展到配置、重启或流量测试。
