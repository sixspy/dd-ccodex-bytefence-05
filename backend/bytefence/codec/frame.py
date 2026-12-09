"""BF02 嵌套 TLV 容器编解码。"""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any

MAGIC = b"BF02"
HEADER_LEN = 5

TAG_PAYLOAD = 0x0001
TAG_NESTED = 0x0002
TAG_DEFLATE = 0x0003
TAG_DICT_ENTRY = 0x0004
TAG_DICT_REF = 0x0005
TAG_CRC32 = 0x0006
TAG_PAD = 0x0007

TAG_LABEL = {
    TAG_PAYLOAD: "载荷",
    TAG_NESTED: "嵌套容器",
    TAG_DEFLATE: "压缩块",
    TAG_DICT_ENTRY: "字典项",
    TAG_DICT_REF: "字典引用",
    TAG_CRC32: "CRC32",
    TAG_PAD: "对齐填充",
}

DEFAULT_MAX_DEPTH = 12
DEFAULT_MAX_TLV = 256

PARTIAL_REASONS = frozenset(
    {"数据过短", "标签或长度截断", "声明长度超出缓冲"},
)

# 切口 5：CRC 区与载荷边界错位（覆盖范围谎称 / CRC 未紧贴真实载荷）。
CRC_MISALIGN_REASON = "CRC 区与载荷错位"


@dataclass
class TlvNode:
    tag: int
    value: bytes
    children: list[TlvNode] = field(default_factory=list)
    resolved_text: str | None = None
    crc_ok: bool | None = None


@dataclass
class DecodeOk:
    version: int
    nodes: list[TlvNode]
    records: list[dict[str, Any]]
    raw_len: int
    dict_size: int


@dataclass
class DecodeReject:
    reason: str
    byte_len: int
    at_offset: int = 0


def pack_tlv(tag: int, value: bytes) -> bytes:
    if tag < 0 or tag > 0xFFFF:
        raise ValueError("标签越界")
    if len(value) > 0xFFFFFFFF:
        raise ValueError("值过长")
    return struct.pack(">HI", tag, len(value)) + value


def encode_container(version: int, tlv_pairs: list[tuple[int, bytes]]) -> bytes:
    if version < 0 or version > 255:
        raise ValueError("版本须为单字节")
    body = b"".join(pack_tlv(tag, val) for tag, val in tlv_pairs)
    return MAGIC + bytes([version]) + body


def encode_payload_record(record_id: str, title: str, body: str, *, extra: dict | None = None) -> bytes:
    payload = {"record_id": record_id, "title": title, "body": body}
    if extra:
        payload.update(extra)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return encode_container(1, [(TAG_PAYLOAD, text.encode("utf-8"))])


def encode_nested(version: int, inner_pairs: list[tuple[int, bytes]]) -> bytes:
    inner_body = b"".join(pack_tlv(t, v) for t, v in inner_pairs)
    return encode_container(version, [(TAG_NESTED, inner_body)])


def encode_with_dict_entry(entry_id: int, entry_bytes: bytes, ref_record: dict[str, Any]) -> bytes:
    ref_json = json.dumps(ref_record, ensure_ascii=False, separators=(",", ":"))
    pairs = [
        (TAG_DICT_ENTRY, struct.pack(">H", entry_id) + entry_bytes),
        (TAG_DICT_REF, struct.pack(">H", entry_id)),
        (TAG_PAYLOAD, ref_json.encode("utf-8")),
    ]
    return encode_container(1, pairs)


