#!/usr/bin/env bash
# 收蛋·快速通道 —— 一次调用完成「网络预检 → 按需同步 → 抓数 → 打印口播文案」
#
# 用法：
#   bash run_now.sh          立刻出结果，数据没出也不等（约 5~10 秒）
#   bash run_now.sh --wait   数据没出就一直等，每 3 分钟重抓，21:45 截止
#
# 设计要点（都是为了"快"）：
#   * 网络预检最多 3 秒，github 不通就直接跳过同步，绝不空等
#   * git pull 用 20 秒硬超时 + 低速熔断，网慢也不会卡死
#   * --copy-only 不落盘 egg-data.json，工作区保持干净 → 下次同步不会被脏文件阻塞
#   * 不碰 git push / GitHub API（网络不通时这两样最容易长时间挂住）
cd "$(dirname "$0")" || exit 1

# Git Bash 默认 locale 下 grep/sed 匹配不了 emoji（💡/💖），用 C locale 按字节匹配
export LC_ALL=C

WAIT=0
[ "$1" = "--wait" ] && WAIT=1

# 重抓截止时间：用「启动当天的 21:45」绝对时间戳，而不是 HHMM。
# 只用 HHMM 会在跨过午夜后重新变成「小于 21:45」，循环就会一直跑到第二天（2026-11-05 踩过，
# 一个后台任务从周五晚跑到周日中午）。用 epoch 比较，过点即停。
DEADLINE=$(date -d "$(date +%Y-%m-%d) 21:45" +%s 2>/dev/null || echo 0)
past_cutoff() {
  [ "$DEADLINE" -gt 0 ] && [ "$(date +%s)" -ge "$DEADLINE" ]
}

# ── 1) 网络预检 + 按需同步 ────────────────────────────────────────────
if curl -s -o /dev/null --max-time 3 https://github.com; then
  if /usr/bin/timeout 20 git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=8 \
       pull --ff-only -q >/dev/null 2>&1; then
    echo "[已同步 $(git log --oneline -1 | cut -c1-8)]"
  else
    echo "[同步跳过（网络慢或本地有改动）]"
  fi
else
  echo "[跳过同步（github 不通）]"
fi

# ── 2) 抓数 + 出文案（数据没出时按需重试）─────────────────────────────
while :; do
  OUT=$(python swsmu_debt_daily.py --copy-only 2>&1)
  RC=$?

  if echo "$OUT" | grep -q "💡"; then
    # --wait 模式：若还有产品未出，继续重抓，直到全齐或 21:45 截止
    if [ "$WAIT" = "1" ] && echo "$OUT" | grep -q "未出" && ! past_cutoff; then
      echo "$(date '+%H:%M:%S') 已有部分净值（仍有产品未出），90 秒后重抓（截止 21:45）"
      sleep 90
      continue
    fi
    echo "$OUT" | grep -E "净值日期:|两个数据源均无|未找到数据|净值未出" | head -8
    echo "---------- 口播文案 ----------"
    echo "$OUT" | sed -n '/💡/,/💖/p'
    exit 0
  fi

  # 非交易日 / 其他情况：如实回报，不重试
  if [ "$RC" != "2" ]; then
    # --wait 模式：网络类错误（SSL 握手超时、URLError 等）算临时故障，继续重抓
    if [ "$WAIT" = "1" ] && echo "$OUT" | grep -qE "URLError|SSL|handshake|timed out|TimeoutError|IncompleteRead|RemoteDisconnected|ConnectionResetError|ReadTimeout" && ! past_cutoff; then
      echo "$(date '+%H:%M:%S') 网络抖动（$RC），30 秒后重试（截止 21:45）"
      sleep 30
      continue
    fi
    echo "$OUT" | tail -6
    exit "$RC"
  fi

  # RC=2 = 当日净值还没出
  if [ "$WAIT" = "0" ] || past_cutoff; then
    echo "$OUT" | tail -3
    echo "（未生成文案：当日净值尚未更新）"
    exit 2
  fi
  echo "$(date '+%H:%M:%S') 净值未出，90 秒后重试（截止 21:45）"
  sleep 90
done
