## 改了什么

（一句话 + 关键文件清单）

## 怎么验（命令 + 输出）

    python3 scripts/selfcheck.py
    # 期望末行：OK selfcheck

    bash tests/run_core.sh
    # 期望末行：ALL PASS

（贴实际输出）

## 回滚步骤

（如何撤销：revert 提交 / 删除文件 / 回滚迁移等）

## 目录所有权自查

- [ ] 本 PR 只改自己名下目录（contracts/migrations=千问、scripts=豆包、tests=workbuddy 审、.github/docs=openclaw）。
- [ ] 未改 main、未改 scripts/quality-gate.sh。
- [ ] 无硬编码绝对路径 / 账号 / 端口 / 域名。
