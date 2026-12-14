#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 SillyGirl-bot 的身份评审 PR：通过就 COMMENT，不通过就 REQUEST_CHANGES。

本脚本只评审、只读评论，不批不合：
  approve 由 workbuddy 以 SillyGirl-bot 身份在 PR 页面上手动发（APPROVED），
  合并由 workflow_run 触发的 scripts/merge-approved.py 收尾——它校验
  SillyGirl-bot 最近一次 review 是 APPROVED、全仓库无人 CHANGES_REQUESTED、
  head sha 一致、mergeable_state == clean，全部满足才合。

为什么必须用 bot 自己的 PAT 而不是 GITHUB_TOKEN：
  required approvals 只认「有写权限的账号」投的 review，GITHUB_TOKEN 投的 approve 一律不计。
  而且 review / approve / merge 必须同一个身份——跨身份的 changes requested 会把自己那条
  approve 挡在外面，PR 永远合不了。

环境变量：
  GH_TOKEN          必填。SillyGirl-bot 的 PAT（Pull requests: RW / Contents: R）
  REPO              owner/name
  LLM_BASE          默认 https://api.deepseek.com
  LLM_KEY           必填
  MODEL             默认 deepseek-chat
  BLOCK_SEVERITIES  默认 critical,high
  API_BASE          默认 https://api.github.com（测试时指向 mock）

用法：
  python3 scripts/code-review.py --pr 12
  python3 scripts/code-review.py --pr 12 --dry-run
退出码：0 正常（含「不通过」与「跳过」）；1 配置缺失或真出错。
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

MAX_DIFF_CHARS = 60000
MAX_INLINE = 10
MAX_FILES_PAGES = 3


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


class Api:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method, path, body=None, timeout=60):
        data = None
        headers = {
            "Authorization": "Bearer %s" % self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sillygirl-codereview",
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip() else None)
        except urllib.error.HTTPError as e:
            raw = ""
            try:
                raw = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"message": raw[:300]}


# ── diff 解析 ────────────────────────────────────────────────
def added_lines(patch):
    """返回该文件在「改动后」被新增/保留行的行号集合（GitHub inline 的 line 必须落在这里）。"""
    out, n, seen = set(), 0, False
    for line in (patch or "").split("\n"):
        if line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            n = int(m.group(1)) if m else 0
            seen = True
            continue
        if not seen:
            continue                        # "+++" 文件头不算
        if line.startswith("+"):
            out.add(n)
            n += 1
        elif line.startswith("-"):
            pass                            # 删除行不占新行号
        elif line.startswith("\\"):
            pass                            # \ No newline at end of file
        else:
            out.add(n)                      # 上下文行也是合法锚点
            n += 1
    return out


def build_diff(files, limit):
    blocks, used, truncated = [], 0, 0
    for i, f in enumerate(files):
        patch = f.get("patch")
        if not patch:
            continue                        # 二进制 / 纯重命名
        block = "### %s (+%d/-%d)\n%s" % (f["filename"], f.get("additions", 0),
                                          f.get("deletions", 0), patch)
        if used + len(block) > limit:
            truncated = len(files) - i
            break
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks), truncated


SYSTEM_PROMPT = (
    "你是严格的代码评审者，只报真实缺陷：逻辑错误、边界条件、并发/竞态、资源泄漏、"
    "安全漏洞、契约破坏（改签名/改语义/改默认值）、错误处理缺失、性能陷阱。"
    "不报风格、命名、注释、格式。没把握就不报，不要为了凑数编问题。"
    "只输出一个 JSON 对象，不要 markdown 代码块，不要解释文字："
    '{"verdict":"pass|blocked","summary":"一句话结论",'
    '"comments":[{"path":"相对路径","line":123,"severity":"critical|high|medium|low",'
    '"category":"bug|security|contract|perf|test","content":"问题与修法，两句以内"}]}'
    "line 必须是改动后文件里的行号；最多 8 条；没有问题时 comments 为空数组。"
)


