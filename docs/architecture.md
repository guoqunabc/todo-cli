# todo-cli — Todo清单 命令行控制器

绕开 GUI，直接通过云 API 读写 Todo清单（杭州乾夕科技 `com.eve.todolist`）的日程数据。

## 项目目的

让用户在终端里管理日程：列出、搜索、查看、新增、标记完成、修改、删除。
所有变更通过云 API 提交，会自动同步到所有客户端（Mac / iOS / Web）。
应用是否在跑都不影响。

## API 通道（已逆向）

- Base: `https://www.evestudio.cn`
- 鉴权：query string `?userId=&token=&versionCode=311002&tdChannelCode=Mac&packageName=com.eve.todolist&appName=Todo清单`
- 标准信封：`{ret: bool, code: int, msg: str, data: any}`，`ret=false && code=100` 表示登出
- 关键端点：
  - `POST /todoList/getCurrentVersion` → `{maxVersion}`，全局乐观锁版本号
  - `POST /todoList/syncGetData?syncNum=N&isFirst=true` → 全量拉任务（CLI 实际用法；`isFirst=false` 的增量模式已废弃，见下文）
  - `POST /todoList/syncPushData` → body `tasksJson=<JSON.stringify([task,...])>`，推送变更（写路径）
  - `POST /todoList/getCategoryList` → 分类列表

## 凭证来源

三种来源，`load_credentials()` 按 **env > creds_file > LevelDB** 顺次尝试，并返回带 `source` 的 `Credentials` 对象：

```python
def load_credentials():
    env_credentials = _load_from_env()
    if env_credentials:
        return env_credentials
    file_credentials = _load_from_creds_file()
    if file_credentials:
        return file_credentials
    return _load_from_leveldb()
```

`creds_file` 只有在文件不存在时才允许回退 LevelDB。文件已经存在但 JSON 损坏、字段非法、权限宽于 `0600` 或是符号链接时直接报错，防止静默切换到旧账号。

### 1. env 模式（VPS / 远程机）

读 `TODO_CLI_TOKEN` + `TODO_CLI_USER_ID`（可选 `TODO_CLI_USER_NAME`）。**两个只设一个 fail-fast**——防止账号串。

### 2. creds_file 模式（本地 Mac · 当前默认）

读 `~/.todo-cli-creds.json`（`mode 600`），格式：
```json
{"userId": 1234567, "token": "...", "userName": "..."}
```

**来源**：应用 `background.js` 的 `qe()` 函数（main 进程，读 renderer LocalStorage 的 user 对象）尾部被注入了 `fs.writeFileSync` 调用；`main-todo-list-loaded` ipc 事件回调里也插入了一次 `qe()` 触发——应用启动 / 主页加载完成时必定写一次。

**改造前 / 后差异**：
- 改造前：应用把 token 单独存 `localStorage.setItem('token', '<32-hex>')`，CLI 用 LevelDB 字节扫描读到
- 改造后：应用把 token 进 `user` 对象（Chromium v8 wire format 编码，简单字节扫描读不到），但 `background.js` 注入的代码同时把 user 对象明文写到 `~/.todo-cli-creds.json` 供 CLI 读

**Why 选择 creds_file 而不是继续解 LevelDB**：v8 wire format 解码复杂且格式可能再变；明文 JSON 文件稳定、跨版本兼容、CLI 改造极小。

**改造文件**：脚本优先识别 `/Applications/Todo清单.app/Contents/Resources/app.asar`，并兼容旧版 `app-arm64.asar`。原 asar 备份在 `~/.cache/todo-cli/<asar 文件名>.bak.<ts>`。注入的代码在 `background.js` 两处：
1. `qe()` 函数内 `return e&&e.userId}catch` 之前——任何 qe() 调用都触发写文件
2. `ipcMain.on("main-todo-list-loaded", ...)` 回调早期——保证应用启动必经

**改造脚本**：`scripts/patch-asar.py`（幂等，应用更新后重跑即恢复）。常用：
- `python3 scripts/patch-asar.py --check`：纯只读检查（应用在跑也可查），exit 0 = 已改造 / 2 = 未改造
- `python3 scripts/patch-asar.py`：执行改造（要求应用先完全退出），自动备份原 asar

### 3. LevelDB 模式（legacy fallback）

从应用 Chromium LocalStorage LevelDB 解析。**对当前改造后的应用版本失效**（token 进了 user 对象，编码改变）。保留代码用于兼容未来 asar 回滚。

- 路径：`~/Library/Application Support/todo-list/Local Storage/leveldb/*.log`
- 编码：UTF-16 LE + 1 字节 type 前缀，UTF-16 字符**从奇数偏移开始**
- 策略：raw bytes 上找 `'"token":"'.encode('utf-16-le')`，按奇偶对齐 decode 窗口，括号配对补成 JSON 对象

### 子命令：`todo export-creds`

打印当前凭证为 shell `export TODO_CLI_*=...` 语句，便于推到 VPS（`todo export-creds > ~/.todo-cli.env` 再 scp）。

### token 失效处理

token 失效后，重新登录 Todo清单并再次导出凭证。不要把凭证文件、环境变量文件或调试探针提交到版本库。

### ⚠️ 应用更新的脆弱点

