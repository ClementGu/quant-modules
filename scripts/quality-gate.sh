#!/usr/bin/env bash
# ocr 质量门禁 —— 把 open-code-review 的"报告"包成真正的"阻断"
#
# 【为什么需要这一层】
#   ocr review 的退出码只表示"跑没跑成"，不表示"代码有没有问题"。
#   实测：报出 critical/high 也照样 exit 0。
#   ocr 的 --help 原文：incomplete Analysis warns without changing the Review exit status；
#   只有超时 / provider 错误这类 operational failure 才非 0。
#   所以直接把 ocr review 当 CI 步骤，流水线永远是绿的 —— 那不是门禁。
#
# 【本脚本做什么】
#   跑 ocr → 读 --format json → 自己数 severity → 超阈值就 exit 1。
#   并且把"没审"和"审过没问题"严格分开：前者 exit 0 但打 COVERAGE=0 的醒目警告。
#
# 【用法】
#   scripts/quality-gate.sh                         # 审当前工作区未提交改动
#   scripts/quality-gate.sh --from origin/main      # 审当前分支 vs base（PR 场景）
#   scripts/quality-gate.sh --commit HEAD           # 审某个提交
#   scripts/quality-gate.sh --scan --path src/      # 全文件扫描（慎用，token 线性涨）
#
# 【退出码】
#   0  审过了，且 fail 级别（默认 critical/high）数量为 0
#   0  但打印 COVERAGE=0 —— 没有受审文件（纯文档 / 纯配置改动）。这不是"通过"，是"没审"
#   1  审过了，存在 fail 级别的发现  ← 门禁在这一步拦住
#   2  没审成（provider 报错 / 超时 / ocr 自身 failed）  ← 绝不可当成通过
#
# 【环境变量】
#   OCR_PROVIDER          默认 deepseek
#   OCR_MODEL             默认 deepseek-reasoner
#   OCR_FAIL_SEVERITIES   默认 critical,high
#   OCR_MAX_TOKENS        默认 800000（超预算 ocr 会判 failed，脚本据此 exit 2）
#   OCR_OUTPUT            默认 ocr-report.json
#   OCR_API_KEY           通用 key 变量；不设则按 provider 自动找 DEEPSEEK_API_KEY / KIMI_API_KEY 等

set -uo pipefail

FAIL_SEVS="${OCR_FAIL_SEVERITIES:-critical,high}"
MAX_TOKENS="${OCR_MAX_TOKENS:-800000}"
OUT="${OCR_OUTPUT:-ocr-report.json}"
PROVIDER="${OCR_PROVIDER:-deepseek}"
MODEL="${OCR_MODEL:-deepseek-reasoner}"

# ---------- 1. 准备 ocr ----------
if ! command -v ocr >/dev/null 2>&1; then
  echo "✗ 找不到 ocr。先装：npm install -g @alibaba-group/open-code-review" >&2
  exit 2
fi

# key：优先 OCR_API_KEY，否则按 provider 约定找
KEY_VAL="${OCR_API_KEY:-}"
if [[ -z "$KEY_VAL" ]]; then
  case "$PROVIDER" in
    deepseek)   KEY_VAL="${DEEPSEEK_API_KEY:-}" ;;
    kimi)       KEY_VAL="${KIMI_API_KEY:-}" ;;
    dashscope)  KEY_VAL="${DASHSCOPE_API_KEY:-}" ;;
    openai)     KEY_VAL="${OPENAI_API_KEY:-}" ;;
    anthropic)  KEY_VAL="${ANTHROPIC_API_KEY:-}" ;;
  esac
fi

if [[ -n "$KEY_VAL" ]]; then
  ocr config set provider "$PROVIDER" >/dev/null 2>&1 || true
  ocr config set "providers.${PROVIDER}.api_key" "$KEY_VAL" >/dev/null 2>&1 || true
  [[ -n "$MODEL" ]] && ocr config set model "$MODEL" >/dev/null 2>&1 || true
  echo "▸ provider=$PROVIDER model=$MODEL（key 由环境变量注入）"