def _crc32_bytes(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _parse_tlv_sequence(
    buf: bytes,
    offset: int,
    *,
    depth: int,
    max_depth: int,
    max_tlv: int,
    strict_crc: bool,
) -> tuple[list[TlvNode], str | None, int]:
    nodes: list[TlvNode] = []
    pos = offset
    dict_table: dict[int, bytes] = {}
    prev_value: bytes | None = None
    count = 0

    while pos < len(buf):
        if count >= max_tlv:
            return nodes, "TLV 数量超限", pos
        if pos + 6 > len(buf):
            return nodes, "标签或长度截断", pos
        tag, length = struct.unpack(">HI", buf[pos : pos + 6])
        pos += 6
        if length > len(buf) - pos:
            return nodes, "声明长度超出缓冲", pos - 6
        value = buf[pos : pos + length]
        pos += length
        count += 1

        node = TlvNode(tag=tag, value=value)

        if tag == TAG_PAYLOAD:
            try:
                text = value.decode("utf-8")
                node.resolved_text = text
                json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError):
                return nodes, "载荷非合法 JSON", pos

        elif tag == TAG_NESTED:
            if depth + 1 > max_depth:
                return nodes, "嵌套深度超限", pos
            children, err, _ = _parse_tlv_sequence(
                value,
                0,
                depth=depth + 1,
                max_depth=max_depth,
                max_tlv=max_tlv,
                strict_crc=strict_crc,
            )
            node.children = children
            if err:
                return nodes, err, pos

        elif tag == TAG_DEFLATE:
            try:
                expanded = zlib.decompress(value)
            except zlib.error:
                return nodes, "压缩块无法展开", pos
            children, err, _ = _parse_tlv_sequence(
                expanded,
                0,
                depth=depth + 1,
                max_depth=max_depth,
                max_tlv=max_tlv,
                strict_crc=strict_crc,
            )
            node.children = children
            if err:
                return nodes, err, pos

        elif tag == TAG_DICT_ENTRY:
            if len(value) < 2:
                return nodes, "字典项过短", pos
            entry_id = struct.unpack(">H", value[:2])[0]
            dict_table[entry_id] = value[2:]

        elif tag == TAG_DICT_REF:
            if len(value) != 2:
                return nodes, "字典引用宽度不对", pos
            ref_id = struct.unpack(">H", value)[0]
            if ref_id not in dict_table:
                return nodes, "字典引用越界", pos
            try:
                node.resolved_text = dict_table[ref_id].decode("utf-8")
            except UnicodeDecodeError:
                return nodes, "字典项非文本", pos

        elif tag == TAG_CRC32:
            if len(value) != 4:
                return nodes, "CRC32 区宽度不对", pos
            if prev_value is None:
                return nodes, "CRC 无前一载荷", pos
            want = struct.unpack(">I", value)[0]
            got = _crc32_bytes(prev_value)
            node.crc_ok = got == want
            if strict_crc and not node.crc_ok:
                return nodes, "CRC32 与载荷不符", pos

        elif tag == TAG_PAD:
            if any(b != 0 for b in value):
                node.resolved_text = "非零填充"

        nodes.append(node)
        if tag not in (TAG_CRC32, TAG_PAD):
            prev_value = value

    return nodes, None, pos


def _iter_tlv_raw(buf: bytes, offset: int, *, depth: int, max_depth: int, max_tlv: int):
    """按原始字节邻接关系产出 (tag, value, 子序列buf/None, 错误/None)。

    与宽松解析不同，这里保留每个 TLV 在序列里的物理先后，供 CRC 对齐核验：
    CRC 标签必须在序列上紧贴它所覆盖的真实载荷，中间不允许插入任何其它 TLV。
    """
    pos = offset
    count = 0
    while pos < len(buf):
        if count >= max_tlv:
            yield None, None, None, "TLV 数量超限"
            return
        if pos + 6 > len(buf):
            yield None, None, None, "标签或长度截断"
            return
        tag, length = struct.unpack(">HI", buf[pos : pos + 6])
        head = pos
        pos += 6
        if length > len(buf) - pos:
            yield None, None, None, "声明长度超出缓冲"
            return
        value = buf[pos : pos + length]
        pos += length
        count += 1
        child_buf = None
        if tag in (TAG_NESTED, TAG_DEFLATE):
            if depth + 1 > max_depth:
                yield None, None, None, "嵌套深度超限"
                return
            if tag == TAG_DEFLATE:
                try:
                    child_buf = zlib.decompress(value)
                except zlib.error:
                    yield None, None, None, "压缩块无法展开"
                    return
            else:
                child_buf = value
        yield (tag, value, head), child_buf, None, None


