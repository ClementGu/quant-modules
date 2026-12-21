"""成本模型验收测试（第4单 v2.1 §10.5：A-28/A-29 + §7.1 选择规则）。"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.errors import EnvError  # noqa: E402
from cost.model import compute_fees, round_half_up  # noqa: E402
from cost.profile import load_profiles, select_profile, validate_profile, cost_complete  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COST_DIR = os.path.join(REPO, "cost")


def _ship():
    ps = load_profiles(COST_DIR)
    return ps[-1][2]  # 唯一出厂版


def test_A28_commission_min_fee_and_normal():
    """A-28：最低佣金触发 + 常规双边；卖出印花税；过户费双边；滑点 none→0。"""
    p = _ship()
    # qty=1000 股 × ¥10 = ¥10,000 = 1,000,000 分；×0.00025 = 250 < 500 → 最低佣金 500
    r = compute_fees(qty=1000, price=10.0, side="buy", profile=p)
    assert r["gross_cents"] == 1000000, r
    assert r["commission_cents"] == 500, r            # max(258, 500) → 最低佣金 500
    assert r["stamp_tax_cents"] == 0, r               # 买入无印花税（0，非 NULL）
    assert r["transfer_fee_cents"] == 9, r            # round(1000000×0.000009)=9（2026-12-22 反推口径）
    assert r["slippage_cents"] == 0, r                # mode none
    # gross=10000000 分（10 万元）：commission = round(10000000×0.0002585)=2585（>500）
    s = compute_fees(qty=1000, price=100.0, side="sell", profile=p)
    assert s["gross_cents"] == 10000000, s
    assert s["commission_cents"] == 2585, s
    assert s["stamp_tax_cents"] == 5000, s            # 仅卖出
    assert s["transfer_fee_cents"] == 90, s
    assert s["fee_total_cents"] == 2585 + 5000 + 90 + 0, s


def test_A28c_real_fill_rates_reproduce_master_broker_fees():
    """2026-12-22 主人定：费率按平安两笔交割单实测反推，逐分复现 5.17 / 14.93。"""
    p = _ship()
    b = compute_fees(1, 19229.17, "buy", p)
    assert (b["gross_cents"], b["commission_cents"], b["transfer_fee_cents"],
            b["stamp_tax_cents"], b["fee_total_cents"]) == (1922917, 500, 17, 0, 517), b
    s = compute_fees(1, 19449.07, "sell", p)
    assert (s["gross_cents"], s["commission_cents"], s["transfer_fee_cents"],
            s["stamp_tax_cents"], s["fee_total_cents"]) == (1944907, 503, 18, 972, 1493), s


def test_A28b_round_half_up():
    assert round_half_up(2.5) == 3          # 非银行家舍入
    assert round_half_up(0.125 * 100) == 13  # 12.5 → 13
    assert round_half_up(-2.5) == -3         # 负数对称进位（远离零）
    # 10 进制精确：3 × 3.335 × 100 = 1000.5 → HALF_UP = 1001（float 复算会得 1000.4999…，故写死期望）
    r = compute_fees(qty=3, price=3.335, side="buy", profile=_ship())
    assert r["gross_cents"] == 1001, r


def test_cost_complete_false_until_slippage_defined():
    """§7.3：slippage.mode=none → cost_complete=false → 只相对排序（不冒充完整成本）。"""
    p = _ship()
    assert cost_complete(p) is False
    done = {**p, "slippage": {"mode": "vol_scaled",
                              "tiers": [{"max_amount_cents": 10 ** 15, "bps": 5}]}}
    assert cost_complete(done) is True
    # 分量缺失 → fee_total None（不填 0 冒充）
    partial = {**p, "transfer_fee": {"rate": None}}
    r = compute_fees(qty=1000, price=10.0, side="buy", profile=partial)
    assert r["transfer_fee_cents"] is None and r["fee_total_cents"] is None


def test_A29_profiles_append_only_selection():
    """A-29：新增更晚 effective_from 的 profile 后，旧区间所选 profile（及费用）不变。"""
    with tempfile.TemporaryDirectory() as td:
        shutil.copy(os.path.join(COST_DIR, "cost_profile.yaml"), td)
        old = load_profiles(td)
        before = select_profile(old, "2026-12-20")
        assert before[0] == "2026-12-17"
        # 追加未来版（费率不同）
        newp = dict(before[2])
        newp["effective_from"] = "2027-06-01"
        newp["commission"] = dict(newp["commission"], rate=0.0003)
        import yaml
        with open(os.path.join(td, "cost_profile_2027.yaml"), "w", encoding="utf-8") as f:
            yaml.safe_dump(newp, f, allow_unicode=True)
        after = load_profiles(td)
        got_old = select_profile(after, "2026-12-20")     # 旧区间 → 旧 profile 原样
        assert got_old[3] == before[3], "旧区间所选 profile 字节哈希变了"
        assert compute_fees(1000, 10.0, "sell", got_old[2]) == \
               compute_fees(1000, 10.0, "sell", before[2])
        got_new = select_profile(after, "2027-06-02")     # 新区间 → 新 profile
        assert got_new[0] == "2027-06-01"
        # 边界：effective_from 当天即用新版
        assert select_profile(after, "2027-06-01")[0] == "2027-06-01"


def test_select_uncovered_and_dup_rejected():
    ps = load_profiles(COST_DIR)
    try:
        select_profile(ps, "2000-01-01")
        assert False, "早于全部 effective_from 必须 EnvError(2)"
    except EnvError as e:
        assert "cost_profile_uncovered" in str(e) and e.code == 2
    with tempfile.TemporaryDirectory() as td:
        src = open(os.path.join(COST_DIR, "cost_profile.yaml"), encoding="utf-8").read()
        open(os.path.join(td, "cost_profile.yaml"), "w", encoding="utf-8").write(src)
        open(os.path.join(td, "cost_profile_dup.yaml"), "w", encoding="utf-8").write(src)
        try:
            load_profiles(td)
            assert False, "effective_from 重复必须被拒（只增不改唯一性）"
        except EnvError as e:
            assert "effective_from 重复" in str(e)


def test_profile_validation_negatives():
    base = dict(load_profiles(COST_DIR)[-1][2])
    import copy

    def expect(bad, frag):
        try:
            validate_profile(bad, "mem")
            assert False, f"应拒绝 {frag}"
        except EnvError as e:
            assert frag in str(e)

    b = copy.deepcopy(base); b["commission"]["rate"] = 1.5
    expect(b, "commission.rate")
    b = copy.deepcopy(base); b["commission"]["min_fee_cents"] = -1
    expect(b, "min_fee_cents")
    b = copy.deepcopy(base); b["effective_from"] = "2026-13-45"
    expect(b, "effective_from")
    b = copy.deepcopy(base); b["slippage"]["mode"] = "magic"
    expect(b, "slippage.mode")
    b = copy.deepcopy(base); b["slippage"]["tiers"] = [{"max_amount_cents": -5, "bps": 1}]
    expect(b, "tiers[0]")


def test_G1_round_half_up_digits_param_removed():
    """门禁 #1：digits 参数移除（分口径唯一，digits>0 截断属误用诱导面）。"""
    import inspect
    from cost.model import round_half_up as rhu
    assert list(inspect.signature(rhu).parameters) == ["x"]


