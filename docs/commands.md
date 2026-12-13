# todo-cli 命令参考

[快速开始](../README.md) · [Agent 调用协议](agent-guide.md) · [版本变更](../CHANGELOG.md)

下面的短码、分类和文件名均为示例。命令中的 `--dry-run` 表示仅预览；去掉它就可能改动云端。`todo --help` 列出全部命令，`todo update --help` 等可查看参数。

```bash
todo --version
todo parse "下周一上午九点开会" --json
```

## 授权与恢复

```bash
todo auth status --json
todo auth verify --json
todo auth events --limit 5
todo auth configure --source env --dry-run
todo auth recover --dry-run
todo auth offline --enable --dry-run
todo week --offline --json
todo pending --json
todo pending inspect "$BATCH_ID" --json
todo pending resume "$BATCH_ID" --dry-run --json
```

[授权与批次恢复指南](auth-recovery.md)涵盖所有配置选项、通知、授权失败判断和恢复步骤。离线读取日程须先授权并保存快照。

## 网络统计

`todo stats --network [--json]` 只读本机统计，不读取凭证，不要求离线授权。`todo doctor --json` 会联网，并在 `network` 中包含本次检查。统计从安装此版本起累计，范围是本机当前系统用户，多个 Todo 账号共用，不反映服务端总配额。

- `requests` 和 `by_endpoint` 统计实际请求次数，含重试。`request_ms` 是请求耗时，`waits` 和 `wait_ms` 是重试等待次数和实际等待毫秒数。
- `cache.tasks`、`cache.categories` 分别报告命中和未命中次数。`hit_rate` 为 0～1，无样本为 `null`。主动刷新不计入命中率。
- `rate_limited` 是累计限流次数。`events` 最多保留 20 条，只含时间戳、接口简称和建议等待秒数。`cooldown_remaining` 是已知剩余秒数，0 不保证服务端已解除限制。
- 记录保存在私有状态目录的 `network.json` 中，不记录账号、凭证、任务内容或请求 URL。预览和离线查询不写统计。`error.code=rate_limited` 时查看 `error.retry_after`，未知为 `null`。此版本不会自动重发遇到 429 的请求。

## 查询与修改

### 查询
```bash
todo today                  # 今日任务（含今日已完成和逾期未完成）
todo today --strict         # 严格只看今天
todo today --pending --subtasks  # 只看待办，并展开子任务
todo overdue                # 拖延清单（按拖延天数倒序）
todo tomorrow               # 明天
todo week --next            # 下一个自然周，周一至周日
todo month                  # 本月
todo agenda --days 14       # 含今天的未来 14 天
todo list                   # 未完成，默认显示最新 50 条
todo list --from today --to +7 --cat 工作 --pending --sort due
todo list --no-date --difficulty 4
todo list --completed --has-reminder --month
todo list --all             # 含已完成
todo list --refresh         # 强制全量同步
todo list --limit 10
todo list --no-id           # 隐藏短 taskId 列
todo list --subtasks        # 列表中展开子任务内容
todo search "关键词"          # 搜标题、描述、子任务
todo search "关键词" --subtasks # 搜索结果中展开子任务内容
todo show ORG1BT            # 看完整字段
todo cats                   # 列分类
todo inbox                  # 收件箱：未分类无日期的任务
todo whoami                 # 本机账号及来源：env / creds_file / keychain / LevelDB
todo doctor                 # 检查应用版本、凭证来源与云端鉴权
todo export-creds --json    # JSON 不含令牌；钥匙串模式禁止明文导出
```

`--from` 和 `--to` 都包含当天。`--sort` 支持 `due`、`created`、`updated` 和 `difficulty`。`list`、`overdue`、`inbox` 默认最多 50 条，`search` 默认 20 条。`--limit 0` 不截断。

### 录入（add）
```bash
# 自然语言（推荐）—— 自动从内容里抽时间词
todo add "明早把方案发给老板" --dry-run
todo add "今晚 9:30 复盘本周" --dry-run
todo add "下周三下午写晋升材料" --dry-run
todo add "23:50 提交日报" --dry-run

# 显式参数（自然语言识别错时用）
todo add "团队周会" --due tomorrow --remind 14:00 --cat 工作 --dry-run
todo add "核对项目材料" --due 2027-05-15 --remind "2027-05-15 09:30" --describe "..." --dry-run
todo add "买牛奶" --no-parse --dry-run  # 把内容当字面量，不做时间提取
```

