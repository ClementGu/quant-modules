"""selfcheck 静态扫描（详设 v3.2.6 §7）。AST + 正则双通道，exit 0/1/2。"""

import ast
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# G2/C-v3.2-9：时钟唯一入口白名单（改白名单=改代码=要单）。
CLOCK_ALLOWLIST = {"core.context.system_now"}

SCAN_PY_GLOBS = [
    "core/*.py",
    "selector/*.py",
    "combos/*.py",
    "modules/*/*.py",
    "scripts/run.py",
    "scripts/selector.py",
    # 第4单（设计 v2.3 §9）：回测与操作层纳入同一套扫描；目录不存在时 glob 为空，规则不生效
    "core/backtest/*.py",
    "scripts/backtest.py",
    "ops/*.py",
    "ops/adapters/*.py",
    "scripts/ops.py",
    # 第4单千问接手：S12/S13 的扫描目录接入（设计 §9；豆包分支只写了 S10/S11/S15）
    "feed/*.py",
    "cost/*.py",
]

# §7-1：设计原文正则的尾部 \b 在 * 后要求右侧为单词字符，而真实 SQL 的 SELECT * FROM 在 * 后是空格，
# 故去掉尾部 \b，按意图拦 SELECT *（准则10 点名）。
_SELECT_STAR_RE = re.compile(r"\bselect\s+\*", re.IGNORECASE)
_RAISE_SQLITE_RE = re.compile(r"raise\s+sqlite3\.")
_RANDOM_CALL_RE = re.compile(r"\brandom\.(random|randint|randrange|choice|choices|uniform|shuffle|sample)\b")
_RANDOM_RANDOM_CTOR_RE = re.compile(r"\brandom\.Random\(\s*\)")
_RANDOM_SEED_RE = re.compile(r"\brandom\.seed\s*\(")
_ABS_PATH_RE = re.compile(r"/(Users|home|root)/[A-Za-z0-9_.-]+")
_KEY_RE = re.compile(r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY)")
_PORT_RE = re.compile(r"\b(?:127\.0\.0\.1|localhost|0\.0\.0\.0):\d{2,5}\b")


def _relpath(f):
    return os.path.relpath(f, REPO_ROOT)


def _module_path(f):
    rel = _relpath(f)
    return rel[:-3].replace(os.sep, ".") if rel.endswith(".py") else rel.replace(os.sep, ".")


def _py_files():
    files = set()
    for pattern in SCAN_PY_GLOBS:
        files.update(glob.glob(os.path.join(REPO_ROOT, pattern)))
    return sorted(files)


def _read(f):
    with open(f, encoding="utf-8") as fh:
        return fh.read()


def _is_clock_call(node):
    f = node.func
    if isinstance(f, ast.Name) and f.id in ("now", "time"):   # now() / from time import time; time()
        return True
    if isinstance(f, ast.Attribute):
        if f.attr in ("now", "today", "utcnow"):              # datetime.now/date.today/datetime.utcnow
            return True
        if f.attr == "time" and isinstance(f.value, ast.Name) and f.value.id == "time":
            return True
    return False


def _clock_fq_names(tree, module_path):
    results = []

    class V(ast.NodeVisitor):
        def __init__(self):
            self.stack = []

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_AsyncFunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node):
            if _is_clock_call(node):
                fname = self.stack[-1] if self.stack else None
                results.append(f"{module_path}.{fname}" if fname else module_path)
            self.generic_visit(node)

    V().visit(tree)
    return results


def _is_sqlite_exc(node):
    if isinstance(node, ast.Attribute):
        return isinstance(node.value, ast.Name) and node.value.id == "sqlite3"
    if isinstance(node, ast.Name):
        return node.id.startswith("sqlite3")
    if isinstance(node, ast.Tuple):
        return any(_is_sqlite_exc(e) for e in node.elts)
    return False


def check_select_star(files, missing, violations):
    for f in files:
        src = _read(f)
        if _SELECT_STAR_RE.search(src):
            violations.append(f"{_relpath(f)}: SELECT *")


def check_clocks(files, missing, violations):
    for f in files:
        src = _read(f)
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            violations.append(f"{_relpath(f)}: 语法错误 {e}")
            continue
        mp = _module_path(f)
        for fq in _clock_fq_names(tree, mp):
            if fq not in CLOCK_ALLOWLIST:
                violations.append(f"{_relpath(f)}: 时钟调用 {fq}")


