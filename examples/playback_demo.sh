#!/usr/bin/env bash
# 模拟入场 API 可运行示例（自带断言，跑完即知是否全部符合预期）。
#
# 覆盖需求中的三条主线：
#   场景一 回补：缓存中有符合回补预算的关键帧 -> 从缓存关键帧分批补起，
#                回补与直播按同一实收顺序交付、同包只交一次；
#   场景二 等待：缓存无可用关键帧 -> 阻塞入场，试发途中标记新关键帧，
#                在等待额度内起播；
#   场景三 掉队恢复：未领包被 16 包缓存淘汰 -> 报告断点，
#                从断点后缓存内最早的关键帧恢复并继续按顺序交付；
#   场景四 失败/校验：回补预算不足且不等待 -> entry_failed；
#                等待额度耗尽 -> entry_failed；选择未开通频道 -> 400。
#
# 用法:
#   docker compose up --build          # 或: uvicorn app.main:app --port 8000
#   BASE_URL=http://127.0.0.1:8000 bash examples/playback_demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

PASS=0
FAIL=0

# ---------- 小工具 ----------
# jget <body文件> <python表达式，根对象为 d>  -> 打印求值结果
jget() {
  "$PY" -c 'import json,sys
d=json.load(open(sys.argv[1],encoding="utf-8"))
print(eval(sys.argv[2], {"d": d}))' "$1" "$2"
}
# jcheck <body文件> <python表达式>  -> 表达式为真返回 0
jcheck() {
  "$PY" -c 'import json,sys
d=json.load(open(sys.argv[1],encoding="utf-8"))
sys.exit(0 if eval(sys.argv[2], {"d": d}) else 1)' "$1" "$2"
}
pretty() { "$PY" -m json.tool "$1" 2>/dev/null || cat "$1"; }
ok()   { echo "  ✅ $1"; PASS=$((PASS + 1)); }
bad()  { echo "  ❌ $1" >&2; FAIL=$((FAIL + 1)); }
check_eq() { # 描述 期望 实际
  local desc="$1" expected="$2" actual="$3"
  if [ "$expected" == "$actual" ]; then
    ok "$desc: $actual"
  else
    bad "$desc: 期望 [$expected] 实际 [$actual]"
  fi
}
check_expr() { # 描述 body文件 表达式
  local desc="$1" file="$2" expr="$3"
  if jcheck "$file" "$expr"; then ok "$desc"; else
    bad "$desc（表达式失败: $expr）"
    pretty "$file" >&2 || true
  fi
}
# api <名称> <METHOD> <路径> [JSON体]：body 存 $TMP_DIR/<名称>.body，HTTP 码存 .code
api() {
  local name="$1" method="$2" path="$3" body="${4:-}"
  local -a args=(-sS -o "$TMP_DIR/$name.body" -w '%{http_code}'
    -X "$method" "${BASE_URL}${path}")
  if [ -n "$body" ]; then
    args+=(-H 'Content-Type: application/json' -d "$body")
  fi
  curl "${args[@]}" > "$TMP_DIR/$name.code"
}
code() { cat "$TMP_DIR/$1.code"; }
body() { cat "$TMP_DIR/$1.body"; }
# 轮询会话列表直到出现目标等待会话（纯 curl 忙等，避免依赖 sleep）
wait_waiting_session() { # building channel 名称前缀
  local building="$1" channel="$2" tries="${3:-200}" i
  for ((i = 0; i < tries; i++)); do
    api "sess_poll" GET /playback/sessions >/dev/null
    if jcheck "$TMP_DIR/sess_poll.body" \
      "any(s['building']=='$building' and s['channel']=='$channel' and s['status']=='waiting' for s in d['sessions'])"; then
      return 0
    fi
  done
  return 1
}
# 顺序试发若干包：send_kf <名称前缀> <频道> <起始包号> <数量> <关键帧包号列表(逗号分隔)>
send_range() {
  local prefix="$1" channel="$2" start="$3" count="$4" kf_list="${5:-}"
  local i no kf
  for ((i = 0; i < count; i++)); do
    no=$((start + i))
    kf=false
    if [[ ",$kf_list," == *",$no,"* ]]; then kf=true; fi
    api "${prefix}_$no" POST /forward/send \
      "{\"channel\":\"$channel\",\"packet_no\":$no,\"is_keyframe\":$kf}" >/dev/null
    if [ "$(code "${prefix}_$no")" != "200" ]; then
      bad "试发 $channel/$no 失败: HTTP $(code "${prefix}_$no")"
      cat "$TMP_DIR/${prefix}_$no.body" >&2 || true
      return 1
    fi
  done
}
nos_of_batch() { jget "$1" "','.join(str(p['packet_no']) for p in d['batch'])"; }
delivered_nos() { jget "$1" "','.join(str(n) for n in d['delivered_packet_nos'])"; }

