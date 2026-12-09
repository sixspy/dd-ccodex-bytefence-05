export function buildCutBody(cut, sessionCode, streamId) {
  const base = { session_code: sessionCode, stream_id: streamId || "demo-stream" };
  if (cut === 10 || cut === 15) {
    if (cut === 15) {
      return {};
    }
    return { session_code: sessionCode };
  }
  if (cut === 12 || cut === 13) {
    return base;
  }
  if (cut === 14) {
    return { session_code: sessionCode, last_block: 3 };
  }
  if (cut === 2) {
    return { session_code: sessionCode, hex_body: "42414430" };
  }
  if (cut === 5) {
    // SMP-CRC-MIS-05：CRC 覆盖窗口与真实载荷错位一截
    return {
      session_code: sessionCode,
      hex_body:
        "42463032010001000000317b227265636f72645f6964223a225245432d4d49532d3035222c227469746c65223a2274222c22626f6479223a2262227d0006000000040ef75016",
    };
  }
  return { session_code: sessionCode, hex_body: "424630320100" };
}