def _is_wrap_decorator(decorator_list):
    for d in decorator_list:
        if isinstance(d, ast.Name) and d.id == "_wrap_sqlite":
            return True
        if isinstance(d, ast.Attribute) and d.attr == "_wrap_sqlite":
            return True
    return False


def check_bare_sqlite(files, missing, violations):
    for f in files:
        src = _read(f)
        if _RAISE_SQLITE_RE.search(src):
            violations.append(f"{_relpath(f)}: raise sqlite3.* 裸抛")
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            violations.append(f"{_relpath(f)}: 语法错误 {e}")
            continue
        rel = _relpath(f)

        class V(ast.NodeVisitor):
            def __init__(self):
                self.wrapped = []   # 每层函数的 @_wrap_sqlite 状态

            def visit_FunctionDef(self, node):
                self.wrapped.append(_is_wrap_decorator(node.decorator_list))
                self.generic_visit(node)
                self.wrapped.pop()

            def visit_AsyncFunctionDef(self, node):
                self.wrapped.append(_is_wrap_decorator(node.decorator_list))
                self.generic_visit(node)
                self.wrapped.pop()

            def visit_Try(self, node):
                for handler in node.handlers:
                    if handler.type is not None and _is_sqlite_exc(handler.type):
                        for sub in ast.walk(handler):
                            if isinstance(sub, ast.Raise) and sub.exc is None:
                                # 经 @_wrap_sqlite 包装的方法，裸 re-raise 会被映射器接住，放行
                                if not (self.wrapped and self.wrapped[-1]):
                                    violations.append(f"{rel}: except sqlite3.* 后裸 raise 原异常")
                self.generic_visit(node)

        V().visit(tree)


def check_module_write_api(files, missing, violations):
    for f in files:
        rel = _relpath(f)
        if not re.match(r"modules/[^/]+/impl\.py$", rel):
            continue
        src = _read(f)
        if "AnalyticsStore" in src:
            violations.append(f"{rel}: 模块引用 AnalyticsStore（写库 API）")
        if re.search(r"sqlite3\.connect", src):
            violations.append(f"{rel}: 模块裸 sqlite3.connect")


def check_random(files, missing, violations):
    for f in files:
        src = _read(f)
        if _RANDOM_RANDOM_CTOR_RE.search(src):
            violations.append(f"{_relpath(f)}: random.Random() 无 seed")
        elif _RANDOM_CALL_RE.search(src) and not _RANDOM_SEED_RE.search(src):
            violations.append(f"{_relpath(f)}: random 无显式 seed")


def check_module_yaml(files, missing, violations):
    try:
        from core.module import load_module_yaml
    except SyntaxError:
        return  # 语法错误已由 check_clocks 上报
    base = os.path.join(REPO_ROOT, "modules")
    for d in sorted(os.listdir(base)):
        dpath = os.path.join(base, d)
        if not os.path.isdir(dpath):
            continue
        yaml_path = os.path.join(dpath, "module.yaml")
        if not os.path.isfile(yaml_path):
            if os.path.isfile(os.path.join(dpath, "impl.py")):
                violations.append(f"modules/{d}: 缺 module.yaml")
            continue
        try:
            load_module_yaml(yaml_path)
        except Exception as e:
            violations.append(f"modules/{d}/module.yaml: {e}")


