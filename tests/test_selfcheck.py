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
