"""selfcheck 静态扫描验收测试（详设 v3.2.6 §7 九条 + 豁免负例）。"""

import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_COPY_DIRS = ("core", "selector", "combos", "modules", "scripts", "contracts", "migrations")


def _copy_repo(tmp):
    for d in _COPY_DIRS:
        shutil.copytree(os.path.join(ROOT, d), os.path.join(tmp, d))
    return tmp


def _run(tmp):
    p = subprocess.run([sys.executable, os.path.join(tmp, "scripts", "selfcheck.py")],
                       capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def _append(path, text):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text + "\n")


def test_selfcheck_clean_pass():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        code, out, err = _run(tmp)
        assert code == 0, f"干净仓库 selfcheck 应 exit 0，got {code}: {out}{err}"
        assert "OK selfcheck" in out


def test_selfcheck_select_star_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "signal.py"), 'x = "SELECT * FROM t"')
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_clock_system_now_allowed():
    # core/context.py::system_now 内的 datetime.now 命中白名单 → 放行（干净仓库已 exit 0）
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        code, out, _ = _run(tmp)
        assert code == 0 and "OK selfcheck" in out


def test_selfcheck_clock_in_analytics_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "analytics.py"),
                "def _bad_clock():\n    from datetime import datetime\n    return datetime.now()")
        code, out, _ = _run(tmp)
        assert code == 1
        assert "analytics" in out


def test_selfcheck_clock_in_module_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "modules", "trend", "impl.py"),
                "def _bad_clock():\n    from datetime import datetime\n    return datetime.now()")
        code, out, _ = _run(tmp)
        assert code == 1
        assert "impl" in out


def test_selfcheck_bare_sqlite_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "analytics.py"),
                "def _bad_sqlite():\n    import sqlite3\n    try:\n        pass\n    except sqlite3.Error:\n        raise")
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_module_write_api_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "modules", "trend", "impl.py"),
                "from core import AnalyticsStore")
        code, out, _ = _run(tmp)
        assert code == 1
        assert "AnalyticsStore" in out


def test_selfcheck_random_no_seed_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "signal.py"),
                "import random\n_x = random.random()")
        code, out, _ = _run(tmp)
        assert code == 1
        assert "random" in out


def test_selfcheck_module_yaml_missing_field():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        path = os.path.join(tmp, "modules", "trend", "module.yaml")
        src = open(path, encoding="utf-8").read()
        src = src.replace("warmup_days: 124", "")
        open(path, "w", encoding="utf-8").write(src)
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_thresholds_param_conflict():
    # C-v3.2.9-3 / §6.5-15：params_schema.smooth 与 thresholds.smooth 显式不等 → exit 2
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        path = os.path.join(tmp, "modules", "sentiment", "module.yaml")
        src = open(path, encoding="utf-8").read()
        src = src.replace("smooth: {type: int, default: 3}", "smooth: {type: int, default: 5}")
        open(path, "w", encoding="utf-8").write(src)
        code, out, err = _run(tmp)
        assert code == 2, f"thresholds 冲突应 exit 2，got {code}: {out}{err}"
        assert "thresholds_param_conflict" in err


def test_selfcheck_thresholds_consistent_pass():
    # 两处一致时正常跑（clean pass 已覆盖 exit 0；此处显式改 pct_window 两处一致验证不误报）
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        path = os.path.join(tmp, "modules", "sentiment", "module.yaml")
        src = open(path, encoding="utf-8").read()
        src = src.replace("pct_window: {type: int, default: 20}", "pct_window: {type: int, default: 21}")
        src = src.replace("      pct_window: 20", "      pct_window: 21")
        open(path, "w", encoding="utf-8").write(src)
        code, out, err = _run(tmp)
        assert code == 0, f"两处一致应 exit 0，got {code}: {out}{err}"


def test_selfcheck_field_contract_mismatch():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        path = os.path.join(tmp, "contracts", "analytics", "field_contract.yaml")
        src = open(path, encoding="utf-8").read()
        src = src.replace("reason:", "reason_extra:")
        open(path, "w", encoding="utf-8").write(src)
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_hardcoded_path_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "signal.py"), 'x = "/Users/foo/bar"')
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_missing_file_exit2():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        os.remove(os.path.join(tmp, "contracts", "analytics", "field_contract.yaml"))
        code, _, _ = _run(tmp)
        assert code == 2


def test_selfcheck_clock_utcnow_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "analytics.py"),
                "def _bad():\n    from datetime import datetime\n    return datetime.utcnow()")
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_clock_time_bare_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "analytics.py"),
                "def _bad():\n    from time import time\n    return time()")
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_random_ctor_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "signal.py"), "import random\n_r = random.Random()")
        code, _, _ = _run(tmp)
        assert code == 1