def llm_review(base, key, model, pr, diff_text, truncated):
    user = ("仓库：%s\nPR #%s：%s\n改动：%s 个文件 +%s/-%s\n\n"
            "只给了 diff，跨文件影响请基于你看到的上下文判断，不确定就不要报。\n\n%s"
            % (pr["repo"], pr["number"], pr.get("title", ""),
               pr.get("changed_files", 0), pr.get("additions", 0), pr.get("deletions", 0),
               diff_text))
    if truncated:
        user += "\n\n[还有 %d 个文件因长度被截断，未提供]" % truncated

    body = json.dumps({
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": user}],
    }).encode("utf-8")
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions", data=body,
        headers={"Authorization": "Bearer %s" % key, "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=600) as r:
        payload = json.loads(r.read().decode("utf-8", "replace"))
    text = (((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if not text:
        err = payload.get("error") or payload
        raise RuntimeError("模型无输出：%s" % str(err)[:200])
    text = re.sub(r"^\s*```(?:json)?", "", text, flags=re.I)
    text = re.sub(r"```\s*$", "", text).strip()
    out = json.loads(text)
    out["comments"] = out.get("comments") or []
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="同一 sha 也重发 review")
    a = ap.parse_args(argv)

    token, repo = env("GH_TOKEN"), env("REPO")
    llm_key = env("LLM_KEY")
    if not token:
        print("::error::GH_TOKEN 缺失。必须是 SillyGirl-bot 的 PAT，用 GITHUB_TOKEN 的话 "
              "approve 不计入 required approvals。")
        return 1
    if not repo or "/" not in repo:
        print("::error::REPO 必须是 owner/name")
        return 1
    if not llm_key:
        print("::error::LLM_KEY 缺失，评审无法进行")
        return 1

    api = Api(env("API_BASE", "https://api.github.com"), token)
    block_sev = [s.strip() for s in env("BLOCK_SEVERITIES", "critical,high").split(",") if s.strip()]

    st, me = api.call("GET", "/user")
    if st != 200:
        print("::error::读 /user 失败 HTTP %s：%s（token 无效或过期）" % (st, me))
        return 1
    login = me.get("login")

    st, pr = api.call("GET", "/repos/%s/pulls/%d" % (repo, a.pr))
    if st != 200:
        print("::error::读 PR #%d 失败 HTTP %s：%s" % (a.pr, st, pr))
        return 1
    if pr.get("state") != "open":
        print("▸ PR #%d 状态 %s，不审" % (a.pr, pr.get("state")))
        return 0
    if pr.get("draft"):
        print("▸ PR #%d 是草稿，不审" % a.pr)
        return 0
    author = ((pr.get("user") or {}).get("login") or "")
    if author == login:
        print("▸ PR #%d 是 %s 自己开的，GitHub 不允许自审自批，跳过" % (a.pr, login))
        return 0

    head_sha = pr["head"]["sha"]

    # 同一 sha 不重复发（重跑 / 重试都会到这里）
    if not a.force:
        st, reviews = api.call("GET", "/repos/%s/pulls/%d/reviews?per_page=100" % (repo, a.pr))
        if st == 200 and isinstance(reviews, list):
            for r in reviews:
                if ((r.get("user") or {}).get("login") == login
                        and r.get("commit_id") == head_sha):
                    print("▸ %s 已在 %s 上给过 review（%s），跳过"
                          % (login, head_sha[:7], r.get("state")))
                    return 0

    files, page = [], 1
    while page <= MAX_FILES_PAGES:
        st, chunk = api.call("GET", "/repos/%s/pulls/%d/files?per_page=100&page=%d"
                             % (repo, a.pr, page))
        if st != 200 or not isinstance(chunk, list) or not chunk:
            break
        files.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    if not files:
        print("▸ PR #%d 没有可审的文件" % a.pr)
        return 0

    diff_text, truncated = build_diff(files, MAX_DIFF_CHARS)
    if not diff_text:
        print("▸ PR #%d 的改动全是二进制/重命名，没有文本 diff" % a.pr)
        return 0

    pr["repo"] = repo
    try:
        res = llm_review(env("LLM_BASE", "https://api.deepseek.com"), llm_key,
                         env("MODEL", "deepseek-chat"), pr, diff_text, truncated)
    except Exception as e:
        print("::error::模型评审失败：%s" % e)
        return 1

    line_map = {f["filename"]: added_lines(f.get("patch")) for f in files}
    inline, loose, blocking = [], [], 0
    for c in res["comments"]:
        sev = str(c.get("severity", "")).lower()
        if sev in block_sev:
            blocking += 1
        lines = line_map.get(c.get("path"))
        line = c.get("line")
        if lines and isinstance(line, int) and line in lines and len(inline) < MAX_INLINE:
            inline.append({"path": c["path"], "line": line, "side": "RIGHT",
                           "body": "**[%s/%s]** %s" % (sev, c.get("category", "issue"),
                                                       c.get("content", ""))})
        else:
            loose.append("- `%s%s` [%s] %s"
                         % (c.get("path"), (":%s" % line) if line else "", sev, c.get("content", "")))

    verdict = "blocked" if blocking else "pass"
    event = "REQUEST_CHANGES" if blocking else "COMMENT"

    body = ("## CodeReview · %s\n\n**结论**：%s　`%s` · %d 个文件 · %s\n\n%s%s\n\n`%s`"
            % (login, ("不通过（%d 条必须修复）" % blocking) if blocking else "通过",
               head_sha[:7], len(files), env("MODEL", "deepseek-chat"),
               ("> %s\n\n" % res.get("summary")) if res.get("summary") else "",
               "修完直接 push，我会重审。" if blocking else "",
               pr.get("html_url", "")))
    if loose:
        body += "\n\n### 其他位置发现（无法定位到改动行，未发行内）\n" + "\n".join(loose)

    if a.dry_run:
        print("▸ dry-run：将提交 %s，行内 %d 条，正文 %d 条" % (event, len(inline), len(loose)))
        for c in inline:
            print("  [行内] %s:%s %s" % (c["path"], c["line"], c["body"]))
        for line in loose:
            print("  [正文] %s" % line)
        print(body)
        return 0

    st, rv = api.call("POST", "/repos/%s/pulls/%d/reviews" % (repo, a.pr),
                      {"commit_id": head_sha, "event": event, "body": body, "comments": inline})
    if st >= 400:
        # 行号越界会整批 422：降级成只发正文，别一条都留不下
        msg = (rv or {}).get("message", "")
        print("::warning::带行内评论提交失败 HTTP %s：%s，降级为仅正文" % (st, msg))
        st, rv = api.call("POST", "/repos/%s/pulls/%d/reviews" % (repo, a.pr),
                          {"commit_id": head_sha, "event": event,
                           "body": body + "\n\n_(行内评论提交失败已降级：%s)_" % msg})
        if st >= 400:
            if st in (401, 403):
                print("::error::没有写 review 的权限（HTTP %s）。确认 %s 在该仓库是 Write，"
                      "且 PAT 有 Pull requests: Write。" % (st, login))
            else:
                print("::error::写 review 失败 HTTP %s：%s" % (st, rv))
            return 1

    if verdict == "blocked":
        print("▸ 已提交 REQUEST_CHANGES：%s（行内 %d，正文 %d）"
              % (head_sha[:7], len(inline), len(loose)))
        print("▸ PR #%d 不通过，已 REQUEST_CHANGES" % a.pr)
        return 0

    print("▸ 已提交 COMMENT（approve 留给 workbuddy）：%s（行内 %d，正文 %d）"
          % (head_sha[:7], len(inline), len(loose)))
    print("▸ PR #%d 通过；合并交给 merge-approved.py 收尾（本脚本不批不合）" % a.pr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
