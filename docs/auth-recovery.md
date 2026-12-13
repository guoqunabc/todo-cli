# 授权、离线访问与批次恢复

**授权恢复后不会自动补写任务。** 先核对账号，再对照云端当前状态，最后决定哪些任务需要继续。以下设置示例只预览；实际应用需要把 `--dry-run` 换成 `--yes`。恢复批次还需要计划 ID。

## 1. 先分清故障类型

```bash
todo auth status --json
todo auth verify --json
todo auth events --limit 10 --json
```

`status` 读取本机记录，不会测试网络。`verify` 和 `doctor` 通过只读版本接口检查授权。看到 `authenticated: false` 时，请同时看 `error.code`，网络故障也会导致无法验证。

| 结果 | 下一步 |
| --- | --- |
| `credentials` | 检查所选来源、文件权限或钥匙串是否锁定。曾保存过本工具专用项时，可按第 2 节恢复。 |
| `conflict` | 检查绑定账号、预期账号或任务版本。不要自行切换账号，也不要删除本地状态文件来绕过保护。 |
| `auth` | 服务端明确拒绝凭证。先通过官方途径重新授权，再配置有效凭证。旧令牌被撤销后不能靠备份恢复。 |
| `rate_limited` | 先用 `todo stats --network` 查看本机冷却状态。`error.retry_after` 为建议等待秒数，`null` 表示未知。写入遇限流时先核对原批次，不要直接重发。 |
| `network` | 等网络恢复后重试只读验证。已开启离线访问时，可以先查看本机快照。 |
| `protocol` / `api` | 检查服务端响应及接口兼容性，不应据此认定令牌已经过期。 |
| `offline_cache` | 缓存缺失、权限不安全、过旧格式或身份不符。不要修改快照，联网并核对账号后重新刷新。 |

**观测记录只反映这台机器上发生的调用。** 普通联网命令按最后的接口结果更新记录。最后一次响应为 429 时不更新授权观测。预览、离线查询和本机状态查询也不更新观测时间。`first_seen`、`last_success`、`last_failure`、`longest_gap` 等采用毫秒。顶层是账号历史，`current_credential` 是当前凭证连续使用期。文件修改时间、观测间隔都不能推算令牌签发或到期时间。

## 2. 绑定账号和恢复访问

首次正常联网成功后，CLI 默认绑定该用户 ID。预览不建立绑定。再次运行若读到其他账号，命令会拒绝继续。建议自动化环境额外配置 `TODO_CLI_EXPECT_USER_ID`，首次运行也能检查目标。CLI 会核对版本响应和任务快照中的 `userId`（如有）。分类响应和写入回执不提供同等的账号校验。

```bash
todo auth configure --source creds_file --dry-run
todo auth configure --source env --dry-run
todo auth configure --source env --switch --user-id 42 --dry-run
todo auth logout --dry-run
```

- `auto` 先读环境变量。两项都未设置才读文件；缺一项、值为空或文件无效均停止。普通命令仅在未绑定且文件不存在时尝试旧版 LevelDB。`configure` 不尝试 LevelDB。指定来源时不回退。
- `--switch` 必须指定目标 `--user-id`，示例中的 42 需换成真实目标 ID。若设置了 `TODO_CLI_EXPECT_USER_ID`，也必须一致。不同账号的历史、通知与批次不混用。
- `logout` 只停用本机 CLI，并关闭离线授权。它不删除本机文件、钥匙串项目或云端任务，也不会注销其他设备。重新启用请运行 `configure` 或 `recover`。

### macOS 钥匙串

```bash
todo auth configure --source creds_file --keychain --dry-run
todo auth recover --dry-run
todo auth recover --user-id 42 --dry-run
```

- **首次保存：** 确认账号后，将第一条命令的 `--dry-run` 换成 `--yes`。CLI 先验证已有凭证，再将它保存到自己的 macOS 默认钥匙串项目，回读一致才切换来源。仅经明确同意覆盖同一账号时才使用 `--replace`。
- **恢复：** `recover` 只读取本工具已保存的指定账号项目，预览也可能触发系统访问提示。已有绑定时默认使用绑定账号。首次恢复需提供用户 ID。实际应用前会重新验证凭证，不会把它导出到明文文件。
- **边界：** 仅支持 macOS。钥匙串锁定或拒绝访问时不会回退。钥匙串写入与本机配置保存分两步；后一步失败时先检查 `recover --dry-run`，不要重复覆盖。切换后原文件仍在，须单独保护。钥匙串模式禁止明文 `export-creds`。没有自动续期或跨机复制。

