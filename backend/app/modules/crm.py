"""会员 CRM 模块：客户自动建档 / RFM 分层 / 客户标签 / 复购分析 / 黑名单联动审单。

设计说明：
- 建档：定时任务扫描核心 orders 表，按 buyer 聚合生成/更新 crm_customers 档案
  （首单/末单时间、订单数、累计消费、客单价、常购类目、主要地区、主要渠道店铺）。
  取消单（CANCELLED）不计入消费口径。
- RFM：R（最近购买距今）/ F（订单频次）/ M（累计金额）各按全量客户分位数打 1-5 分，
  同值同分；按三维高低（得分≥3 为高）组合映射 8 类标准 RFM 分层。
- 标签：自动标签（大额买家 / 复购客 / 高退货率*）+ 手工标签增删；
  * 高退货率仅在库中存在售后表（表名含 aftersale/refund 且可关联买家）时计算，否则跳过。
- 复购分析：整体复购率（≥2 单客户占比）、分渠道复购对比、首购→复购平均间隔与分布。
- 黑名单：对核心 rules 表 AUDIT 规则 params_json 做“读-改-写”，维护 blacklist_buyers
  数组，核心审单引擎（services/rules.audit_order）即时真实生效。
- 对核心表只读聚合；唯一写入点是 rules.params_json（明确业务动作，符合模块规范）。
"""
import json, time, bisect, csv, io
from flask import Blueprint, request, jsonify, Response
from ..db import q, x, now, log_event, get_setting, set_setting

MODULE = {"key": "crm", "label": "会员 CRM", "icon": "👥", "order": 14}

SCHEMA = """
CREATE TABLE IF NOT EXISTS crm_customers(
  id INTEGER PRIMARY KEY,
  buyer TEXT UNIQUE,
  first_order_at REAL,
  last_order_at REAL,
  order_count INTEGER DEFAULT 0,
  total_amount REAL DEFAULT 0,
  avg_amount REAL DEFAULT 0,
  top_category TEXT,
  main_region TEXT,
  main_shop TEXT,
  r_score INTEGER,
  f_score INTEGER,
  m_score INTEGER,
  segment TEXT,
  updated_at REAL);
CREATE INDEX IF NOT EXISTS idx_crm_customers_segment ON crm_customers(segment);
CREATE INDEX IF NOT EXISTS idx_crm_customers_buyer ON crm_customers(buyer);
CREATE TABLE IF NOT EXISTS crm_tags(
  id INTEGER PRIMARY KEY,
  customer_id INTEGER,
  tag TEXT,
  source TEXT DEFAULT 'manual',
  created_at REAL,
  UNIQUE(customer_id, tag));
CREATE INDEX IF NOT EXISTS idx_crm_tags_cid ON crm_tags(customer_id);
CREATE TABLE IF NOT EXISTS crm_notes(
  id INTEGER PRIMARY KEY,
  customer_id INTEGER,
  note TEXT,
  operator TEXT DEFAULT 'admin',
  created_at REAL);
CREATE INDEX IF NOT EXISTS idx_crm_notes_cid ON crm_notes(customer_id);
CREATE TABLE IF NOT EXISTS crm_snapshots(
  id INTEGER PRIMARY KEY,
  snap_date TEXT,
  segment TEXT,
  n INTEGER DEFAULT 0,
  gmv REAL DEFAULT 0,
  created_at REAL,
  UNIQUE(snap_date, segment));
CREATE TABLE IF NOT EXISTS crm_audiences(
  id INTEGER PRIMARY KEY,
  name TEXT,
  rules_json TEXT DEFAULT '{}',
  created_at REAL,
  updated_at REAL);
"""

bp = Blueprint("m_crm", __name__, url_prefix="/api/crm")

# 有效消费订单口径：取消单不计入
VALID = "status != 'CANCELLED'"

# 8 类标准 RFM 分层：名称 / 三维规则 / 人群说明 / 建议动作
SEGMENT_DEFS = [
    ("重要价值", "R高 F高 M高", "最近有购买、下单频繁且消费额高的核心客群", "VIP 专属权益，新品优先触达，重点维护"),
    ("重要保持", "R低 F高 M高", "历史高频高消费，但近期未再回访", "定向召回：大额券 + 专属客服回访"),
    ("重要发展", "R高 F低 M高", "近期有大额购买但频次偏低", "交叉/关联推荐，培养购买习惯提频"),
    ("重要挽留", "R低 F低 M高", "曾有大额消费，频次低且长期未购买", "高价值挽留：调研流失原因 + 强力召回"),
    ("一般价值", "R高 F高 M低", "近期活跃且高频，但客单价低", "满减/搭售提升客单价"),
    ("一般保持", "R低 F高 M低", "历史高频低消费，近期沉默", "轻触达：上新提醒、内容种草"),
    ("一般发展", "R高 F低 M低", "新客或低频低消费，近期有购买", "新客礼包，引导二次购买"),
    ("流失风险", "R低 F低 M低", "低频低消费且长期未购买", "低成本批量召回，无响应则放弃"),
]
SEGMENT_NAMES = [s[0] for s in SEGMENT_DEFS]

AUTO_TAG_BIG = "大额买家"
AUTO_TAG_REPEAT = "复购客"
AUTO_TAG_RETURN = "高退货率"
AUTO_TAGS = (AUTO_TAG_BIG, AUTO_TAG_REPEAT, AUTO_TAG_RETURN)


