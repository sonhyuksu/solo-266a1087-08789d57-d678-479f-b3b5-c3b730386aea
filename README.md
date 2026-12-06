# 校园直播组播开通服务（FastAPI）

两路有带宽上限的上联、固定码率频道下的组播订阅**整批开通/改线**服务，内置**本地模拟转发器**
试发编号包。数据保存在进程内存中，单 worker 运行，保证任何时刻只有一套已生效分配。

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

种子数据（6 笔已生效订阅）：

- U1 承载 C1、C2 = 45/100 Mbps（余量 55）：B1/B2 订 C1，B3 订 C2
- U2 承载 C3、C4 = 80/80 Mbps（余量 0，恰好打满）：B4/B5 订 C3，B6 订 C4

## 二、目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由
│   ├── models.py      # 常量、Pydantic 请求模型与入参校验
│   ├── solver.py      # 整批可行性求解（DFS 枚举 + 带宽/改线剪枝，最小改线优先）
│   └── state.py       # 内存状态、种子订阅、本地模拟转发器
├── tests/test_api.py  # 17 个端到端用例
├── examples/api_demo.sh  # 可运行的 curl 全流程示例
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

### 方式 B：本地 Python

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 跑测试与示例

```bash
pip install -r requirements-dev.txt
pytest -q
bash examples/api_demo.sh          # 默认 BASE_URL=http://127.0.0.1:8000
```

## 四、API 一览

| 方法/路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `GET /topology` | 上联容量、频道码率、当前分配与两路余量 |
| `GET /subscriptions` | 当前已生效订阅与两路余量视图 |
| `POST /subscriptions/provision` | 批量开通/改线；无解返回 `no_solution` 并保留原分配 |
| `POST /forward/send` | 模拟转发器发送一个编号包 |
| `GET /forward/log` | 累计发送记录与各楼栋实收包号 |
| `POST /forward/reset` | 清空转发日志（不影响订阅分配） |

### 批量开通请求体

```json
{
  "items": [
    {"building": "B9", "channel": "C2", "allowed_uplinks": ["U2"], "max_rewires": 2},
    {"building": "B4", "channel": "C3", "allowed_uplinks": ["U1"], "max_rewires": 2},
    {"building": "B5", "channel": "C3", "allowed_uplinks": ["U1"], "max_rewires": 2}
  ]
}
```

成功响应（节选）：`status=activated`、`rewires` 改线清单（含原/新上联）、
`after.uplinks` 两路的承载频道、已用/上限/余量带宽。

无解响应：`status=no_solution`、`reason`、`rewires=[]`、`preserved_assignment`（原分配快照）。

### 转发请求/响应

```json
// POST /forward/send
{"channel": "C3", "packet_no": 1001}
```

```json
{
  "status": "sent",
  "channel": "C3",
  "packet_no": 1001,
  "uplink_copies": {"U1": 1, "U2": 0},
  "delivered": {"B4": "U1", "B5": "U1"},
  "delivered_buildings": ["B4", "B5"],
  "delivered_count": 2
}
```

- `uplink_copies`：两路各发的份数（同频道同上联只发一份）。
- `delivered`：楼栋实收（楼栋 → 经由上联），只有订阅该频道的楼栋各一份。
- 各楼栋累计实收包号通过 `GET /forward/log` 查询。

## 五、求解器说明

1. 校验批量内 `max_rewires` 一致、`(楼栋, 频道)` 不重复；
2. 合并已有订阅，超过 12 笔直接判无解；
3. 未出现在本批的已有订阅作为固定负载先占带宽；本批中的已有订阅释放原上联占用，重新参与决策；
4. DFS 枚举每笔在 `allowed_uplinks` 中的选择，按 `(上联, 频道)` 去重计带宽，
   超带宽/超改线预算即剪枝；完整解按**改线数最少**优先，同改线数取确定性字典序；
5. 无完整解则不动任何状态；有解才整批替换并返回改线清单与两路余量。

## 六、交付核对（已实现 / 已验证 / 未完成）

### 已实现

- 两路上限上联 + 四个固定码率频道，组播去重计带宽（同频道同上联一份）；
- 批量开通：每笔带允许上联与整批改线上限，可行则整批开通、保留已有订阅，返回改线清单和两路余量；
- 无解保留原分配（含 12 笔上限、带宽硬约束、改线预算三类无解路径）；
- 本地模拟转发器：编号包按唯一已生效分配转发，返回两路份数与楼栋实收包号，支持日志查询/清空；
- Docker Compose（单 worker + 健康检查）、可运行 curl 示例、17 个 pytest 用例。

### 已验证（本环境实测）

- `pytest`：17/17 通过，覆盖初始拓扑、2 笔改线开通、预算不足无解保留、12 笔上限、
  带宽硬约束与去重不增带宽、强制改线、参数校验、转发去重、改线后按新分配收包、日志清空；
- 真实 uvicorn 进程跑通 `examples/api_demo.sh` 全流程：
  - 改线开通返回 B4/B5 两笔 U2→U1 改线，U1 90/100、U2 60/80；
  - 无解请求后分配不变，随后 C3 包仍按原分配由 U1 发 1 份、B4/B5 各收一份；
  - C2 包在两路各发 1 份（B3 走 U1、B9 走 U2），日志与楼栋实收包号一致。

### 未完成 / 限制

- 本环境没有 Docker 守护进程，`docker compose up --build` 未在本机实测；
  Dockerfile/compose 已写好，镜像内依赖与本地一致，需在有 Docker 的环境验证；
- 状态为进程内存存储，重启回到种子数据，未接数据库/持久化；
- 未做鉴权、多租户与水平扩展（单 worker 是有意为之，以保证单一已生效分配语义）。