def test_selfcheck_module_missing_yaml():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        os.remove(os.path.join(tmp, "modules", "trend", "module.yaml"))
        code, out, _ = _run(tmp)
        assert code == 1
        assert "module.yaml" in out


def test_selfcheck_syntax_error_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "signal.py"), "def broken(:")
        code, out, _ = _run(tmp)
        assert code == 1
        assert "语法错误" in out


def test_selfcheck_module_yaml_not_dict():
    """module.yaml 顶层非 dict（list/标量）→ selfcheck 须由 schema 检查报错退出 1，而非 AttributeError 崩溃。"""
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        for content in ("- a\n- b\n", "just-a-string\n"):
            path = os.path.join(tmp, "modules", "trend", "module.yaml")
            open(path, "w", encoding="utf-8").write(content)
            code, out, err = _run(tmp)
            assert code == 1, (content, out, err)
            assert "Traceback" not in err and "AttributeError" not in err, err


def _write_tmp_file(tmp, rel, text):
    path = os.path.join(tmp, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _edit(tmp, rel, old, new):
    path = os.path.join(tmp, *rel.split("/"))
    src = open(path, encoding="utf-8").read()
    assert old in src, old
    open(path, "w", encoding="utf-8").write(src.replace(old, new, 1))


def test_selfcheck_contract_bt_pk_not_in_fields():
    """第4单：回测表主键不在字段表内 → exit 1。"""
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _edit(tmp, "contracts/analytics/field_contract.yaml", "  bt_metric:\n    pk: [bt_id]",
              "  bt_metric:\n    pk: [bt_id, no_such_col]")
        code, out, _ = _run(tmp)
        assert code == 1 and "bt_metric" in out, (code, out)


def test_selfcheck_contract_bt_ddl_mismatch():
    """第4单：回测建表语句与契约列不一致 → exit 1。"""
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _edit(tmp, "migrations/0006_backtest.sql", "  win_rate             REAL,", "  win_rate_x           REAL,")
        code, out, _ = _run(tmp)
        assert code == 1 and "bt_metric" in out, (code, out)


def test_selfcheck_s10_place_outside_adapters():
    """S10：ops/ 内除 adapters/ 外调用 place( → exit 1；放在 adapters/ 内的单次调用 → exit 0。"""
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "ops/plan.py", "def send(adapter, order):\n    return adapter.place(order)\n")
        code, out, _ = _run(tmp)
        assert code == 1 and "S10" in out, (code, out)
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "ops/adapters/dry_run.py",
                        "class DryRunAdapter:\n    def place(self, order):\n        return {'status': 'accepted'}\n")
        code, out, err = _run(tmp)
        assert code == 0, (code, out, err)


def test_selfcheck_s11_place_retry_blocked():
    """S11：适配器内 place( 落在循环或异常处理块内、或出现 retry 命名 → exit 1。"""
    bad = ("class A:\n    def place(self, o):\n        return o\n    def send(self, o):\n        for i in range(3):\n"
           "            r = self.place(o)\n        return r\n")
    bad_try = ("class B:\n    def place(self, o):\n        return o\n    def send(self, o):\n        try:\n"
               "            return self.place(o)\n        except Exception:\n            return None\n")
    bad_name = "class C:\n    def place_with_retry(self, o):\n        return o\n"
    for i, text in enumerate((bad, bad_try, bad_name)):
        with tempfile.TemporaryDirectory() as tmp:
            _copy_repo(tmp)
            _write_tmp_file(tmp, f"ops/adapters/a{i}.py", text)
            code, out, _ = _run(tmp)
            assert code == 1 and "S11" in out, (i, code, out)


def test_selfcheck_s14_clock_in_backtest_blocked():
    """S14：core/backtest/ 内调用白名单外的时钟 → exit 1。"""
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _append(os.path.join(tmp, "core", "backtest", "metrics.py"), "import datetime\n_now = datetime.datetime.now()\n")
        code, out, _ = _run(tmp)
        assert code == 1 and "backtest" in out, (code, out)


def test_selfcheck_s15_backtest_reader_wrap_blocked():
    """S15：core/backtest/ 内包装行情读取器并改写 start → exit 1；不改写 start 的包装 → exit 0。"""
    wrapped = ("class LimitedReader:\n    def __init__(self, reader, floor):\n        self.reader, self.floor = reader, floor\n"
               "    def bars(self, market, code, start, end, freq='1d', as_of=None):\n"
               "        start = max(start, self.floor)\n        return self.reader.bars(market, code, start, end, freq, as_of)\n")
    passthrough = ("class PassthroughReader:\n    def __init__(self, reader):\n        self.reader = reader\n"
                   "    def bars(self, market, code, start, end, freq='1d', as_of=None):\n"
                   "        return self.reader.bars(market, code, start, end, freq, as_of)\n")
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "core/backtest/limited.py", wrapped)
        code, out, _ = _run(tmp)
        assert code == 1 and "S15" in out, (code, out)
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "core/backtest/passthrough.py", passthrough)
        code, out, err = _run(tmp)
        assert code == 0, (code, out, err)



