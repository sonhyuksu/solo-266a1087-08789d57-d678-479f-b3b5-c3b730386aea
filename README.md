# 校园直播组播开通服务（FastAPI）

两路有带宽上限的上联、固定码率频道下的组播订阅**整批开通/改线**服务，内置**本地模拟转发器**
试发编号包（可标记关键帧），并在此之上提供**楼栋播放器中途入场（关键帧起播）**能力：
每栋楼按频道保留最近 16 个实收包，支持缓存关键帧回补、等待新关键帧、分批领包、
淘汰断点报告与关键帧恢复。数据保存在进程内存中，单 worker 运行，保证任何时刻只有一套已生效分配。

## 一、领域规则

| 对象 | 设定 |
| --- | --- |
| 上联 | `U1` 上限 100 Mbps、`U2` 上限 80 Mbps |
| 频道（固定码率） | `C1`=20、`C2`=25、`C3`=45、`C4`=35 Mbps |
| 楼栋 | `B1`–`B12` |
| 订阅总数 | 开通后合计最多 **12 笔** |
| 组播去重 | 同一频道经同一上联只传一份，**带宽也只计一份**（按 `(上联, 频道)` 去重，与订阅楼栋数无关） |
| 整批语义 | 有可行分配则整批开通并保留全部已有订阅；无解则**原分配原样保留** |
| 改线预算 | 批量中每笔携带 `max_rewires`（同一批量须一致），限制本批已有订阅最多改线数；求解器返回**改线最少**的可行解 |
| 转发 | 单包只按当前唯一一套已生效分配转发：每路上联承载该频道即发 1 份；仅订阅该频道的楼栋各收 1 份 |
| 入场缓存 | **每栋楼 × 每个频道**保留最近 **16 个实收包**（只记录转发器确实送到该楼栋的包） |

种子数据（6 笔已生效订阅）：

- U1 承载 C1、C2 = 45/100 Mbps（余量 55）：B1/B2 订 C1，B3 订 C2
- U2 承载 C3、C4 = 80/80 Mbps（余量 0，恰好打满）：B4/B5 订 C3，B6 订 C4

### 1.1 模拟入场与关键帧起播规则

楼栋播放器在直播中途打开频道，必须从关键帧起播。入场接口 `POST /playback/enter`
由播放器给出两个预算：

- `max_backfill_packets`：最多补领多少个**入场前**的缓存包（按所选关键帧到入场边沿的
  实收跨度计数，**含起播关键帧本身**）；
- `max_wait_packets`：缓存没有符合回补预算的关键帧时，最多等待多少个**入场后的后续实收包**
  去碰新关键帧（关键帧包本身也占用一个等待额度）。

起播决策（确定性，缓存优先）：

1. 先看本楼本频道的 16 包缓存：取**最新的关键帧**（到入场最新包的跨度最小）。
   若其跨度 ≤ `max_backfill_packets`，立即以 `start_source=cache_backfill` 起播；
   最新关键帧都超预算时，更老的关键帧跨度更大，不可能符合预算。
2. 否则在 `max_wait_packets` 个后续实收包内并发等待：试发接口每发出一个本楼实收包
   就唤醒等待中的入场；期间出现关键帧即 `start_source=waited_keyframe` 起播，
   并返回实际观察到的包数 `wait_packets_observed`。
3. 等待额度用完仍无关键帧，返回 HTTP 200 + `status=entry_failed`
   （`reason=wait_budget_exhausted`）；缓存无解且等待额度为 0 时返回
   `reason=no_startable_keyframe`。
4. 播放器只能选择**本楼已开通**的频道，否则 HTTP 400 `reason=not_subscribed`；
   楼栋/频道/预算非法按 FastAPI 校验返回 422。

领包与交付语义：

- 入场成功返回 `session_id`，播放器用 `POST /playback/sessions/{id}/fetch`
  分批领包（`max_packets` 1..64，默认 8）。
- 回补段与直播段共用同一条 `(楼栋,频道)` 的 **`seq` 实收顺序游标**
  （`seq` 从 1 单调递增，包被淘汰也不回退），交付顺序就是实际实收顺序；
  每个交付包带 `phase=backfill|live`（以入场边沿 `entry_edge_seq` 分界）。
- **同一个 `packet_no` 在同一次入场中只交付一次**（重复试发同号包会被去重，游标照常前进）。
- fetch 到边沿且无新包时返回空 `batch` 与 `caught_up=true`，可继续轮询领取直播新包。

掉队（缓存淘汰）恢复：

- 若游标指向的包已不在 16 包缓存中（`cursor_seq < oldest_seq`），fetch 返回
  `breakpoint`：断点序号区间、缺失包数与仍保留元数据的缺失包号；
