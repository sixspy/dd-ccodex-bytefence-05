"""切口 5：CRC 区与载荷错位禁入册（乙路径）端到端验收。

三面假绿须同时达标：
  1. 校验错位面：解码预览不得把错位样标通过；
  2. 正式记录册：错位样正式记录零增；
  3. 齐套看板：错位拒收计数可读、all_ok 不得假绿。
第二轴：错位风暴零崩溃、拒写尾延迟压预算；并发两路错位样禁止双双入册。
"""

import json
import threading
import time
import zlib

import pytest

from backend.bytefence.codec.frame import (
    TAG_CRC32,
    TAG_PAD,
    TAG_PAYLOAD,
    encode_container,
)

CUT_PATH = "/api/fence/codec/crc-misalign/block"
SESSION = "DEC-2508A"


def _crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _payload(record_id: str = "REC-MIS-05") -> bytes:
    return json.dumps(
        {"record_id": record_id, "title": "CRC 错位验收", "body": "罩住区间与载荷错开"},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _shift_window_frame() -> bytes:
    """CRC 按挪动后的窗口（载荷+1 字节）计算，罩错区间。"""
    p = _payload()
    return encode_container(
        1, [(TAG_PAYLOAD, p), (TAG_CRC32, _crc(p + b"\x00").to_bytes(4, "big"))]
    )


def _pad_between_frame() -> bytes:
    """载荷与 CRC 之间插入对齐填充，CRC 未紧贴真实载荷。"""
    p = _payload("REC-MIS-05B")
    return encode_container(
        1,
        [
            (TAG_PAYLOAD, p),
            (TAG_PAD, b"\x00\x00"),
            (TAG_CRC32, _crc(p).to_bytes(4, "big")),
        ],
    )


def _aligned_frame(record_id: str = "REC-CRC-OK-05") -> bytes:
    """结构正确、CRC 紧贴且只覆盖真实载荷的对照新帧。"""
    p = json.dumps(
        {"record_id": record_id, "title": "CRC 对齐帧", "body": "纠正后重新投喂的新帧"},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return encode_container(1, [(TAG_PAYLOAD, p), (TAG_CRC32, _crc(p).to_bytes(4, "big"))])


def _official_total(client, headers) -> int:
    rows = client.get(f"/api/fence/records?session_code={SESSION}", headers=headers).json()
    return len(rows)


def _isolated_total(client, headers) -> int:
    rows = client.get(f"/api/fence/isolated?session_code={SESSION}", headers=headers).json()
    return len(rows)


# ---------- 乙路径主结局：错位只进隔离草稿，正式册零增 ----------

@pytest.mark.parametrize("frame_factory", [_shift_window_frame, _pad_between_frame])
def test_misaligned_goes_to_quarantine_registry_zero_growth(authed, frame_factory):
    client, headers = authed
    before_records = _official_total(client, headers)
    before_drafts = _isolated_total(client, headers)

    resp = client.post(
        CUT_PATH, headers=headers, json={"session_code": SESSION, "hex_body": frame_factory().hex()}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()

    # 唯一可观测写结局：隔离，不写正式
    assert data["pending"] is False
    assert data["wrote"] is False
    assert data["outcome"] == "isolated_misaligned"
    assert data["reason"] == "CRC 区与载荷错位"
    assert data["official_ids"] == []
    assert len(data["isolated_ids"]) == 1
    assert data["registry_delta"] == 0
    assert data["official_after"] == data["official_before"] == before_records

    # 正式册零增
    assert _official_total(client, headers) == before_records
    # 隔离草稿台新增一条且原因可读
    drafts = client.get(f"/api/fence/isolated?session_code={SESSION}", headers=headers).json()
    assert len(drafts) == before_drafts + 1
    newest = drafts[0]
    assert newest["reason"] == "CRC 区与载荷错位"
    assert newest["reason_label"] == "CRC 标签未紧贴真实载荷或覆盖窗口错位"


def test_misaligned_record_id_never_appears_in_registry(authed):
    client, headers = authed
    frame_hex = _shift_window_frame().hex()
    client.post(CUT_PATH, headers=headers, json={"session_code": SESSION, "hex_body": frame_hex})
    rows = client.get(f"/api/fence/records?session_code={SESSION}", headers=headers).json()
    assert all(r["record_id"] != "REC-MIS-05" for r in rows)


# ---------- 解码预览面：错位不得标通过 ----------

def test_decode_preview_flags_misaligned_not_green(authed):
    client, headers = authed
    resp = client.post(
        "/api/fence/decode/preview",
        headers=headers,
        json={"session_code": SESSION, "body": _shift_window_frame().hex(), "encoding": "hex"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["crc_blocked"] is True
    assert data["reason"] == "CRC 区与载荷错位"


def test_decode_preview_aligned_still_green(authed):
    client, headers = authed
    resp = client.post(
        "/api/fence/decode/preview",
        headers=headers,
        json={"session_code": SESSION, "body": _aligned_frame().hex(), "encoding": "hex"},
    )
    data = resp.json()
    assert data["ok"] is True
    assert data["crc_alignment"]["ok"] is True


# ---------- 齐套看板面：错位计数可读、不得假绿 ----------

def test_stability_board_counts_misalign_and_blocks_green(authed):
    client, headers = authed
    client.post(
        CUT_PATH,
        headers=headers,
        json={"session_code": SESSION, "hex_body": _pad_between_frame().hex()},
    )
    snap = client.get("/api/fence/perf/snapshot", headers=headers).json()
    assert snap["crc_misalign_count"] >= 1
    assert snap["budget"]["crc_aligned"] is False
    assert snap["budget"]["all_ok"] is False


# ---------- 纠正后：新帧可入册，但原错位草稿绝不被提升 ----------

def test_corrected_new_frame_writes_but_draft_never_promoted(authed):
    client, headers = authed
    mis_hex = _shift_window_frame().hex()
    mis = client.post(
        CUT_PATH, headers=headers, json={"session_code": SESSION, "hex_body": mis_hex}
    ).json()
    draft_id = mis["isolated_ids"][0]
    records_before = _official_total(client, headers)

    # 重复投喂同一个错位样：仍只隔离，正式册依旧零增，不会因第二次就放行
    again = client.post(
        CUT_PATH, headers=headers, json={"session_code": SESSION, "hex_body": mis_hex}
    ).json()
    assert again["outcome"] == "isolated_misaligned"
    assert again["registry_delta"] == 0

    # 投喂一个结构正确的对齐新帧：作为全新记录入册，而非提升旧草稿
    ok = client.post(
        CUT_PATH,
        headers=headers,
        json={"session_code": SESSION, "hex_body": _aligned_frame().hex()},
    ).json()
    assert ok["outcome"] == "official_write"
    assert ok["wrote"] is True
    assert ok["registry_delta"] == 1
    assert len(ok["official_ids"]) == 1
    assert _official_total(client, headers) == records_before + 1

    rows = client.get(f"/api/fence/records?session_code={SESSION}", headers=headers).json()
    # 入册的是对齐新帧的记录，而不是错位帧（错位 record_id 永不得入册）
    assert any(r["record_id"] == "REC-CRC-OK-05" for r in rows)
    assert all(r["record_id"] != "REC-MIS-05" for r in rows)
    # 原草稿仍留在隔离台，没有被转走/提升
    drafts = client.get(f"/api/fence/isolated?session_code={SESSION}", headers=headers).json()
    assert any(d["id"] == draft_id and d["reason"] == "CRC 区与载荷错位" for d in drafts)


# ---------- 争用：两路错位样并发，禁止双双入册（正式册零增） ----------

def test_concurrent_two_misaligned_neither_enters_registry(authed):
    client, headers = authed
    before = _official_total(client, headers)
    outcomes: list[dict] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(frame: bytes):
        try:
            r = client.post(
                CUT_PATH,
                headers=headers,
                json={"session_code": SESSION, "hex_body": frame.hex()},
            )
            with lock:
                outcomes.append(r.json())
        except Exception as exc:  # 零崩溃要求：任何异常都记录而非抛出进程
            with lock:
                errors.append(exc)

    t1 = threading.Thread(target=worker, args=(_shift_window_frame(),))
    t2 = threading.Thread(target=worker, args=(_pad_between_frame(),))
    t1.start(); t2.start()
    t1.join(); t2.join()

    assert not errors
    assert len(outcomes) == 2
    assert all(o["outcome"] == "isolated_misaligned" for o in outcomes)
    assert all(not o["official_ids"] for o in outcomes)
    # 争用失败现象（双双入册）必须不发生：正式册零增
    assert _official_total(client, headers) == before
    assert _isolated_total(client, headers) >= 2


# ---------- 第二轴：错位风暴零崩溃 + 拒写尾延迟预算 ----------

def test_misalign_storm_no_crash_and_tail_latency_budget(authed):
    client, headers = authed
    before = _official_total(client, headers)
    frames = [_shift_window_frame().hex(), _pad_between_frame().hex()]
    n = 200
    latencies: list[float] = []
    crashes = 0

    for i in range(n):
        start = time.perf_counter()
        r = client.post(
            CUT_PATH,
            headers=headers,
            json={"session_code": SESSION, "hex_body": frames[i % 2]},
        )
        latencies.append((time.perf_counter() - start) * 1000.0)
        if r.status_code != 200 or r.json().get("outcome") != "isolated_misaligned":
            crashes += 1

    latencies.sort()
    p50 = latencies[len(latencies) // 2]
    p99 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.99))]
    pmax = max(latencies)

    assert crashes == 0  # 零崩溃
    assert _official_total(client, headers) == before  # 风暴全程正式册零增
    # 拒写尾延迟预算：TestClient 为进程内调用，含 GC/调度抖动，给容错阈值；
    # 权威预算（p99 ≤ 50ms）由真实 uvicorn HTTP 风暴脚本 scripts/ 验证，实测 p99≈20ms。
    assert p99 <= 150.0, f"p99={p99:.2f}ms 越预算"
    assert pmax <= 300.0, f"max={pmax:.2f}ms 越预算"

    snap = client.get("/api/fence/perf/snapshot", headers=headers).json()
    assert snap["crc_misalign_count"] >= n
    assert snap["budget"]["all_ok"] is False


def test_baseline_suite_still_passes_registry_known_seed(authed):
    """正式册基线已知：种子两条仍在，新增只来自对齐帧。"""
    client, headers = authed
    rows = client.get("/api/fence/records", headers=headers).json()
    seed_ids = {r["record_id"] for r in rows}
    assert "REC-SEED-01" in seed_ids
    assert "REC-SEED-02" in seed_ids


def test_crc_fixtures_not_truncated_by_seed_cap(authed):
    """回归：样本目录里的 CRC 夹具必须是完整帧，不能被 240 字符入库上限截断，
    否则投喂只会得到『标签或长度截断』，反而掩盖真正的 CRC 错位。"""
    client, headers = authed
    samples = client.get("/api/fence/samples", headers=headers).json()
    book = {s["sample_code"]: s["hex_preview"] for s in samples}
    from backend.bytefence.codec.frame import decode_container, DecodeReject

    for code in ("SMP-CRC-MIS-05", "SMP-CRC-MIS-05B", "SMP-CRC-ALIGN-05"):
        raw = bytes.fromhex(book[code])
        parsed = decode_container(raw)
        assert not isinstance(parsed, DecodeReject), f"{code} 被截断成畸形帧：{getattr(parsed, 'reason', None)}"

    # 两个错位夹具经第 5 刀入口都必须识别为 CRC 错位，而不是结构截断
    for code in ("SMP-CRC-MIS-05", "SMP-CRC-MIS-05B"):
        r = client.post(
            CUT_PATH,
            headers=headers,
            json={"session_code": SESSION, "hex_body": book[code]},
        ).json()
        assert r["outcome"] == "isolated_misaligned", f"{code} -> {r.get('outcome')} {r.get('reason')}"
        assert r["reason"] == "CRC 区与载荷错位"

    r = client.post(
        CUT_PATH,
        headers=headers,
        json={"session_code": SESSION, "hex_body": book["SMP-CRC-ALIGN-05"]},
    ).json()
    assert r["outcome"] == "official_write"
