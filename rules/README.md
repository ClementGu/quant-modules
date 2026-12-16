# rules/

本目录只做**只读引用**，不落实体文件。涨跌停限幅规则实体在数据层仓库：

- 仓库：`stock-data-foundation`
- 路径：`rules/limit_rules.yaml`

## 探测规则（详设 v3.2.6 §9，不写死绝对路径）

由 `--market-db` 的绝对路径**逐级向上**找含 `migrations/` 目录的仓库根 `R`，则：

    limit_rules.yaml = R/rules/limit_rules.yaml

- 找不到 `R` → `EnvError(2) repo_root_not_found`。
- 找到 `R` 但 `R/rules/limit_rules.yaml` 缺失 → `EnvError(2)`（limit_rules.yaml 缺失）。
- 也可用 `run.py --limit-rules <path>` 显式指定，跳过探测。

## 哈希

    limit_rules_hash = sha256(file_bytes)

对文件**原始字节**做 sha256，不做规范化（与 selector 的 `rules_hash` 语义区分）。

## 三处共用

数据层 `verify.py`、框架 `sentiment`（`limit_pct_by_board`）、回测撮合（涨跌停可成交性）读取同一份
`limit_rules.yaml`、同一 `limit_rules_hash`；读取到的哈希不一致 → `exit 2`。