- 同时从**断点之后缓存内最早的关键帧** `resync.recovery_keyframe` 恢复，
  同一次 fetch 即从该关键帧继续按实收顺序交付（取最早关键帧可最大限度接续）；
- 若断点后的缓存里暂时没有关键帧，返回 `status=awaiting_keyframe`、空批次与断点信息；
  之后试发出关键帧，再次 fetch 会报告新的断点并自动恢复；
- 回补与恢复**只读楼栋缓存**，不触发任何上联发包；上联转发始终按原开通分配与原去重规则。

## 二、目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由（开通/转发/入场/领包/查询）
│   ├── models.py      # 常量、Pydantic 请求模型与入参校验
│   ├── solver.py      # 整批可行性求解（DFS 枚举 + 带宽/改线剪枝，最小改线优先）
│   ├── state.py       # 内存状态、种子订阅、本地模拟转发器
│   └── playback.py    # 16 包实收缓存、入场决策、分批领包、断点与关键帧恢复
├── tests/
│   ├── test_api.py        # 原有 17 个端到端用例（开通/改线/转发）
│   └── test_playback.py   # 新增 18 个入场用例（回补/并发等待/耗尽/断点恢复/去重）
├── examples/
│   ├── api_demo.sh          # 原有 curl 全流程示例（开通/无解/转发/日志）
│   └── playback_demo.sh     # 入场四场景自带断言示例（50 项核对）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── requirements-dev.txt
```

## 三、运行方式

### 方式 A：Docker Compose

```bash
docker compose up --build
# 服务: http://localhost:8000  交互文档: http://localhost:8000/docs
```

> Compose 固定单 worker（内存状态要求单进程）；容器带 `/health` 健康检查。
> `app/playback.py` 随 `COPY app ./app` 一起进入镜像，无需额外构建步骤。

### 方式 B：本地 Python

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 跑测试与示例

```bash
pip install -r requirements-dev.txt
pytest -q                                   # 35 passed
bash examples/api_demo.sh                   # 原有开通/转发全流程
bash examples/playback_demo.sh              # 入场：回补/等待/掉队恢复/失败，自带断言
```

两个示例脚本默认 `BASE_URL=http://127.0.0.1:8000`，可用环境变量覆盖；
`playback_demo.sh` 每一步都有断言，结束时打印 `通过 N 项，失败 0 项`，有失败则退出码非 0。

## 四、API 一览

| 方法/路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `GET /topology` | 上联容量、频道码率、当前分配与两路余量 |
| `GET /subscriptions` | 当前已生效订阅与两路余量视图 |
| `POST /subscriptions/provision` | 批量开通/改线；无解返回 `no_solution` 并保留原分配 |
| `POST /forward/send` | 模拟转发器发送一个编号包；可选 `is_keyframe`（或 `keyframe`）标记关键帧 |
| `GET /forward/log` | 累计发送记录与各楼栋实收包号 |
| `POST /forward/reset` | 清空转发日志，并联动清空入场缓存/会话（不影响订阅分配） |
| `GET /playback` | 入场子系统概览：各 `(楼栋,频道)` 缓存水位与全部会话 |
| `GET /playback/cache/{building}/{channel}` | 查看某楼某频道最近 16 个实收包（含关键帧标记、淘汰元数据） |
| `POST /playback/enter` | **模拟入场**：按两类预算决定缓存回补或等待新关键帧 |
| `POST /playback/sessions/{session_id}/fetch` | **分批领包**：返回下一批包，报告/处理断点与恢复 |
| `GET /playback/sessions` | 全部入场会话摘要 |
| `GET /playback/sessions/{session_id}` | 单会话详情：交付包号顺序、断点/恢复事件流水 |
| `POST /playback/reset` | 只清空入场缓存与会话（不影响转发日志和订阅） |

### 批量开通请求体（不变）

```json
{
  "items": [
    {"building": "B9", "channel": "C2", "allowed_uplinks": ["U2"], "max_rewires": 2},
    {"building": "B4", "channel": "C3", "allowed_uplinks": ["U1"], "max_rewires": 2}
  ]
}
```

成功响应：`status=activated`、`rewires` 改线清单、`after` 分配与两路余量。
无解响应：`status=no_solution`、`reason`、`rewires=[]`、`preserved_assignment`。

### 试发关键帧（扩展原转发接口，向后兼容）

```json
// POST /forward/send
{"channel": "C1", "packet_no": 110, "is_keyframe": true}
```