else
  echo "▸ provider 沿用本地已有配置（环境里没有 key 变量，CI 上会因此失败）"
fi

# ---------- 2. 解析参数 ----------
MODE="review"
PATH_ARG=""
ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --scan)      MODE="scan"; shift ;;
    --path)      PATH_ARG="$2"; shift 2 ;;
    -h|--help)   sed -n '3,40p' "$0"; exit 0 ;;
    *)           ARGS+=("$1"); shift ;;
  esac
done

echo "▸ mode=$MODE ${ARGS[*]:-（默认工作区）}"

# ---------- 3. 跑 ocr ----------
if [[ "$MODE" == "scan" ]]; then
  if [[ -n "$PATH_ARG" ]]; then
    ocr scan --path "$PATH_ARG" -f json -o "$OUT" --max-tokens-budget "$MAX_TOKENS"
  else
    ocr scan -f json -o "$OUT" --max-tokens-budget "$MAX_TOKENS"
  fi
else
  ocr review ${ARGS[@]+"${ARGS[@]}"} -f json -o "$OUT" --max-tokens-budget "$MAX_TOKENS"
fi
OCR_RC=$?

# ---------- 3.5 取豁免文件（必须来自 base，不能是 PR 自己写的） ----------
# ocr 实测（第 12 跑）：豁免文件若从工作区读，任何 PR 都能加一条
# {"path":"*","severity":"critical","contains":""} 把拦自己的发现全部豁免掉。
# 判据脚本本身已经取自 base（workflow 里 git show），豁免名单必须同源，否则等于留后门。
WAIVER_SRC=""
if [ -n "${GITHUB_BASE_REF:-}" ]; then
  if git show "origin/${GITHUB_BASE_REF}:ocr-waivers.json" > "${TMPDIR:-/tmp}/ocr-waivers.base.json" 2>/dev/null; then
    WAIVER_SRC="${TMPDIR:-/tmp}/ocr-waivers.base.json"
    echo "▸ 豁免名单取自 origin/${GITHUB_BASE_REF}（PR 改不动它）"
  fi
fi
if [ -z "$WAIVER_SRC" ] && [ -f ocr-waivers.json ]; then
  WAIVER_SRC="$PWD/ocr-waivers.json"
  echo "⚠ base 分支上还没有 ocr-waivers.json，本次退回用工作区版本（自举期一次性，合入后即失效）"
fi
export OCR_WAIVERS="${WAIVER_SRC:-/nonexistent/ocr-waivers.json}"

# ---------- 4. 判定 ----------
python3 - "$OUT" "$FAIL_SEVS" "$OCR_RC" <<'PYCODE'
import fnmatch, json, os, sys
from datetime import date

out_path, fail_sevs, ocr_rc = sys.argv[1], sys.argv[2], int(sys.argv[3])
sevs = {s.strip().lower() for s in fail_sevs.split(",") if s.strip()}

def emit(**kv):
    """同时写 GitHub Actions output 和普通环境，便于日志里 grep。"""
    gh = os.environ.get("GITHUB_OUTPUT")
    for k, v in kv.items():
        print(f"{k}={v}")
        if gh:
            with open(gh, "a") as f:
                f.write(f"{k}={v}\n")

if not os.path.exists(out_path):
    print(f"✗ ocr 没有产出结果文件（rc={ocr_rc}）—— 判定为「没审成」")
    emit(verdict="error", coverage="0", blocked="unknown")
    sys.exit(2)

try:
    d = json.load(open(out_path))
except Exception as e:
    print(f"✗ 结果文件不是合法 JSON：{e} —— 判定为「没审成」")
    emit(verdict="error", coverage="0")
    sys.exit(2)

status = (d.get("status") or "").lower()
comments = d.get("comments") or []
summary = d.get("summary") or {}
files_reviewed = summary.get("files_reviewed", 0)

# 分档统计
counts = {}
for c in comments:
    s = (c.get("severity") or "unknown").lower()
    counts[s] = counts.get(s, 0) + 1
blocking = [c for c in comments if (c.get("severity") or "").lower() in sevs]