`todo add "整理资料" --complete --dry-run` 预览直接创建已完成任务。提交后会检查完成状态，不会自动补发 `done`。

add 常用选项：`--complete` / `--plan-id` / `--bind-account` / `--describe` / `--due` / `--remind` / `--cat` / `--difficulty 0-5` / `--sublist` / `--no-parse` / `--check-duplicate` / `--dry-run`

### 状态变更（done / undo）

`undo` 仅取消完成。要撤回上一次修改，使用 `revert` 和本机操作 ID。

```bash
todo done ORG1BT --dry-run  # taskId 可传 6 位短码（list 输出最左列）
todo undo ORG1BT --dry-run
```

### 修改（update，任意字段组合）
```bash
todo update ORG1BT --content "新标题" --dry-run
todo update ORG1BT --due +3 --remind 09:00 --dry-run
todo update ORG1BT --cat 学习 --dry-run
todo update ORG1BT --clear-due --clear-remind --clear-cat --dry-run  # 移回收件箱
todo update ORG1BT --difficulty 4 --dry-run
todo update ORG1BT --due tomorrow --shift-reminder --dry-run
todo update ORG1BT --clear-remind --dry-run  # 取消提醒
```

`update --due +3` 从今天算起，`postpone --days 3` 从任务的原日期算起。

任务已有提醒时，改日期须说明如何处理提醒：`--shift-reminder` 按本地日历平移，`--keep-reminder` 保留原时刻，也可以指定 `--remind` 或 `--clear-remind`。设置和清除同一字段不能同时使用。

### 批量与延期

```bash
todo done ORG1BT ABCdef --dry-run
todo undo ORG1BT ABCdef --dry-run
todo postpone ORG1BT +1 --dry-run
todo postpone ORG1BT ABCdef --days 3 --dry-run
todo postpone --overdue --to tomorrow --dry-run
todo import tasks.json --check-duplicate --dry-run
```

`+N` 和 `--days N` 从各自原计划日期起算，无日期才从今天算。要把积压任务统一移到明天，请用 `--to tomorrow`。延期会同步平移提醒。`--check-duplicate` 检查同批次和云端同名同日的待办。新增已完成记录时还会检查已完成任务。查重无法消除其他设备同时新增的风险。

批量命令先检查整批输入。导入、批量提交、删除、撤回和恢复需要确认。只有在确认范围后才传入 `--yes`。

- `--dry-run --json` 返回 `plan_id` 时，提交可加 `--plan-id "$PLAN_ID"`。CLI 会校验账号、服务地址、目标顺序、已有任务版本、指定分类的 ID 与名称、变更内容和分组参数。摘要覆盖的内容或范围变化会拒绝提交。它不锁定日程，也不能防止重复提交新增计划。
- 无分类且不查重时，`add`、`import` 默认支持免凭证预览，不返回计划 ID。加 `--bind-account` 可加载当前账号生成计划 ID。已有任务缺失版本时不要绕过校验。
- 使用计划 ID 时，`import`、`done`、`undo`、`postpone` 默认每组最多 5 条。指定 `--batch-size`（1～5）时，预览与提交须一致，即使设为 1，提交也必须带 `--plan-id`。每组共享提交和回读，按完整 ID 判定各条结果，组内不保证原子性。未变更项不占名额。导入时，下一组涉及的分类若已改名或删除，CLI 会在发送前停止。
- 不传计划 ID 的旧流程、删除和中断恢复仍逐条提交。出现失败、结果未知或核验异常时停止下一组，已提交项不会自动回滚。用 `pending` 核对原批次。

`import` 接收 UTF-8 JSON 数组。文件名 `-` 表示标准输入。每项可以是标题，也可以是含 `content` 的对象。可选字段为 `due`、`remind`、`cat`、`describe`、`sublist`（字符串）、`difficulty`（0～5 的整数）、`complete` 和 `no_parse`（布尔值，默认 `false`）。不接受服务端 ID 或原始同步字段。

```json
[{"content":"检查投影","complete":true}, "明早买早餐", {"content":"周会", "due":"next-monday", "remind":"14:00", "cat":"工作", "difficulty":4}]
```

### 子任务

