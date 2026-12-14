#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PR 正文门禁（M5，design-v4 §11.6 交接行落地）。

判据：PR 正文必须包含三栏标题「改了什么」「怎么验」「回滚」——
允许 ## / ### 前缀与全角冒号（如 "## 改了什么："）。
纯文本判据：不做网络请求、不读仓库、不依赖第三方包。

输入（二选一，argv[1] 文件路径优先）：
  1) argv[1] 文件路径 -> 读该文件全部内容作为正文；
  2) 环境变量 PR_BODY。
两者皆无 -> exit 2（输入缺失，明示用法）。

退出码：
  0  三栏齐全
  1  缺至少一栏（逐条打印缺哪栏）
  2  输入缺失（无 PR_BODY 且无 argv[1]，或 argv[1] 文件无法读取）
"""
import os
import re
import sys

# 三栏标题（顺序即报告顺序）。「回滚」同时覆盖模板里的「回滚步骤」。
REQUIRED = ("改了什么", "怎么验", "回滚")

_HEADING = re.compile(r"^#{1,6}\s*")


def _heading_text(line):
    """去掉行首空白与可选 markdown 标题前缀（#/##/###...）后的文本。"""
    return _HEADING.sub("", line.strip(), count=1)


def _has_title(body, title):
    """正文中是否存在以该标题开头的一行（标题后允许跟全角冒号等内容）。"""
    for raw in body.splitlines():
        if _heading_text(raw).startswith(title):
            return True
    return False


def _read_body(argv):
    if len(argv) > 1:
        path = argv[1]
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError as e:
            print("无法读取正文文件：%s（%s）" % (path, e), file=sys.stderr)
            sys.exit(2)
    if "PR_BODY" in os.environ:
        return os.environ["PR_BODY"]
    print("缺少正文输入：请通过 PR_BODY 环境变量传入，"
          "或把正文文件路径作为 argv[1] 传入。", file=sys.stderr)
    sys.exit(2)


def main(argv):
    body = _read_body(argv)
    missing = [t for t in REQUIRED if not _has_title(body, t)]
    if missing:
        for t in missing:
            print("缺栏：%s" % t)
        return 1
    print("PR 正文三栏齐全：改了什么 / 怎么验 / 回滚")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