def test_selfcheck_s12_raw_bar_persist_blocked():
    """S12：feed/ 内 fetch 原始 bar 直接进 execute/print → exit 1；经 hash 派生 → exit 0。"""
    bad = ("def leak(src, conn):\n    bars = src.fetch([('sh', '600000')], 'a', 'b', '1d')\n"
           "    conn.execute('INSERT INTO t VALUES (?)', (bars,))\n")
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "feed/leak.py", bad)
        code, out, _ = _run(tmp)
        assert code == 1 and "S12" in out, (code, out)
    good = ("import hashlib\n\ndef ok(src, conn):\n    bars = src.fetch([('sh', '600000')], 'a', 'b', '1d')\n"
            "    h = hashlib.sha256(repr(bars).encode()).hexdigest()\n"
            "    conn.execute('INSERT INTO t VALUES (?)', (h,))\n")
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "feed/okmod.py", good)
        code, out, err = _run(tmp)
        assert code == 0, (code, out, err)


def test_selfcheck_s13_cost_rate_literal_blocked():
    """S13：cost/ 内出现 (0,1) 浮点费率字面量 → exit 1；整型单位换算不受影响。"""
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "cost/sneaky.py", "RATE = 0.0005\n")
        code, out, _ = _run(tmp)
        assert code == 1 and "S13" in out, (code, out)


def test_selfcheck_s11_retry_attr_kwarg_blocked():
    """门禁 P3 扩展验证：self.retry= 赋值形、place(retry=…) 关键字形都必须拦。"""
    for i, text in enumerate((
            "class A:\n    def __init__(self):\n        self.retry_count = 0\n",
            "def send(adapter, o):\n    return adapter.place(o, retry=True)\n",
            "class B:\n    def place(self, o, retry=0):\n        return o\n")):
        with tempfile.TemporaryDirectory() as tmp:
            _copy_repo(tmp)
            _write_tmp_file(tmp, f"ops/adapters/r{i}.py", text)
            code, out, _ = _run(tmp)
            assert code == 1 and "S11" in out, (i, code, out)


def test_selfcheck_s15_kwonly_start_blocked():
    """门禁 P4 扩展验证：`def bars(self, m, c, *, start, end, …)` 改写 start 必须拦。"""
    wrapped = ("class W:\n    def __init__(self, r, floor):\n        self.r, self.f = r, floor\n"
               "    def bars(self, m, c, *, start, end, freq='1d', as_of=None):\n"
               "        start = max(start, self.f)\n        return self.r.bars(m, c, start, end)\n")
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "core/backtest/wrapped_kw.py", wrapped)
        code, out, _ = _run(tmp)
        assert code == 1 and "S15" in out, (code, out)


def test_selfcheck_s15_module_fn_and_daily_dates():
    """门禁26#2/#22：模块级 def daily_dates(start,…) 改写 start 也要拦。"""
    txt = "def daily_dates(start, end, as_of=None):\n    start = '2024-12-01'\n    return [start, end]\n"
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "core/backtest/daywrap.py", txt)
        code, out, _err = _run(tmp)
        assert code == 1 and "S15" in out, (code, out)


def test_selfcheck_s13_non_rate_floats_allowed():
    """门禁26#18：(0,1) 非费率语义浮点不再误伤；rate 语义位仍拦。"""
    ok = "TOL = 1e-9\nHALF = 0.5\ndef scale(x, factor=0.5):\n    return x * factor\n"
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "cost/tols.py", ok)
        code, out, _ = _run(tmp)
        assert code == 0, (code, out)
    bad = "BUY_RATE = 0.001\n"
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "cost/badr.py", bad)
        code, out, _ = _run(tmp)
        assert code == 1 and "S13" in out, (code, out)


def test_selfcheck_s12_cross_function_same_name_ok():
    """门禁26#19：污点按函数作用域——另一函数同名变量入 execute 不再冤枉。"""
    txt = ("class S:\n    def fetch(self, *a):\n        return []\n"
           "def _fetch(src):\n    bars = src.fetch()\n    return bars\n"
           "def _persist(conn):\n    bars = [1, 2]\n    conn.execute('INSERT INTO t VALUES (?)', bars)\n")
    with tempfile.TemporaryDirectory() as tmp:
        _copy_repo(tmp)
        _write_tmp_file(tmp, "feed/scoped.py", txt)
        code, out, _ = _run(tmp)
        assert code == 0, (code, out)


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