```bash
todo sub list ORG1BT --json
todo sub add ORG1BT "准备材料" --dry-run
todo sub done ORG1BT 1 --dry-run
todo sub undo ORG1BT 1 --dry-run
todo sub rename ORG1BT 1 "准备评审材料" --dry-run
todo sub move ORG1BT 1 2 --dry-run
todo sub rm ORG1BT 1 --dry-run
```

编号从 1 开始。勾选子任务不会自动完成父任务。原始清单格式无法安全识别时拒绝修改。

### 软删除（rm）
```bash
todo rm ORG1BT --dry-run                # 预览单条删除
todo rm ORG1BT ABCdef --dry-run          # 预览批量删除
```

### 回顾（review）
```bash
todo review                              # 本周（完成 / 新增 / 完成率 / 拖延 / 长期挂着）
todo review --month                      # 改成本月
todo review --long-limit 20              # 「挂太久了」最多列 20 条
```

新增任务完成率只统计本期新增的任务，其中已完成数除以新增数。另列的本期完成总数优先取 `completeTime`，缺失时按同步或更新时间估算。

## 历史与恢复

```bash
todo history --limit 10
todo history ORG1BT --json
todo backup --dry-run
todo backup list            # 列出已保存的本地备份
todo diff "$BACKUP_ID" --json
todo restore "$BACKUP_ID" --task ORG1BT --expect-version 42 --dry-run
todo revert "$OPERATION_ID" --dry-run
```

- `~/.local/share/todo-cli/` 下的历史和备份按账号与服务地址隔离，目录 `0700`，文件 `0600`。历史和备份包含明文任务，仅保存在本机，不会自动清理。请保护该目录。
- 每次提交前先记一条未核验历史，回读后更新同一条。失败或中断也可能留下未核验记录。`revert` 只允许撤回已核验且版本、内容仍匹配的操作。
- 真实执行 `todo backup` 会在本机保存完整任务快照。`$BACKUP_ID` 来自 `todo backup list`，`$OPERATION_ID` 来自 `todo history`。`diff` 对比标题、描述、日期、提醒、分类 ID、重要程度、子任务和完成状态。`restore` 只恢复这些字段，不重建分类、附件或重复规则，不删除新增任务。
- 已有任务发生变化时，整批恢复会停止。先看 `diff`，再用 `--task` 和 `--expect-version` 指定要恢复的任务及其**当前云端版本**。缺失任务会以新 ID 重建；同名同日任务会阻止重建。撤回新增会软删除，撤回删除会创建副本。

## 时区

日期和提醒的解析、显示与筛选默认使用系统本地时区及其夏令时规则。VPS 可以用 IANA 时区名显式配置：

```bash
TODO_CLI_TZ=Asia/Shanghai todo today
```

---

## 时间格式

`add` 的内容里出现这些词会被自动识别（除非用 `--no-parse` 关闭）：

| 类别 | 支持词 |
|------|-------|
| 日期 | `今天 / 今晚 / 今夜 / 今晨` `明天 / 明晚 / 明早` `后天 / 大后天` `周一 ~ 周日 / 下周一 ~ 下周日` |
| 时段 | `上午 / 早上 / 早` `下午 / 傍晚` `晚上 / 夜里` `中午` |
| 时刻 | `9 点` `9:30` `9 点半` `21:30` |

支持中文数字时刻、`半小时后`、`30 分钟后`、`本周一`、`下下周五` 等。裸写「周三」指严格下一次周三；「本周三」和「下周三」按自然周计算。自动提取针对单个时间意图，复杂标题先用 `todo parse` 检查。

指定 `--due` 或 `--remind` 时，标题会完整保留，不再自动解析：

| 字段 | 接受 |
|------|------|
| `--due` | `today` `tomorrow` `+3` `-1` `2026-05-07` `05-07`（不带年默认今年，过期则明年） |
| `--remind` | `HH:MM`（默认今天，已过则明天；若同时给 `--due` 则使用该计划日）<br>`YYYY-MM-DD HH:MM`（绝对时间） |

---

## taskId 解析顺序

`todo done / undo / update / rm / show <query>` 的 `<query>` 按以下优先级匹配：

1. 完整 taskId（`tid_…_…`）
2. 六位短码精确匹配，区分大小写
3. 标题精确匹配
4. 标题关键词唯一匹配；多条命中则列出候选，不执行写入

不按任意 ID 片段查找。`tid_` 开头的查询或命中已删除任务的 ID、短码不会回退到标题。空查询和歧义目标会被拒绝。批量删除和跳过确认的删除只接受完整 ID 或短码。