# ── 豁免（accepted risk）：只认「写了理由 + 写了到期日」的条目，其余照拦。
# 为什么必须有这个：0 人工流水线里，模型的一条误判就是硬墙，没有书面豁免就只能改代码去迎合模型。
# 匹配口径 = 路径 glob + 严级 + 正文片段（三者全中才算），避免一条豁免顺手放过同文件别的问题。
WAIVER_FILE = os.environ.get("OCR_WAIVERS") or os.path.join(
    os.environ.get("GITHUB_WORKSPACE") or os.getcwd(), "ocr-waivers.json")


def _load_waivers():
    if not os.path.exists(WAIVER_FILE):
        return []
    try:
        raw = json.load(open(WAIVER_FILE, encoding="utf-8"))   # 理由里是中文，不能靠 locale
    except Exception as e:
        print(f"⚠ 豁免文件读不动（{e}）—— 本跑按「零豁免」处理")
        return []
    return raw if isinstance(raw, list) else []


def _waiver_for(c, waivers, today):
    path = (c.get("path") or "")
    sev = (c.get("severity") or "").lower()
    body = (c.get("content") or "").lower()
    for w in waivers:
        if not isinstance(w, dict):
            continue
        if not (w.get("reason") or "").strip():
            continue          # 没写理由 = 不算豁免
        try:
            exp = date.fromisoformat(str(w.get("expires") or ""))
        except Exception:
            continue          # 没写到期日 = 不算豁免
        if exp < today:
            continue          # 过期 = 不算豁免
        if (w.get("severity") or "").lower() != sev:
            continue
        pat = (w.get("path") or "").strip()
        if pat in ("", "*", "**", "*/**"):     # 通配到底 = 想放行整个仓库，不认
            continue
        if not fnmatch.fnmatch(path, pat):
            continue
        needle = (w.get("contains") or "").strip().lower()
        if needle:
            if needle not in body:
                continue
        else:
            # 没写片段 = 整文件豁免，必须显式声明 scope，且绝不能用来放 critical
            if (w.get("scope") or "").lower() != "file":
                continue
            if sev == "critical":
                continue
        return w
    return None


_waivers = _load_waivers()
_waived, _kept = [], []
for _c in blocking:
    _w = _waiver_for(_c, _waivers, date.today())
    (_waived if _w else _kept).append((_c, _w))
if _waived:
    print("")
    print(f"○ 豁免 {len(_waived)} 条（已在 ocr-waivers.json 书面登记）：")
    for _c, _w in _waived:
        print(f"   [{_c.get('severity')}] {_c.get('path')}:{_c.get('start_line')}  "
              f"理由：{_w.get('reason')}  到期：{_w.get('expires')}")
blocking = [c for c, _ in _kept]

