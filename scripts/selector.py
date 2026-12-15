"""selector CLI（详设 v3.2.2 §4.5 / §10）。

用法：python3 scripts/selector.py --db /path/market.db --config selector/universe.yaml [--as-of 2026-12-10]
输出 JSON：{pool, rules_hash, data_as_of, pool_hash, counts}
退出码：0 成功（pool 可为空）/ 1 数据问题 / 2 环境不足。
"""

import argparse
import json
import os
import sys

# 使脚本目录外可 import core / selector（python3 scripts/selector.py 直接运行）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import EnvError, QuantError, SqliteMarketReader
from core.context import Ctx
from selector.config import load_config
from selector.engine import apply_selector


def _build_ctx(market, as_of):
    return Ctx(
        date=as_of or "",
        as_of=as_of,
        freq="1d",
        clock="",
        market=market,
        universe=[],
        params={},
        logger=None,
        cache=None,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="selector 声明式筛选")
    parser.add_argument("--db", required=True, help="market.db 路径")
    parser.add_argument("--config", required=True, help="selector 配置 yaml")
    parser.add_argument("--as-of", default=None, help="筛选时点 YYYY-MM-DD（缺省=data_as_of）")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
        market = SqliteMarketReader(args.db)
        try:
            ctx = _build_ctx(market, args.as_of)
            result = apply_selector(ctx, cfg)
        finally:
            market.close()
        out = {
            "pool": result.pool,
            "rules_hash": result.rules_hash,
            "data_as_of": result.data_as_of,
            "pool_hash": result.pool_hash,
            "counts": result.counts,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except QuantError as e:
        print(f"环境不足/数据问题: {e}", file=sys.stderr)
        return int(e.code)
    except Exception as e:  # 兜底：非 QuantError 一律 fail-closed（env）
        print(f"环境不足: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