def test_G2_missing_cost_dir_is_env_error():
    """门禁 #2：cost_dir 缺失/非目录 → EnvError(2)，不放行裸 OSError。"""
    try:
        load_profiles("/nonexistent_cost_dir_zz")
        assert False
    except EnvError as e:
        assert "cost_profile_missing" in str(e) and e.code == 2


def test_G13_vol_scaled_requires_tiers():
    """门禁 #13：mode=vol_scaled 且 tiers 空/缺失 → 校验期 EnvError
    （旧可入库且 cost_complete=True，但 compute 算不出滑点）。"""
    base = _ship()
    for bad_slippage in ({"mode": "vol_scaled"},
                         {"mode": "vol_scaled", "tiers": []}):
        try:
            validate_profile({**base, "slippage": bad_slippage}, "<t>")
            assert False, f"应拒绝 {bad_slippage}"
        except EnvError as e:
            assert "tiers" in str(e)
    # none 模式允许空 tiers
    validate_profile({**base, "slippage": {"mode": "none", "tiers": []}}, "<t>")


def test_G14_select_profile_order_independent():
    """门禁 #14：select 不依赖入参顺序（旧实现假定已排序）。"""
    mk = lambda ef: (ef, f"<p{ef}>", {"version": ef}, "sha")
    unsorted = [mk("2026-12-01"), mk("2025-01-01"), mk("2026-06-01")]
    got = select_profile(unsorted, "2026-08-15")
    assert got[0] == "2026-06-01", got
    # 2024-06-01 早于全部 effective_from → 无覆盖 EnvError（倒序入参同判）
    try:
        select_profile(list(reversed(unsorted)), "2024-06-01")
        assert False
    except EnvError as e:
        assert "cost_profile_uncovered" in str(e)


def main():
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception:
            failed += 1
            print(f"FAIL {fn.__name__}")
            traceback.print_exc()
    total = len(tests)
    print(f"{total - failed}/{total} PASS")
    if failed:
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
