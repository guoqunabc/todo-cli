#!/usr/bin/env python3
"""Todo清单 应用 asar 改造脚本——让应用启动时把凭证写到 ~/.todo-cli-creds.json。

为什么需要：应用某次改造后（详见 docs/architecture.md），token 不再单独存
LocalStorage `'token'` key，而是进 `'user'` 对象 + Chromium v8 wire format 编码——
todo-cli 旧的 LevelDB 字节扫描读不到。解法是改造应用的 asar 资源包，
让 main 进程在读到 user 对象时同时写一份明文 JSON 到 ~/.todo-cli-creds.json。

何时用：
  - 第一次部署本工具
  - 用户在 Todo清单 应用里按了"检查更新"后 asar 资源包被覆盖
  - 用户手动删了 ~/.todo-cli-creds.json，想重做改造

幂等：检测到 background.js 已含注入字串则跳过，不会重复打包。

依赖：npx @electron/asar（首次运行会自动下载）。
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

APP_BUNDLE = Path("/Applications/Todo清单.app")
ASAR_NAMES = ("app.asar", "app-arm64.asar")
BAK_DIR = Path.home() / ".cache/todo-cli"

# 注入点 1：读取登录用户的函数尾部，写凭证文件
ANCHOR_1 = 'return e&&e.userId}catch(e){return console.error("检查用户登录状态失败:"'
MARKER = "todo-cli-creds-patch-v2"
LEGACY_MARKER = "todo-cli-creds.json"
INJECT_1 = (
    f'/*{MARKER}*/'
    'if(e&&e.userId&&e.token){'
    'try{'
    'const _f=require("fs"),_o=require("os"),_p=require("path");'
    '_f.writeFileSync('
    '_p.join(_o.homedir(),".todo-cli-creds.json"),'
    'JSON.stringify({userId:e.userId,token:e.token,userName:e.userName||""}),'
    '{mode:0o600}'
    ')'
    '}catch(_){}'
    '}'
)

# 注入点 2：main-todo-list-loaded ipc 回调，主动触发上面识别出的函数
ANCHOR_2 = 'console.log("🎯 收到渲染进程通知：todo-list.vue 页面已加载完成"),'
LOGIN_FUNCTION_RE = re.compile(r"async function ([A-Za-z_$][A-Za-z0-9_$]*)\(\)\{")


def die(msg: str, hint: str | None = None) -> None:
    sys.stderr.write(f"✗ {msg}\n")
    if hint:
        sys.stderr.write(f"  💡 {hint}\n")
    sys.exit(1)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """跑命令，失败时打印 stderr 并 die。"""
    r = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
        die(f"命令失败: {' '.join(cmd[:3])}...")
    return r


def resolve_asar_path(explicit: str | None, app_bundle: Path = APP_BUNDLE) -> Path:
    """解析目标 asar；优先新版 app.asar，并兼容旧版 app-arm64.asar。"""
    if explicit:
        return Path(explicit).expanduser()

    resources = app_bundle / "Contents" / "Resources"
    for name in ASAR_NAMES:
        candidate = resources / name
        if candidate.exists():
            return candidate
    return resources / ASAR_NAMES[0]


def inject_code(code: str) -> str:
    """校验唯一注入位置并返回改造后的 background.js。"""
    for label, anchor in [("anchor1", ANCHOR_1), ("anchor2", ANCHOR_2)]:
        count = code.count(anchor)
        if count != 1:
            raise ValueError(f"{label} 在 background.js 中出现 {count} 次（应为 1）")

    anchor_pos = code.index(ANCHOR_1)
    prefix = code[max(0, anchor_pos - 4096):anchor_pos]
    function_matches = list(LOGIN_FUNCTION_RE.finditer(prefix))
    if not function_matches:
        raise ValueError("无法识别读取登录用户的函数名")
    login_function = function_matches[-1].group(1)
    inject_2 = f"{login_function}().catch(()=>{{}}),"

    code = code.replace(ANCHOR_1, INJECT_1 + ANCHOR_1)
    return code.replace(ANCHOR_2, ANCHOR_2 + inject_2)


def main() -> None:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument(
        "--asar",
        default=None,
        help="目标 asar 路径（默认自动识别 app.asar / app-arm64.asar）",
    )
    p.add_argument("--check", action="store_true",
                   help="只检查是否已改造，不动文件")
    args = p.parse_args()

    asar_path = resolve_asar_path(args.asar)
    if not asar_path.exists():
        candidates = "、".join(
            str(APP_BUNDLE / "Contents" / "Resources" / name)
            for name in ASAR_NAMES
        )
        die(f"asar 不存在: {asar_path}",
            hint=f"确认 Todo清单 应用已安装；默认检查 {candidates}，也可用 --asar 指定路径")

    # 幂等 / --check 路径：纯只读，应用是否在跑都可查
    # 直接 grep asar 二进制看有没有 marker 字符串，跳过 200MB 解包
    asar_bytes = asar_path.read_bytes()
    if MARKER.encode() in asar_bytes:
        print(f"✓ asar 已含改造痕迹（{MARKER}），跳过")
        sys.exit(0 if args.check else 0)
    has_legacy_patch = LEGACY_MARKER.encode() in asar_bytes
    if args.check:
        if has_legacy_patch:
            print("✗ asar 含旧版改造，需要从备份恢复后重新改造")
            sys.exit(2)
        print("✗ asar 未改造")
        sys.exit(2)
    if has_legacy_patch:
        die(
            "asar 含旧版改造，不能安全重复注入",
            hint="先恢复最近的 app.asar 备份，再重新运行本脚本",
        )

    # 以下是写路径——必须先关闭应用
    pgrep = subprocess.run(["pgrep", "-fl", "Todo清单"], capture_output=True, text=True)
    if pgrep.stdout.strip():
        die("Todo清单 应用正在跑，请先退出后重试",
            hint="完全退出（菜单栏退出 / Cmd+Q），不只是关窗口")

    # 解包到临时目录
    tmp = Path("/tmp") / f"todo-asar-patch-{int(time.time())}"
    tmp.mkdir(parents=True, exist_ok=True)
    extracted = tmp / "extracted"

    print(f"→ 解包 asar 到 {extracted}")
    run(["npx", "--yes", "@electron/asar", "extract", str(asar_path), str(extracted)])

    bg_path = extracted / "background.js"
    if not bg_path.exists():
        die(f"background.js 不在 asar 里: {bg_path}")
    code = bg_path.read_text()

    try:
        new_code = inject_code(code)
    except ValueError as exc:
        die(str(exc), hint="应用版本变了，注入点失效——需要重新分析 background.js")

    # 备份原 asar
    BAK_DIR.mkdir(parents=True, exist_ok=True)
    bak_path = BAK_DIR / f"{asar_path.name}.bak.{int(time.time())}"
    print(f"→ 备份原 asar 到 {bak_path}")
    shutil.copy(asar_path, bak_path)

    # 注入
    bg_path.write_text(new_code)
    print(f"→ 注入 {len(new_code) - len(code)} 字节")

    # 重打包
    new_asar = tmp / f"{asar_path.stem}-new.asar"
    print(f"→ 重打包到 {new_asar}")
    run(["npx", "--yes", "@electron/asar", "pack", str(extracted), str(new_asar)])

    # 替换
    print(f"→ 替换 {asar_path}")
    shutil.copy(new_asar, asar_path)

    # 清理临时目录
    shutil.rmtree(tmp)

    print()
    print("✓ 改造完成。下一步：")
    print("  1. 启动 Todo清单 应用，等主窗口加载完成")
    print("  2. 跑 `todo whoami`，应显示 (来源: creds_file ...)")
    print()
    print(f"原 asar 备份在 {bak_path}（验证通过后可删）")


if __name__ == "__main__":
    main()
