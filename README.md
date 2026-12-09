# 畸形字节流对抗编解码台（bytefence）

## 所属领域与场景

- **所属领域：系统与存储**
- **子方向：畸形字节流对抗编解码**
- **产品：嵌套 TLV 容器 BF02 的投喂/解码/正式册/隔离草稿/内存稳定看板**
- **正交说明：与 `projects/42-siloflux`（筒仓探头分片）不同机理，不考仓温/切流**

## 一键起环境

```bash
cd projects/43-bytefence
docker compose up -d --build
```

浏览器访问 `http://127.0.0.1:14715` ，工号 **fence01** / 口令 **fence01**。

本地开发（推荐跑题反馈）：

```bash
cd projects/43-bytefence
pip install -r requirements.txt
set BYTEFENCE_DB=data/bytefence.sqlite
uvicorn backend.bytefence.app:app --reload --port 14711
python -m pytest
```

环境变量 `BYTEFENCE_DB` 默认本地 `data/bytefence.sqlite`；Compose 内为 `/data/bytefence.sqlite`。

## 页面

| 页面 | 说明 |
| --- | --- |
| 登录 | 编解码值班登录 |
| 样本投喂台 | 十六进制/Base64 样本追加投喂与目录夹具 |
| 解码预览 | TLV 树预览与整包一次写入 |
| 正式记录册 | 解码成功的正式业务记录 |
| 隔离草稿台 | 畸形样本拒写后的隔离痕迹 |
| 内存与稳定看板 | 解码堆、尖峰、首包与齐套绿 |

## 容器格式（BF02）

字节序均为大端（BE）：

| 偏移 | 长度 | 含义 |
| --- | ---: | --- |
| 0 | 4 | 魔数 ASCII `BF02` |
| 4 | 1 | `version` 版本号 |
| 5 | … | TLV 序列：`tag` u16、`len` u32、value 字节 |

可选标签：`0x0001` 载荷 JSON、`0x0002` 嵌套容器、`0x0003` deflate 包裹、`0x0004` 字典项、`0x0005` 字典引用（u16 id）、`0x0006` 前一值 CRC32、`0x0007` 对齐填充。

投喂：`POST /api/fence/ingest/chunk`，字段 `session_code`、`stream_id`、`body`（hex/base64）、`encoding`。合法帧写入 `official_records`；基础畸形拒收并记隔离/拒收，**进程不崩**（主链路已实现浅树解析与结构化拒写）。

### 切口 5：CRC 区与载荷错位禁入册（乙路径，编号 bytefence-05）

- 复现条件 `SMP-CRC-MIS-05`：CRC32 覆盖窗口与真实载荷错开一截（`SMP-CRC-MIS-05`），或载荷与 CRC32 之间被对齐填充挪位（`SMP-CRC-MIS-05B`）；`SMP-CRC-ALIGN-05` 为纠正后的对齐对照帧。
- 入口 `POST /api/fence/codec/crc-misalign/block`，字段 `session_code`、`hex_body`。
- **唯一写结局（乙路径，禁止甲乙并用）**：错位样只进 `isolated_drafts`（原因 `CRC 区与载荷错位`），`official_records` 零增；纠正后也**不得**把原草稿提升为正式，只有重新投喂一个结构正确、CRC 对齐的新帧才入册。
- 三面同时达标才算真绿：解码预览对含 CRC 帧做对齐核验、错位即 `ok=false`；正式册零增；内存与稳定看板给 `crc_misalign_count` 且 `budget.all_ok=false` 不假绿。
- 第二轴：错位风暴进程零崩溃，拒写尾延迟 p99 压在 50ms 预算内；两路错位样并发禁止双双入册。
- 对齐核验见 `backend/bytefence/codec/frame.py::verify_crc_alignment`（按 TLV 物理邻接关系递归核验嵌套/deflate 内层）。

## 主接口

- `GET /api/fence/health`
- `POST /api/fence/session/enter` / `leave`
- `GET /api/fence/samples`、`/sessions`、`/records`、`/isolated`、`/buffers`
- `POST /api/fence/ingest/chunk`、`/ingest/oneshot`、`/decode/preview`
- `GET /api/fence/perf/snapshot`

十五个切口见 [CUTS.md](./CUTS.md)。

## 种子

`fixtures/`：≥5 样本夹具（合法 + 多种畸形）、≥2 路解码会话、正式记录、隔离草稿、半包缓冲与内存快照种子行。