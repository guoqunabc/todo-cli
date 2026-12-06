# todo-cli

终端里管理 Todo清单（杭州乾夕科技 `com.eve.todolist`）日程的小工具。
直连云 API，应用是否在跑都行，变更自动同步到所有设备（Mac / iOS / Web）。

```
$ todo today
⏳ 拖延中（2 条）
nyY9eu  · 2026-05-01  [学习]  完成课程练习
...

📅 今天
dva7DR  · 2026-05-06  整理项目方案
fv5zwv  ✔ 2026-05-06  回复客户邮件
6DtXJi  ✔ 2026-05-06  [2/2]  准备周会材料

— 今天 1 待办 / 2 完成；拖延 2 条 —
```

---

## 安装 / 调用方式

**命令行**：`todo` 命令在 `~/.local/bin/todo`，指向本仓库的 `todo.py`。链接坏了重建：
```bash
ln -sf ~/Projects/todo-cli/todo.py ~/.local/bin/todo
```

`todo.py` 只保留兼容入口，内部实现位于 `todo_cli/`：

- `credentials.py`：凭证来源、校验与来源标记
- `client.py`：HTTP 协议、读请求重试和写请求不确定结果
- `cache.py`：账号隔离、`0600` 权限和原子快照
- `domain.py`：日期解析、任务规则、一致性同步与写后核验
- `cli.py`：命令参数、用户输出和退出码

**对话**：装了 Skill `~/.agents/skills/todo-cli/` 之后，在支持这套 agent skills 的工具里直接说自然语言就行：
- 「今天有什么」「拖延任务」「本周回顾」
- 「明晚 9:30 提醒我复盘」「把报告那条标记完成」「删掉旧项目那条」

---

## 命令清单

### 看
```bash
todo today                  # 今日待办（默认含拖延，会单独列出「⏳ 拖延中」段）
todo today --strict         # 严格只看今天
todo today --subtasks       # 今日待办，并展开子任务内容
todo overdue                # 拖延清单（按拖延天数倒序）
todo list                   # 所有未完成（按 createTime 倒序，最新在顶）
todo list --all             # 含已完成
todo list --refresh         # 强制全量同步
todo list --limit 10
todo list --no-id           # 隐藏短 taskId 列
todo list --subtasks        # 列表中展开子任务内容
todo search <关键词>          # 搜内容/描述
todo search <关键词> --subtasks # 搜索结果中展开子任务内容
todo show <taskId>          # 看完整字段
todo cats                   # 列分类
todo inbox                  # 收件箱：未分类无日期的任务
todo whoami                 # 当前账号（含来源标识：env / creds_file / LevelDB）
todo export-creds           # 导出凭证为 shell export 语句（跨机部署用）
```

### 录入（add）
```bash
# 自然语言（推荐）—— 自动从内容里抽时间词
todo add "明早把方案发给老板"
todo add "今晚 9:30 复盘本周"
todo add "下周三下午写晋升材料"
todo add "23:50 提交日报"

# 显式参数（自然语言识别错时用）
todo add "团队周会" --due tomorrow --remind 14:00 --cat 工作
todo add "项目材料对齐" --due 2026-05-15 --remind "2026-05-15 09:30" --describe "..."
todo add "买牛奶" --no-parse              # 把内容当字面量，不做时间提取
```

完整 add 选项：`--describe` / `--due` / `--remind` / `--cat` / `--difficulty 0-5` / `--sublist` / `--no-parse`

### 状态变更（done / undo）
```bash
todo done ORG1BT       # taskId 可传 6 位短码（list 输出最左列）
todo undo ORG1BT
```

### 修改（update，任意字段组合）
```bash
todo update ORG1BT --content "新标题"
todo update ORG1BT --due +3 --remind 09:00
todo update ORG1BT --cat 学习
todo update ORG1BT --clear-due           # 移回收件箱
todo update ORG1BT --clear-remind        # 取消提醒
```

### 软删除（rm）
```bash
todo rm ORG1BT                           # 默认带 y/N 确认
todo rm ORG1BT --force                   # 跳过确认
```

### 回顾（review）
```bash
todo review                              # 本周（完成 / 新增 / 完成率 / 拖延 / 长期挂着）
todo review --month                      # 改成本月
todo review --long-limit 20              # 「挂太久了」最多列 20 条
```

---

## 列表显示元素

```
6DtXJi  ✔ 2026-05-06  [工作]  [2/4]  内容  ⏰ 09:30
└短ID──┴状态┴日期──────┴分类──┴子任务进度┴内容┴提醒
```

| 列 | 含义 |
|----|------|
| 短 ID | 6 位 base62，对齐 taskId 中段，方便手动复制 |
| 状态 | `·` 未完成 / `✔` 已完成 |
| 日期 | `YYYY-MM-DD` 计划日期（todoTime） |
| `[分类]` | 按 `todo cats` 中的分类名显示，无则不显示 |
| `[done/total]` | 子任务进度（如有） |
| 内容 | taskContent |
| `⏰ 时间` | 提醒时刻（如有） |

常用查看命令支持 `--subtasks` 展开子任务内容：`today` / `list` / `overdue` / `search` / `inbox`。
展开后的子任务格式为 `- [ ] 未完成` / `- [x] 已完成`。

---

## 时间格式

`add` 的内容里出现这些词会被自动识别（除非用 `--no-parse` 关闭）：

| 类别 | 支持词 |
|------|-------|
| 日期 | `今天 / 今晚 / 今夜 / 今晨` `明天 / 明晚 / 明早` `后天 / 大后天` `周一 ~ 周日 / 下周一 ~ 下周日` |
| 时段 | `上午 / 早上 / 早` `下午 / 傍晚` `晚上 / 夜里` `中午` |
| 时刻 | `9 点` `9:30` `9 点半` `21:30` |

