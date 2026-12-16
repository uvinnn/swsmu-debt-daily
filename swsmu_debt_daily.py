#!/usr/bin/env python3
"""
申万菱信债基每日收蛋文案自动生成器
数据来源：天天基金公开 API（https://fund.eastmoney.com）
部署环境：GitHub Actions（每天 20:00 北京时间自动运行）
推送渠道：钉钉群机器人 + egg-data.json（供 H5 页面读取）
"""

import re
import json
import sys
import os
import time
import hmac
import hashlib
import base64
import urllib.request
import urllib.parse
from datetime import datetime, date, timedelta, timezone

# ============================================================
# 时间基准：一律用北京时间
# ============================================================
# 重要：GitHub Actions 的 runner 时钟是 UTC，若直接用本机时间会差 8 小时，
# 导致重试截止/静默时段/日期判断全部错位（曾把北京 09:13 误判成"凌晨静默时段"）。
BJ_TZ = timezone(timedelta(hours=8))


def bjnow():
    """当前北京时间"""
    return datetime.now(BJ_TZ)


def bj_today():
    """当前北京日期"""
    return bjnow().date()

# ============================================================
# 配置
# ============================================================

# 目标产品列表（同蛋数时按 sort_order 升序排列）
# 排序规则：蛋数高→低，同蛋数主推产品优先，然后非主推
# 主推4只顺序：稳鑫30天A → 稳鑫60天A → 稳鑫90天A → 申万菱信季季瑞A
TARGET_FUNDS = [
    ("015489", "稳鑫30天A", True, 1),
    ("016748", "稳鑫60天A", True, 2),
    ("015923", "稳鑫90天A", True, 3),
    ("022061", "申万菱信季季瑞A", True, 4),
    ("007240", "安泰瑞利C", False, 5),
    ("011986", "申万菱信合利C", False, 6),
    ("005990", "安泰惠利C", False, 7),
# 2026-09-04 起：应用户要求，安泰裕利C(019046) 不再播报，已从列表移除
    ("019045", "安泰裕利A", False, 8),  # 2026-12-16 起：应用户要求新增播报
    ("007391", "安泰丰利A", False, 9),  # 2026-12-16 起：应用户要求新增播报
]

# 天天基金 API
API_URL = (
    "https://fund.eastmoney.com/Data/Fund_JJJZ_Data.aspx"
    "?t=1&lx=1&letter=&gsid=80045188&sort=zdf,desc&page=1,200"
)

# 文案模板
TEMPLATE = """💡闲钱理财债短情长，小顾家的债基今天也来给大家加加油！

{product_list}

📚讨论区活动福利多多，小伙伴们关注起来！
💖欢迎大家持续关注~"""

# 钉钉机器人配置（从环境变量读取）
DINGTALK_WEBHOOK = os.environ.get("DINGTALK_WEBHOOK", "")
DINGTALK_SECRET = os.environ.get("DINGTALK_SECRET", "")

# egg-data.json 路径
EGG_DATA_PATH = "egg-data.json"

# --copy-only / COPY_ONLY=1：控制台只输出口播文案（对话里只要这段，不打印日报卡片预览）
# 注意：只影响控制台输出，钉钉仍然照常推「口播 + 日报」两条
COPY_ONLY = "--copy-only" in sys.argv or os.environ.get("COPY_ONLY") == "1"

# ---- 运行时间窗口（北京时间）----
# 净值明细刷出越来越晚（近期常常 20:30 之后才陆续出、极端到 21:46 才齐），
# 重试截止从 20:30 后移到 21:45，避免"数据其实会出、但脚本已经放弃"。
RETRY_CUTOFF_HOUR, RETRY_CUTOFF_MINUTE = 21, 45

# 深夜静默时段：GitHub 的 cron 高峰期可能把 20:00 的任务延迟到凌晨才真正执行，
# 那种运行既拿不到有效数据、又会在深夜往钉钉推告警，所以直接静默退出。
# FORCE_PUSH=1（人工更正重推）和 --copy-only（本地/对话手动跑）不受限制。
QUIET_FROM_HOUR, QUIET_TO_HOUR = 22, 7

