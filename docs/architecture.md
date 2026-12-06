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

**历史来源**：旧版补丁在应用的 `background.js` 写入本地凭证文件，并在 `main-todo-list-loaded` 事件中触发。原厂应用启动时不会刷新该文件。

**改造前 / 后差异**：
- 改造前：应用把 token 单独存 `localStorage.setItem('token', '<32-hex>')`，CLI 用 LevelDB 字节扫描读到
- 改造后：应用把 token 进 `user` 对象（Chromium v8 wire format 编码，简单字节扫描读不到），但 `background.js` 注入的代码同时把 user 对象明文写到 `~/.todo-cli-creds.json` 供 CLI 读

**Why 选择 creds_file 而不是继续解 LevelDB**：v8 wire format 解码复杂且格式可能再变；明文 JSON 文件稳定、跨版本兼容、CLI 改造极小。

**改造文件**：脚本优先识别 `/Applications/Todo清单.app/Contents/Resources/app.asar`，并兼容旧版 `app-arm64.asar`。原 asar 备份在 `~/.cache/todo-cli/<asar 文件名>.bak.<ts>`。注入的代码在 `background.js` 两处：
1. `qe()` 函数内 `return e&&e.userId}catch` 之前——任何 qe() 调用都触发写文件
2. `ipcMain.on("main-todo-list-loaded", ...)` 回调早期——保证应用启动必经

**补丁检查**：`python3 scripts/patch-asar.py --check` 只读检查归档中的补丁标记。退出码 0 表示已改造，2 表示无当前补丁或只含旧版补丁。

### 3. LevelDB 模式（legacy fallback）

从应用 Chromium LocalStorage LevelDB 解析。**对当前改造后的应用版本失效**（token 进了 user 对象，编码改变）。保留代码用于兼容未来 asar 回滚。

- 路径：`~/Library/Application Support/todo-list/Local Storage/leveldb/*.log`
- 编码：UTF-16 LE + 1 字节 type 前缀，UTF-16 字符**从奇数偏移开始**
- 策略：raw bytes 上找 `'"token":"'.encode('utf-16-le')`，按奇偶对齐 decode 窗口，括号配对补成 JSON 对象

### 子命令：`todo doctor` 与 `todo export-creds`

`todo doctor` 显示应用版本、凭证来源及文件更新时间，并通过只读接口验证云端鉴权。`todo export-creds` 打印当前凭证的 shell `export TODO_CLI_*=...` 语句，便于部署到 VPS。

### 应用更新后的凭证检查

应用更新会带回原厂归档。已有凭证的有效性以 `todo doctor` 为准。macOS 4.1.0 和 4.1.1 均含原生依赖和归档完整性信息。当前补丁的重打包会丢失解包标记，替换归档还会破坏原厂签名。对这两个版本暂停使用脚本的写入模式。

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
- ack 成功后全量拉取稳定快照，按本次修改字段核验远端状态。新增时也核验显式填写的描述、重要程度和子任务。
- ack 成功但缓存刷新失败时，命令仍报告“云端已提交”，同时使旧缓存失效并输出警告
- 写请求响应丢失、截断或无法解码时先查询远端；目标状态已经出现则视为成功，否则报告“结果未知”，不盲目重试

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