def verify_crc_alignment(
    data: bytes,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_tlv: int = DEFAULT_MAX_TLV,
) -> dict:
    """核验整帧所有 CRC32 标签的覆盖范围与真实载荷是否对齐。

    判定为错位（return ok=False）的情形：
      1. CRC 标签在物理序列上没有紧贴可覆盖载荷（前面是另一个 CRC / 填充 / 帧首）；
      2. CRC 宽度不是 4 字节；
      3. CRC 存储值 != 紧贴载荷的 CRC32（覆盖窗口被挪动，罩错区间）。
    嵌套容器与 deflate 内层递归同样核验。
    """
    if len(data) < HEADER_LEN:
        return {"ok": False, "reason": "数据过短", "at_offset": 0, "crc_total": 0, "crc_failed": 1}
    if data[:4] != MAGIC:
        return {"ok": False, "reason": "魔数不是 BF02", "at_offset": 0, "crc_total": 0, "crc_failed": 1}

    counters = {"total": 0, "failed": 0}

    def walk(buf: bytes, depth: int, base: int) -> str | None:
        prev_coverable: bytes | None = None  # 序列上紧贴当前位置的可覆盖载荷
        for item, child_buf, err, err_text in _iter_tlv_raw(
            buf, 0, depth=depth, max_depth=max_depth, max_tlv=max_tlv
        ):
            if err is not None:
                return err_text
            tag, value, head = item
            if tag == TAG_CRC32:
                counters["total"] += 1
                misaligned = (
                    len(value) != 4
                    or prev_coverable is None
                    or struct.unpack(">I", value)[0] != _crc32_bytes(prev_coverable)
                )
                if misaligned:
                    counters["failed"] += 1
                    return CRC_MISALIGN_REASON
                # 已消费的 CRC 自身不能充当下一个 CRC 的载荷
                prev_coverable = None
            elif tag in (TAG_NESTED, TAG_DEFLATE):
                sub_err = walk(child_buf, depth + 1, base)
                if sub_err is not None:
                    return sub_err
                prev_coverable = value
            else:
                # 填充、字典项/引用等任何 TLV 插在载荷与 CRC 之间都会打断邻接关系
                prev_coverable = value
        return None

    reason = walk(data[HEADER_LEN:], 0, HEADER_LEN)
    if reason is not None:
        return {
            "ok": False,
            "reason": reason,
            "at_offset": HEADER_LEN,
            "crc_total": counters["total"],
            "crc_failed": max(1, counters["failed"]),
        }
    return {"ok": True, "reason": None, "at_offset": len(data), "crc_total": counters["total"], "crc_failed": 0}


def _collect_records(nodes: list[TlvNode], out: list[dict[str, Any]]) -> None:
    for node in nodes:
        if node.tag == TAG_PAYLOAD and node.resolved_text:
            try:
                item = json.loads(node.resolved_text)
                if isinstance(item, dict) and "record_id" in item:
                    out.append(item)
            except json.JSONDecodeError:
                pass
        if node.children:
            _collect_records(node.children, out)


def _tree_dict(node: TlvNode) -> dict[str, Any]:
    label = TAG_LABEL.get(node.tag, f"0x{node.tag:04X}")
    body: dict[str, Any] = {
        "tag": node.tag,
        "label": label,
        "len": len(node.value),
    }
    if node.resolved_text is not None:
        body["text"] = node.resolved_text[:400]
    if node.crc_ok is not None:
        body["crc_ok"] = node.crc_ok
    if node.children:
        body["children"] = [_tree_dict(c) for c in node.children]
    elif node.tag == TAG_PAYLOAD and node.resolved_text:
        try:
            body["json"] = json.loads(node.resolved_text)
        except json.JSONDecodeError:
            pass
    return body


def decode_container(
    data: bytes,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_tlv: int = DEFAULT_MAX_TLV,
    strict_crc: bool = False,
    allow_trailing: bool = False,
) -> DecodeOk | DecodeReject:
    if len(data) < HEADER_LEN:
        return DecodeReject("数据过短", len(data))
    if data[:4] != MAGIC:
        return DecodeReject("魔数不是 BF02", 4)
    version = data[4]
    body = data[HEADER_LEN:]
    nodes, err, consumed = _parse_tlv_sequence(
        body,
        0,
        depth=0,
        max_depth=max_depth,
        max_tlv=max_tlv,
        strict_crc=strict_crc,
    )
    if err:
        return DecodeReject(err, len(data), at_offset=HEADER_LEN + consumed)
    if not allow_trailing and consumed < len(body):
        return DecodeReject("帧后仍有尾随字节", len(data), at_offset=HEADER_LEN + consumed)
    records: list[dict[str, Any]] = []
    _collect_records(nodes, records)
    return DecodeOk(
        version=version,
        nodes=nodes,
        records=records,
        raw_len=len(data),
        dict_size=sum(1 for n in nodes if n.tag == TAG_DICT_ENTRY),
    )