# 出文案的最低数据量：8 只里至少 5 只有净值就先出文案（缺的在文案/日报里点名），
# 早给一版远好过让用户干等——完整版随后自动补推（去重逻辑允许"缺产品的版本"被完整版覆盖）。
MIN_FUNDS_FOR_COPY = 1  # 2026-12-02：原为5，数据偏晚时仅1只出数即异常退出，降为1避免整晚停摆

# 早推时点：过了这个点数据还不齐，就先推现有部分版，不再干等到 21:45 截止
EARLY_PUSH_HOUR, EARLY_PUSH_MINUTE = 20, 15


def retry_cutoff(now=None):
    """今日重试截止时间"""
    now = now or bjnow()
    return now.replace(hour=RETRY_CUTOFF_HOUR, minute=RETRY_CUTOFF_MINUTE,
                       second=0, microsecond=0)


def in_quiet_hours(now=None):
    """是否处于深夜静默时段"""
    now = now or bjnow()
    return now.hour >= QUIET_FROM_HOUR or now.hour < QUIET_TO_HOUR


def fetch_fund_data():
    """从天天基金 API 抓取申万菱信全部基金净值数据。"""
    # 带 _=时间戳 防 CDN 缓存（重试模式下同一 URL 可能被缓存，读到旧净值日期）
    req = urllib.request.Request(
        API_URL + f"&_={int(time.time() * 1000)}",
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://fund.eastmoney.com/",
        })
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("gbk", errors="replace")

    # 提取 showday 数组
    showday = []
    sd_match = re.search(r'showday:\s*(\[[^\]]+\])', raw)
    if sd_match:
        showday = eval(sd_match.group(1))

    # 提取 datas 数组
    datas = []
    datas_start = raw.index('datas:[') + len('datas:')
    depth = 0
    datas_end = datas_start
    for i in range(datas_start, len(raw)):
        c = raw[i]
        if c == '[':
            depth += 1
        elif c == ']':
            depth -= 1
            if depth == 0:
                datas_end = i + 1
                break

    datas_str = raw[datas_start:datas_end]

    row_pattern = re.compile(r'\[([^\]]*(?:\[[^\]]*\][^\]]*)*)\]')
    for m in row_pattern.finditer(datas_str):
        row_str = m.group(1)
        fields = []
        i = 0
        while i < len(row_str):
            while i < len(row_str) and row_str[i] in ' \t\n\r':
                i += 1
            if i >= len(row_str):
                break
            if row_str[i] == '"':
                j = i + 1
                while j < len(row_str):
                    if row_str[j] == '\\':
                        j += 2
                    elif row_str[j] == '"':
                        break
                    else:
                        j += 1
                fields.append(row_str[i+1:j])
                i = j + 1
            elif row_str[i] == ',':
                fields.append('')
                i += 1
            else:
                j = i
                while j < len(row_str) and row_str[j] != ',':
                    j += 1
                val = row_str[i:j].strip()
                if val == '':
                    fields.append('')
                else:
                    fields.append(val)
                i = j
            while i < len(row_str) and row_str[i] == ',':
                i += 1
        if fields:
            datas.append(fields)

    return datas, showday


def fetch_latest_growth(code):
    """
    备用数据源：从天天基金「单只基金历史净值」接口取最新一日增长率。
    用途：批量接口对部分产品（如暂停申购的份额）不返回当日净值字段，
          直接用会误判成 0 蛋，这里兜底补齐。
    返回 (净值日期, 日增长率字符串)，取不到返回 (None, None)

    注意：纯 JSON 与 JSONP(callback=cb) 两个 URL 变体在 CDN 上缓存版本可能不一致
    （实测一个已刷新到当日、另一个还停在昨日），所以两个都查、取日期更新的那条。
    """
    ts = int(time.time() * 1000)
    variants = [
        (f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}"
         f"&pageIndex=1&pageSize=5&_={ts}", False),
        (f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}"
         f"&pageIndex=1&pageSize=5&callback=cb&_={ts}", True),
    ]
    best = (None, None)
    for url, is_jsonp in variants:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "http://fund.eastmoney.com/",
        })
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                txt = resp.read().decode("utf-8", "replace").strip()
            if is_jsonp:
                if txt.startswith("cb("):
                    txt = txt[3:]
                if txt.endswith(")"):
                    txt = txt[:-1]
            lst = json.loads(txt)["Data"]["LSJZList"]
            if lst:
                cand = (lst[0].get("FSRQ"), lst[0].get("JZZZL"))
                if best[0] is None or (cand[0] or "") > (best[0] or ""):
                    best = cand
        except Exception as e:
            print(f"    备用接口异常({code} {'JSONP' if is_jsonp else 'JSON'}): {e}")
    return best


