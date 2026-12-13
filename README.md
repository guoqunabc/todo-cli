# todo-cli · Todo清单命令行工具

用中文录入任务，按日期或分类查看日程，批量调整计划。终端默认显示可读文本；脚本和 AI Agent 可以用同一套命令预览变更、提交任务、核验结果。

[命令参考](docs/commands.md) · [Agent 调用指南](docs/agent-guide.md) · [授权与恢复](docs/auth-recovery.md) · [更新日志](CHANGELOG.md) · [GitHub Releases](https://github.com/guoqunabc/todo-cli/releases)

```bash
todo parse "下周一上午九点开会"           # 本地解析，不需要账号
todo add "明早八点取快递" --dry-run      # 只看计划，不新增
todo week --next --pending               # 查看下周待办，需要云端鉴权
todo agenda --days 14 --json             # 将未来 14 天的任务交给脚本处理
```

**这是非官方客户端。** 它直接调用 Todo清单的云端接口，桌面应用不必运行。实际写入会影响账号里的任务，其他设备会在同步后看到变化。上游接口可能调整，请只使用你有权管理的账号。

## 安装与离线试用

适用于 macOS 和 Linux。使用 Python 3.11 或以上版本，运行时只用标准库。精简 Linux 环境请确认系统已安装 IANA 时区数据（通常是 `tzdata`）。暂不支持原生 Windows。

```bash
git clone https://github.com/guoqunabc/todo-cli.git
cd todo-cli
python3 -m todo_cli --version
python3 -m todo_cli parse "买早餐" --json
```

最后一条命令应该保留标题「买早餐」，不添加日期和提醒：

```json
{"ok":true,"command":"parse","taskContent":"买早餐","todoTime":0,"reminderTime":0,"date":null,"reminder":null,"warnings":[]}
```

想在任意目录使用 `todo`，可以在仓库根目录创建链接。若已有同名命令，请先检查 `command -v todo`，不要覆盖其他工具。

```bash
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/todo.py" "$HOME/.local/bin/todo"
export PATH="$HOME/.local/bin:$PATH"
todo --help
```

也可以始终在仓库根目录用 `python3 -m todo_cli` 代替 `todo`。从 Git 克隆安装时，在工作区干净的原仓库执行 `git pull --ff-only`。源码副本没有 Git 历史，不能直接拉取。用 `todo --version` 检查实际入口。

## 连接自己的账号

**云端命令需要已有的有效凭证。** CLI 不提供注册、登录或自动续期。若没有可用凭证，可先使用 `parse` 和不涉及分类、查重的 `add --dry-run`。

| 方式 | 配置 |
|---|---|
| 环境变量 | 由密钥管理工具同时注入 `TODO_CLI_USER_ID` 和 `TODO_CLI_TOKEN`。`TODO_CLI_USER_NAME` 可选。 |
| 本地文件 | 将 `userId`、`token` 和可选的 `userName` 存入 `~/.todo-cli-creds.json`，使用普通文件，权限设为 `0600`。 |

自动模式先检查环境变量，两项均未设置时才读文件。变量不完整或选中的文件无效会报错。显式来源和 macOS 钥匙串见[授权指南](docs/auth-recovery.md)。不要依赖旧客户端自动登录，也不要运行归档补丁的写入模式。

```bash
todo doctor --json         # 联网验证，不写日程；可能更新本机绑定
todo today --strict        # 只看今天，不包含逾期任务
```

默认按系统本地时区处理日期。在远程主机上可用 `TODO_CLI_TZ=Asia/Shanghai todo today` 指定时区。遇到 `auth` 错误时，先更新所选来源的凭证，再运行 `doctor`。

## 授权与中断恢复

```bash
todo auth status --json                    # 读取本机观测，不联网
todo auth verify --json                    # 只读验证当前授权
todo auth events --json                    # 读取本机失效和恢复通知
todo auth offline --enable --dry-run       # 预览离线授权
todo auth configure --keychain --dry-run   # macOS：预览切换到本工具钥匙串项
todo pending --json                        # 检查被中断的批次
```

首次正常联网成功后会绑定账号。切换账号需显式确认。默认不会启用离线访问、迁移旧凭证或弹出系统通知。批次中断后先核对，再用计划 ID 继续明确未提交的项目。**恢复授权不会自动重发操作，也无法延长令牌有效期。**

[账号绑定、钥匙串与批次恢复](docs/auth-recovery.md) · [v1.1.0 验收记录](docs/acceptance-v1.1.0.md)

## 日常使用

| 想做什么 | 示例 |
|---|---|
| 看逾期任务和今天的子任务 | `todo today --pending --subtasks` |
| 在本周待办中筛选分类 | `todo list --week --cat 工作 --pending --sort due` |
| 搜索标题、描述和子任务 | `todo search "评审" --limit 0` |
| 看本月新增任务完成率 | `todo review --month` |
| 预览批量延期，提醒随日期平移 | `todo postpone ABC123 DEF456 --days 2 --dry-run` |
| 预览新增子任务 | `todo sub add ABC123 "整理反馈" --dry-run` |
| 核对最近的本机操作 | `todo history --limit 5` |

示例短码需替换为实际任务 ID。`list` 默认显示 50 条，`search` 默认显示 20 条。`--limit 0` 取消截断，JSON 中的 `total` 和 `returned` 分别表示匹配数和返回数。

### 从预览到提交

先检查解析后的标题、日期和提醒。下例**第二条命令会实际新增任务**；`--check-duplicate` 会检查同名同日的未完成任务。

```bash
todo add "明天下午三点检查报告" --check-duplicate --dry-run
todo add "明天下午三点检查报告" --check-duplicate
```

修改已有任务时，可以把预览返回的 `before_version` 传给 `--expect-version`。如果期间有人改过任务，命令会拒绝用过期版本提交。删除、导入、批量变更、撤回和恢复需要确认。

### 批量录入与网络诊断（v1.2.0）

一次导入就能同时记录已完成和待办事项。[真实云端验收](docs/acceptance-v1.2.0.md)已验证单组 5 条混合导入。`complete` 使用 JSON 布尔值。先将以下示例保存为 `tasks.json`：

```json
[{"content":"检查投影","complete":true},{"content":"整理会议记录","complete":false}]
```

```bash
todo import tasks.json --check-duplicate --dry-run --json
```

核对任务、日期、分类和勾选状态。确认后，将预览返回的 `plan_id` 赋给 `PLAN_ID`。以下命令会写入云端：

```bash
todo import tasks.json --check-duplicate --plan-id "${PLAN_ID:?请先设置预览返回的计划 ID}" --yes --json
```

带计划 ID 的导入默认每组最多 5 条。同一组可能部分成功，失败时会停止发送下一组。**不要重跑整个文件**。先用 `todo pending` 找到原批次，再按[恢复指南](docs/auth-recovery.md)核对。原有不带计划 ID 的命令仍逐条提交。

`todo stats --network` 可离线查看本机请求量、缓存命中率、重试耗时及最近限流记录。`todo doctor` 会联网检查授权，并显示已知冷却时间。详见[命令参考](docs/commands.md#网络统计)。

### 让 Agent 调用

1. 用 `--json` 读取结果。搜索后保留完整的 `taskId`，不要从表格中猜测目标。
2. 使用 `--dry-run` 检查影响范围。预览不锁定任务，提交前仍须确认用户授权和当前版本。
3. 逐条检查 `results`。**退出码为 0 也可能仅表示已提交、尚未核验。** 遇到超时、状态未知或部分成功，先回读，禁止整批重发。

详见 [Agent 调用指南](docs/agent-guide.md)，包含单条写入、批量失败和恢复示例。修改代码的 Agent 请读 [AGENTS.md](AGENTS.md)。

## 备份与隐私

- `todo backup` 将当前账号的完整任务快照保存在本机。先用 `todo backup --dry-run` 看数量。恢复前用 `diff` 比较差异，`revert` 则用于撤回单条已核验操作。`undo` 仅取消完成。
- 恢复只覆盖支持的任务字段。已删除任务需要用新 ID 重建；备份不包含附件文件、分类定义或完整重复规则。详见[恢复说明](docs/commands.md#历史与恢复)。
- `~/.cache/todo-cli/` 保存缓存，`~/.local/share/todo-cli/` 保存操作历史、批次日志和备份。文件含明文日程，历史、批次和备份不会自动过期。不要将这些目录、凭证、完整请求 URL 或生产 JSON 放入仓库或问题报告。
- `export-creds` 文本模式会输出明文凭证，钥匙串模式禁止此操作。日常诊断用 `doctor`，不要让 Agent 收集令牌。

## 开发与验证

```bash
python3 -m unittest discover -s tests -v
```

测试使用虚构任务、临时目录和模拟 HTTP，不需要真实账号。同步、版本核验和缓存策略见[架构说明](docs/architecture.md)。
