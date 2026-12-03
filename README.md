# 子午汐律 · 任务调度中心

交易日历由`交易日历独立巡检`每日北京时间09:17只读检查公开日历
的覆盖、来源状态和真实运行记录。阶段性的`交易日历接入验收`独立工作流及过期固定版本配置
已退役；现有Test构建、Stock只读预检和相关单元测试继续验证日历接入，不运行额外正式策略、不改账本、不发送策略邮件。公开日历仓08:47独立监测并按超期
条件补检，无需给Runner新增公开日历仓写令牌。日历周检查超过8天、第四季度
已支持解析且缺少下一年度的日检查超过48小时会要求补检；无解析器的来源仅每周监测。

RUNNER 保留以下 **4 个手动业务工作流**，另有每周临时测试工作流清理、交易日历巡检和生产结果恢复，共 **7 个工作流**。手动入口从 Actions → 选择工作流 → **Run workflow** → 分支 `main` 启动，仅仓库所有者 `chaonpu` 可以执行。策略、构建和发布没有 push 或定时派发入口。

| 工作流 | 作用 | 入口 |
| --- | --- | --- |
| APK 构建与签名（手动） | Test 全量验证、构建 APK、私有隔离签名 | [运行](https://github.com/chaonpu/Runner/actions/workflows/android-production.yml) |
| APK 发布（手动） | 选择预览仅暂存 Runner，或正式推送 ziwuxilv 并核验 | [运行](https://github.com/chaonpu/Runner/actions/workflows/android-publish.yml) |
| A股策略（手动） | 预检、运行 A股策略、推进快照与账本、核验回执 | [运行](https://github.com/chaonpu/Runner/actions/workflows/production-dispatch.yml) |
| 美股策略（手动） | 预检、运行美股策略、推进快照与账本、核验回执 | [运行](https://github.com/chaonpu/Runner/actions/workflows/stock-us.yml) |

策略与 APK 构建入口默认 `execute=false`，可先只读检查，再勾选实际执行。**APK 发布入口改为「预览 / 正式」二选一，默认预览，两者都会真实执行选定模式**。执行期间留在同一个任务中跟踪，完成后结束；不依赖五分钟定时检查。

**2026-10-31 起取消 APK 构建入口的 `live_smoke` 实时行情验证选项**。新构建不再请求在线图表测试；保留全部离线单元测试、Release Lint、APK 编译、通知权限、证书和签名来源校验。行情代码变更后由 Test/main 的「行情源码变更后在线验证（不构建APK）」独立自动检查实际供应商行情；该检查不派发 APK、签名或发布，结果不伪装成构建链已通过的证据。历史已登记的实时验证任务仍按原选项核验和受控恢复。

## APK 构建与签名

1. 在 **Test/main** 提交要发布的代码，确认 `versionName`、`versionCode` 和 `release/version.json` 一致。正式发布必须比当前公开版本更新；RUNNER 不会替你虚增版本号。
2. 打开「APK 构建与签名」，`source_sha` 填 Test/main 完整 **40 位 SHA**。当前已有令牌可能无法读取分支 SHA，建议明确填写。
3. 首次运行 `resume=false`。可先不勾选 `execute` 检查；真实构建勾选 `execute` 后运行。
4. 成功后 [构建登记](state/android-production.json) 中该 SHA 的 `phase` 应为 `signed_verified`，同时登记 `testRunId`、`signingRunId`。签名包保存在私有签名仓库 `windows-signed-release`，保留 3 天，请及时发布。

剩余额度 **≥100 分钟使用云端，<100 分钟才转自托管**，APK 构建、A股和美股策略采用同一门槛，不再叠加预计耗时或预留分钟数。公开标准运行器用量不扣减私有仓库免费额度；额度无法读取、证据过期或口径无法核实时暂停派发，不当作低余额。Test 构建与私有签名按各自账户额度独立选路；签名额度 ≥100 分钟使用云端，否则要求 `ziwuxilv-sign-win` 在线且空闲。走 Windows 时 Test 还需 `ziwuxilv-test-win` 在线且空闲。云端任务启动后失败不会自动换机重建。

已有未完成任务只有 `test_started`、`test_verified`、`signer_started` 可使用原 `source_sha` + `resume=true` + `execute=true` 继续。`reserved`、`signer_reserved` 或不确定失败需核对原 Run，不能清空登记后重试。已成功的同一 SHA 不重复构建。

## APK 发布（预览 / 正式）

打开「APK 发布」，只需两项：

| 输入 | 用法 |
| --- | --- |
| `release_mode` | **预览（默认）**：在 `chaonpu/Runner` 创建已验证签名 APK 传输 ZIP 的预发布 Release，**绝不推送** `chaonpu/ziwuxilv`。**正式**：复用已暂存包或首次暂存后推送 `ziwuxilv` 并核验正式 APK。 |
| `update_log` | 可选的用户可见更新说明；留空读取已签名源码对应版本的具体更新说明 |

1. 先完成「APK 构建与签名」，确保源码 SHA 达到 `signed_verified`。
2. 打开发布工作流，选择 `main` 和 **预览** 或 **正式**。不需要再勾选 `execute`，也不需要输入 SHA 或版本号。
3. **预览**成功后到 Runner 的 Releases 下载 `ziwuxilv-verified-vX.Y.Z.zip`，解压获得已签名 APK；它是**公开 Runner 仓库的预发布资源**，可被其他人下载，但不触发 APP 更新。**正式**成功后到 `ziwuxilv` 的 Release 下载正式 APK，且更新清单已核验。

自动使用最新登记的构建，必须已达到 `signed_verified`；最新构建尚未完成时停止，不退回旧包。源码 SHA 和准确 Test／签名 Run 从登记读取，版本号和 Code 从该签名产物读取，并核验 APK 实际包名、版本、原生产证书和 SHA-256。选中的版本、源码与 Run 会显示在摘要中。只读取私有签名产物及运行元数据，不读取 Test 源码。

有唯一的已准备或发布中的任务时，自动继续原任务；更新说明留空即可沿用原文。预览重复运行只复核原 Runner ZIP 的 Release 身份和 SHA256，不重复上传；已进入正式派发或正式发布状态的版本不能再执行预览。`staging_reserved`、`dispatch_reserved` 表示结果不确定，仍需核对原 Run，不能盲目重试。相同版本不会重复暂存或派发；正式模式重复运行只核验已有发布，正式验证成功后可清理 Runner 中转包。未完成任务超过一个时停止供人工核对。

复用现有 `CHAONPU_ACTIONS_READ_TOKEN`，需包含公开仓库 `chaonpu/ziwuxilv` 的 **Actions: Read and write**；无需新令牌。公开 Release 和更新清单由发布仓库自身的 `GITHUB_TOKEN` 写入。发布后核验正式清单、准确版本、证书、更新说明、下载地址及 APK 哈希，只有 `published=true` 才代表成功。请新建手动运行，不用旧 Run 的 Re-run。

底层保留 `prepare`／`verify` 接口供维护核对，用户界面只展示「预览」与「正式」。

## A股与美股策略

分别打开对应工作流，只需一个选项：

| 输入 | 用法 |
| --- | --- |
| `execute` | 不勾选仅预检；勾选后自动选日期和模式并运行一次 |

无需输入日期或选择补算模式。手动启动后，按市场时区和交易所日历选最近已收盘交易日：该市场当地仍是这个交易日时正式运行；已跨日、周末或节假日时自动使用 `theoretical_catchup`。美股使用纽约交易日，支持夏令时和提前收盘。自动选择的日期、模式会写入运行摘要，预检也显示相同计划。

已有已核验任务或权威数据已到目标日时跳过。需要推进时，原有账本引擎按历史行情补齐两次快照间的每日收益；补算推进理论持仓、快照与账本，不发送正式策略邮件。当前原生策略仅计算最近已收盘交易日，不逐日重放漏跑期间的历史选股和调仓决策；缺行情或发现未入账调仓时停止，不编造历史结果。跨出已配置交易所日历范围时停止，需先更新日历。

策略业务仍只允许手动触发，历史清理不会派发策略任务。内部兼容的日期参数也必须匹配最近已收盘交易日。

预检与业务计算都按账户额度选择：≥100 分钟使用云端，<100 分钟要求 Windows `ziwuxilv-stock-win` 在线且空闲。云端预检不依赖 Windows 在线。两市场共用串行锁，避免同时改账本。运行结束关闭本次临时许可，日常配置保持 OFF；这是手动执行模式，不表示功能禁用。

同一市场、同一日期已有 **verified** 登记，或私有检查确认权威数据已经覆盖该日期时，工作流会绿色完成并显示“已有结果，已跳过”；不会重复调仓、入账或生成新的正式报告。未完成、失败待核对或响应不确定的登记仍会停止，不会冒充已完成。遇到 `hold` 或失败，先核对日志中的原 Run ID 和 [任务登记](state/tasks.json)，不要删除记录或盲目 Re-run。成功以**下游业务成功 + 数据库回执核验成功**为准。

## 维护与验证

[临时测试工作流及记录清理（每周）](https://github.com/chaonpu/Runner/actions/workflows/private-history-cleanup.yml) 在北京时间每周日 **04:30** 自动执行（UTC 周六 20:30）。手动入口默认 `dry_run=true`，可随时预览。清除勾选会执行删除。

每次分页枚举 `chaonpu`、`anwpustudent-lab` 两个账户名下和 `ZIWUXILV` 组织的仓库，并逐个核对当前已知的六仓：Runner、Stock、ziwuxilv、ziwuxilv-android、Test 和 database。仓库默认分支上的工作流定义与所有分支的运行记录共同参与判断。只清理已确认与 APP 构建及线上使用无关、仅支持手动派发的临时测试。定时、推送、PR、可复用调用等自动入口及所有常规业务流程均保留。最近修改定义、运行、重跑或更新运行状态均算使用，严格超过连续 30 天才可清理。排队及运行中的工作流保留全部历史。从未运行的定义取最近一次修改该文件的提交时间。已移除定义的工作流按各次运行的原始提交检查 YAML，有自动触发记录、历史定义不可读或用途不明时保留全部记录。

永久保留 Runner 现有七个工作流及其生产链的全部运行记录，包括两市策略、云端与 Windows 预检、发布恢复、APK 构建签名与公开发布、交易日历更新与补检。APP 的社区图片上传、资料更新、相关测试和构建传输验收均受保护。独立手动测试可在工作流顶层 `env` 设置 `RUNNER_CLEANUP_CLASS: temporary-test` 声明可清理；其余非 APP 仓也识别名称或路径同时明确标注“一次性 / 临时”和“测试 / 诊断”的手动流程。清理器也会追踪可复用工作流调用和 `workflow_run` 关系。执行前重读活动及文件身份，按默认分支和已核实的文件 SHA 删除定义，随后清理对应记录。每仓每次最多删除 500 条运行记录，余量下周继续。摘要及 7 天计数报告列出候选、实删、延后及读取失败的仓库，私有仓库只输出计数。

运行记录使用 `CHAONPU_ACTIONS_READ_TOKEN` 和 `TEST_ACTIONS_READ_TOKEN`。私有定义使用两个账户对应的 `*_SOURCE_READ_TOKEN`。可用 Runner 仓库的 `CHAONPU_CLEANUP_TOKEN`、`TEST_CLEANUP_TOKEN`、`ZIWUXILV_CLEANUP_TOKEN` 分别指定两个账户和组织的清理凭据。覆盖新私有仓库需令牌有该仓访问权。预览需 Metadata、Contents、Actions 读权限，实际删除运行需 Actions 写权限，删除工作流文件需 Contents 和 Workflows 写权限，默认分支还须允许相应提交。权限不足会在该仓的结果中标明。删除运行也会删除该运行附带的日志和产物。

维护者在本地运行：`python3 -m unittest discover -s tests -p 'test_*.py' -v`。当前交易所日历覆盖 2026 年，跨年需先更新 `config/exchange_schedule_2026.json`，覆盖不足时系统停止执行。

旧的部署、演练及阶段性说明保留作历史记录；**当前使用以本 README 为准**。

本次验证证据及实际运行边界见 [2026-10-18 手动入口验收](docs/manual-workflows-acceptance-20261018.md)。