# ---------------------------------------------------------------- 工具
def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def _fmt_date(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "-"


def _mode_map(sql):
    """执行“按 buyer 分组、按权重降序”的 SQL，取每个 buyer 的第一行 v（即众数）。"""
    m = {}
    for r in q(sql):
        m.setdefault(r["buyer"], r["v"])
    return m


def _qscore(v, sorted_vals):
    """分位数打分：v 在升序序列 sorted_vals 中的中位百分位 → 1..5 分，同值必同分。"""
    n = len(sorted_vals)
    if n == 0:
        return 3
    lo = bisect.bisect_left(sorted_vals, v)
    hi = bisect.bisect_right(sorted_vals, v)
    pct = (lo + hi) / (2.0 * n)
    return min(5, int(pct * 5) + 1)


def _segment(r, f, m):
    """三维得分 → 8 类标准分层（得分≥3 记为“高”）。"""
    rh, fh, mh = r >= 3, f >= 3, m >= 3
    if mh:
        if rh and fh:
            return "重要价值"
        if fh:
            return "重要保持"
        if rh:
            return "重要发展"
        return "重要挽留"
    if rh and fh:
        return "一般价值"
    if fh:
        return "一般保持"
    if rh:
        return "一般发展"
    return "流失风险"


# ---------------------------------------------------------------- 建档
def sync_customers():
    """按 buyer 聚合 orders → 建/更新客户档案。返回 (新增数, 更新数)。"""
    agg = q(f"""SELECT buyer, MIN(created_at) fo, MAX(created_at) lo, COUNT(*) n,
                       ROUND(SUM(amount),2) total
                FROM orders WHERE {VALID} AND buyer IS NOT NULL AND buyer != ''
                GROUP BY buyer""")
    if not agg:
        return 0, 0
    cats = _mode_map(f"""SELECT o.buyer buyer, p.category v, SUM(oi.qty*oi.price) w
                         FROM order_items oi
                         JOIN orders o ON o.id = oi.order_id
                         JOIN products p ON p.id = oi.product_id
                         WHERE o.{VALID}
                         GROUP BY o.buyer, p.category ORDER BY o.buyer, w DESC""")
    regions = _mode_map(f"""SELECT buyer, region v, COUNT(*) w FROM orders WHERE {VALID}
                            GROUP BY buyer, region ORDER BY buyer, w DESC""")
    shops = _mode_map(f"""SELECT o.buyer buyer, s.name v, COUNT(*) w
                          FROM orders o JOIN shops s ON s.id = o.shop_id
                          WHERE o.{VALID}
                          GROUP BY o.buyer, s.name ORDER BY o.buyer, w DESC""")
    t, created, updated = now(), 0, 0
    for r in agg:
        avg = round((r["total"] or 0) / r["n"], 2) if r["n"] else 0.0
        exists = q("SELECT id FROM crm_customers WHERE buyer=?", (r["buyer"],), one=True)
        x("""INSERT INTO crm_customers(buyer, first_order_at, last_order_at, order_count,
               total_amount, avg_amount, top_category, main_region, main_shop, updated_at)
             VALUES(?,?,?,?,?,?,?,?,?,?)
             ON CONFLICT(buyer) DO UPDATE SET
               first_order_at=excluded.first_order_at, last_order_at=excluded.last_order_at,
               order_count=excluded.order_count, total_amount=excluded.total_amount,
               avg_amount=excluded.avg_amount, top_category=excluded.top_category,
               main_region=excluded.main_region, main_shop=excluded.main_shop,
               updated_at=excluded.updated_at""",
          (r["buyer"], r["fo"], r["lo"], r["n"], r["total"] or 0, avg,
           cats.get(r["buyer"]), regions.get(r["buyer"]), shops.get(r["buyer"]), t))
        if exists:
            updated += 1
        else:
            created += 1
    return created, updated


def compute_rfm():
    """全量客户 RFM 打分 + 分层。返回参与打分的客户数。"""
    custs = q("SELECT id, last_order_at, order_count, total_amount FROM crm_customers")
    if not custs:
        return 0
    t = now()
    rec_sorted = sorted(t - (c["last_order_at"] or t) for c in custs)
    freq_sorted = sorted(c["order_count"] or 0 for c in custs)
    mon_sorted = sorted(c["total_amount"] or 0 for c in custs)
    for c in custs:
        rec = t - (c["last_order_at"] or t)
        r = 6 - _qscore(rec, rec_sorted)          # 距今越近 → 分越高
        f = _qscore(c["order_count"] or 0, freq_sorted)
        m = _qscore(c["total_amount"] or 0, mon_sorted)
        x("UPDATE crm_customers SET r_score=?, f_score=?, m_score=?, segment=?, updated_at=? WHERE id=?",
          (r, f, m, _segment(r, f, m), t, c["id"]))
    return len(custs)


# ---------------------------------------------------------------- 自动标签
def _aftersale_counts():
    """探测售后表并统计每位买家的售后单数。存在 → {buyer: 售后单数}；
    不存在 → None（“高退货率”标签整体跳过，存量标签保持不动）。
    优先精确适配售后模块的 aftersale_tickets（剔除已驳回/取消的工单），
    否则按表名模糊探测（含 aftersale/after_sale/refund/return 且能关联买家）。"""
    if q("SELECT name FROM sqlite_master WHERE type='table' AND name='aftersale_tickets'", one=True):
        rows = q("""SELECT buyer, COUNT(*) n FROM aftersale_tickets
                    WHERE COALESCE(status,'') NOT IN ('REJECTED','CANCELLED')
                    GROUP BY buyer""")
        return {r["buyer"]: r["n"] for r in rows if r["buyer"]}
    tables = q("""SELECT name FROM sqlite_master WHERE type='table' AND
                  (name LIKE '%aftersale%' OR name LIKE '%after_sale%'
                   OR name LIKE '%refund%' OR name LIKE '%return%')""")
    for tb in tables:
        name = tb["name"]
        if not name.replace("_", "").isalnum():   # 防注入：表名仅允许字母数字下划线
            continue
        cols = [c["name"] for c in q(f"PRAGMA table_info({name})")]
        if "buyer" in cols:
            rows = q(f"SELECT buyer, COUNT(*) n FROM {name} GROUP BY buyer")
        elif "order_id" in cols:
            rows = q(f"""SELECT o.buyer buyer, COUNT(*) n FROM {name} a
                         JOIN orders o ON o.id = a.order_id GROUP BY o.buyer""")
        else:
            continue
        return {r["buyer"]: r["n"] for r in rows if r["buyer"]}
    return None


def apply_auto_tags():
    """根据档案计算自动标签（source='auto'），过期自动标签移除，手工标签不动。"""
    big_threshold = get_setting("crm_big_amount", 500)
    returns = _aftersale_counts()
    t, added = now(), 0
    for c in q("SELECT id, buyer, order_count, total_amount FROM crm_customers"):
        want = set()
        if (c["total_amount"] or 0) >= big_threshold:
            want.add(AUTO_TAG_BIG)
        if (c["order_count"] or 0) >= 2:
            want.add(AUTO_TAG_REPEAT)
        if returns is not None and c["order_count"]:
            if returns.get(c["buyer"], 0) / c["order_count"] >= 0.3:
                want.add(AUTO_TAG_RETURN)
        have = {r["tag"] for r in q(
            "SELECT tag FROM crm_tags WHERE customer_id=? AND source='auto'", (c["id"],))}
        for tag in want - have:
            x("INSERT OR IGNORE INTO crm_tags(customer_id,tag,source,created_at) VALUES(?,?,'auto',?)",
              (c["id"], tag, t))
            added += 1
        for tag in have - want:
            if tag == AUTO_TAG_RETURN and returns is None:
                continue    # 售后数据源不存在：跳过该标签的增删，存量不动
            x("DELETE FROM crm_tags WHERE customer_id=? AND tag=? AND source='auto'", (c["id"], tag))
    return added


# ---------------------------------------------------------------- 黑名单（读-改-写 rules）
def get_blacklist():
    """汇总所有启用中 AUDIT 规则的 blacklist_buyers（审单引擎逐条规则匹配，取并集）。"""
    seen, out = set(), []
    for r in q("SELECT params_json FROM rules WHERE rtype='AUDIT' AND enabled=1 ORDER BY priority"):
        try:
            arr = json.loads(r["params_json"] or "{}").get("blacklist_buyers") or []
        except Exception:
            arr = []
        for b in arr:
            if b not in seen:
                seen.add(b)
                out.append(b)
    return out


def blacklist_add(buyer):
    """读-改-写第一条 AUDIT 规则 params_json，加入黑名单买家。"""
    r = q("SELECT * FROM rules WHERE rtype='AUDIT' ORDER BY enabled DESC, priority LIMIT 1", one=True)
    if not r:
        return False, "系统中不存在 AUDIT 审单规则"
    p = json.loads(r["params_json"] or "{}")
    bl = list(p.get("blacklist_buyers") or [])
    if buyer in bl:
        return True, "已在黑名单中"
    bl.append(buyer)
    p["blacklist_buyers"] = bl
    x("UPDATE rules SET params_json=? WHERE id=?", (json.dumps(p, ensure_ascii=False), r["id"]))
    log_event("crm", f"CRM：买家[{buyer}]加入黑名单，审单规则「{r['name']}」即时生效")
    return True, None


def blacklist_remove(buyer):
    """从所有 AUDIT 规则中移除该买家（审单是逐规则匹配，必须全部清除才真正放行）。"""
    hit = 0
    for r in q("SELECT * FROM rules WHERE rtype='AUDIT'"):
        p = json.loads(r["params_json"] or "{}")
        bl = list(p.get("blacklist_buyers") or [])
        if buyer in bl:
            p["blacklist_buyers"] = [b for b in bl if b != buyer]
            x("UPDATE rules SET params_json=? WHERE id=?", (json.dumps(p, ensure_ascii=False), r["id"]))
            hit += 1
    if hit:
        log_event("crm", f"CRM：买家[{buyer}]移出黑名单（更新 {hit} 条审单规则）")
    return hit


# ---------------------------------------------------------------- 复购分析
def _first_second_intervals():
    """每个买家 首单→第二单 的时间间隔（秒）。只统计有效订单。"""
    rows = q(f"SELECT buyer, created_at FROM orders WHERE {VALID} ORDER BY buyer, created_at")
    res, cur, ts = {}, None, []
    for r in rows:
        if r["buyer"] != cur:
            if cur is not None and len(ts) >= 2:
                res[cur] = ts[1] - ts[0]
            cur, ts = r["buyer"], []
        ts.append(r["created_at"])
    if cur is not None and len(ts) >= 2:
        res[cur] = ts[1] - ts[0]
    return res


def repurchase_stats():
    total = q("SELECT COUNT(*) n FROM crm_customers", one=True)["n"]
    repeat_n = q("SELECT COUNT(*) n FROM crm_customers WHERE order_count>=2", one=True)["n"]
    rate = round(repeat_n / total * 100, 1) if total else 0.0

    by_shop = q(f"""SELECT s.name shop, COUNT(*) buyers,
                           SUM(CASE WHEN t.n >= 2 THEN 1 ELSE 0 END) repeat_n
                    FROM (SELECT shop_id, buyer, COUNT(*) n FROM orders
                          WHERE {VALID} GROUP BY shop_id, buyer) t
                    JOIN shops s ON s.id = t.shop_id
                    GROUP BY s.name ORDER BY buyers DESC""")
    for r in by_shop:
        r["rate"] = round(r["repeat_n"] / r["buyers"] * 100, 1) if r["buyers"] else 0.0

    intervals = list(_first_second_intervals().values())
    avg_sec = sum(intervals) / len(intervals) if intervals else 0
    if avg_sec <= 0:
        avg_str = "-"
    elif avg_sec < 86400:
        avg_str = f"{avg_sec/3600:.1f} 小时"
    else:
        avg_str = f"{avg_sec/86400:.1f} 天"
    buckets = [("24小时内", 86400), ("1-3天", 3*86400), ("3-7天", 7*86400),
               ("7-30天", 30*86400), ("30天以上", float("inf"))]
    dist, lo = [], 0
    for label, hi in buckets:
        dist.append({"label": label, "n": sum(1 for v in intervals if lo <= v < hi)})
        lo = hi

    seg_rows = {r["segment"]: r for r in q(
        """SELECT segment, COUNT(*) total, SUM(CASE WHEN order_count>=2 THEN 1 ELSE 0 END) repeat_n
           FROM crm_customers WHERE segment IS NOT NULL GROUP BY segment""")}
    by_segment = []
    for name in SEGMENT_NAMES:
        s = seg_rows.get(name)
        if s:
            by_segment.append({"segment": name, "total": s["total"], "repeat_n": s["repeat_n"],
                               "rate": round(s["repeat_n"] / s["total"] * 100, 1) if s["total"] else 0.0})
    return {"total_n": total, "repeat_n": repeat_n, "rate": rate,
            "avg_interval_sec": round(avg_sec, 1), "avg_interval_str": avg_str,
            "by_shop": by_shop, "buckets": dist, "by_segment": by_segment}


# ---------------------------------------------------------------- 分层快照（趋势）
def snapshot_segments():
    """把当日各分层的人数/GMV 落一份快照（同日重跑覆盖更新），用于分层迁移趋势。"""
    day = time.strftime("%Y-%m-%d", time.localtime(now()))
    stats = {r["segment"]: r for r in q(
        """SELECT segment, COUNT(*) n, ROUND(COALESCE(SUM(total_amount),0),2) gmv
           FROM crm_customers WHERE segment IS NOT NULL GROUP BY segment""")}
    t = now()
    for name in SEGMENT_NAMES:
        s = stats.get(name) or {"n": 0, "gmv": 0}
        x("""INSERT INTO crm_snapshots(snap_date, segment, n, gmv, created_at) VALUES(?,?,?,?,?)
             ON CONFLICT(snap_date, segment) DO UPDATE SET
               n=excluded.n, gmv=excluded.gmv, created_at=excluded.created_at""",
          (day, name, s["n"], s["gmv"] or 0, t))
    return day


def snapshot_series(days=14):
    """近 N 天各分层人数序列（快照缺失的日期补 0），供前端画趋势。"""
    lt = time.localtime(now())
    today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    dates = [time.strftime("%Y-%m-%d", time.localtime(today0 - i * 86400))
             for i in range(days - 1, -1, -1)]
    rows = q("SELECT snap_date, segment, n, gmv FROM crm_snapshots WHERE snap_date>=?", (dates[0],))
    grid = {(r["snap_date"], r["segment"]): r for r in rows}
    series = []
    for name in SEGMENT_NAMES:
        pts = [grid.get((d, name), {"n": 0}) for d in dates]
        series.append({"segment": name, "counts": [p["n"] for p in pts],
                       "latest": pts[-1]["n"] if pts else 0})
    return {"dates": [d[5:] for d in dates], "series": series}


# ---------------------------------------------------------------- 沉睡召回 / 跨渠道 / CLV
def _clv_estimate(c, ref=None):
    """粗算 3 年期客户价值：客单价 × 年化频次 × 3。年化频次按已观察消费跨度推算，
    跨度不足 30 天的新客按 30 天保底，避免刚下首单被外推成超高频。"""
    ref = ref or now()
    if not c["order_count"]:
        return 0.0
    span_days = max(30.0, (ref - (c["first_order_at"] or ref)) / 86400)
    annual_freq = c["order_count"] / span_days * 365
    return round((c["avg_amount"] or 0) * annual_freq * 3, 2)


def dormant_list(days=30, limit=50):
    """沉睡客户召回清单：last_order 距今超过 N 天，按历史价值(累计消费)倒序。"""
    cutoff = now() - days * 86400
    rows = q("""SELECT * FROM crm_customers WHERE last_order_at < ?
                ORDER BY total_amount DESC LIMIT ?""", (cutoff, limit))
    t = now()
    for r in rows:
        r["days_since"] = round((t - r["last_order_at"]) / 86400, 1)
        r["clv"] = _clv_estimate(r, t)
        r["last_str"] = _fmt(r["last_order_at"])
    total = q("SELECT COUNT(*) n, ROUND(COALESCE(SUM(total_amount),0),2) gmv "
              "FROM crm_customers WHERE last_order_at < ?", (cutoff,), one=True)
    return {"rows": rows, "dormant_n": total["n"], "gmv_at_risk": total["gmv"], "days": days}


def cross_channel_stats():
    """跨渠道购买分析：客户购买渠道数分布 + 跨渠道高价值客户。"""
    per_buyer = q(f"""SELECT buyer, COUNT(DISTINCT shop_id) ch FROM orders
                      WHERE {VALID} GROUP BY buyer""")
    dist = {"1": 0, "2": 0, "3+": 0}
    multi = set()
    for r in per_buyer:
        if r["ch"] >= 3:
            dist["3+"] += 1
        else:
            dist[str(r["ch"])] += 1
        if r["ch"] >= 2:
            multi.add(r["buyer"])
    total = len(per_buyer)
    top = []
    if multi:
        marks = ",".join("?" * len(multi))
        top = q(f"""SELECT id, buyer, order_count, total_amount, segment, main_shop
                    FROM crm_customers WHERE buyer IN ({marks})
                    ORDER BY total_amount DESC LIMIT 10""", tuple(multi))
    return {"dist": [{"label": "单一渠道", "n": dist["1"]},
                     {"label": "2 个渠道", "n": dist["2"]},
                     {"label": "3 个及以上", "n": dist["3+"]}],
            "total": total, "multi_n": len(multi),
            "multi_pct": round(len(multi) / total * 100, 1) if total else 0.0,
            "top": top}


# ---------------------------------------------------------------- 会员等级
LEVEL_DEFAULTS = [["青铜会员", 0], ["白银会员", 500], ["黄金会员", 2000], ["钻石会员", 5000]]


def _levels():
    lv = get_setting("crm_levels", LEVEL_DEFAULTS)
    return sorted(lv, key=lambda kv: kv[1])


def _level_of(total):
    """按累计消费匹配会员等级（取满足门槛的最高档）。"""
    name = None
    for n, m in _levels():
        if (total or 0) >= m:
            name = n
    return name or _levels()[0][0]


# ---------------------------------------------------------------- 回购预测
def predict_repurchase():
    """按个人平均购买间隔外推下次回购时间：
    interval = (末单-首单)/(单数-1)；expected = 末单 + interval；
    偏离超过 ±20% interval 分别记为 逾期(OVERDUE)/窗口期(DUE)/未到期(OK)。
    返回 逾期+窗口期 客户清单（按价值倒序）与三态统计。"""
    t = now()
    counts = {"OVERDUE": 0, "DUE": 0, "OK": 0}
    out = []
    for c in q("""SELECT * FROM crm_customers
                  WHERE order_count >= 2 AND last_order_at IS NOT NULL"""):
        interval = (c["last_order_at"] - c["first_order_at"]) / (c["order_count"] - 1)
        if interval <= 0:
            continue
        expected = c["last_order_at"] + interval
        overdue = t - expected
        status = "OVERDUE" if overdue > interval * 0.2 else ("DUE" if overdue >= -interval * 0.2 else "OK")
        counts[status] += 1
        if status == "OK":
            continue
        out.append({"id": c["id"], "buyer": c["buyer"], "segment": c["segment"],
                    "order_count": c["order_count"], "total_amount": c["total_amount"],
                    "interval_days": round(interval / 86400, 1),
                    "expected_str": _fmt(expected),
                    "overdue_days": round(overdue / 86400, 1),
                    "status": status})
    out.sort(key=lambda r: (0 if r["status"] == "OVERDUE" else 1, -r["total_amount"]))
    return {"rows": out[:30], "counts": counts}


# ---------------------------------------------------------------- 客群圈选
def _audience_where(rules):
    """把客群条件 JSON 安全地编译为 WHERE 片段（字段白名单 + 全参数化）。"""
    where, args = ["1=1"], []
    segs = [s for s in (rules.get("segments") or []) if s in SEGMENT_NAMES]
    if segs:
        where.append(f"c.segment IN ({','.join('?' * len(segs))})")
        args += segs
    for tg in [str(tg).strip()[:20] for tg in (rules.get("tags") or []) if str(tg).strip()]:
        where.append("EXISTS(SELECT 1 FROM crm_tags t WHERE t.customer_id=c.id AND t.tag=?)")
        args.append(tg)

    def _num(key):
        v = rules.get(key)
        if v in (None, ""):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    if _num("min_total") is not None:
        where.append("c.total_amount >= ?")
        args.append(_num("min_total"))
    if _num("max_total") is not None:
        where.append("c.total_amount <= ?")
        args.append(_num("max_total"))
    if _num("min_orders") is not None:
        where.append("c.order_count >= ?")
        args.append(int(_num("min_orders")))
    if _num("dormant_days") is not None:
        where.append("c.last_order_at < ?")
        args.append(now() - _num("dormant_days") * 86400)
    return " AND ".join(where), args


def audience_members(rules, limit=None):
    w, args = _audience_where(rules or {})
    sql = f"SELECT c.* FROM crm_customers c WHERE {w} ORDER BY c.total_amount DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return q(sql, args)


def _rules_summary(rules):
    """客群条件的人话摘要（前端展示）。"""
    parts = []
    if rules.get("segments"):
        parts.append("分层∈" + "/".join(rules["segments"]))
    if rules.get("tags"):
        parts.append("标签含 " + "/".join(rules["tags"]))
    if rules.get("min_total") not in (None, ""):
        parts.append(f"累计≥¥{rules['min_total']}")
    if rules.get("max_total") not in (None, ""):
        parts.append(f"累计≤¥{rules['max_total']}")
    if rules.get("min_orders") not in (None, ""):
        parts.append(f"订单≥{rules['min_orders']}")
    if rules.get("dormant_days") not in (None, ""):
        parts.append(f"沉睡>{rules['dormant_days']}天")
    return " 且 ".join(parts) or "全部客户"


# ---------------------------------------------------------------- 定时任务 / 演示数据
def _job_sync():
    """定时全量建档：聚合建档 → RFM 打分分层 → 自动标签 → 当日分层快照。"""
    created, updated = sync_customers()
    compute_rfm()
    apply_auto_tags()
    snapshot_segments()
    if created:
        log_event("crm", f"CRM 自动建档：新增 {created} 位客户档案，刷新 {updated} 位")
    return created


JOBS = [("CRM客户建档", 30, _job_sync)]


def seed_demo():
    """档案全部来自核心 orders 表真实聚合，不造假数据；启动时做一次全量建档（天然幂等）。"""
    _job_sync()


# ================================================================ API
@bp.get("/overview")
def overview():
    tot = q("SELECT COUNT(*) n, ROUND(COALESCE(SUM(total_amount),0),2) gmv FROM crm_customers", one=True)
    repeat_n = q("SELECT COUNT(*) n FROM crm_customers WHERE order_count>=2", one=True)["n"]
    vip_n = q("SELECT COUNT(*) n FROM crm_customers WHERE segment='重要价值'", one=True)["n"]
    bl = get_blacklist()
    last = q("SELECT MAX(updated_at) t FROM crm_customers", one=True)["t"]
    # 近 14 天新增客户趋势（按首单日期）
    lt = time.localtime(now())
    today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    days, counts = [], []
    for i in range(13, -1, -1):
        d0 = today0 - i * 86400
        days.append(time.strftime("%m-%d", time.localtime(d0)))
        counts.append(q("SELECT COUNT(*) n FROM crm_customers WHERE first_order_at>=? AND first_order_at<?",
                        (d0, d0 + 86400), one=True)["n"])
    # 会员等级分布（按累计消费实时归档）
    level_dist = {name: 0 for name, _m in _levels()}
    for c in q("SELECT total_amount FROM crm_customers"):
        level_dist[_level_of(c["total_amount"])] += 1
    return jsonify(cards={"customers": tot["n"], "gmv": tot["gmv"],
                          "repeat_n": repeat_n,
                          "repurchase_rate": round(repeat_n / tot["n"] * 100, 1) if tot["n"] else 0.0,
                          "vip_n": vip_n, "blacklist_n": len(bl)},
                   levels=[{"name": name, "n": level_dist[name]} for name, _m in _levels()],
                   trend={"days": days, "counts": counts},
                   big_amount=get_setting("crm_big_amount", 500),
                   last_sync=_fmt(last))


@bp.get("/segments")
def segments():
    stats = {r["segment"]: r for r in q(
        "SELECT segment, COUNT(*) n, ROUND(SUM(total_amount),2) gmv FROM crm_customers GROUP BY segment")}
    tn = sum(r["n"] for r in stats.values()) or 0
    tg = sum(r["gmv"] or 0 for r in stats.values()) or 0
    rows = []
    for name, rule, desc, advice in SEGMENT_DEFS:
        s = stats.get(name) or {"n": 0, "gmv": 0}
        top = q("""SELECT id, buyer, total_amount FROM crm_customers WHERE segment=?
                   ORDER BY total_amount DESC LIMIT 3""", (name,))
        rows.append({"name": name, "rule": rule, "desc": desc, "advice": advice,
                     "n": s["n"], "n_pct": round(s["n"] / tn * 100, 1) if tn else 0.0,
                     "gmv": round(s["gmv"] or 0, 2),
                     "gmv_pct": round((s["gmv"] or 0) / tg * 100, 1) if tg else 0.0,
                     "top": top})
    return jsonify(rows=rows, total_n=tn, total_gmv=round(tg, 2))


SORTS = {"last": "last_order_at DESC", "total": "total_amount DESC",
         "count": "order_count DESC", "avg": "avg_amount DESC",
         "first": "first_order_at ASC", "rfm": "(r_score + f_score + m_score) DESC"}


@bp.get("/customers")
def customers():
    page = max(1, int(request.args.get("page", 1) or 1))
    size = 15
    search = (request.args.get("search") or "").strip()
    seg = (request.args.get("segment") or "").strip()
    tag = (request.args.get("tag") or "").strip()
    order_by = SORTS.get(request.args.get("sort") or "last", SORTS["last"])
    where, args = ["1=1"], []
    if search:
        where.append("c.buyer LIKE ?")
        args.append(f"%{search}%")
    if seg:
        where.append("c.segment = ?")
        args.append(seg)
    if tag:
        where.append("EXISTS(SELECT 1 FROM crm_tags t WHERE t.customer_id=c.id AND t.tag=?)")
        args.append(tag)
    w = " AND ".join(where)
    total = q(f"SELECT COUNT(*) n FROM crm_customers c WHERE {w}", args, one=True)["n"]
    rows = q(f"SELECT c.* FROM crm_customers c WHERE {w} ORDER BY {order_by}, c.id LIMIT ? OFFSET ?",
             (*args, size, (page - 1) * size))
    bl = set(get_blacklist())
    for r in rows:
        r["tags"] = q("SELECT tag, source FROM crm_tags WHERE customer_id=? ORDER BY source, id", (r["id"],))
        r["in_blacklist"] = r["buyer"] in bl
        r["level"] = _level_of(r["total_amount"])
        r["first_str"] = _fmt_date(r["first_order_at"])
        r["last_str"] = _fmt(r["last_order_at"])
    return jsonify(rows=rows, total=total, page=page, size=size)


@bp.get("/customers/export")
def customers_export():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["买家", "首单日期", "末单时间", "订单数", "累计消费", "客单价",
                "常购类目", "主要地区", "主渠道", "R", "F", "M", "分层", "标签"])
    for c in q("SELECT * FROM crm_customers ORDER BY total_amount DESC"):
        tags = "|".join(t["tag"] for t in q("SELECT tag FROM crm_tags WHERE customer_id=?", (c["id"],)))
        w.writerow([c["buyer"], _fmt_date(c["first_order_at"]), _fmt(c["last_order_at"]),
                    c["order_count"], c["total_amount"], c["avg_amount"],
                    c["top_category"] or "", c["main_region"] or "", c["main_shop"] or "",
                    c["r_score"], c["f_score"], c["m_score"], c["segment"] or "", tags])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=crm_customers.csv"})