echo "================================================================"
echo " 模拟入场 API 示例  BASE_URL=$BASE_URL"
echo "================================================================"

# ---------- 0. 健康检查 + 重置到干净状态 ----------
api health GET /health
check_eq "GET /health" "200" "$(code health)"
check_expr "健康状态 ok" "$TMP_DIR/health.body" "d['status']=='ok'"
api reset POST /forward/reset
check_eq "重置转发/入场状态" "200" "$(code reset)"

# =================================================================
# 场景一：从缓存关键帧回补（B1 / C1，种子已开通，走 U1）
# 先发 16 包 101..116（正好填满 16 包缓存），关键帧 101、110
# =================================================================
echo; echo "================ 场景一：缓存关键帧回补 ================"
send_range s1 C1 101 16 "101,110"

api enter1 POST /playback/enter \
  '{"building":"B1","channel":"C1","max_wait_packets":0,"max_backfill_packets":8}'
echo "--- POST /playback/enter（回补决策）---"; pretty "$TMP_DIR/enter1.body"
check_eq "入场 HTTP 200" "200" "$(code enter1)"
check_expr "入场成功" "$TMP_DIR/enter1.body" "d['status']=='started'"
check_expr "起播来源=缓存回补" "$TMP_DIR/enter1.body" "d['start_source']=='cache_backfill'"
check_eq "选中最新符合预算的关键帧 110" "110" \
  "$(jget "$TMP_DIR/enter1.body" "d['start_keyframe']['packet_no']")"
check_eq "回补跨度=7（110..116 含关键帧）" "7" \
  "$(jget "$TMP_DIR/enter1.body" "d['backfill_span']")"
SID1=$(jget "$TMP_DIR/enter1.body" "d['session_id']")
echo "会话 ID: $SID1"

api f1 POST "/playback/sessions/$SID1/fetch" '{"max_packets":4}'
echo "--- 第一批领包（最多 4）---"; pretty "$TMP_DIR/f1.body"
check_eq "第一批按实收顺序为 110,111,112,113" "110,111,112,113" "$(nos_of_batch "$TMP_DIR/f1.body")"
check_expr "第一批全部标记为回补段" "$TMP_DIR/f1.body" "all(p['phase']=='backfill' for p in d['batch'])"

api f2 POST "/playback/sessions/$SID1/fetch" '{"max_packets":10}'
check_eq "第二批领完剩余回补 114,115,116" "114,115,116" "$(nos_of_batch "$TMP_DIR/f2.body")"
check_expr "第二批后追上缓存边沿" "$TMP_DIR/f2.body" "d['caught_up'] is True"

api f3 POST "/playback/sessions/$SID1/fetch" '{"max_packets":5}'
check_eq "无新包时本批为空" "0" "$(jget "$TMP_DIR/f3.body" "len(d['batch'])")"

# 入场后的直播包按同一顺序续接
send_range s1l C1 117 2 "118"
api f4 POST "/playback/sessions/$SID1/fetch" '{"max_packets":10}'
check_eq "回补后直播续交 117,118" "117,118" "$(nos_of_batch "$TMP_DIR/f4.body")"
check_expr "新包阶段标记为 live" "$TMP_DIR/f4.body" "all(p['phase']=='live' for p in d['batch'])"

api sess1 GET "/playback/sessions/$SID1"
check_eq "同一次入场交付序列 = 110..118（无重复）" \
  "110,111,112,113,114,115,116,117,118" "$(delivered_nos "$TMP_DIR/sess1.body")"

# =================================================================
# 场景二：等新关键帧（B3 / C2，种子已开通，走 U1）
# 先试发 201..204 四个非关键包；后台发起入场（最多等 5 个后续包，
# 回补预算 2 但缓存里根本没有关键帧），随后试发 205/206 非关键、207 关键。
# =================================================================
echo; echo "================ 场景二：等待新关键帧 ================"
send_range s2 C2 201 4 ""

# 后台发起阻塞入场
curl -sS -o "$TMP_DIR/enter2.body" -w '%{http_code}' \
  -X POST "${BASE_URL}/playback/enter" -H 'Content-Type: application/json' \
  -d '{"building":"B3","channel":"C2","max_wait_packets":5,"max_backfill_packets":2}' \
  > "$TMP_DIR/enter2.code" &
ENTER2_PID=$!

if wait_waiting_session B3 C2; then ok "后台入场已进入 waiting 状态"; else
  bad "未观察到 B3/C2 等待中的入场会话"
fi

send_range s2w C2 205 2 ""          # 205、206 非关键帧，占用 2 个等待额度
api s2k POST /forward/send \
  '{"channel":"C2","packet_no":207,"is_keyframe":true}' >/dev/null