def parse_egg_count(growth_rate_str):
    """将日增长率字符串转换为收蛋数（1bp = 1蛋）"""
    try:
        rate = float(growth_rate_str)
    except (ValueError, TypeError):
        return 0
    return int(round(rate * 100))


def format_change(growth_rate):
    """把日增长率统一格式化为 +0.02% / -0.02% / 0.00%

    历史脏数据里出现过 '+-0.02'、'--0.01' 这类双符号，H5 用 parseFloat 判定涨跌配色
    时会得到 NaN 而显示成灰色，所以这里把开头连续的 +/- 折叠成单个符号。
    """
    s = str(growth_rate).strip().replace('%', '').replace(' ', '')
    s = re.sub(r'^[+\-]+', lambda m: '-' if '-' in m.group(0) else '+', s)
    try:
        val = float(s)
    except (ValueError, TypeError):
        return f"{s}%"
    if val > 0:
        return f"+{val:.2f}%"
    if val < 0:
        return f"-{abs(val):.2f}%"
    return "0.00%"


def build_copy(egg_results):
    """生成最终文案，按蛋数从高到低，同蛋数按 sort_order"""
    egg_results.sort(key=lambda x: (-x["egg"], x["sort_order"]))

    lines = []
    for item in egg_results:
        if item["egg"] >= 0:
            lines.append(f"【{item['name']}】收{item['egg']}蛋；")
        else:
            lines.append(f"【{item['name']}】碎{abs(item['egg'])}蛋；")

    return TEMPLATE.format(product_list="\n".join(lines))


def _dingtalk_post(payload, label="钉钉"):
    """通过钉钉群机器人发送消息（加签模式），payload 为完整消息体 dict"""
    if not DINGTALK_WEBHOOK or not DINGTALK_SECRET:
        print(f"⚠️ 未配置钉钉 Webhook，跳过推送（{label}）")
        return False

    timestamp = str(round(time.time() * 1000))
    secret_enc = DINGTALK_SECRET.encode('utf-8')
    string_to_sign = f'{timestamp}\n{DINGTALK_SECRET}'
    string_to_sign_enc = string_to_sign.encode('utf-8')
    hmac_code = hmac.new(secret_enc, string_to_sign_enc, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))

    url = f"{DINGTALK_WEBHOOK}&timestamp={timestamp}&sign={sign}"

    data = json.dumps(payload).encode('utf-8')

    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        result = json.loads(resp.read().decode('utf-8'))
        if result.get("errcode") == 0:
            print(f"✅ {label}推送成功")
            return True
        else:
            print(f"❌ {label}推送失败: {result}")
            return False


def send_dingtalk(text):
    """发送纯文本消息（用于失败/延迟告警）"""
    return _dingtalk_post({"msgtype": "text", "text": {"content": text}})


H5_URL = "https://uvinnn.github.io/swsmu-debt-daily/egg-tracker.html"


