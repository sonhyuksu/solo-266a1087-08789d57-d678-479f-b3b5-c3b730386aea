#!/usr/bin/env bash
# 可运行的 API 示例：完整演示 查询 -> 改线开通 -> 无解保留 -> 模拟转发 -> 日志。
# 用法: BASE_URL=http://127.0.0.1:8000 bash examples/api_demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

jq_or_cat() {
  if command -v jq >/dev/null 2>&1; then jq .; else cat; fi
}

echo "================ 1. 健康检查 ================"
curl -sS "${BASE_URL}/health" | jq_or_cat

echo "================ 2. 拓扑与初始分配（两路余量）================"
curl -sS "${BASE_URL}/topology" | jq_or_cat

echo "================ 3. 整批改线开通（最小改线 2 笔，预算=2）================"
# 种子状态: U1 承载 C1,C2=45/100；U2 承载 C3,C4=80/80（打满）。
# B9-C2 只能走 U2 -> U2 需腾出带宽；B4/B5 的 C3 强制改到 U1（同频道只计一份）。
curl -sS -X POST "${BASE_URL}/subscriptions/provision" \
  -H 'Content-Type: application/json' \
  -d '{
    "items": [
      {"building": "B9", "channel": "C2", "allowed_uplinks": ["U2"], "max_rewires": 2},
      {"building": "B4", "channel": "C3", "allowed_uplinks": ["U1"], "max_rewires": 2},
      {"building": "B5", "channel": "C3", "allowed_uplinks": ["U1"], "max_rewires": 2}
    ]
  }' | jq_or_cat

echo "================ 4. 模拟转发 C3 的 1001 号包（按已生效分配）================"
curl -sS -X POST "${BASE_URL}/forward/send" \
  -H 'Content-Type: application/json' \
  -d '{"channel": "C3", "packet_no": 1001}' | jq_or_cat

echo "================ 5. 再发 C2 的 2002 号包 ================"
curl -sS -X POST "${BASE_URL}/forward/send" \
  -H 'Content-Type: application/json' \
  -d '{"channel": "C2", "packet_no": 2002}' | jq_or_cat

echo "================ 6. 无解场景：改线预算只有 1（保留原分配）================"
# 注意：此时第 3 步已生效；本请求无解时当前分配不变。
curl -sS -X POST "${BASE_URL}/subscriptions/provision" \
  -H 'Content-Type: application/json' \
  -d '{
    "items": [
      {"building": "B10", "channel": "C1", "allowed_uplinks": ["U2"], "max_rewires": 1},
      {"building": "B11", "channel": "C1", "allowed_uplinks": ["U2"], "max_rewires": 1},
      {"building": "B6",  "channel": "C4", "allowed_uplinks": ["U1"], "max_rewires": 1}
    ]
  }' | jq_or_cat

echo "================ 7. 无解后再发 C3 包，验证仍按原已生效分配转发 ================"
curl -sS -X POST "${BASE_URL}/forward/send" \
  -H 'Content-Type: application/json' \
  -d '{"channel": "C3", "packet_no": 1002}' | jq_or_cat

echo "================ 8. 转发日志与各楼栋实收包号 ================"
curl -sS "${BASE_URL}/forward/log" | jq_or_cat

echo "================ 9. 清空转发日志（不影响订阅分配）================"
curl -sS -X POST "${BASE_URL}/forward/reset" | jq_or_cat
