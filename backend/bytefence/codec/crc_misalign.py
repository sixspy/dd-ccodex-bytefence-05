"""切口 5：CRC 区与载荷错位禁入册（乙路径）。

当班口径（只留一条可观测写结局，禁止甲乙并用）：
- CRC 区与载荷边界错位的样本 -> 只写隔离草稿台 isolated_drafts，
  正式记录册 official_records 零增，拒写痕迹可在隔离台读出；
- 结构正确、CRC 对齐的新帧 -> 走正式写入；
- 纠正后也**不得**把原错位草稿直接当正式：草稿没有任何提升为正式的通道，
  只有重新投喂一个结构正确的新帧才会入册。
"""

from __future__ import annotations

from backend.bytefence.clock import now_text
from backend.bytefence.codec.frame import (
    CRC_MISALIGN_REASON,
    DecodeReject,
    decode_container,
    verify_crc_alignment,
)
from backend.bytefence.lookup import require_session

CUT_NO = 5
TITLE = "CRC 区与载荷错位禁入册"
PATH = "/api/fence/codec/crc-misalign/block"


def _isolate_misaligned(conn, session_code: str, raw: bytes, detail: str) -> int:
    conn.execute(
        """
        INSERT INTO isolated_drafts (session_code, reason, hex_preview, isolated_at, byte_len)
        VALUES (?, ?, ?, ?, ?)
        """,
        (session_code, CRC_MISALIGN_REASON, raw[:120].hex(), now_text(), len(raw)),
    )
    return conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def _write_official(conn, session_code: str, parsed, stream_id: str = "crc-misalign") -> list[int]:
    import json

    ids: list[int] = []
    for rec in parsed.records:
        conn.execute(
            """
            INSERT INTO official_records (
              session_code, record_id, title, body, payload_json, decoded_at, container_version, official
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                session_code,
                str(rec.get("record_id", f"auto-{stream_id}")),
                str(rec.get("title", "未命名记录")),
                str(rec.get("body", "")),
                json.dumps(rec, ensure_ascii=False),
                now_text(),
                parsed.version,
            ),
        )
        ids.append(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
    return ids


def _official_count(conn, session_code: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM official_records WHERE session_code = ?",
        (session_code,),
    ).fetchone()
    return int(row["c"] or 0)


def block_crc_misalign(conn, session_code: str, hex_body: str, *, operator: str) -> dict:
    """投喂一个 BF02 帧，按 CRC 对齐核验决定唯一写结局。"""
    require_session(conn, session_code)

    from backend.bytefence.codec.frame import body_from_text

    try:
        raw = body_from_text(hex_body or "", "hex")
    except ValueError as exc:
        return {
            "pending": False,
            "cut": CUT_NO,
            "title": TITLE,
            "detail": f"拒写：{exc}",
            "wrote": False,
            "outcome": "reject_decode",
            "session_code": session_code,
            "operator": operator,
            "official_ids": [],
            "isolated_ids": [],
            "official_before": _official_count(conn, session_code),
            "official_after": _official_count(conn, session_code),
        }

    before = _official_count(conn, session_code)
    parsed = decode_container(raw)

    # 先过结构解码：基础畸形同样不进正式册，进隔离台留痕。
    if isinstance(parsed, DecodeReject):
        draft_id = _isolate_misaligned(conn, session_code, raw, parsed.reason)
        after = _official_count(conn, session_code)
        return {
            "pending": False,
            "cut": CUT_NO,
            "title": TITLE,
            "detail": f"拒写：{parsed.reason}，样本已隔离，正式册零增",
            "wrote": False,
            "outcome": "reject_decode",
            "reason": parsed.reason,
            "session_code": session_code,
            "operator": operator,
            "byte_len": len(raw),
            "official_ids": [],
            "isolated_ids": [draft_id],
            "official_before": before,
            "official_after": after,
            "registry_delta": after - before,
        }

    # 结构可解，再做 CRC 覆盖范围对齐核验（本切口的主防线）。
    alignment = verify_crc_alignment(raw)
    if not alignment["ok"]:
        draft_id = _isolate_misaligned(conn, session_code, raw, alignment["reason"])
        after = _official_count(conn, session_code)
        return {
            "pending": False,
            "cut": CUT_NO,
            "title": TITLE,
            "detail": "拒写：CRC 区与载荷错位，样本已进隔离草稿，正式册零增",
            "wrote": False,
            "outcome": "isolated_misaligned",
            "reason": alignment["reason"],
            "session_code": session_code,
            "operator": operator,
            "byte_len": len(raw),
            "crc_alignment": alignment,
            "official_ids": [],
            "isolated_ids": [draft_id],
            "official_before": before,
            "official_after": after,
            "registry_delta": after - before,
        }

    # 仅当结构正确且 CRC 对齐：作为一个全新帧写正式册（不是提升任何旧草稿）。
    official_ids = _write_official(conn, session_code, parsed)
    after = _official_count(conn, session_code)
    return {
        "pending": False,
        "cut": CUT_NO,
        "title": TITLE,
        "detail": "CRC 对齐核验通过，新帧写入正式记录册",
        "wrote": True,
        "outcome": "official_write",
        "session_code": session_code,
        "operator": operator,
        "byte_len": len(raw),
        "crc_alignment": alignment,
        "official_ids": official_ids,
        "isolated_ids": [],
        "official_before": before,
        "official_after": after,
        "registry_delta": after - before,
    }