## 3. 离线只读

首次使用需要联网授权。预览并确认后启用，再刷新任务和分类。原有缓存若不含保存时间，也需要刷新。

```bash
todo auth offline --enable --dry-run
# 确认后执行 todo auth offline --enable --yes，再刷新：
todo list --refresh --limit 1
todo cats --refresh
todo today --offline
todo search '评审' --offline --json
todo review --offline
todo auth offline --disable --dry-run
```

日程的 `--offline` 支持任务查询、分类、回顾和 `sub list`。即使只查分类，也需要有效的任务快照。它与 `--refresh` 互斥，绝不联网，也不能提交变更。输出会标出快照时间和过期风险。JSON 的 `snapshot.saved_at` 是 Unix 秒，`age_seconds` 是快照年龄，时间戳代表本地快照写入时刻。

离线授权要求账号、服务地址和凭证指纹匹配，并检查缓存目录和文件权限。更换凭证或重新绑定后，需重新授权并刷新。断网时无法获知远端注销，服务器授权异常不会抹除事先授予的本机查看权限。共享设备请停用离线访问，并保护操作系统账号。

## 4. 通知接口

首次明确失效和首次恢复分别生成 `auth_revoked`、`auth_recovered`。网络错误不会解除失效告警。`auth events` 和 `auth history` 读取相同的本机事件，保留最近 100 条，默认显示 20 条。按 `id` 去重；`pending_count` 是未完成批次数，未知时为 `null`。

JSON 命令在状态变化时附带 `notification`，通知不含用户 ID、令牌、任务标题或内容。默认不向外部服务发送消息。macOS 若需桌面通知，可为调用进程设置 `TODO_CLI_NOTIFY=macos` 并允许系统通知。没有后台常驻进程；无人调用时不会主动探测。切换到新凭证后，须有成功的联网调用，才能确认恢复。

## 5. 继续中断的批次

**同一组中的任务可能只有部分成功。** 用 `results[]` 和完整 ID 逐项核对。恢复时重新生成计划 ID，不能沿用最初导入的计划 ID。恢复仍逐条提交。

多条任务写入、导入和批量处理逾期任务，会在首次提交前保存原始计划。计划已确定的日期和任务 ID 不会重新生成。单条普通操作仍查 `history`。以下 `$BATCH_ID` 来自 `pending` 或原命令输出。

```bash
todo pending --json
todo pending inspect "$BATCH_ID" --json
todo pending reconcile "$BATCH_ID" --dry-run --json
todo pending resume "$BATCH_ID" --dry-run --json
```

| 核对状态 | 恢复行为 |
| --- | --- |
| `verified` / `unchanged` | 已符合目标或无需变更，跳过。 |
| `ready` | 未发送或收到明确拒绝，且前提仍成立，允许重新确认。 |
| `blocked` | 可能已发出但结果无法证实。禁止自动重放，需人工检查。 |
| `conflict` | 任务已变、ID 被占用或可能重复，不提交。 |

`reconcile` 默认只读，传 `--yes` 仅将新核验结果写回本机，不提交任务。能核实完整内容与版本时也会修复原操作历史。删除回执丢失时，必须读到比原任务更新的明确删除标记。仅凭任务消失不能判定成功。

`resume --dry-run` 会列出可继续项和 `plan_id`。请先逐条核对日期、提醒和影响范围。**只有确认后才执行下列命令**，`$PLAN_ID` 取自本次恢复预览：

```bash
todo pending resume "$BATCH_ID" --plan-id "$PLAN_ID" --yes --json
```

每次提交前都会复查剩余批次和云端状态。恢复涉及分类的变更时，还会重新查询分类。可执行范围改变、分类消失或名称变化时需重新预览。只提交 `ready` 项，其他项保持跳过或待核对。查看 `blocked`、`reconciliation` 和 `results`，不要单凭退出码判断整批完成。本机写锁不等于跨设备事务。

## 6. 本机数据

授权设置、观测、通知、网络统计和批次日志存于 `~/.local/share/todo-cli/state/`。私有目录权限为 `0700`，普通文件为 `0600`。授权配置不存令牌；批次含明文任务和原计划，已完成批次也不会自动删除。请勿上传或共享此目录。文件损坏时先保留原件，切勿通过清空状态来消除冲突。