def preview_tree(data: bytes) -> dict[str, Any]:
    parsed = decode_container(data, allow_trailing=True)
    if isinstance(parsed, DecodeReject):
        return {"ok": False, "reason": parsed.reason, "byte_len": parsed.byte_len}
    result = {
        "ok": True,
        "version": parsed.version,
        "tlv_count": len(parsed.nodes),
        "records": parsed.records,
        "tree": [_tree_dict(n) for n in parsed.nodes],
    }
    # 帧内若带 CRC 标签，额外给出对齐核验面，供解码预览识别「假绿」。
    if any(_node_has_tag(n, TAG_CRC32) for n in parsed.nodes):
        result["crc_alignment"] = verify_crc_alignment(data)
    return result


def _node_has_tag(node: TlvNode, tag: int) -> bool:
    if node.tag == tag:
        return True
    return any(_node_has_tag(child, tag) for child in node.children)


def strict_preview(data: bytes) -> dict[str, Any]:
    """解码预览严格面：CRC 错位即判拒解，绝不标通过。"""
    parsed = decode_container(data, allow_trailing=False)
    if isinstance(parsed, DecodeReject):
        return {"ok": False, "reason": parsed.reason, "byte_len": parsed.byte_len}
    alignment = verify_crc_alignment(data)
    if not alignment["ok"]:
        return {
            "ok": False,
            "reason": alignment["reason"],
            "byte_len": len(data),
            "crc_alignment": alignment,
        }
    return {
        "ok": True,
        "version": parsed.version,
        "tlv_count": len(parsed.nodes),
        "records": parsed.records,
        "tree": [_tree_dict(n) for n in parsed.nodes],
        "crc_alignment": alignment,
    }


def decode_stream(buf: bytes) -> tuple[list[DecodeOk], list[DecodeReject], bytes]:
    """整缓冲可含多帧 BF02；主链路按帧切分。"""
    oks: list[DecodeOk] = []
    rejects: list[DecodeReject] = []
    rest = buf
    guard = 0
    while rest and guard < 500:
        guard += 1
        if len(rest) < 4:
            break
        idx = rest.find(MAGIC)
        if idx < 0:
            rejects.append(DecodeReject("找不到 BF02 魔数", len(rest)))
            break
        if idx > 0:
            rejects.append(DecodeReject("帧前噪声", idx))
            rest = rest[idx:]
            continue
        if len(rest) < HEADER_LEN:
            break
        # 试探性找下一魔数界定帧长，或整包解析
        next_magic = rest.find(MAGIC, HEADER_LEN)
        if next_magic == -1:
            chunk = rest
        else:
            chunk = rest[:next_magic]
        parsed = decode_container(chunk, allow_trailing=False)
        if isinstance(parsed, DecodeReject):
            if parsed.reason in PARTIAL_REASONS and next_magic == -1:
                break
            rejects.append(parsed)
            if next_magic == -1:
                rest = b""
            else:
                rest = rest[next_magic:]
            continue
        oks.append(parsed)
        if next_magic == -1:
            rest = b""
        else:
            rest = rest[next_magic:]
    return oks, rejects, rest


def split_arbitrary(data: bytes, cuts: list[int] | None = None) -> list[bytes]:
    if cuts is None:
        mid = max(1, len(data) // 2)
        cuts = [mid]
    chunks: list[bytes] = []
    last = 0
    for cut in sorted(set(cuts)):
        if cut <= last or cut >= len(data):
            continue
        chunks.append(data[last:cut])
        last = cut
    chunks.append(data[last:])
    return [c for c in chunks if c]


def body_from_text(body: str, encoding: str) -> bytes:
    enc = (encoding or "hex").lower()
    raw = body.strip().replace(" ", "").replace("\n", "")
    if not raw:
        return b""
    if enc == "hex":
        if len(raw) % 2:
            raise ValueError("十六进制须偶数位")
        try:
            return bytes.fromhex(raw)
        except ValueError as exc:
            raise ValueError("十六进制无法解析") from exc
    if enc in ("b64", "base64"):
        import base64

        try:
            return base64.b64decode(raw, validate=False)
        except Exception as exc:
            raise ValueError("Base64 无法解析") from exc
    raise ValueError("encoding 仅支持 hex 或 base64")