def build_daily_report(egg_results, nav_date, no_nav=None):
    """
    构建钉钉「收蛋日报」卡片（markdown）。
    样式对齐线上历史版本：
      🐔 收蛋日报 | YYYY-MM-DD
      今日合计收 X 蛋
      - 🔴 产品 收 N 蛋   （正收益红点）
      - ⚫ 产品 收 0 蛋   （零收益黑点）
      - 🟢 产品 碎 N 蛋   （负收益绿点）
      👉 查看详情（跳转 H5 追踪页）
    """
    egg_results = sorted(egg_results, key=lambda x: (-x["egg"], x["sort_order"]))
    total = sum(r["egg"] for r in egg_results if r["egg"] > 0)

    lines = []
    for r in egg_results:
        if r["egg"] > 0:
            lines.append(f"- 🔴 {r['name']} 收 {r['egg']} 蛋")
        elif r["egg"] == 0:
            lines.append(f"- ⚫ {r['name']} 收 0 蛋")
        else:
            lines.append(f"- 🟢 {r['name']} 碎 {abs(r['egg'])} 蛋")

    md = f"### 🐔 收蛋日报 | {nav_date}\n\n"
    md += f"**今日合计收 {total} 蛋**\n\n"
    md += "\n".join(lines) + "\n\n"
    if no_nav:
        md += (f"⚠️ {('、'.join(no_nav))} 今日净值未公布，真实收益未知，"
               f"未计入本日报（非 0 蛋）\n\n")
    md += f"👉 [查看详情]({H5_URL})"

    title = f"🐔 收蛋日报 | {nav_date}"
    return title, md


def push_dingtalk_daily(copy_text, title, report_md):
    """
    钉钉分两条推送：
      ① 口播文案（纯文本，原样可复制，直接贴到蚂蚁财富号投放）
      ② 收蛋日报卡片（markdown，带日期/合计/涨跌标识/跳转 H5）
    """
    ok_copy = _dingtalk_post(
        {"msgtype": "text", "text": {"content": copy_text}},
        label="①口播文案",
    )
    ok_report = _dingtalk_post(
        {"msgtype": "markdown", "markdown": {"title": title, "text": report_md}},
        label="②收蛋日报",
    )
    if ok_copy and ok_report:
        print("✅ 两条消息均已推送（口播文案 + 收蛋日报）")
    else:
        print(f"⚠️ 推送结果：口播文案 {'成功' if ok_copy else '失败'}，"
              f"收蛋日报 {'成功' if ok_report else '失败'}")
    return ok_copy and ok_report


