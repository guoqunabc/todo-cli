# todo-cli — Todo清单 命令行控制器

绕开 GUI，直接通过云 API 读写 Todo清单（杭州乾夕科技 `com.eve.todolist`）的日程数据。

## 项目目的

让用户在终端里管理日程：列出、搜索、查看、新增、标记完成、修改、删除。
任务变更提交到云端，客户端独立同步。本地历史与备份不会上传。
应用是否在跑都不影响。

## API 通道（已逆向）

- Base: `https://www.evestudio.cn`
- 鉴权：query string `?userId=&token=&versionCode=311002&tdChannelCode=Mac&packageName=com.eve.todolist&appName=Todo清单`
- 标准信封：`{ret: bool, code: int, msg: str, data: any}`，`ret=false && code=100` 表示登出
- 关键端点：
  - `POST /todoList/getCurrentVersion` → `{maxVersion}`，全局同步版本号
  - `POST /todoList/syncGetData?syncNum=N&isFirst=true` → 全量拉任务（CLI 实际用法；`isFirst=false` 的增量模式已废弃，见下文）
  - `POST /todoList/syncPushData` → body `tasksJson=<JSON.stringify([task,...])>`，推送变更（写路径）
  - `POST /todoList/getCategoryList` → 分类列表

## 凭证与本地数据

`load_credentials()` 依次检查环境变量、权限受限的凭证文件和旧版兼容来源。只设置一个必需环境变量、文件损坏或权限过宽时，CLI 会停止，不会静默切换账号。新安装不能依赖旧版自动登录。配置和排错见 [README](../README.md)。

`doctor` 用版本接口验证云端鉴权，不会提交日程。凭证指纹仅用于区分缓存。禁止记录包含鉴权参数的请求 URL。CLI 不直接操作桌面应用数据库，也不要求修改应用归档。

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

### 计划与分组核验

普通写入预览不保存计划文件。`plan.py` 对已解析的内容、顺序、版本、账号、API 和风险选项生成摘要，排除新增时生成的 ID 和时间。提交时重新计算并比对。已有任务的预览读取完整快照，计划提交可复用通过云端版本检查的快照。删除和按逾期范围选择仍需完整读取。

`bulk.py` 只处理使用计划 ID 的非破坏性分组写入。每组先核对目标，再保存每条操作历史。分类变更可能不更新任务版本，后续导入组会独立核对目标分类的 ID 和名称。发送前一次性标记整组 `in_flight`。按 ID 匹配回执，回读前保存成功回执的最低版本。每组只读一次稳定快照，逐项核验。缺失、重复或畸形回执不能证明拒绝；须从更新版本和目标字段确认效果，否则保持未知。中断恢复沿用独立的预览和逐条提交，不重放原数组。

`network.py` 在 CLI 调用期间累计请求、重试等待、缓存和限流数据，结束时加锁合并到本机 `state/network.json`。事件只保留最近 20 条，接口名来自固定列表。网络统计不参与账号识别和写入决策。

### 缓存

- `~/.cache/todo-cli/snapshot.json` — schema v2 任务快照，权限 `0600`，同目录临时文件写完后原子替换
- 缓存身份包含 `userId`、token SHA-256 短指纹、API base 和服务端版本；任一不符都视为 miss
- `snapshot_fetch()`: 读时调 `getCurrentVersion`，身份和版本全部一致才使用缓存
- `snapshot_full()`: 比较任务拉取前后的版本，只有版本稳定才保存；版本变化时最多重试三轮

**早期增量+合并方案被废弃**——服务端 `syncGetData` 增量模式对软删任务返回 `delete=false`，导致旧缓存里的"幽灵任务"不被清除。直接全量是最稳的。

### 写入结果与核验

- 读请求遇到网络错误或 5xx 可指数退避重试；`syncPushData` 不自动重放
- 成功响应必须唯一匹配目标 `taskId`，`succeed` 是布尔值 `true`，且版本是非负整数
- ack 成功后全量拉取不低于确认版本的稳定快照，按本次修改字段核验远端状态。新增时也核验显式填写的描述、重要程度和子任务。
- ack 成功但缓存刷新失败时，命令仍报告“云端已提交”，同时使旧缓存失效并输出警告
- 写请求响应丢失、截断或无法解码时先查询远端；目标状态已经出现则视为成功，否则报告“结果未知”，不盲目重试

### 已知不规则点

- `createTime` 推上去会被服务端用自己的时间覆盖（容差 ms 级，通常无害）
- 服务端对 `delete: 1` (int) 当 false；只认 `deleting: true` (bool)
- `--difficulty` 对应 `snowAssess`，即应用中的「重要程度」。

## 授权和中断恢复

`auth.py` 管理显式来源、账号绑定和离线许可。`auth_events.py` 按账号与 API 记录最后一次联网结果。`keychain.py` 仅管理本工具创建的 macOS 项。`offline.py` 只读取匹配的私有快照，不持有网络客户端。

`state_store.py` 提供本机私有文件、校验和与进程锁。`batch_journal.py` 保存变更计划，发送前写入 `in_flight`。`pending.py` 重新拉取快照核对，仅在计划摘要匹配时提交 `ready` 项。校验和用于发现损坏，不防御同一系统用户恶意篡改。详见[授权与恢复](auth-recovery.md)。

## 单次操作的执行顺序

1. `cli.py` 为每次调用创建独立上下文。`queries.py` 负责筛选，`selection.py` 拒绝不明确的目标，`dates.py` 与 `task_ops.py` 处理时间和子任务。
2. `writes.py` 先用 `changes.py` 构造整批变更。预览在这里结束。真实提交会复查已有目标，`--expect-version` 可把单任务预览和提交关联起来。两次调用之间没有服务端锁。
3. `history.py` 在每条请求发出前记录未核验操作。`domain.py` 调用 `client.py` 提交并回读，随后更新同一条记录。写入结果不明时，不允许重发整批。
4. `recovery.py` 对比可恢复字段，拒绝覆盖版本不符的任务。已删除的任务只能以新 ID 重建。备份不会删除云端新增任务。

`cache.py` 还提供独立的分类缓存，有效期 300 秒。文本列表按需加载分类，未知分类可触发一次刷新。需要设置分类的写入会先核对云端分类。

具体状态和错误处理见 [Agent 调用协议](agent-guide.md)。