@bp.get("/customers/<int:cid>")
def customer_detail(cid):
    c = q("SELECT * FROM crm_customers WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="客户不存在"), 404
    c["first_str"] = _fmt_date(c["first_order_at"])
    c["last_str"] = _fmt(c["last_order_at"])
    c["days_since"] = round((now() - c["last_order_at"]) / 86400, 1) if c["last_order_at"] else None
    c["tags"] = q("SELECT tag, source FROM crm_tags WHERE customer_id=? ORDER BY source, id", (cid,))
    c["in_blacklist"] = c["buyer"] in set(get_blacklist())
    orders = q("""SELECT o.id, o.platform_no, o.amount, o.status, o.created_at, o.region,
                         o.exception_reason, s.name shop
                  FROM orders o LEFT JOIN shops s ON s.id = o.shop_id
                  WHERE o.buyer=? ORDER BY o.created_at DESC LIMIT 100""", (c["buyer"],))
    for o in orders:
        o["created"] = _fmt(o["created_at"])
        o["items"] = q("""SELECT p.sku, p.name, oi.qty FROM order_items oi
                          JOIN products p ON p.id = oi.product_id WHERE oi.order_id=?""", (o["id"],))
    cat_dist = q(f"""SELECT p.category cat, ROUND(SUM(oi.qty*oi.price),2) amt
                     FROM order_items oi JOIN orders o ON o.id=oi.order_id
                     JOIN products p ON p.id=oi.product_id
                     WHERE o.buyer=? AND o.{VALID}
                     GROUP BY p.category ORDER BY amt DESC""", (c["buyer"],))
    shop_dist = q(f"""SELECT s.name shop, COUNT(*) n, ROUND(SUM(o.amount),2) amt
                      FROM orders o JOIN shops s ON s.id=o.shop_id
                      WHERE o.buyer=? AND o.{VALID}
                      GROUP BY s.name ORDER BY n DESC""", (c["buyer"],))
    c["clv"] = _clv_estimate(c)
    c["level"] = _level_of(c["total_amount"])
    notes = q("SELECT * FROM crm_notes WHERE customer_id=? ORDER BY id DESC LIMIT 50", (cid,))
    for nrow in notes:
        nrow["created"] = _fmt(nrow["created_at"])
    return jsonify(customer=c, orders=orders, cat_dist=cat_dist, shop_dist=shop_dist, notes=notes)


@bp.post("/customers/<int:cid>/notes")
def add_note(cid):
    c = q("SELECT * FROM crm_customers WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="客户不存在"), 404
    note = ((request.json or {}).get("note") or "").strip()
    if not note:
        return jsonify(ok=False, msg="备注内容不能为空"), 400
    if len(note) > 200:
        return jsonify(ok=False, msg="备注过长（≤200字）"), 400
    from flask import session
    op = session.get("user") or "admin"
    nid = x("INSERT INTO crm_notes(customer_id,note,operator,created_at) VALUES(?,?,?,?)",
            (cid, note, op, now()))
    log_event("crm", f"CRM：客户[{c['buyer']}]新增跟进备注")
    return jsonify(ok=True, id=nid)


@bp.post("/customers/<int:cid>/notes/<int:nid>/delete")
def del_note(cid, nid):
    n = q("SELECT * FROM crm_notes WHERE id=? AND customer_id=?", (nid, cid), one=True)
    if not n:
        return jsonify(ok=False, msg="备注不存在"), 404
    x("DELETE FROM crm_notes WHERE id=?", (nid,))
    return jsonify(ok=True)


@bp.post("/customers/<int:cid>/tags")
def add_tag(cid):
    c = q("SELECT * FROM crm_customers WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="客户不存在"), 404
    tag = ((request.json or {}).get("tag") or "").strip()
    if not tag:
        return jsonify(ok=False, msg="标签不能为空"), 400
    if len(tag) > 20:
        return jsonify(ok=False, msg="标签过长（≤20字）"), 400
    x("INSERT OR IGNORE INTO crm_tags(customer_id,tag,source,created_at) VALUES(?,?,'manual',?)",
      (cid, tag, now()))
    log_event("crm", f"CRM：客户[{c['buyer']}]添加标签「{tag}」")
    return jsonify(ok=True, tags=q("SELECT tag, source FROM crm_tags WHERE customer_id=?", (cid,)))


@bp.post("/customers/<int:cid>/tags/remove")
def remove_tag(cid):
    c = q("SELECT * FROM crm_customers WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="客户不存在"), 404
    tag = ((request.json or {}).get("tag") or "").strip()
    n = q("SELECT COUNT(*) n FROM crm_tags WHERE customer_id=? AND tag=?", (cid, tag), one=True)["n"]
    x("DELETE FROM crm_tags WHERE customer_id=? AND tag=?", (cid, tag))
    if n:
        log_event("crm", f"CRM：客户[{c['buyer']}]移除标签「{tag}」")
    return jsonify(ok=True, removed=n)


@bp.get("/tags/stats")
def tag_stats():
    """标签统计：各标签客户数与来源（列表页筛选器 / 标签云展示用）。"""
    rows = q("""SELECT tag, source, COUNT(*) n FROM crm_tags
                GROUP BY tag, source ORDER BY n DESC, tag""")
    merged = {}
    for r in rows:
        it = merged.setdefault(r["tag"], {"tag": r["tag"], "n": 0, "sources": []})
        it["n"] += r["n"]
        it["sources"].append(r["source"])
    return jsonify(rows=sorted(merged.values(), key=lambda it: -it["n"]))


@bp.get("/repurchase")
def repurchase():
    return jsonify(**repurchase_stats())


@bp.get("/snapshots")
def snapshots():
    days = min(60, max(3, int(request.args.get("days", 14) or 14)))
    return jsonify(**snapshot_series(days))


@bp.get("/dormant")
def dormant():
    days = min(365, max(1, int(request.args.get("days", 30) or 30)))
    return jsonify(**dormant_list(days))


@bp.get("/cross_channel")
def cross_channel():
    return jsonify(**cross_channel_stats())


@bp.get("/repurchase_predict")
def repurchase_predict():
    return jsonify(**predict_repurchase())


@bp.get("/regions")
def regions():
    """地区客群分析：按客户主要地区汇总人数 / GMV / 客单价 / 复购率 / 重要价值占比。"""
    rows = q("""SELECT COALESCE(main_region,'未知') region,
                       COUNT(*) customers,
                       ROUND(SUM(total_amount),2) gmv,
                       ROUND(AVG(avg_amount),2) avg_ticket,
                       SUM(CASE WHEN order_count>=2 THEN 1 ELSE 0 END) repeat_n,
                       SUM(CASE WHEN segment='重要价值' THEN 1 ELSE 0 END) vip_n
                FROM crm_customers GROUP BY COALESCE(main_region,'未知')
                ORDER BY gmv DESC""")
    total_gmv = sum(r["gmv"] or 0 for r in rows) or 0
    for r in rows:
        r["repurchase_rate"] = round(r["repeat_n"] / r["customers"] * 100, 1) if r["customers"] else 0.0
        r["vip_pct"] = round(r["vip_n"] / r["customers"] * 100, 1) if r["customers"] else 0.0
        r["gmv_pct"] = round((r["gmv"] or 0) / total_gmv * 100, 1) if total_gmv else 0.0
    return jsonify(rows=rows, total_gmv=round(total_gmv, 2))


# ---------------- 客群圈选 ----------------
@bp.get("/audiences")
def audiences_list():
    rows = q("SELECT * FROM crm_audiences ORDER BY id DESC")
    for r in rows:
        rules = json.loads(r["rules_json"] or "{}")
        r["rules"] = rules
        r["summary"] = _rules_summary(rules)
        r["count"] = q(f"SELECT COUNT(*) n FROM crm_customers c WHERE {_audience_where(rules)[0]}",
                       _audience_where(rules)[1], one=True)["n"]
        r["created"] = _fmt(r["created_at"])
    return jsonify(rows=rows)


@bp.post("/audiences/preview")
def audiences_preview():
    rules = (request.json or {}).get("rules") or {}
    members = audience_members(rules, limit=500)
    return jsonify(ok=True, count=len(members), summary=_rules_summary(rules),
                   sample=[{"buyer": m["buyer"], "total_amount": m["total_amount"],
                            "segment": m["segment"]} for m in members[:10]])


@bp.post("/audiences")
def audiences_create():
    d = request.json or {}
    name = (d.get("name") or "").strip()
    if not name:
        return jsonify(ok=False, msg="客群名称不能为空"), 400
    if len(name) > 30:
        return jsonify(ok=False, msg="客群名称过长（≤30字）"), 400
    rules = d.get("rules") or {}
    t = now()
    aid = x("INSERT INTO crm_audiences(name,rules_json,created_at,updated_at) VALUES(?,?,?,?)",
            (name, json.dumps(rules, ensure_ascii=False), t, t))
    log_event("crm", f"CRM：创建客群「{name}」（{_rules_summary(rules)}）")
    return jsonify(ok=True, id=aid)


@bp.post("/audiences/<int:aid>/delete")
def audiences_delete(aid):
    a = q("SELECT * FROM crm_audiences WHERE id=?", (aid,), one=True)
    if not a:
        return jsonify(ok=False, msg="客群不存在"), 404
    x("DELETE FROM crm_audiences WHERE id=?", (aid,))
    log_event("crm", f"CRM：删除客群「{a['name']}」")
    return jsonify(ok=True)


@bp.get("/audiences/<int:aid>/export")
def audiences_export(aid):
    a = q("SELECT * FROM crm_audiences WHERE id=?", (aid,), one=True)
    if not a:
        return jsonify(ok=False, msg="客群不存在"), 404
    rules = json.loads(a["rules_json"] or "{}")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["买家", "订单数", "累计消费", "客单价", "分层", "会员等级", "主渠道", "末单时间"])
    for m in audience_members(rules):
        w.writerow([m["buyer"], m["order_count"], m["total_amount"], m["avg_amount"],
                    m["segment"] or "", _level_of(m["total_amount"]),
                    m["main_shop"] or "", _fmt(m["last_order_at"])])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename=crm_audience_{aid}.csv"})


@bp.get("/blacklist")
def blacklist_list():
    rows = []
    for b in get_blacklist():
        c = q("""SELECT id, order_count, total_amount, segment, last_order_at
                 FROM crm_customers WHERE buyer=?""", (b,), one=True)
        rows.append({"buyer": b, "customer": c,
                     "last_str": _fmt(c["last_order_at"]) if c else "-"})
    blocked = q("""SELECT COUNT(*) n FROM orders WHERE status='EXCEPTION'
                   AND exception_reason LIKE '%黑名单%'""", one=True)["n"]
    recent = q("""SELECT o.id, o.platform_no, o.buyer, o.amount, o.created_at, o.exception_reason,
                         s.name shop
                  FROM orders o LEFT JOIN shops s ON s.id=o.shop_id
                  WHERE o.status='EXCEPTION' AND o.exception_reason LIKE '%黑名单%'
                  ORDER BY o.created_at DESC LIMIT 20""")
    for r in recent:
        r["created"] = _fmt(r["created_at"])
    return jsonify(rows=rows, total=len(rows), blocked_orders=blocked, recent_blocked=recent)


@bp.post("/blacklist/add")
def blacklist_add_api():
    buyer = ((request.json or {}).get("buyer") or "").strip()
    if not buyer:
        return jsonify(ok=False, msg="买家名不能为空"), 400
    ok, msg = blacklist_add(buyer)
    return jsonify(ok=ok, msg=msg, blacklist=get_blacklist()), (200 if ok else 400)


@bp.post("/blacklist/remove")
def blacklist_remove_api():
    buyer = ((request.json or {}).get("buyer") or "").strip()
    if not buyer:
        return jsonify(ok=False, msg="买家名不能为空"), 400
    hit = blacklist_remove(buyer)
    return jsonify(ok=True, removed_from_rules=hit, blacklist=get_blacklist())


@bp.post("/sync")
def manual_sync():
    created, updated = sync_customers()
    scored = compute_rfm()
    tagged = apply_auto_tags()
    log_event("crm", f"CRM 手动全量同步：新增 {created} / 更新 {updated} / 打分 {scored} / 新增自动标签 {tagged}")
    return jsonify(ok=True, created=created, updated=updated, scored=scored, auto_tagged=tagged)


@bp.post("/settings")
def crm_settings():
    d = request.json or {}
    try:
        big = float(d.get("big_amount"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="大额买家阈值必须是数字"), 400
    if big <= 0:
        return jsonify(ok=False, msg="阈值必须大于 0"), 400
    set_setting("crm_big_amount", big)
    apply_auto_tags()
    log_event("crm", f"CRM：大额买家阈值调整为 ¥{big:g}，自动标签已重算")
    return jsonify(ok=True, big_amount=big)
