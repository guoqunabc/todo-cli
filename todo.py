#!/usr/bin/env python3
"""Todo清单 CLI 与历史解析辅助函数的兼容入口。"""

from todo_cli.cli import entrypoint, main
from todo_cli.domain import (  # 保留历史测试和脚本使用的导入路径
    _parse_chinese_datetime,
    _parse_sublist,
    _sublist_progress,
    parse_due,
    parse_remind,
    render_table,
)


if __name__ == "__main__":
    entrypoint()