wait "$ENTER2_PID"
echo "--- 等待到关键帧后的入场响应 ---"; pretty "$TMP_DIR/enter2.body"
check_eq "等待入场 HTTP 200" "200" "$(cat "$TMP_DIR/enter2.code")"
check_expr "等待场景入场成功" "$TMP_DIR/enter2.body" "d['status']=='started'"
check_expr "起播来源=等待新关键帧" "$TMP_DIR/enter2.body" "d['start_source']=='waited_keyframe'"
check_eq "新关键帧包号 207" "207" \
  "$(jget "$TMP_DIR/enter2.body" "d['start_keyframe']['packet_no']")"
check_eq "实际等待 3 个后续实收包" "3" \
  "$(jget "$TMP_DIR/enter2.body" "d['wait_packets_observed']")"
SID2=$(jget "$TMP_DIR/enter2.body" "d['session_id']")

api g1 POST "/playback/sessions/$SID2/fetch" '{"max_packets":2}'
check_eq "起播关键帧 207 在首批交付" "207" "$(nos_of_batch "$TMP_DIR/g1.body")"
send_range s2l C2 208 2 "209"
api g2 POST "/playback/sessions/$SID2/fetch" '{"max_packets":4}'
check_eq "随后直播按序交付 208,209" "208,209" "$(nos_of_batch "$TMP_DIR/g2.body")"
api sess2 GET "/playback/sessions/$SID2"
check_eq "会话交付序列 207,208,209（不含入场前无关键帧的 201..206）" \
  "207,208,209" "$(delivered_nos "$TMP_DIR/sess2.body")"

# =================================================================
# 场景三：掉队恢复（B4 / C3，种子已开通，原走 U2）
# 先发 301..318（关键帧 301、317）-> 入场从 317 补起，只领 1 包；
# 再猛发 319..340（关键帧 325、333），把待领的 318..324 挤出 16 包缓存；
# fetch 应报告断点 [18,24]（包 318..324），并从断点后最早关键帧 325 恢复。
# =================================================================
echo; echo "================ 场景三：淘汰断点与关键帧恢复 ================"
send_range s3 C3 301 18 "301,317"

api enter3 POST /playback/enter \
  '{"building":"B4","channel":"C3","max_wait_packets":0,"max_backfill_packets":5}'
echo "--- 入场决策（从缓存关键帧 317 起播）---"; pretty "$TMP_DIR/enter3.body"
check_eq "场景三入场 HTTP 200" "200" "$(code enter3)"
check_eq "起播关键帧 317" "317" \
  "$(jget "$TMP_DIR/enter3.body" "d['start_keyframe']['packet_no']")"
SID3=$(jget "$TMP_DIR/enter3.body" "d['session_id']")

api h0 POST "/playback/sessions/$SID3/fetch" '{"max_packets":1}'
check_eq "先只领 1 包 317，游标停在 318" "317" "$(nos_of_batch "$TMP_DIR/h0.body")"

send_range s3f C3 319 22 "325,333"   # 319..340，缓存滚动淘汰
api h1 POST "/playback/sessions/$SID3/fetch" '{"max_packets":10}'
echo "--- 触发断点后的领包响应（含 breakpoint 与 resync）---"; pretty "$TMP_DIR/h1.body"
check_expr "报告淘汰断点" "$TMP_DIR/h1.body" "d['breakpoint'] is not None and d['breakpoint']['type']=='packets_evicted'"
check_eq "断点序号区间 [18,24]" "[18, 24]" \
  "$(jget "$TMP_DIR/h1.body" "str(d['breakpoint']['missing_seq_range'])")"
check_eq "断点缺失包号 318..324" "318,319,320,321,322,323,324" \
  "$(jget "$TMP_DIR/h1.body" "','.join(str(p['packet_no']) for p in d['breakpoint']['missing_packets'])")"
check_eq "从断点后最早关键帧 325 恢复" "325" \
  "$(jget "$TMP_DIR/h1.body" "d['resync']['recovery_keyframe']['packet_no']")"
check_eq "恢复同批按序交付 325..334" \
  "325,326,327,328,329,330,331,332,333,334" "$(nos_of_batch "$TMP_DIR/h1.body")"

api h2 POST "/playback/sessions/$SID3/fetch" '{"max_packets":10}'
check_eq "第二批追上边沿 335..340" "335,336,337,338,339,340" "$(nos_of_batch "$TMP_DIR/h2.body")"
check_expr "第二批后已追上" "$TMP_DIR/h2.body" "d['caught_up'] is True"

send_range s3l C3 341 2 "342"
api h3 POST "/playback/sessions/$SID3/fetch" '{"max_packets":10}'
check_eq "恢复后直播续交 341,342" "341,342" "$(nos_of_batch "$TMP_DIR/h3.body")"