def check_thresholds_param_conflict():
    """C-v3.2.9-3：params_schema 顶层 smooth/pct_window 与 thresholds 内联 dict 同名键
    显式写死但不等 → exit 2 thresholds_param_conflict（单一真相源 = params_schema；
    加载时覆盖同名键，但两处显式漂移必须被拦，防改一处忘另一处）。
    """
    import yaml
    conflicts = []
    base = os.path.join(REPO_ROOT, "modules")
    for d in sorted(os.listdir(base)):
        yaml_path = os.path.join(base, d, "module.yaml")
        if not os.path.isdir(os.path.join(base, d)) or not os.path.isfile(yaml_path):
            continue
        try:
            with open(yaml_path, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception:
            continue  # 解析失败由 check_module_yaml 上报
        if not isinstance(data, dict):
            continue  # module.yaml 顶层非 dict（list/标量）：由 check_module_yaml 上报，此处不 AttributeError
        schema = data.get("params_schema")
        if not isinstance(schema, dict):
            continue
        thresholds_spec = schema.get("thresholds")
        if not isinstance(thresholds_spec, dict):
            continue
        th_default = thresholds_spec.get("default")
        if not isinstance(th_default, dict):
            continue
        for key in ("smooth", "pct_window"):
            top = schema.get(key)
            if isinstance(top, dict) and "default" in top and key in th_default:
                if top["default"] != th_default[key]:
                    conflicts.append(
                        f"modules/{d}/module.yaml: params_schema.{key}={top['default']!r} "
                        f"与 thresholds.{key}={th_default[key]!r} 不等"
                    )
    return conflicts


def check_field_contract(files, missing, violations):
    import sqlite3
    import yaml
    try:
        from core.signal import Signal
        import core.analytics as analytics
    except SyntaxError:
        return  # 语法错误已由 check_clocks 上报

    fc_path = os.path.join(REPO_ROOT, "contracts", "analytics", "field_contract.yaml")
    m1_path = os.path.join(analytics._MIGRATIONS_DIR, "0001_analytics.sql")
    if not os.path.isfile(fc_path):
        missing.append("contracts/analytics/field_contract.yaml")
        return
    if not os.path.isfile(m1_path):
        missing.append("migrations/0001_analytics.sql")
        return

    with open(fc_path, encoding="utf-8") as f:
        contract = yaml.safe_load(f)
    fields = set(contract["tables"]["sig"]["fields"])
    signal_fields = set(Signal.__dataclass_fields__)
    expected = (signal_fields - {"tags", "trace"}) | {"tags_json", "trace_json", "run_id"}
    if fields != expected:
        violations.append(f"field_contract sig 字段与 Signal 不一致: {fields ^ expected}")
    if "weak" in fields:
        violations.append("field_contract 含 weak 列")

    with open(m1_path, encoding="utf-8") as f:
        m1 = f.read()
    conn = sqlite3.connect(":memory:")
    conn.executescript(m1)
    ddl_cols = {row[1] for row in conn.execute("PRAGMA table_info(sig)")}
    conn.close()
    if ddl_cols != fields:
        violations.append(f"DDL sig 列与 field_contract 不一致: {ddl_cols ^ fields}")

    # 第4单（设计 v2.3 §3.9）：每张表主键须在字段表内；回测四表的建表语句须与契约逐列一致
    for table, spec in contract["tables"].items():
        table_fields = set(spec.get("fields") or {})
        if not set(spec.get("pk") or []) <= table_fields:
            violations.append(f"field_contract {table} 主键不在字段表内: {set(spec['pk']) - table_fields}")
    m6_path = os.path.join(analytics._MIGRATIONS_DIR, "0006_backtest.sql")
    if not os.path.isfile(m6_path):
        missing.append("migrations/0006_backtest.sql")
        return
    conn = sqlite3.connect(":memory:")
    conn.executescript(_read(m6_path))
    for table in ("bt_run", "bt_day", "bt_trade", "bt_metric"):
        ddl_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        spec6 = (contract.get("tables") or {}).get(table)
        if spec6 is None:   # 门禁 P19：契约缺表/改名 → 明确违规，不再 KeyError 崩栈
            violations.append(f"field_contract 缺表 {table}（bt 迁移列核对无法进行）")
            continue
        contract_cols = set(spec6.get("fields") or {})
        if ddl_cols != contract_cols:
            violations.append(f"DDL {table} 列与 field_contract 不一致: {ddl_cols ^ contract_cols}")
    conn.close()


def _calls_named(tree, name):
    """遍历 tree，产出名为 name 的 ast.Call 节点（循环/异常归属另由
    _inside_loop_or_try 判定）。门禁26#3：旧 docstring 谎报返回元组。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            if called == name:
                yield node


def _inside_loop_or_try(tree, target):
    """target 是否处在循环或「带 except 处理」的 try 内部。
    门禁26#10：try/finally（无 handler）不存在吞异常重试，不得计入 S11 射程；
    AsyncFor 同为循环。"""
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)) or \
                (isinstance(node, ast.Try) and node.handlers):
            for sub in ast.walk(node):
                if sub is target and sub is not node:
                    return True
    return False


def check_ops_place_scope(files, missing, violations):
    """S10：ops/ 内除 adapters/ 外不得出现 place( 调用（下单只能经适配器）。"""
    for f in files:
        rel = _relpath(f).replace(os.sep, "/")
        if not rel.startswith("ops/") or rel.startswith("ops/adapters/"):
            continue
        try:
            tree = ast.parse(_read(f))
        except SyntaxError:
            continue  # 语法错误已由 check_clocks 上报
        if any(True for _ in _calls_named(tree, "place")):
            violations.append(f"{rel}: S10 操作层直接调用 place(")


def check_adapters_no_retry(files, missing, violations):
    """S11：ops/adapters/ 内不得重试下单：place( 不得在循环或异常处理块内，不得出现 retry 命名。"""
    for f in files:
        rel = _relpath(f).replace(os.sep, "/")
        if not rel.startswith("ops/adapters/"):
            continue
        try:
            tree = ast.parse(_read(f))
        except SyntaxError:
            continue
        for call in _calls_named(tree, "place"):
            if _inside_loop_or_try(tree, call):
                violations.append(f"{rel}: S11 place( 位于循环或异常处理块内（疑似重试）")
        for node in ast.walk(tree):
            names = [getattr(node, "name", None), getattr(node, "id", None),
                     getattr(node, "attr", None)]                      # self.retry=0 形态
            if isinstance(node, ast.keyword):
                names.append(node.arg)                                 # place(retry=…) 形态
            if isinstance(node, ast.arg):
                names.append(node.arg)                                 # def place(…, retry=0) 形参
            hit = [n for n in names if isinstance(n, str) and "retry" in n.lower()]
            if hit:
                violations.append(f"{rel}: S11 适配器出现 retry 命名 {hit[0]!r}")


def check_backtest_no_reader_wrap(files, missing, violations):
    """S15：core/backtest/ 内不得包装行情读取器并改写读取起始日期（回测必须读到起点之前的历史）。"""
    for f in files:
        rel = _relpath(f).replace(os.sep, "/")
        if not rel.startswith("core/backtest/"):
            continue
        try:
            tree = ast.parse(_read(f))
        except SyntaxError:
            continue
        # 门禁26#22/#2：daily_dates 同为 reader 协议带 start 的方法（clamp 一样截历史）；
        # 模块级同名函数（def bars(start,...) 包装）同扫；self.start=… 属性目标命中。
        _READER_FNS = ("bars", "cross_section", "trading_days", "daily_dates")
        tree0 = ast.parse(_read(f))
        fns = [(getattr(c, "name", "?"), g)
               for c in (n for n in ast.walk(tree0) if isinstance(n, ast.ClassDef))
               for g in c.body] + \
              [("<module>", n) for n in ast.iter_child_nodes(tree0)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for owner, fn in fns:
            if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and fn.name in _READER_FNS):   # 门禁 P35：async def 同扫
                continue
            args = {a.arg for a in list(fn.args.args) + list(fn.args.posonlyargs)
                    + list(fn.args.kwonlyargs)}   # 门禁 P4：kw-only/pos-only 形参同扫
            if "start" not in args:
                continue

            def _hits_start(tg):
                if isinstance(tg, ast.Name):
                    return tg.id == "start"
                if isinstance(tg, ast.Attribute):   # self.start = … 同样改写起点
                    return tg.attr == "start"
                if isinstance(tg, (ast.Tuple, ast.List)):   # start, end = … 元组目标
                    return any(_hits_start(e) for e in tg.elts)
                return False
            for node in ast.walk(fn):
                tgs = []
                if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                    tgs = node.targets if isinstance(node, ast.Assign) else [node.target]
                elif isinstance(node, ast.NamedExpr):              # (start := …)
                    tgs = [node.target]
                elif isinstance(node, (ast.For, ast.AsyncFor)):    # for start in …
                    tgs = [node.target]
                elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                    tgs = [node.optional_vars]
                if any(_hits_start(t) for t in tgs):
                    tag = fn.name if owner == "<module>" else f"{owner}.{fn.name}"
                    violations.append(f"{rel}: S15 {tag} 改写了读取起始日期 start")

def check_hardcoded(files, missing, violations):
    for f in files:
        src = _read(f)
        if _ABS_PATH_RE.search(src):
            violations.append(f"{_relpath(f)}: 硬编码绝对路径")
        if _KEY_RE.search(src):
            violations.append(f"{_relpath(f)}: 硬编码密钥")
        if _PORT_RE.search(src):
            violations.append(f"{_relpath(f)}: 硬编码端口")


def check_feed_no_raw_persist(files, missing, violations):
    """S12：fetch 原始结果变量直接流入 execute/print → 拦（必须先过清洗/映射）。

    门禁26#19：污点集按 FunctionDef 作用域独立收集与检查——跨函数同名不误伤；
    模块级语句视为独立作用域。"""
    for f in files:
        rel = _relpath(f).replace(os.sep, "/")
        if not rel.startswith("feed/"):
            continue
        try:
            tree = ast.parse(_read(f))
        except SyntaxError:
            continue
        scopes = [n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for scope in scopes:
            tainted = set()
            for node in ast.walk(scope):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) \
                        and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "fetch":
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            tainted.add(t.id)
            if not tainted:
                continue
            for node in ast.walk(scope):
                if not isinstance(node, ast.Call):
                    continue
                fn_ = node.func
                fname = fn_.attr if isinstance(fn_, ast.Attribute) else getattr(fn_, "id", None)
                if fname not in ("execute", "print"):
                    continue

                def _flat(xs):
                    for x in xs:
                        if isinstance(x, (ast.Tuple, ast.List)):
                            yield from _flat(x.elts)
                        else:
                            yield x
                args = list(_flat(list(node.args) + [kw.value for kw in node.keywords]))
                if any(isinstance(a, ast.Name) and a.id in tainted for a in args):
                    hit = [a for a in args if isinstance(a, ast.Name) and a.id in tainted][0]
                    violations.append(f"{rel}: S12 fetch 原始 bar {hit.id!r} 直接流入 {fname}(")
                    break


def check_cost_no_rate_literals(files, missing, violations):
    """S13：cost/ 内「费率语义位」出现 0<v<1 字面量 → 拦；费率只能来自 profile。
    门禁26#18：此前任意 (0,1) 浮点全拦——容差 1e-9、对半比 0.5 等合法常量误伤。
    收窄：仅赋值目标名/关键字名/函数形参默认值名含 rate 时才判定。"""
    for f in files:
        rel = _relpath(f).replace(os.sep, "/")
        if not rel.startswith("cost/"):
            continue
        try:
            tree = ast.parse(_read(f))
        except SyntaxError:
            continue
        def _lit01(v):
            return isinstance(v, ast.Constant) and isinstance(v.value, float) and 0 < v.value < 1
        for node in ast.walk(tree):
            hits = []
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and "rate" in t.id.lower() for t in node.targets) \
                    and _lit01(node.value):
                hits.append(node.value.value)
            elif isinstance(node, ast.keyword) and "rate" in (node.arg or "").lower() \
                    and _lit01(node.value):
                hits.append(node.value.value)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = node.args
                names = [x.arg for x in list(a.args) + list(a.kwonlyargs)]
                dflt = list(a.defaults) + [x for x in a.kw_defaults if x is not None]
                off = len(names) - len(a.defaults)
                for i_, nm in enumerate(names):
                    k = i_ - off
                    if "rate" in nm.lower() and 0 <= k < len(a.defaults) and _lit01(a.defaults[k]):
                        hits.append(a.defaults[k].value)
                for nm, dv in zip(a.kwonlyargs, a.kw_defaults):
                    if "rate" in nm.arg.lower() and dv is not None and _lit01(dv):
                        hits.append(dv.value)
            for v in hits:
                violations.append(f"{rel}: S13 费率语义位出现字面量 {v!r}（费率一律来自 cost_profile）")


CHECKS = [
    check_select_star,
    check_clocks,
    check_bare_sqlite,
    check_module_write_api,
    check_random,
    check_module_yaml,
    check_field_contract,
    check_hardcoded,
    # 第4单（设计 v2.3 §9）S10 / S11 / S15；S14 由 check_clocks 覆盖新增的扫描目录
    check_ops_place_scope,
    check_adapters_no_retry,
    check_backtest_no_reader_wrap,
    check_feed_no_raw_persist,
    check_cost_no_rate_literals,
]


def main(argv=None) -> int:
    files = _py_files()
    missing = []
    violations = []
    for check in CHECKS:
        check(files, missing, violations)
    if missing:
        for m in sorted(set(missing)):
            print(f"缺文件: {m}", file=sys.stderr)
        return 2
    conflicts = check_thresholds_param_conflict()
    if conflicts:
        for c in conflicts:
            print(f"thresholds_param_conflict: {c}", file=sys.stderr)
        return 2
    if violations:
        for v in violations:
            print(v)
        return 1
    print("OK selfcheck")
    return 0


if __name__ == "__main__":
    sys.exit(main())
