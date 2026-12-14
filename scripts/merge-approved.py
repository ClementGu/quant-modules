#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收尾合并：在门禁 workflow 全部跑完之后，把「bot 已 APPROVE 且状态 clean」的 PR 合掉。

为什么不在评审 job 里直接合：
  评审 job 自己就是一个 status check。它跑着的时候，PR 的 mergeable_state 恒为 unstable，
  此时 PUT /merge 会被拒，GraphQL enablePullRequestAutoMerge 也会被拒（"in unstable status"）；
  等它跑完 PR 变成 clean 时，job 已经结束，没人去合了 —— 死锁。
  本脚本跑在 workflow_run 触发的 follow-up workflow 里，那种 workflow 的 check 挂在默认分支上，
  不会挂在 PR 的 head 上，所以没有这个自锁。

判据（全部满足才合）：
  1. PR 打开、非 draft、head sha 与本脚本拿到的一致（防止合错提交）；
  2. SillyGirl-bot 最近一次 review 是 APPROVED，且全仓库没有任何人处于 CHANGES_REQUESTED；
  3. mergeable_state == clean；
  4. 合并带 sha 钉住。
任何一条不满足都只打日志、exit 0，绝不猜着合。

环境变量：GH_TOKEN（SillyGirl-bot PAT）、REPO、BOT_LOGIN（默认 SillyGirl-bot）、
          MERGE_METHOD（默认 squash）、API_BASE
由 .github/workflows/code-review-merge.yml 在门禁 workflow 成功后调用，受 AUTO_MERGE 约束。

用法：python3 scripts/merge-approved.py --pr 12 [--dry-run]
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def env(k, d=""):
    return os.environ.get(k) or d


class Api:
    def __init__(self, base, token):
        self.base, self.token = base.rstrip("/"), token

    def call(self, method, path, body=None, timeout=60):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": "Bearer %s" % self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sillygirl-merge",
        }
        if data is not None:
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
                return e.code, {"raw": raw}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--sha", default=env("HEAD_SHA"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    repo = env("REPO")
    token = env("GH_TOKEN")
    bot = env("BOT_LOGIN", "SillyGirl-bot")
    method = env("MERGE_METHOD", "squash")
    if not repo or not token:
        print("::error::REPO / GH_TOKEN 缺失")
        return 1
    api = Api(env("API_BASE", "https://api.github.com"), token)

    st, pr = api.call("GET", "/repos/%s/pulls/%d" % (repo, a.pr))
    if st != 200:
        print("::error::读 PR #%d 失败 HTTP %s" % (a.pr, st))
        return 1
    if pr.get("state") != "open" or pr.get("draft"):
        print("▸ #%d 不是打开中的非 draft PR（state=%s draft=%s），不合"
              % (a.pr, pr.get("state"), pr.get("draft")))
        return 0
    head = (pr.get("head") or {}).get("sha") or ""
    if a.sha and head != a.sha:
        print("▸ #%d head=%s，与期望 %s 不一致（可能又推了新提交），本次不合"
              % (a.pr, head[:7], a.sha[:7]))
        return 0

    # 翻页取全量：只看第一页时，最近的 APPROVED / CHANGES_REQUESTED 可能落在后面页，
    # 会被误判成「没审过」或漏掉 blocker（评审 comments 指出过）。
    revs, page = [], 1
    while page <= 10:
        st, batch = api.call("GET", "/repos/%s/pulls/%d/reviews?per_page=100&page=%d"
                             % (repo, a.pr, page))
        if st != 200:
            print("::error::读 reviews 失败 HTTP %s" % st)
            return 1
        batch = batch or []
        revs.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    last, last_sha = {}, {}
    for r in revs or []:
        who = ((r.get("user") or {}).get("login") or "")
        s = (r.get("state") or "").upper()
        if s in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            last[who] = s
            last_sha[who] = r.get("commit_id") or ""
    if last.get(bot) != "APPROVED":
        print("▸ #%d 上 %s 最近一次 review 不是 APPROVED（%s），不合"
              % (a.pr, bot, last.get(bot) or "无"))
        return 0
    blockers = [w for w, s in last.items() if s == "CHANGES_REQUESTED"]
    if blockers:
        print("▸ #%d 还有 CHANGES_REQUESTED 未撤：%s，不合" % (a.pr, ", ".join(sorted(blockers))))
        return 0

    # 审批是否针对当前 head：workflow_run 的 head_sha 在 pull_request 事件下到底指向
    # merge ref 还是分支 head 有过争议，所以不依赖它 —— 直接看 approve 钉在哪个 commit 上。
    appr_sha = last_sha.get(bot) or ""
    if not appr_sha:
        # fail-closed：拿不到 approve 钉在哪个 commit，就无法证明它针对当前 head
        print("▸ #%d 的 APPROVED 没有 commit_id，无法确认针对当前 head，不合" % a.pr)
        return 0
    if appr_sha != head:
        print("▸ #%d 的 APPROVED 钉在 %s，当前 head 是 %s（审批已过期），不合"
              % (a.pr, appr_sha[:7], head[:7]))
        return 0

    state = pr.get("mergeable_state")
    if state != "clean":
        print("▸ #%d mergeable_state=%s，不合（blocked=缺必需检查/approve，unstable=有检查未完成，"
              "behind=落后 base，dirty=冲突）" % (a.pr, state))
        return 0

    if a.dry_run:
        print("▸ dry-run：将 %s 合并 #%d（sha %s）" % (method, a.pr, head[:7]))
        return 0

    st, mg = api.call("PUT", "/repos/%s/pulls/%d/merge" % (repo, a.pr),
                      {"sha": head, "merge_method": method})
    if st >= 400:
        msg = (mg or {}).get("message", "")
        if st == 409 or "Head branch was modified" in msg:
            print("::warning::#%d 审完之后 head 变了，需重审：%s" % (a.pr, msg))
            return 0
        if "not mergeable" in msg.lower() or st == 405:
            print("▸ #%d 此刻不可合（%s），留待下次" % (a.pr, msg))
            return 0
        print("::error::合并 #%d 失败 HTTP %s：%s" % (a.pr, st, msg))
        return 1

    print("▸ 已合并 #%d（%s，sha %s）" % (a.pr, method, head[:7]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
