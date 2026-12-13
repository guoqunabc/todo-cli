# todo-cli — Todo清单 命令行控制器

CLI 通过 Todo清单云端接口读写任务，不依赖桌面应用运行。其他客户端独立同步。操作历史、备份和网络统计保存在本机。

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

`auth.resolve()` 先检查本机绑定。已指定来源时只读该来源；自动模式才调用 `load_credentials()`。凭证指纹用于缓存隔离、离线许可和凭证变更识别。来源优先级和故障处理见[授权与恢复](auth-recovery.md)。

`doctor` 用版本接口验证授权，不写日程，可能更新本机绑定、授权观测及统计。不要记录凭证或完整请求地址，不要修改桌面应用归档。

## 写路径核心规则（已验证）

任务变更只通过 `syncPushData` 提交，不直接写客户端数据库。按操作设置以下字段：

| 操作 | `status` | `delete` | `deleting` | 说明 |
|------|---------|---------|----------|------|
| 新增 | `"add"` | `false` | – | `version=0`，taskId 自生成 |
| 修改 | `"update"` | `false` | – | bump `updateTime` |
| 完成 / 取消 | `"update"` | `false` | – | 切 `complete` |
| 软删 | `"delete"` | `true` | **`true`** | 缺 `deleting` 服务端不会翻 delete |

`gen_task_id()` 生成 `tid_<用户 ID><六位随机码>_<毫秒时间戳>`。`syncPushData` 返回逐项回执，不返回完整任务。按 `taskId` 匹配 `succeed` 和 `version`，不要依赖响应顺序。

### 计划与分组核验

`plan.py` 对已解析的任务、顺序、版本、分类、账号、API 和风险选项计算摘要。新增任务的生成 ID 和时间不参与摘要。普通预览不保存计划文件。带 `--plan-id` 提交时重新计算并比较；摘要不锁定服务器，也不能代替查重。

`writes.py` 构建计划并检查冲突。已有目标的预览读取完整快照。带计划 ID 的提交可复用通过版本检查的快照，删除和按逾期范围选择仍完整读取。`--expect-version` 只约束指定单条任务的原版本。

分组模式由 `bulk.py` 处理。发送前逐项记录历史，一次标记整组 `in_flight`。回读前记录成功回执的版本下限。每组共享稳定快照，按 ID 核验各项。组内可能部分成功，出现异常时停止下一组。适用命令和分组大小见[命令参考](commands.md#批量与延期)。

### 缓存

- `~/.cache/todo-cli/snapshot.json` — schema v2 任务快照，权限 `0600`，同目录临时文件写完后原子替换
- 缓存身份包含 `userId`、token SHA-256 短指纹、API base 和服务端版本；任一不符都视为 miss
- `snapshot_fetch()`: 读时调 `getCurrentVersion`，身份和版本全部一致才使用缓存
- `snapshot_full()`: 比较任务拉取前后的版本，只有版本稳定才保存；默认共尝试最多三轮（含首次）

旧增量模式曾把软删除任务返回为 `delete=false`，因此不再将增量与旧缓存合并。分类缓存在线有效期为 300 秒。离线读取允许使用已过期的分类缓存并发出警告。分类变更未必推进任务版本，写入前会在线解析指定分类，后续导入组还会复查分类 ID 和名称。

### 写入结果与核验

- 读请求遇到网络错误或 5xx 可退避重试。429 不自动重试，写请求不自动重放。
- 成功回执须唯一匹配目标，`succeed` 为 `true`，版本为非负整数。写后读取不低于确认版本的稳定快照，核验本次变更字段，包括新增时的完成状态。
- 已收到成功回执但回读失败时，报告已提交、待核验。若回读成功，仅本地缓存保存失败，则保留核验结论并警告，不主动清除旧缓存。
- 响应丢失或无法解析时只回读核对。没有可信的删除回执，必须看到更高版本的明确删除标记，任务消失本身不能证明成功。不能确认的条目禁止重放。
- 任务符合目标不等于可以撤回。若版本或其他可编辑字段与计划不符，不允许自动撤回。详见 [Agent 调用协议](agent-guide.md)。

### 已知不规则点

- `createTime` 推上去会被服务端用自己的时间覆盖（容差 ms 级，通常无害）
- 服务端对 `delete: 1` (int) 当 false；只认 `deleting: true` (bool)
- `--difficulty` 对应 `snowAssess`，即应用中的「重要程度」。

## 授权和中断恢复

`auth.py` 管理显式来源、账号绑定和离线许可。`auth_events.py` 按账号与 API 记录授权观测。429 不更新授权状态。`keychain.py` 仅管理本工具创建的 macOS 项。`offline.py` 只读取匹配的私有快照，不持有网络客户端。

`state_store.py` 提供本机私有文件、校验和与进程锁。`batch_journal.py` 保存变更计划，发送前写入 `in_flight`。`pending.py` 重新拉取快照核对，仅在计划摘要匹配时提交 `ready` 项。校验和用于发现损坏，不防御同一系统用户恶意篡改。详见[授权与恢复](auth-recovery.md)。

## 模块分工

- `cli.py` 管理命令上下文，`queries.py` 处理筛选和回顾，`selection.py` 负责唯一匹配。`dates.py` 和 `task_ops.py` 处理日期、延期与子任务。
- `changes.py` 构造与核验变更。单条写入由 `domain.py` 调用 `client.py`。`history.py` 管理操作和备份，`recovery.py` 处理差异、撤回与恢复。
- `network.py` 按调用累计请求与等待时间，结束时合并到本机 `state/network.json`。统计跨账号共享，不参与授权或写入决策。详见[网络统计](commands.md#网络统计)。