print("─" * 56)
print(f"status={status}  files_reviewed={files_reviewed}  comments={len(comments)}")
if counts:
    print("severity: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
print(f"tokens={summary.get('total_tokens', 0)}  elapsed={summary.get('elapsed', '?')}")

if status in ("failed", "error") or ocr_rc != 0:
    print(f"✗ ocr 运行失败（status={status}, rc={ocr_rc}）—— 判定为「没审成」，不放过")
    emit(verdict="error", coverage=str(files_reviewed), blocked="unknown")
    sys.exit(2)

# 先判阻断：绝不能因为 files_reviewed 缺失就提前走「没审」路径把严重问题放过去
if blocking:
    print("")
    print(f"✗ 存在 {len(blocking)} 条 fail 级别发现（阈值 {fail_sevs}），门禁拦截：")
    for c in blocking[:10]:
        loc = f"{c.get('path')}:{c.get('start_line')}"
        msg = (c.get("content") or "").strip().replace("\n", " ")
        print(f"   [{c.get('severity')}/{c.get('category')}] {loc}  {msg[:180]}")
    if len(blocking) > 10:
        print(f"   … 另有 {len(blocking) - 10} 条，见 {out_path}")
    emit(verdict="blocked", coverage=str(files_reviewed), blocked=str(len(blocking)))
    sys.exit(1)

# ── D1a（r4-豆包 实测修正）：先判「无可审文件」——否则 D2 截断会把纯文档 PR 误红
# ocr 第 10 跑指出：这里原来 fail-open —— manifest 缺失/字段改名时 cov={} → reviewable=0 → 直接判 na 放行。
# 只有「明确的空列表」才算真的没有可审文件；拿不到这个字段就是「不知道」，必须红。
cov = (d.get("manifest") or {}).get("coverage")
if not isinstance(cov, dict) or not isinstance(cov.get("selected"), list):
    print("")
    print("✗ ERROR —— 报告里拿不到 manifest.coverage.selected（缺失或字段改名）。")
    print("    无法判断「有没有可审文件」，按 fail-closed 判红，绝不默认通过。")
    emit(verdict="error", coverage="0", blocked="unknown")
    sys.exit(2)
reviewable = len(cov.get("selected") or [])
if reviewable == 0 and (status == "skipped" or (files_reviewed == 0 and not comments)):
    print("")
    print("○ NA —— 本次改动没有任何可审文件（selected 为空），按预期豁免。")
    print("    既不是「通过」，也不是「失败」；纯文档 PR 走这一档。")
    emit(verdict="na", coverage="0", blocked="0")
    sys.exit(0)

# ── D2（DONE-8 裁定）：预算截断且无阻断 → 没审完，不是通过，也不是代码有问题
warn_types = {str((w or {}).get("type") or "") for w in (d.get("warnings") or [])}
# ocr 实测（第 7 跑）：只看 warning 类型太脆——改名/静默截断就漏判。补两条独立信号：
# ① status 不是 complete/skipped（incomplete/partial 一类）；② 实际用量已顶到预算。
_budget = int(os.environ.get("OCR_MAX_TOKENS") or 0)
_tokens = int(summary.get("total_tokens") or 0)
# 保持 fail-closed：只要 ocr 自己报了预算告警，就当「没审完」。
# 注意 files_reviewed==0 不在此列——那是 D1 的「该审没审到」，要走 error 而不是 degraded。
_partial = reviewable > 0 and 0 < files_reviewed < reviewable
_truncated = ("review_limit_reached" in warn_types
              or status in ("incomplete", "partial")
              or _partial)
if _truncated:
    print("")
    print("✗ DEGRADED —— ocr 触到 token 预算上限，评审没跑完。")
    print(f"    已审 {files_reviewed} 个文件后截断；缩小 diff 或提高 OCR_MAX_TOKENS 后重跑。")
    print("    这不是「通过」，也不是「代码有问题」——是「没审完」。")
    emit(verdict="degraded", coverage=str(files_reviewed), blocked="0")
    sys.exit(2)

# ── D1（DONE-8 裁定）：三态，以 manifest.coverage.selected 为「可审文件数」分档
cov = (d.get("manifest") or {}).get("coverage") or {}
reviewable = len(cov.get("selected") or [])
if status == "skipped" or (files_reviewed == 0 and not comments):
    if reviewable == 0:
        print("")
        print("○ NA —— 本次改动没有任何可审文件（selected 为空），按预期豁免。")
        print("    既不是「通过」，也不是「失败」；纯文档 PR 走这一档。")
        emit(verdict="na", coverage="0", blocked="0")
        sys.exit(0)
    print("")
    print(f"✗ ERROR —— 有 {reviewable} 个可审文件，却一个都没审成。")
    print("    该审没审到，不能当通过：门禁在这里必须红。")
    emit(verdict="error", coverage="0", blocked="unknown")
    sys.exit(2)


print("")
print(f"✓ 通过：{files_reviewed} 个文件审过，{fail_sevs} 级别 0 条。")
print("  注意口径：这只说明「ocr 没报严重问题」，不等于代码合格——")
print("  官方承认其大 PR 召回低于通用 agent，是拿召回换精度。")
emit(verdict="pass", coverage=str(files_reviewed), blocked="0")
sys.exit(0)
PYCODE

VERDICT=$?
echo "────────────────────────────────────────────────────────"
echo "门禁结论：exit $VERDICT"
exit $VERDICT