应用更新后，新版 asar 会覆盖改造，creds_file 不再写入——CLI 本地路径立即断（env 路径不受影响，远程机器仍能跑）。补救：

```bash
# 完全退出应用后
python3 scripts/patch-asar.py
# 启动应用，验证 ~/.todo-cli-creds.json 重新出现
```

如果上游应用更新改了 background.js 的关键 anchor 字符串（`return e&&e.userId}catch...` 或 `console.log("🎯 收到渲染进程通知...")`），脚本会报"anchor 出现 N 次（应为 1）"——需要重新分析 background.js 找新的注入点，更新 `scripts/patch-asar.py` 里的 `ANCHOR_1` / `ANCHOR_2` 常量。

## 数据库（仅供参考，正常不直接读写）

- 路径：`~/Library/Application Support/todo-list/task.db`
- 本地数据库使用 SQLCipher；CLI 不直接读取或修改该数据库
- 主表 `table_task`，字段：
  - `taskId TEXT PRIMARY KEY` — 格式 `tid_<userId><6位base62>_<毫秒时间戳>`
  - `taskContent`, `taskDescribe` — 标题、描述
  - `status` — `sync`（已同步）/ `add`（待上传）
  - `complete` — 0/1
  - `todoTime` — 计划日期（毫秒，0 点）
  - `reminderTime` — 提醒时间（毫秒）
  - `taskSort` — 排序权重
  - `delete` — 软删除
  - `version` — 单调递增，与 `getCurrentVersion.maxVersion` 共享同一计数器
  - `standbyStr2` — 子任务清单，格式 `- [x]a[end] -- [ ]b`

## 写路径核心规则（已验证）

**所有写都走 `syncPushData`，不直接写 SQLite**——服务端是事实来源，应用下次同步会自动拉到改动；UI 不会被破坏。

按操作类型，关键字段如下（**status 三态对了，服务端才会按正确语义处理**）：

| 操作 | `status` | `delete` | `deleting` | 说明 |
|------|---------|---------|----------|------|
| 新增 | `"add"` | `false` | – | `version=0`，taskId 自生成 |
| 修改 | `"update"` | `false` | – | bump `updateTime` |
| 完成 / 取消 | `"update"` | `false` | – | 切 `complete` |
| 软删 | `"delete"` | `true` | **`true`** | 缺 `deleting` 服务端不会翻 delete |

★ **`deleting: true` 是软删的关键**——前端 mutation 同时设 `status="delete"`、`delete=true`、`deleting=true`，但只有最后这个字段决定服务端真正翻 delete 标志位。把 status="add"+delete=true 推过去，服务器只会 bump version，delete 不变。

### taskId 生成

```python
alphabet = ascii_letters + digits  # 62 chars
rand6 = "".join(random.choice(alphabet) for _ in range(6))
tid = f"tid_{userId}{rand6}_{int(time.time() * 1000)}"
```

### syncPushData 调用

```
POST https://www.evestudio.cn/todoList/syncPushData?<auth query>
Content-Type: application/x-www-form-urlencoded

tasksJson=<JSON.stringify([task,...])>
```

返回 `{list: [{taskId, version, succeed}]}`，**只 ack 不回完整对象**。
读最新状态需要再调一次 `syncGetData`（snapshot_full）。

### 缓存

- `~/.cache/todo-cli/snapshot.json` — schema v2 任务快照，权限 `0600`，同目录临时文件写完后原子替换
- 缓存身份包含 `userId`、token SHA-256 短指纹、API base 和服务端版本；任一不符都视为 miss
- `snapshot_fetch()`: 读时调 `getCurrentVersion`，身份和版本全部一致才使用缓存
- `snapshot_full()`: 比较任务拉取前后的版本，只有版本稳定才保存；版本变化时最多重试三轮

**早期增量+合并方案被废弃**——服务端 `syncGetData` 增量模式对软删任务返回 `delete=false`，导致旧缓存里的"幽灵任务"不被清除。直接全量是最稳的。

### 写入结果与核验

- 读请求遇到网络错误或 5xx 可指数退避重试；`syncPushData` 不自动重放
- 服务端 ack 必须唯一匹配目标 `taskId` 且 `succeed=true`
- ack 成功后全量拉取稳定快照，按本次修改字段核验远端状态
- ack 成功但缓存刷新失败时，命令仍报告“云端已提交”，同时使旧缓存失效并输出警告
- 写请求响应丢失时先查询远端；目标状态已经出现则视为成功，否则报告“结果未知”，不盲目重试

### 已知不规则点

- `createTime` 推上去会被服务端用自己的时间覆盖（容差 ms 级，通常无害）
- 服务端对 `delete: 1` (int) 当 false；只认 `deleting: true` (bool)
- `--difficulty` 字段名 `snowAssess`（雪花评估？应用 GUI 上叫"重要程度"）

## 代码结构

- `todo.py`：保留 shebang 和历史导入路径的兼容入口
- `todo_cli/credentials.py`：凭证
- `todo_cli/client.py`：云 API transport 与协议校验
- `todo_cli/cache.py`：快照缓存
- `todo_cli/domain.py`：任务规则和一致性服务
- `todo_cli/cli.py`：命令与输出
- `tests/`：标准库 unittest 回归

## 用法见 README.md