api sess3 GET "/playback/sessions/$SID3"
check_eq "完整交付序列 = 317 + 325..342（断点段 318..324 不交付）" \
  "317,325,326,327,328,329,330,331,332,333,334,335,336,337,338,339,340,341,342" \
  "$(delivered_nos "$TMP_DIR/sess3.body")"
check_expr "会话事件流包含断点恢复记录" "$TMP_DIR/sess3.body" \
  "any(e['type']=='breakpoint_resync' for e in d['events'])"

# =================================================================
# 场景四：失败路径与入参校验
# 先为两个“专用楼栋”开通频道（同频道同上联已承载，不增加带宽），
# 保证本节缓存与前三节互不污染。
# =================================================================
echo; echo "================ 场景四：入场失败与校验 ================"
api prov4a POST /subscriptions/provision \
  '{"items":[{"building":"B7","channel":"C1","allowed_uplinks":["U1"],"max_rewires":0}]}'
check_eq "为失败场景开通 B7/C1" "200" "$(code prov4a)"
check_expr "B7/C1 开通 activated" "$TMP_DIR/prov4a.body" "d['status']=='activated'"
api prov4b POST /subscriptions/provision \
  '{"items":[{"building":"B8","channel":"C2","allowed_uplinks":["U1"],"max_rewires":0}]}'
check_eq "为等待场景开通 B8/C2" "200" "$(code prov4b)"
check_expr "B8/C2 开通 activated" "$TMP_DIR/prov4b.body" "d['status']=='activated'"

# 4a 回补预算不足且等待额度为 0：B7/C1 刚开通、缓存只有本节 5 包，
# 唯一关键帧 501 在最老位置，跨度 5 > 预算 2
send_range s4a C1 501 5 "501"
api enter4a POST /playback/enter \
  '{"building":"B7","channel":"C1","max_wait_packets":0,"max_backfill_packets":2}'
echo "--- 回补预算不足响应 ---"; pretty "$TMP_DIR/enter4a.body"
check_eq "失败入场 HTTP 仍为 200（业务结果）" "200" "$(code enter4a)"
check_expr "状态 entry_failed" "$TMP_DIR/enter4a.body" "d['status']=='entry_failed'"
check_eq "失败原因 no_startable_keyframe" "no_startable_keyframe" \
  "$(jget "$TMP_DIR/enter4a.body" "d['reason']")"

# 4b 等待额度耗尽：B8/C2 刚开通，3 个非关键包 401..403 打底，
# 后台入场 max_wait=2；随后 404、405 两个后续非关键包耗尽额度
send_range s4b C2 401 3 ""
curl -sS -o "$TMP_DIR/enter4b.body" -w '%{http_code}' \
  -X POST "${BASE_URL}/playback/enter" -H 'Content-Type: application/json' \
  -d '{"building":"B8","channel":"C2","max_wait_packets":2,"max_backfill_packets":0}' \
  > "$TMP_DIR/enter4b.code" &
ENTER4B_PID=$!
wait_waiting_session B8 C2 || true
send_range s4w C2 404 2 ""        # 404、405 两个后续非关键包
wait "$ENTER4B_PID"
echo "--- 等待额度耗尽响应 ---"; pretty "$TMP_DIR/enter4b.body"
check_expr "等待耗尽 -> entry_failed" "$TMP_DIR/enter4b.body" \
  "d['status']=='entry_failed' and d['reason']=='wait_budget_exhausted'"
check_eq "观察到 2 个后续包" "2" \
  "$(jget "$TMP_DIR/enter4b.body" "d['wait_packets_observed']")"

# 4c 选择本楼未开通的频道 -> 400 not_subscribed（B9 在本示例中始终未开通）
api enter4c POST /playback/enter \
  '{"building":"B9","channel":"C1","max_wait_packets":1,"max_backfill_packets":4}'
echo "--- 未开通频道响应 ---"; pretty "$TMP_DIR/enter4c.body"
check_eq "未开通频道 HTTP 400" "400" "$(code enter4c)"
check_expr "原因 not_subscribed" "$TMP_DIR/enter4c.body" "d['reason']=='not_subscribed'"

# 4d 非法预算 -> 422
api enter4d POST /playback/enter \
  '{"building":"B1","channel":"C1","max_wait_packets":-1,"max_backfill_packets":4}'
check_eq "负预算 HTTP 422" "422" "$(code enter4d)"

echo; echo "================================================================"
echo " 示例核对完成：通过 $PASS 项，失败 $FAIL 项"
echo " 可继续手动探索："
echo "   curl -sS $BASE_URL/playback | python3 -m json.tool"
echo "   curl -sS $BASE_URL/playback/cache/B4/C3 | python3 -m json.tool"
echo "   curl -sS $BASE_URL/playback/sessions | python3 -m json.tool"
echo "================================================================"
if [ "$FAIL" -ne 0 ]; then exit 1; fi