显式参数（优先级高于自然语言）：

| 字段 | 接受 |
|------|------|
| `--due` | `today` `tomorrow` `+3` `-1` `2026-05-07` `05-07`（不带年默认今年，过期则明年） |
| `--remind` | `HH:MM`（默认今天，已过则明天；若同时给 `--due` 则附在 due 当天）<br>`YYYY-MM-DD HH:MM`（绝对时间） |

---

## taskId 解析顺序

`todo done / undo / update / rm / show <query>` 的 `<query>` 按以下优先级匹配：

1. 完整 taskId（`tid_…_…`）
2. taskId 后缀或包含子串（最常用：直接复制屏幕上 6 位短码）
3. 任务内容关键词（必须唯一命中，多匹配时会列出候选）

---

## 凭证

三种来源，优先级 **env > creds_file > LevelDB**：

- **本地 Mac**：默认无 env，读 `~/.todo-cli-creds.json`——该文件由 Todo清单 应用启动时自动写入（应用代码已改造，每次 `main-todo-list-loaded` 事件触发时同步一份明文 JSON 含 `userId/token/userName`）。文件 `mode 600`，仅当前用户可读。
- **VPS / 远程机**：设 `TODO_CLI_TOKEN` + `TODO_CLI_USER_ID`（可选 `TODO_CLI_USER_NAME`），CLI 就走 env 模式，不读其他来源。两个 env 只设一个会 fail-fast 报错（防止账号串）。
- **LevelDB**：legacy fallback。应用改造前的旧版本会把 token 单独存 `localStorage.setItem('token', ...)`，改造后 token 进 `user` 对象（Chromium v8 wire format 编码，简单字节扫描读不到），所以这条路对当前应用版本失效——但保留代码以兼容未来回滚。

`todo whoami` 输出里会显示当前来源（`env` / `creds_file` / `LevelDB`）。

## 应用改造（让 creds_file 自动落盘）

`~/.todo-cli-creds.json` 由 Todo清单 应用启动时写入——前提是应用的 asar 资源包已经被改造过。本仓自带改造脚本，会优先识别新版 `app.asar`，并兼容旧版 `app-arm64.asar`：

```bash
# 检查应用是否已改造（只读，应用是否在跑都可查）
python3 scripts/patch-asar.py --check
# exit 0 = 已改造 / exit 2 = 未改造

# 执行改造（应用必须先完全退出）
python3 scripts/patch-asar.py
# 备份会自动放到 ~/.cache/todo-cli/<asar 文件名>.bak.<ts>

# 改造完启动应用，主窗口加载后 ~/.todo-cli-creds.json 自动生成
todo whoami  # 应显示 (来源: creds_file ...)
```

**什么时候需要重新跑改造**：
- 首次部署
- 用户在 Todo清单 应用里按了"检查更新"——新版 asar 覆盖了改造
- 应用重装

脚本幂等——已改造的 asar 不会重复打包。

## 跨机使用（VPS / 远程机）

```bash
# 1. 在本地 Mac 上抓凭证（要求 Todo清单 应用已登录）
todo export-creds > ~/.todo-cli.env

# 2. 把凭证推到 VPS（仅文本，无二进制；权限 600）
scp ~/.todo-cli.env vps:~/.todo-cli.env
ssh vps "chmod 600 ~/.todo-cli.env"

# 3. 在 VPS 上把 todo-cli 拉过去
ssh vps "git clone <repo> ~/todo-cli && ln -sf ~/todo-cli/todo.py ~/.local/bin/todo"

# 4. 在 VPS 上跑（每次先 source 凭证；或加进 ~/.bashrc）
ssh vps 'source ~/.todo-cli.env && todo today'
```

**token 失效后**：回到 Mac 上重新登录 Todo清单，再运行 `todo export-creds > ~/.todo-cli.env` 并重新传到远程机器。

## 缓存

`~/.cache/todo-cli/snapshot.json` — 任务快照，权限固定为 `0600`，通过同目录临时文件原子替换。

缓存同时绑定 `userId`、token 指纹、API 地址和服务端版本，切换账号或 token 后不会误用旧账号任务。旧格式缓存会自动视为失效，并在下次同步时升级。

全量同步会比较拉取前后的服务端版本。只有两个版本相同，才会保存快照；同步期间若其他设备持续写入，CLI 会重试，仍不稳定时明确报错，不会把旧列表标成最新版本。

写操作收到服务端确认后，会拉取稳定快照核验目标字段。缓存刷新失败时，CLI 会明确区分“云端已提交”和“本地状态尚未核验”。写请求响应丢失时不会直接重放，而是先查询远端状态，避免重复新增。

## 测试

```bash
cd ~/Projects/todo-cli
python3 -m unittest discover -s tests -v
```

当前 57 个用例覆盖中文时间解析、子任务、asar 注入、凭证 fail-fast、账号缓存隔离、原子写入、同步版本竞态、HTTP 重试策略、畸形写响应核验、写后状态核验和删除语义。测试只使用标准库 `unittest`。

设计原则、API 通道和字段语义详见 [docs/architecture.md](docs/architecture.md)。

## 免责声明与安全

本项目是非官方工具，与 Todo清单及其开发者无关联，仅用于管理用户本人有权访问的账号数据。第三方应用升级后，云 API、字段语义或 asar 注入点可能失效。

不要提交 token、`.env`、`~/.todo-cli-creds.json`、任务快照、应用 asar 或备份文件。仓库已通过 `.gitignore` 排除这些常见敏感文件，但提交前仍应自行检查。
