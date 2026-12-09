"""真实 HTTP 错位风暴：零崩溃 + 拒写尾延迟预算（p99 ≤ 50ms）+ 并发争用零双成。

前置：先起真实服务
    BYTEFENCE_DB=/tmp/bf05_live.sqlite \
      python -m uvicorn backend.bytefence.app:app --host 127.0.0.1 --port 14711
运行：
    python -I scripts/verify_crc_misalign_storm.py
权威第二轴口径：串行 300 次错位投喂 + 8 线程并发 160 次，全部隔离、正式册零增。
"""
import json, time, statistics, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

BASE = "http://127.0.0.1:14711"

def login():
    req = urllib.request.Request(BASE + "/api/fence/session/enter",
        data=json.dumps({"username": "fence01", "password": "fence01"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    return json.load(urllib.request.urlopen(req))["token"]

TOK = login()
sreq = urllib.request.Request(BASE + "/api/fence/samples", headers={"Authorization": "Bearer " + TOK})
samps = {s["sample_code"]: s["hex_preview"] for s in json.load(urllib.request.urlopen(sreq))}
MIS, MISB = samps["SMP-CRC-MIS-05"], samps["SMP-CRC-MIS-05B"]

def official_total():
    req = urllib.request.Request(BASE + "/api/fence/records?session_code=DEC-2508A",
                                 headers={"Authorization": "Bearer " + TOK})
    return len(json.load(urllib.request.urlopen(req)))

def fire(hx):
    body = json.dumps({"session_code": "DEC-2508A", "hex_body": hx}).encode()
    req = urllib.request.Request(BASE + "/api/fence/codec/crc-misalign/block", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + TOK)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())
            return (time.perf_counter() - t0) * 1000.0, r.status, data.get("outcome"), len(data.get("official_ids", []))
    except urllib.error.HTTPError as e:
        return (time.perf_counter() - t0) * 1000.0, e.code, "HTTP_ERROR", 0

before = official_total()
N = 300
frames = [MIS, MISB]

# 串行风暴：测尾延迟
lat, statuses, outcomes, official_writes = [], [], [], []
t_start = time.perf_counter()
for i in range(N):
    ms, code, outcome, writes = fire(frames[i % 2])
    lat.append(ms); statuses.append(code); outcomes.append(outcome); official_writes.append(writes)
wall = time.perf_counter() - t_start

lat_sorted = sorted(lat)
def pct(p): return lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * p))]
p50, p95, p99, pmax = pct(0.50), pct(0.95), pct(0.99), max(lat)
crashes = sum(1 for c in statuses if c != 200)
mis_isolated = sum(1 for o in outcomes if o == "isolated_misaligned")
total_official = sum(official_writes)

print(f"串行风暴 N={N}  墙钟 {wall:.2f}s  吞吐 {N/wall:.0f} req/s")
print(f"  HTTP 非200(崩溃)={crashes}  隔离={mis_isolated}  正式写入次数={total_official}")
print(f"  拒写延迟 ms  p50={p50:.2f}  p95={p95:.2f}  p99={p99:.2f}  max={pmax:.2f}")

# 并发争用：8 线程 × 两路错位，禁止双双入册
def concurrent_round():
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(fire, [MIS, MISB] * 16))
    return res
rounds = [concurrent_round() for _ in range(5)]
concr_official = sum(w for r in rounds for *_, w in [(x[0], x[1], x[2], x[3]) for x in r])
concr_crash = sum(1 for r in rounds for x in r if x[1] != 200)
concr_iso = sum(1 for r in rounds for x in r if x[2] == "isolated_misaligned")

after = official_total()
print(f"并发 5 轮 ×32 = 160 次：崩溃={concr_crash} 隔离={concr_iso} 正式写入={concr_official}")
print(f"正式册 风暴前={before} 风暴后={after} 增量={after-before}")

ok = True
def report(name, cond, extra=""):
    global ok
    print(("PASS" if cond else "FAIL"), name, extra); ok = ok and cond

report("零崩溃(串行)", crashes == 0)
report("串行全部识别为错位隔离", mis_isolated == N)
report("串行正式册零写入", total_official == 0)
report("p99 拒写尾延迟 ≤ 50ms", p99 <= 50.0, f"{p99:.2f}ms")
report("最大延迟 ≤ 120ms", pmax <= 120.0, f"{pmax:.2f}ms")
report("并发零崩溃", concr_crash == 0)
report("并发两路错位无双双入册", concr_official == 0)
report("并发全部隔离", concr_iso == 160)
report("风暴全程正式册零增", after == before, f"{before}->{after}")

# 看板终态
req = urllib.request.Request(BASE + "/api/fence/perf/snapshot", headers={"Authorization": "Bearer " + TOK})
snap = json.load(urllib.request.urlopen(req))
report("看板错位计数 >= 风暴量", snap["crc_misalign_count"] >= N, str(snap["crc_misalign_count"]))
report("看板终态不假绿 all_ok=False", snap["budget"]["all_ok"] is False)

print("\n==== 真实 HTTP 错位风暴：", "全部达标" if ok else "存在未达标项", "====")
raise SystemExit(0 if ok else 1)