def has_record_today(nav_date):
    """今天是否已经为这份净值写过记录（无论完整与否，用于避免重复推部分版）"""
    if not os.path.exists(EGG_DATA_PATH):
        return False
    try:
        with open(EGG_DATA_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    today_str = bj_today().strftime("%Y-%m-%d")
    return any(rec.get("date") == today_str and rec.get("nav_date") == nav_date
               for rec in data.get("records", []))


def already_pushed_today(nav_date, no_nav=None):
    """
    判断今天这份净值数据是否已经推送过（避免同一天重复发钉钉）。
    判定条件：egg-data.json 中已存在 date=今天 且 nav_date 相同的记录，
    且「缺失清单」与本次一致 —— 只在数据有进展（补齐了产品）时才允许补推，
    否则多时段运行会把同一份部分版重复推好几次。
    设置环境变量 FORCE_PUSH=1 可强制再次推送。
    """
    if os.environ.get("FORCE_PUSH") == "1":
        return False
    if not os.path.exists(EGG_DATA_PATH):
        return False
    try:
        with open(EGG_DATA_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False

    today_str = bj_today().strftime("%Y-%m-%d")
    cur_missing = set(no_nav or [])
    for rec in data.get("records", []):
        if rec.get("date") == today_str and rec.get("nav_date") == nav_date:
            prev_missing = set(rec.get("no_nav") or [])
            # 与上次推的内容完全一样 → 跳过；有进展（缺失变少/变多）→ 允许再推
            return cur_missing == prev_missing
    return False


def update_egg_data(egg_results, nav_date, copy_text, no_nav=None):
    """更新 egg-data.json（历史累积格式，H5 页面读取）"""
    today_str = bj_today().strftime("%Y-%m-%d")

    # 排序后构建当日记录
    sorted_results = sorted(egg_results, key=lambda x: (-x["egg"], x["sort_order"]))
    total_eggs = sum(r["egg"] for r in sorted_results if r["egg"] > 0)

    today_record = {
        "date": today_str,
        "nav_date": nav_date,
        "total": total_eggs,
        "results": [
            {
                "code": r["code"],
                "name": r["name"],
                "eggs": r["egg"],
                "change": format_change(r["growth_rate"])
            }
            for r in sorted_results
        ],
        "copy": copy_text
    }

    # 记录"净值未出、未纳入文案"的产品，留痕备查（绝不按 0 蛋计入）
    if no_nav:
        today_record["no_nav"] = no_nav

    # 读取现有数据
    existing = {"records": []}
    if os.path.exists(EGG_DATA_PATH):
        try:
            with open(EGG_DATA_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {"records": []}

    records = existing.get("records", [])

    # 替换同一天的数据，否则插入
    replaced = False
    for i, rec in enumerate(records):
        if rec.get("date") == today_str:
            # 防回退：本地已存的是更完整的版本（产品更多且无缺失），
            # 本次却是部分版（产品更少 / 有 no_nav），则不覆盖，避免把完整记录写坏。
            old_n, new_n = len(rec.get("results", [])), len(today_record["results"])
            if old_n > new_n and not rec.get("no_nav"):
                print(f"⏭️ 本地已有更完整记录（{old_n} 只 vs 本次 {new_n} 只），"
                      f"保留旧记录不覆盖（如需强制请设 FORCE_PUSH=1）")
                if os.environ.get("FORCE_PUSH") != "1":
                    return
            records[i] = today_record
            replaced = True
            break
    if not replaced:
        records.insert(0, today_record)

    # 按日期降序，保留最多 90 天
    records.sort(key=lambda r: r.get("date", ""), reverse=True)
    records = records[:90]

    with open(EGG_DATA_PATH, "w", encoding="utf-8") as f:
        json.dump({"records": records}, f, ensure_ascii=False, indent=2)

    print(f"✅ egg-data.json 已更新（共 {len(records)} 条记录）")


# ── A股休市日「权威日历」（来源：上证公告〔2025〕45号 / 国办发明电〔2025〕7号）──
# 为什么要内置日历：第三方节假日 API（timor.tech）的 2026 年数据错乱，会把
#   2026-09-28（周一，中秋假期后照常开市）误判成「中秋节」休市，
# 导致整个交易日被静默跳过 —— 当晚钉钉不推、H5 无数据，且没有任何报错。
# 对已收录的年份一律以本地权威日历为准，API 只作为未收录年份的兜底。
# ⚠️ 每年 12 月交易所公布次年休市安排后，需要往这里补一行新年份的集合。
A_SHARE_CLOSED_DAYS = {
    "2026": {
        "2026-01-01", "2026-01-02", "2026-01-03",                                # 元旦
        "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
        "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",                   # 春节
        "2026-04-04", "2026-04-05", "2026-04-06",                                # 清明节
        "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",     # 劳动节
        "2026-06-19", "2026-06-20", "2026-06-21",                                # 端午节
        "2026-09-25", "2026-09-26", "2026-09-27",                                # 中秋节
        "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
        "2026-10-05", "2026-10-06", "2026-10-07",                                # 国庆节
    },
}


def is_trading_day(check_date):
    """
    判断是否为A股交易日。
    - 周六/周日直接返回 False
    - 已收录年份（见 A_SHARE_CLOSED_DAYS）按本地权威日历判断，不依赖第三方接口
    - 未收录年份回退 timor.club 节假日 API
    - API 不可用时，回退到仅跳过周末（宁可多发不漏发）
    """
    # 先排除周末
    if check_date.weekday() >= 5:  # 5=周六, 6=周日
        return False

    # 权威日历优先（2026 等已收录年份）
    closed = A_SHARE_CLOSED_DAYS.get(str(check_date.year))
    if closed is not None:
        return check_date.strftime("%Y-%m-%d") not in closed

    # 查询节假日 API（timor.club，免费，无需 key）
    try:
        date_str = check_date.strftime("%Y%m%d")
        url = f"https://timor.tech/api/holiday/info/{date_str}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        # type: 0=工作日, 1=周末, 2=节假日, 3=调休（本是休息日但需上班）
        day_type = data.get("type", {}).get("type")
        if day_type == 3:
            # 调休工作日（本是周末但要上班），债基正常交易
            return True
        if day_type in (1, 2):
            # 周末或法定节假日
            return False
        # type==0 或 API 返回异常，视为工作日
        return True
    except Exception as e:
        print(f"  ⚠️ 节假日 API 查询失败 ({e})，按工作日处理")
        return True


def main():
    today = bj_today()
    print(f"[{bjnow().strftime('%Y-%m-%d %H:%M:%S')}] 开始抓取基金净值数据...")

    # 深夜静默保护：GitHub cron 高峰期会把 20:00 的任务延迟到凌晨才跑，
    # 那种运行数据已过时，只静默退出，不推送、不告警（避免深夜打扰用户）。
    if (not COPY_ONLY and os.environ.get("FORCE_PUSH") != "1"
            and os.environ.get("ALLOW_QUIET") != "1" and in_quiet_hours()):
        print(f"🌙 当前 {bjnow().strftime('%H:%M')} 属静默时段（延迟触发的运行），"
              f"跳过推送与告警，数据由次日任务统一处理。")
        sys.exit(0)

    # 非交易日直接退出（不发钉钉，不更新数据）
    if not is_trading_day(today):
        weekday_name = ["周一","周二","周三","周四","周五","周六","周日"][today.weekday()]
        print(f"📅 今天是 {today.strftime('%Y-%m-%d')} {weekday_name}，非交易日，跳过执行。")
        sys.exit(0)

    all_data, showday = fetch_fund_data()
    print(f"  获取到 {len(all_data)} 条基金数据")
    print(f"  净值日期: {showday}")

    latest_nav_date = showday[0] if showday else "未知"
    today_str = today.strftime("%Y-%m-%d")

    egg_results = []
    missing = []      # 数据源里完全找不到该产品
    no_nav = []       # 产品存在，但拿不到当日净值（真实收益未知，绝不能按 0 蛋算）

    for code, name, is_priority, sort_order in TARGET_FUNDS:
        found = None
        for row in all_data:
            if len(row) > 0 and row[0] == code:
                found = row
                break

        if not found:
            missing.append(f"{code} {name}")
            print(f"  ⚠️ {code} {name}: 未找到数据")
            continue

        growth_rate = found[8] if len(found) > 8 else "0"

        # 批量接口当日字段为空（常见于暂停申购产品）→ 用单只净值接口兜底补齐
        if not str(growth_rate).strip():
            f_date, f_rate = fetch_latest_growth(code)
            # 数据源偶发闪断（同一只上一分钟有、这一分钟没有）→ 立刻复检一次，避免假"未出"
            if not (f_date == latest_nav_date and str(f_rate).strip() not in ("", "None")):
                time.sleep(2)
                f_date2, f_rate2 = fetch_latest_growth(code)
                if f_date2 == latest_nav_date and str(f_rate2).strip() not in ("", "None"):
                    f_date, f_rate = f_date2, f_rate2
            if f_date == latest_nav_date and str(f_rate).strip() not in ("", "None"):
                growth_rate = f_rate
                print(f"    ↳ 批量接口无当日数据，备用接口补齐：{f_date} {f_rate}%")
            else:
                # 两个数据源都没有当日净值 → 真实收益未知，绝不臆造为 0 蛋，直接剔除并上报
                no_nav.append(f"{name}（{code}）")
                print(f"  ⚠️ {code} {name}: 两个数据源均无 {latest_nav_date} 的净值，"
                      f"真实收益未知，不参与今日文案（备用接口最新 {f_date}）")
                continue

        egg = parse_egg_count(growth_rate)

        egg_results.append({
            "code": code,
            "name": name,
            "egg": egg,
            "is_priority": is_priority,
            "sort_order": sort_order,
            "growth_rate": growth_rate,
            "nav_date": latest_nav_date,
        })

        print(f"  {code} {name}: {growth_rate}% → {egg}蛋")

    if missing:
        print(f"\n⚠️ 数据源中未找到以下产品: {', '.join(missing)}")

    if no_nav:
        print(f"\n⚠️ 以下产品今日({latest_nav_date})净值未出，真实收益未知，已从文案中剔除: {', '.join(no_nav)}")

    # 数据不足（找不到 + 净值未出）：有效产品太少就不出文案，避免把残缺版推出去
    available = len(egg_results)
    if available < MIN_FUNDS_FOR_COPY and not COPY_ONLY:
        detail = []
        if missing:
            detail.append("数据源缺失: " + ", ".join(missing))
        if no_nav:
            detail.append("净值未出: " + ", ".join(no_nav))
        print(f"❌ 有效数据仅 {available} 只（不足 {MIN_FUNDS_FOR_COPY} 只），本次不生成文案")
        # 重试模式下：净值日期可能已切到今天、只是明细刷出慢（如批量接口已显示
        # 明天日期但当日增长率为空），此时不该告警收场，而是等下一轮重试。
        # exit 4 = "数据不齐但值得重试"，由 run_with_retry 统一处理；
        # 截止之后仍缺，才真正告警收场。
        if os.environ.get("RETRY_MODE") == "1":
            if bjnow() < retry_cutoff():
                print(f"⏳ 重试模式下暂不告警，等待下一轮重试（截止 "
                      f"{RETRY_CUTOFF_HOUR}:{RETRY_CUTOFF_MINUTE:02d}）..."
                      f"当前缺失 {len(missing) + len(no_nav)} 只")
                sys.exit(4)
        send_dingtalk("❌ 债基数据抓取失败\n" + "\n".join(detail) + "\n请手动检查。")
        sys.exit(1)
    elif available < MIN_FUNDS_FOR_COPY:
        # 手动/对话模式：不管几只，都给出现有数据（宁早勿等），并明确标注
        print(f"⚠️ 手动模式：仅 {available}/{len(TARGET_FUNDS)} 只有净值，先按现有数据出部分版"
              f"（仅供预览，建议等齐再投放）")

    # 净值日期检查
    if today_str not in latest_nav_date:
        print(f"⚠️ 净值日期({latest_nav_date})不是今天({today_str})，数据可能尚未更新")
        sys.exit(2)

    # 部分产品净值未出时的策略：过了早推时点先推一版部分版（标注缺谁），
    # 之后不再重复推同样的部分版，静默重试到数据补齐（或截止）再推最终版
    if no_nav and os.environ.get("RETRY_MODE") == "1":
        now = bjnow()
        early = now.replace(hour=EARLY_PUSH_HOUR, minute=EARLY_PUSH_MINUTE,
                            second=0, microsecond=0)
        if now < early:
            print(f"⏳ {', '.join(no_nav)} 净值未出，等数据陆续刷出"
                  f"（{EARLY_PUSH_HOUR}:{EARLY_PUSH_MINUTE:02d} 后仍缺就先推部分版）...")
            sys.exit(2)
        if has_record_today(latest_nav_date):
            if now < retry_cutoff():
                print(f"⏳ 今日已推过部分版，{', '.join(no_nav)} 仍未出，"
                      f"静默重试到数据补齐（截止 "
                      f"{RETRY_CUTOFF_HOUR}:{RETRY_CUTOFF_MINUTE:02d}）...")
                sys.exit(2)
            print("⚠️ 已到截止时间，出最终版（若与已推内容相同会自动跳过推送）")
        else:
            print(f"⚠️ 已过 {EARLY_PUSH_HOUR}:{EARLY_PUSH_MINUTE:02d}，"
                  f"{', '.join(no_nav)} 仍未出 → 先推现有部分版（已在文案/日报中注明），"
                  f"数据齐后自动补推完整版")

    # 一只都没有：直接说明未公布，不生成空文案
    if not egg_results:
        print(f"⚠️ {latest_nav_date} 的净值一条都没拿到，今日不生成文案。")
        sys.exit(2)

    # 生成文案（蚂蚁财富号投放用，只用确认拿到当日净值的产品）
    copy = build_copy(egg_results)

    print("\n" + "=" * 50)
    print(copy)
    print("=" * 50)

    # 钉钉推送（同一天同一份净值只推一次；上次缺产品的日报允许补推完整版）
    title, report_md = build_daily_report(egg_results, latest_nav_date, no_nav)

    # --copy-only：只在控制台输出口播文案（对话里只要这段），不打印日报卡片预览
    if not COPY_ONLY:
        print("\n----- 钉钉推送预览（2 条）-----")
        print(f"① 口播文案（text）\n{copy}\n")
        print(f"② 收蛋日报（markdown）\n{report_md}")
        print("-------------------------------")

    if already_pushed_today(latest_nav_date, no_nav):
        print("⏭️ 今日该净值已推送过同样内容，跳过推送（如需强制推送请设 FORCE_PUSH=1）")
    else:
        push_dingtalk_daily(copy, title, report_md)

    # 2. 更新 egg-data.json（H5 页面数据源，只写确认有净值的产品）
    #    --copy-only 是"只看看文案"的模式（对话/快速查看用），不落盘：
    #    避免本地反复改写 egg-data.json 导致 git 工作区一直脏、pull/合并被阻塞。
    #    数据落盘统一由云端 Actions 负责（它才是钉钉与 H5 的数据源）。
    if COPY_ONLY:
        print("ℹ️ --copy-only 模式：不写入 egg-data.json（数据由云端 Actions 落盘）")
    else:
        update_egg_data(egg_results, latest_nav_date, copy, no_nav=no_nav)


def run_with_retry():
    """
    内置重试模式：从调用时刻起，每 5 分钟重试一次，直到成功或 21:45 截止。
    - exit code=0：成功，退出
    - exit code=2：净值未更新，等待重试
    - exit code=4：数据不齐（净值明细刷出慢），等待重试
    - 其他 exit code：脚本异常，直接退出
    截止后仍失败则发钉钉告警并退出（exit code=3）
    """
    retry_interval = 300
    os.environ["RETRY_MODE"] = "1"   # 告诉 main()：部分产品净值未出时先重试，别急着出部分日报

    attempt = 0
    while True:
        attempt += 1
        now = bjnow()
        print(f"\n[重试模式] === 第 {attempt} 次尝试 {now.strftime('%Y-%m-%d %H:%M:%S')} ===")

        code = 0
        try:
            main()
        except SystemExit as e:
            code = e.code if e.code is not None else 1
        except Exception as e:
            print(f"[重试模式] ❌ 脚本异常: {e}")
            sys.exit(1)

        if code == 0:
            print("[重试模式] ✅ 成功！")
            sys.exit(0)
        elif code in (2, 4):
            if now > retry_cutoff():
                # 截止前最后兜底：以非重试模式再跑一次，有多少数据发多少（缺失产品会注明）
                print(f"[重试模式] ⏰ 已到 {RETRY_CUTOFF_HOUR}:{RETRY_CUTOFF_MINUTE:02d} 截止，"
                      f"做最后一次尝试（能发多少发多少）")
                os.environ.pop("RETRY_MODE", None)
                try:
                    main()
                    sys.exit(0)
                except SystemExit as e:
                    code = e.code if e.code is not None else 1
                if code == 0:
                    sys.exit(0)
                if in_quiet_hours():
                    print("[重试模式] 🌙 当前属静默时段，不发送深夜告警。")
                    sys.exit(3)
                send_dingtalk(f"⚠️ 当晚净值数据延迟更新，截至 {RETRY_CUTOFF_HOUR}:"
                              f"{RETRY_CUTOFF_MINUTE:02d} 尚未获取到足量数据，请手动检查。")
                sys.exit(3)
            print(f"[重试模式] ⏳ 数据未齐，{retry_interval}秒后重试（截止 "
                  f"{RETRY_CUTOFF_HOUR}:{RETRY_CUTOFF_MINUTE:02d}）...")
            time.sleep(retry_interval)
        else:
            print(f"[重试模式] ❌ 脚本异常退出 (exit code: {code})")
            sys.exit(code)


if __name__ == "__main__":
    if "--with-retry" in sys.argv:
        run_with_retry()
    else:
        main()