- 旧客户端不带该字段时默认 `false`；也接受别名 `"keyframe": true`。
- 响应在原字段外新增 `is_keyframe`；转发份数、`delivered` 楼栋实收与原规则完全一致。
- 每次转发后，对每个实际收到该包的楼栋，把包（`seq`/`packet_no`/关键帧/经由上联）
  写入其 16 包缓存，并唤醒正在该 `(楼栋,频道)` 上等待新关键帧的入场。

### 模拟入场请求/响应

```json
// POST /playback/enter
{
  "building": "B1",
  "channel": "C1",
  "max_wait_packets": 0,
  "max_backfill_packets": 8
}
```

缓存回补成功（节选）：

```json
{
  "status": "started",
  "session_id": "ES-0001",
  "start_source": "cache_backfill",
  "start_keyframe": {"seq": 10, "packet_no": 110, "is_keyframe": true},
  "entry_edge_seq": 16,
  "backfill_span": 7,
  "wait_packets_observed": null,
  "fetch": {"method": "POST", "path": "/playback/sessions/ES-0001/fetch", "body": {"max_packets": 8}}
}
```

等待新关键帧成功时，`POST /playback/enter` 会**阻塞到决策完成**：期间用另一个 curl
（或测试线程）持续 `POST /forward/send`；第 3 个后续包是关键帧时返回
`start_source=waited_keyframe`、`start_keyframe.packet_no=207`、`wait_packets_observed=3`。

入场失败（HTTP 200 业务结果）：

```json
{
  "status": "entry_failed",
  "session_id": "ES-0005",
  "reason": "wait_budget_exhausted",
  "stage": "wait",
  "wait_packets_observed": 2,
  "detail": "已等待 2 个后续实收包（额度 max_wait_packets=2），仍未出现关键帧"
}
```

### 分批领包与断点恢复

```json
// POST /playback/sessions/ES-0003/fetch
{"max_packets": 10}
```

正常批次（节选）：

```json
{
  "status": "started",
  "session_id": "ES-0003",
  "batch_size": 10,
  "batch": [
    {"seq": 25, "packet_no": 325, "is_keyframe": true, "via_uplink": "U2",
     "order_in_entry": 2, "phase": "backfill"},
    {"seq": 26, "packet_no": 326, "is_keyframe": false, "via_uplink": "U2",
     "order_in_entry": 3, "phase": "backfill"}
  ],
  "breakpoint": {
    "type": "packets_evicted",
    "detected_at_cursor_seq": 18,
    "oldest_cached_seq": 25,
    "missing_seq_range": [18, 24],
    "missing_count": 7,
    "missing_packets": [{"seq": 18, "packet_no": 318, "is_keyframe": false}],
    "cache_capacity": 16
  },
  "resync": {"type": "keyframe_resync", "from_cursor_seq": 18,
             "recovery_keyframe": {"seq": 25, "packet_no": 325, "is_keyframe": true}},
  "cursor_seq": 35, "latest_seq": 42, "caught_up": false, "delivered_total": 11
}
```

- 断点场景下 `breakpoint.missing_packets` 给出仍保留元数据的被淘汰包；
  若元数据已超出保留窗口，至少给出 `missing_seq_range` 与 `missing_count`。
- 缓存中暂无关键帧时响应 `status=awaiting_keyframe`、`batch=[]`；
  再次 fetch（可在试发新关键帧之后）即恢复。
- 对 `entry_failed` 会话 fetch 返回 409；对仍在等待中的会话 fetch 返回 409
  `session_in_progress`；未知会话返回 404。

## 五、求解器说明（原有，未改动语义）

1. 校验批量内 `max_rewires` 一致、`(楼栋, 频道)` 不重复；
2. 合并已有订阅，超过 12 笔直接判无解；
3. 未出现在本批的已有订阅作为固定负载先占带宽；本批中的已有订阅释放原上联占用，重新参与决策；
4. DFS 枚举每笔在 `allowed_uplinks` 中的选择，按 `(上联, 频道)` 去重计带宽，
   超带宽/超改线预算即剪枝；完整解按**改线数最少**优先，同改线数取确定性字典序；
5. 无完整解则不动任何状态；有解才整批替换并返回改线清单与两路余量。

## 六、交付核对（实际完成 / 已验证 / 未完成）

### 已实现

- 原有能力全部保留：两路上限上联 + 四个固定码率频道、组播去重计带宽、
  批量整批开通/改线、无解保留原分配（12 笔上限/带宽/改线预算三类路径）、
  模拟转发器与日志、Docker Compose、curl 示例。
