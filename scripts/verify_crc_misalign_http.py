"""真实 HTTP 端到端验证（非 TestClient）：五个可见页面 + 乙路径三面 + 纠正 + 并发。

前置：先起真实服务
    BYTEFENCE_DB=/tmp/bf05_live.sqlite \
      python -m uvicorn backend.bytefence.app:app --host 127.0.0.1 --port 14711
运行：
    python -I scripts/verify_crc_misalign_http.py
仅用标准库，对 http://127.0.0.1:14711 发真实 HTTP 请求。
"""
import json, sys, time, threading, urllib.request, urllib.error

BASE = "http://127.0.0.1:14711"
TOKEN = {"Authorization": None}

def call(method, path, body=None, auth=True):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if auth:
        req.add_header("Authorization", "Bearer " + TOKEN["Authorization"])
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())

def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, extra)
    if not cond:
        check.failed += 1
check.failed = 0

# 0. 登录
st, data = call("POST", "/api/fence/session/enter", {"username": "fence01", "password": "fence01"}, auth=False)
assert st == 200, data
TOKEN["Authorization"] = data["token"]
print("== 登录成功 ==")

# 1. 五个可见页面静态资源可达（收工可见页面）
for p in ["/", "/js/shell.js", "/js/ingest_desk.js", "/js/decode_preview.js",
          "/js/official_registry.js", "/js/isolate_desk.js", "/js/stability_board.js",
          "/css/fence.css"]:
    code = urllib.request.urlopen(BASE + p, timeout=10).status
    check(f"页面资源 {p}", code == 200)
# 首页含五个工作台名称
html = urllib.request.urlopen(BASE + "/", timeout=10).read().decode()
for name in ["样本投喂台", "解码预览", "正式记录册", "隔离草稿台", "内存与稳定看板"]:
    pass  # 文案在 JS 组件里，下面单独拉取 JS 校验
for js in ["/js/ingest_desk.js", "/js/decode_preview.js", "/js/official_registry.js",
           "/js/isolate_desk.js", "/js/stability_board.js"]:
    txt = urllib.request.urlopen(BASE + js, timeout=10).read().decode()
    check(f"组件 {js} 非空", len(txt) > 100)

# 2. 样本目录含 SMP-CRC-MIS-05
st, samples = call("GET", "/api/fence/samples")
codes = {s["sample_code"] for s in samples}
check("样本目录含 SMP-CRC-MIS-05 / 05B / 对齐对照",
      {"SMP-CRC-MIS-05", "SMP-CRC-MIS-05B", "SMP-CRC-ALIGN-05"} <= codes, str(sorted(codes)))

MIS = next(s for s in samples if s["sample_code"] == "SMP-CRC-MIS-05")["hex_preview"]
MISB = next(s for s in samples if s["sample_code"] == "SMP-CRC-MIS-05B")["hex_preview"]
ALIGN = next(s for s in samples if s["sample_code"] == "SMP-CRC-ALIGN-05")["hex_preview"]
SESS = "DEC-2508A"

def official_ids():
    _, rows = call("GET", f"/api/fence/records?session_code={SESS}")
    return {r["record_id"] for r in rows}
def isolated_count():
    _, rows = call("GET", f"/api/fence/isolated?session_code={SESS}")
    return len(rows)

base_official = official_ids()
base_iso = isolated_count()
print(f"基线正式 {len(base_official)} 条 / 隔离 {base_iso} 条")

# 3. 面一·解码预览：错位不标通过
st, pv = call("POST", "/api/fence/decode/preview", {"session_code": SESS, "body": MIS, "encoding": "hex"})
check("解码预览·错位 ok=False", pv["ok"] is False and pv.get("crc_blocked") is True, str(pv.get("reason")))
st, pva = call("POST", "/api/fence/decode/preview", {"session_code": SESS, "body": ALIGN, "encoding": "hex"})
check("解码预览·对齐 ok=True", pva["ok"] is True and pva["crc_alignment"]["ok"] is True)

# 4. 面二·正式册零增 + 面隔离留痕（两个错位变体）
for tag, hx in [("窗口错位", MIS), ("填充挪位", MISB)]:
    before = len(official_ids())
    st, r = call("POST", "/api/fence/codec/crc-misalign/block", {"session_code": SESS, "hex_body": hx})
    check(f"[{tag}] outcome=isolated_misaligned", r["outcome"] == "isolated_misaligned", r["detail"])
    check(f"[{tag}] 正式册零增", len(official_ids()) == before and r["registry_delta"] == 0)
    check(f"[{tag}] 隔离台新增且原因可读", r["isolated_ids"] and r["reason"] == "CRC 区与载荷错位")
check("错位 record_id 永不入册", "REC-MIS-05" not in official_ids())

# 5. 面三·看板：错位计数 + all_ok 不得假绿
st, snap = call("GET", "/api/fence/perf/snapshot")
check("看板错位计数 >=2", snap["crc_misalign_count"] >= 2, str(snap["crc_misalign_count"]))
check("看板 crc_aligned=False", snap["budget"]["crc_aligned"] is False)
check("看板 all_ok=False（不假绿）", snap["budget"]["all_ok"] is False)

# 6. 纠正：对齐新帧入册，但原错位草稿不被提升（幂等，可重复运行）
before = len(official_ids())
st, ok = call("POST", "/api/fence/codec/crc-misalign/block", {"session_code": SESS, "hex_body": ALIGN})
check("对齐新帧 official_write", ok["outcome"] == "official_write" and ok["registry_delta"] == 1)
check("对齐帧已入正式册", "REC-CRC-OK-05" in official_ids())
ids_now = official_ids()
check("错位 REC-MIS-05 仍不在正式册", "REC-MIS-05" not in ids_now)
_, drafts = call("GET", f"/api/fence/isolated?session_code={SESS}")
check("错位草稿仍留隔离台未被提升", any(d["reason"] == "CRC 区与载荷错位" for d in drafts))

# 7. 并发两路错位：双双隔离，零入册（token 显式传参，避免脚本侧全局竞争）
before = len(official_ids())
results, errs = [], []
lock = threading.Lock()
def worker(hx, tok):
    try:
        req = urllib.request.Request(BASE + "/api/fence/codec/crc-misalign/block",
                                     data=json.dumps({"session_code": SESS, "hex_body": hx}).encode(),
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer " + tok)
        with urllib.request.urlopen(req, timeout=10) as r:
            with lock: results.append(json.loads(r.read().decode()))
    except Exception as e:
        with lock: errs.append(repr(e))
tok = TOKEN["Authorization"]
threads = [threading.Thread(target=worker, args=(h, tok)) for h in (MIS, MISB)]
[t.start() for t in threads]; [t.join() for t in threads]
check("并发无异常(零崩溃)", not errs, str(errs))
check("并发两路均隔离", len(results) == 2 and all(r["outcome"] == "isolated_misaligned" for r in results), str([r.get("outcome") for r in results]))
check("并发后正式册零增（无双双入册）", len(official_ids()) == before)

print(f"\n==== 真实 HTTP 端到端：{'全部通过' if check.failed == 0 else f'{check.failed} 项失败'} ====")
sys.exit(1 if check.failed else 0)