- 新增模拟入场子系统 `app/playback.py`：
  - 每栋楼 × 每频道最近 **16 个实收包**环形缓存（含单调 `seq`、关键帧标记、经由上联、
    被淘汰包元数据），试发接口可标记关键帧（`is_keyframe`/`keyframe` 双字段名，默认 false）；
  - `POST /playback/enter`：校验本楼已开通频道（否则 400），按
    `max_backfill_packets` / `max_wait_packets` 两预算做确定性关键帧决策，
    支持缓存关键帧回补与锁外并发等待新关键帧（队列在状态锁内注册，不丢通知），
    预算用尽返回 `entry_failed`；
  - `POST /playback/sessions/{id}/fetch` 分批领包：回补/直播同一 `seq` 实收顺序、
    `packet_no` 同次入场去重、`phase` 标注；
  - 淘汰断点报告（序号区间/缺失包号）+ 断点后缓存最早关键帧自动恢复；
    无关键帧时 `awaiting_keyframe` 挂起并可在后续 fetch 恢复；
  - 缓存查询、会话列表/详情、`/playback/reset`，并与 `/forward/reset` 联动；
  - 回补只读缓存；上联发包规则、去重、带宽与开通语义零改动（原 17 个测试未改一行全部通过）。
- 新增 `tests/test_playback.py` 18 个用例与 `examples/playback_demo.sh`
  四场景自带断言示例；本 README 同步更新 API 文档。

### 已验证（本环境实测）

- 依赖按 `requirements.txt` / `requirements-dev.txt` 安装（Python 3.11.2，
  fastapi 0.165.2 / pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0，与镜像内一致）。
- `pytest -q`：**35/35 通过**（原 17 + 新增 18）；新增文件单独连跑 3 遍均 18/18，
  含真实线程 + TestClient 的并发等待用例，无时序 flake。
- 真实 `uvicorn app.main:app --workers 1` 进程（与 Docker CMD 相同）上实测：
  - `bash examples/playback_demo.sh` 退出码 0，**50 项断言全部通过**，完整覆盖：
    - 回补：16 包中关键帧 110 跨度 7 ≤ 预算 8，分批领 110..113 / 114..116，
      空批追上边沿，直播 117/118 同序续交，会话交付序列 110..118 无重复；
    - 等待：后台入场后观察到 waiting，试发 205/206 非关键、207 关键，
      第 3 个后续包额度内起播（`wait_packets_observed=3`），随后 208/209 顺序交付；
    - 掉队恢复：领走 317 后停在游标 18，再发 22 包使 318..324（seq18..24）被淘汰，
      fetch 报告断点 `[18,24]` 与缺失包号，从最早关键帧 325 恢复并交付 325..334，
      再交 335..340、直播 341/342，最终序列 `317 + 325..342`，断点段不交付；
    - 失败/校验：B7/C1 回补预算 2 < 关键帧跨度 5 → `no_startable_keyframe`；
      B8/C2 等待 2 个非关键包 → `wait_budget_exhausted`；B9/C1 未开通 → 400；负预算 → 422；
    - 脚本还现场用开通接口为 B7/C1、B8/C2 开通专用频道，验证入场与开通服务联动。
  - `bash examples/api_demo.sh` 在新起的真实 uvicorn 上退出码 0，
    改线 2 笔（U1 90/100、U2 60/80）、无解保留、改线后转发等原有结果与文档一致。
  - `GET /docs` 返回 200，`/openapi.json` 正常生成全部 10 个 playback/forward 路径
    与 `EnterPlaybackRequest`、`FetchPacketsRequest` 等 schema；
    `docker-compose.yml` 经 YAML 解析通过，Dockerfile 仍为 `python:3.11-slim` + 同一 requirements。

### 未完成 / 限制

- **本沙箱没有 docker CLI 也没有 Docker 守护进程**（`docker`/`podman` 均不存在、
  无 `/var/run/docker.sock`），`docker compose up --build` 未在本机实测；
  已用与镜像相同的 Python 3.11 + 锁定依赖在真实 uvicorn 单进程下完成等价运行验证，
  需在有 Docker 的环境按 README 方式做一次容器构建/健康检查确认。
- 状态仍为进程内存存储，重启回到种子数据（含运行期开通），未接数据库/持久化；
  单 worker 是有意为之（单一已生效分配 + 内存游标/缓存语义），未做水平扩展。
- 等待新关键帧采用“入场请求在服务端真实挂起、由并发试发推进”的模拟方式；
  超长等待会占用一个 HTTP 请求，未做超时/鉴权/多租户；生产级播放器应改为
  长轮询/WebSocket 或独立会话轮询（本服务的 fetch 接口本身已是可轮询的分批模型）。
- 未做鉴权、限流与可观测性指标；被淘汰包元数据仅保留最近 256 条用于断点报告，
  更早的淘汰只保证序号区间可报告。
