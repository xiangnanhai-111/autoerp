"""通知中心：多渠道通知（站内信/企业微信/钉钉/邮件）+ 订阅矩阵 + 免打扰/聚合 + 收件箱 + 发送日志。

工作方式：
- 定时任务扫描 alerts / orders / purchase_orders / recons / stock_logs 等核心表的新记录，
  转换为标准事件（notify_seen 表保证每条源记录只触发一次）；
- 按「事件类型 × 渠道 × 接收人」订阅矩阵生成通知消息（模板变量替换）；
- 站内信真实投递到收件箱；webhook/邮件渠道真实尝试发送，网络不可达时优雅降级为
  DEGRADED（降级待发），可在发送日志中一键重试；
- 夜间免打扰时段内非 HIGH 级别消息转 DELAYED，时段结束后自动补发；
- 相同「事件类型+渠道+接收人」在聚合窗口内只保留一条消息（agg_count 累加，防轰炸）。
"""
import json, time, re, hmac, hashlib, base64, smtplib, urllib.parse
from email.mime.text import MIMEText
from email.header import Header
from flask import Blueprint, request, jsonify, session
import requests
from ..db import q, x, now, log_event, get_setting, set_setting

MODULE = {"key": "notify", "label": "通知中心", "icon": "🔔", "order": 19}

# ---------------------------------------------------------------- 常量与配置

CHANNEL_TYPES = {
    "inbox":    "站内信",
    "wecom":    "企业微信机器人",
    "dingtalk": "钉钉群机器人",
    "email":    "邮件 SMTP",
    "webhook":  "自定义 Webhook",
}

# 事件类型注册表：key -> (中文名, 默认级别)。HIGH 级别不受免打扰限制。
EVENT_TYPES = {
    "alert_high":      {"label": "高级别告警",   "level": "HIGH"},
    "alert_med":       {"label": "中级别告警",   "level": "MED"},
    "exception_order": {"label": "例外单产生",   "level": "MED"},
    "po_pending":      {"label": "采购单待确认", "level": "LOW"},
    "recon_diff":      {"label": "对账差异",     "level": "MED"},
    "loss_order":      {"label": "亏损单",       "level": "HIGH"},
    "stocktake_diff":  {"label": "盘点差异",     "level": "LOW"},
    "digest":          {"label": "每日摘要",     "level": "LOW"},
    "escalation":      {"label": "升级提醒",     "level": "HIGH"},
    "test":            {"label": "测试消息",     "level": "LOW"},
}

# 默认消息模板：{var} 形式变量替换
DEFAULT_TEMPLATES = {
    "alert_high":      ("【高危告警】{title}", "级别 {level} / 类型 {atype}。{detail}"),
    "alert_med":       ("【告警】{title}", "级别 {level} / 类型 {atype}。{detail}"),
    "exception_order": ("【例外单】订单 {platform_no} 进入人工池", "原因：{reason}；买家 {buyer}，金额 ¥{amount}，请尽快到订单履约页处理。"),
    "po_pending":      ("【采购】采购单 PO-{po_id} 待人工确认", "供应商 {supplier}，金额 ¥{total_cost}，超出自动下单阈值，请到采购管理页确认。"),
    "recon_diff":      ("【对账差异】订单 {platform_no} 差异 ¥{diff}", "预期净额 ¥{expected}，账单实际 ¥{actual}，归类：{category}。"),
    "loss_order":      ("【亏损单】订单 {platform_no} 亏损 ¥{loss}", "订单金额 ¥{amount}，核算利润 ¥{profit}，请检查定价 / 平台扣费 / 成本配置。"),
    "stocktake_diff":  ("【盘点差异】{sku} 库存调整 {delta}", "仓库 {wh}，来源：{ref}。请核对实物库存。"),
    "digest":          ("【每日摘要】{date} 通知运行简报",
                        "昨日以来：发送 {sent} 条，降级待发 {degraded} 条，聚合拦截 {agg} 条，"
                        "当前未读 {unread} 条。分渠道：{channels}。最高频事件：{top_event}。"),
    "escalation":      ("【升级】HIGH 通知超时未读：{title}",
                        "站内信 #{msg_id} 于 {time} 送达，超过 {minutes} 分钟无人查看，已按升级策略再次提醒。原内容：{body}"),
    "test":            ("【测试】渠道「{channel}」连通性测试", "这是一条测试消息，由 {user} 于 {time} 手工触发。收到即代表渠道配置正确。"),
}

DND_DEFAULT = {"enabled": False, "start": "22:00", "end": "08:00"}
DIGEST_DEFAULT = {"enabled": False, "hour": 9}
RETRY_DEFAULT = {"max": 3, "backoff": 300}   # 降级消息自动重试：最多次数 / 线性退避秒数
ESCALATE_DEFAULT = {"enabled": False, "minutes": 30}  # HIGH 站内信超时未读 → 升级提醒
AGG_WINDOW_DEFAULT = 5      # 分钟
SCAN_BATCH = 40             # 每轮每类源最多处理条数，防止单轮阻塞
FAIL_BACKOFF = 60           # 渠道发送失败后的退避秒数（期间直接降级不再尝试网络）

_fail_cache = {}            # channel_id -> 最近一次网络失败时间戳（进程内退避）

SCHEMA = """
CREATE TABLE IF NOT EXISTS notify_channels(
  id INTEGER PRIMARY KEY, ctype TEXT, name TEXT, config_json TEXT DEFAULT '{}',
  enabled INTEGER DEFAULT 1, created_at REAL);
CREATE TABLE IF NOT EXISTS notify_subs(
  id INTEGER PRIMARY KEY, event_type TEXT, channel_id INTEGER, receiver TEXT,
  enabled INTEGER DEFAULT 1, created_at REAL,
  UNIQUE(event_type, channel_id, receiver));
CREATE TABLE IF NOT EXISTS notify_templates(
  id INTEGER PRIMARY KEY, event_type TEXT UNIQUE, title_tpl TEXT, body_tpl TEXT);
CREATE TABLE IF NOT EXISTS notify_messages(
  id INTEGER PRIMARY KEY, ts REAL, event_type TEXT, level TEXT,
  channel_id INTEGER, ctype TEXT, receiver TEXT,
  title TEXT, body TEXT, rendered TEXT DEFAULT '',
  status TEXT DEFAULT 'QUEUED', fail_reason TEXT DEFAULT '',
  dedup_key TEXT, agg_count INTEGER DEFAULT 1,
  deliver_after REAL, sent_at REAL, read_at REAL, retries INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_notify_msg_inbox ON notify_messages(ctype, receiver, read_at);
CREATE INDEX IF NOT EXISTS idx_notify_msg_dedup ON notify_messages(dedup_key, ts);
CREATE INDEX IF NOT EXISTS idx_notify_msg_status ON notify_messages(status);
CREATE TABLE IF NOT EXISTS notify_seen(
  src TEXT, ref_id INTEGER, ts REAL, PRIMARY KEY(src, ref_id));
CREATE TABLE IF NOT EXISTS notify_contacts(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE, email TEXT DEFAULT '', mobile TEXT DEFAULT '',
  wecom_uid TEXT DEFAULT '', note TEXT DEFAULT '', created_at REAL);
"""

bp = Blueprint("m_notify", __name__, url_prefix="/api/notify")


# ---------------------------------------------------------------- 工具函数

def _user():
    return session.get("user") or "admin"


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _render(tpl, vars_):
    """模板变量替换：{name} -> vars_['name']；未提供的变量保留原样，绝不抛异常。"""
    def rep(m):
        v = vars_.get(m.group(1))
        return str(v) if v is not None else m.group(0)
    return re.sub(r"\{(\w+)\}", rep, tpl or "")


def _tpl(event_type):
    r = q("SELECT * FROM notify_templates WHERE event_type=?", (event_type,), one=True)
    if r:
        return r["title_tpl"], r["body_tpl"]
    return DEFAULT_TEMPLATES.get(event_type, ("{title}", "{detail}"))


def _seen(src, ref_id):
    return bool(q("SELECT 1 FROM notify_seen WHERE src=? AND ref_id=?", (src, ref_id), one=True))


def _mark(src, ref_id):
    x("INSERT OR IGNORE INTO notify_seen(src,ref_id,ts) VALUES(?,?,?)", (src, ref_id, now()))


def _dnd_state(t=None):
    """返回 (是否处于免打扰时段, 时段结束的 epoch 秒)。支持跨零点时段（如 22:00-08:00）。"""
    cfg = get_setting("notify_dnd", DND_DEFAULT)
    if not cfg or not cfg.get("enabled"):
        return False, 0
    try:
        sh, sm = [int(v) for v in str(cfg.get("start", "22:00")).split(":")]
        eh, em = [int(v) for v in str(cfg.get("end", "08:00")).split(":")]
    except (ValueError, AttributeError):
        return False, 0
    s, e = sh * 60 + sm, eh * 60 + em
    if s == e:
        return False, 0
    t = t or now()
    lt = time.localtime(t)
    cur = lt.tm_hour * 60 + lt.tm_min
    inside = (s <= cur < e) if s < e else (cur >= s or cur < e)
    if not inside:
        return False, 0
    midnight = t - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
    until = midnight + e * 60
    if until <= t:
        until += 86400
    return True, until


# ---------------------------------------------------------------- 渠道发送实现

def _contact(name):
    """按接收人名查通讯录联系人（用于 @提醒 与邮件收件人解析）。"""
    if not name or name == "all":
        return None
    return q("SELECT * FROM notify_contacts WHERE name=?", (name,), one=True)


def _wecom_payload(title, body, level, ts, contact=None):
    """企业微信群机器人 markdown 消息体（真实格式，联系人配置 wecom_uid 时 @提醒）。"""
    color = {"HIGH": "warning", "MED": "comment", "LOW": "comment"}.get(level, "comment")
    content = (f"**{title}**\n"
               f"> 级别：<font color=\"{color}\">{level}</font>\n"
               f"> {body}\n"
               f"> 时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))} · 来自 AutoERP 通知中心")
    if contact and contact.get("wecom_uid"):
        content += f"\n<@{contact['wecom_uid']}>"
    return {"msgtype": "markdown", "markdown": {"content": content}}


def _dingtalk_payload(title, body, level, ts, contact=None):
    """钉钉群机器人 markdown 消息体（真实格式，联系人配置手机号时 atMobiles @提醒）。"""
    text = (f"### {title}\n\n"
            f"- 级别：**{level}**\n\n"
            f"> {body}\n\n"
            f"###### {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))} · AutoERP 通知中心")
    payload = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    if contact and contact.get("mobile"):
        payload["at"] = {"atMobiles": [contact["mobile"]], "isAtAll": False}
        payload["markdown"]["text"] += f"\n\n@{contact['mobile']}"
    return payload


def _webhook_payload(m):
    """自定义 Webhook 通用 JSON 报文：第三方系统（自建告警台/飞书网关等）可直接消费。"""
    return {"source": "AutoERP", "event_type": m["event_type"], "level": m["level"],
            "title": m["title"], "body": m["body"], "receiver": m["receiver"],
            "ts": int(m["ts"]), "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["ts"]))}


def _post_signed_webhook(url, payload, secret=""):
    """自定义 Webhook 发送：可选 HMAC-SHA256 签名头（X-Notify-Timestamp / X-Notify-Signature）。"""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if secret:
        ts_s = str(int(time.time()))
        sig = hmac.new(secret.encode("utf-8"), f"{ts_s}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
        headers.update({"X-Notify-Timestamp": ts_s, "X-Notify-Signature": sig})
    r = requests.post(url, data=raw, headers=headers, timeout=4)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}")
    return True


def _dingtalk_sign(url, secret):
    """钉钉加签：timestamp + HMAC-SHA256(secret) 拼到 webhook URL（官方算法）。"""
    ts_ms = str(round(time.time() * 1000))
    raw = f"{ts_ms}\n{secret}".encode("utf-8")
    sign = base64.b64encode(hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest())
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts_ms}&sign={urllib.parse.quote_plus(sign)}"


def _post_webhook(url, payload):
    """POST 到 webhook；HTTP 错误或平台 errcode!=0 均视为失败（抛异常触发降级）。"""
    r = requests.post(url, json=payload, timeout=4)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}")
    try:
        j = r.json()
        if isinstance(j, dict) and j.get("errcode") not in (None, 0):
            raise RuntimeError(f"平台返回 errcode={j.get('errcode')} {j.get('errmsg', '')}")
    except ValueError:
        pass  # 非 JSON 响应且 2xx，视为成功
    return True


def _send_email(cfg, title, body, to_override=None):
    """标准库 smtplib 真实发信：支持 SSL(465)/STARTTLS(587)。联系人配置邮箱时优先寄给联系人。"""
    host, port = cfg.get("host", ""), int(cfg.get("port", 465) or 465)
    to = [a.strip() for a in str(to_override or cfg.get("to", "")).split(",") if a.strip()]
    if not host or not to:
        raise RuntimeError("邮件渠道未配置 host / to")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = cfg.get("user", "autoerp@localhost")
    msg["To"] = ", ".join(to)
    cls = smtplib.SMTP_SSL if cfg.get("ssl", True) else smtplib.SMTP
    with cls(host, port, timeout=5) as s:
        if not cfg.get("ssl", True) and cfg.get("starttls"):
            s.starttls()
        if cfg.get("user") and cfg.get("password"):
            s.login(cfg["user"], cfg["password"])
        s.sendmail(msg["From"], to, msg.as_string())
    return True


def _build_rendered(ctype, cfg, m):
    """拼装各渠道的真实报文并返回展示用字符串（存 rendered 列，日志页可查看）。"""
    contact = _contact(m["receiver"])
    if ctype == "wecom":
        return json.dumps(_wecom_payload(m["title"], m["body"], m["level"], m["ts"], contact),
                          ensure_ascii=False, indent=1)
    if ctype == "dingtalk":
        return json.dumps(_dingtalk_payload(m["title"], m["body"], m["level"], m["ts"], contact),
                          ensure_ascii=False, indent=1)
    if ctype == "email":
        to = (contact or {}).get("email") or cfg.get("to", "")
        return f"To: {to}\nSubject: {m['title']}\n\n{m['body']}"
    if ctype == "webhook":
        return json.dumps(_webhook_payload(m), ensure_ascii=False, indent=1)
    return m["body"]


def _deliver(mid, force=False):
    """投递单条消息：站内信直接置 SENT；外部渠道真实尝试，失败降级 DEGRADED。"""
    m = q("""SELECT m.*, c.ctype ct, c.config_json cfg_json, c.name cname, c.enabled cen
             FROM notify_messages m LEFT JOIN notify_channels c ON c.id=m.channel_id
             WHERE m.id=?""", (mid,), one=True)
    if not m or m["status"] == "SENT":
        return False
    ctype = m["ct"] or m["ctype"]
    try:
        cfg = json.loads(m["cfg_json"] or "{}")
    except ValueError:
        cfg = {}
    rendered = _build_rendered(ctype, cfg, m)
    x("UPDATE notify_messages SET rendered=? WHERE id=?", (rendered, mid))
    try:
        if not m["cen"] and not force:
            raise RuntimeError("渠道已停用")
        if ctype == "inbox":
            pass  # 站内信：写库即投递成功
        elif ctype in ("wecom", "dingtalk"):
            url = str(cfg.get("webhook", "")).strip()
            if not url.startswith("http"):
                raise RuntimeError("未配置 webhook 地址")
            if not force and _fail_cache.get(m["channel_id"], 0) > now() - FAIL_BACKOFF:
                raise RuntimeError("渠道近期不可达，退避中（记录待发）")
            if ctype == "dingtalk" and cfg.get("secret"):
                url = _dingtalk_sign(url, cfg["secret"])
            _post_webhook(url, json.loads(rendered))
        elif ctype == "webhook":
            url = str(cfg.get("webhook", "")).strip()
            if not url.startswith("http"):
                raise RuntimeError("未配置 webhook 地址")
            if not force and _fail_cache.get(m["channel_id"], 0) > now() - FAIL_BACKOFF:
                raise RuntimeError("渠道近期不可达，退避中（记录待发）")
            _post_signed_webhook(url, json.loads(rendered), str(cfg.get("secret", "")))
        elif ctype == "email":
            contact = _contact(m["receiver"])
            _send_email(cfg, m["title"], m["body"], (contact or {}).get("email") or None)
        else:
            raise RuntimeError(f"未知渠道类型 {ctype}")
        x("UPDATE notify_messages SET status='SENT', sent_at=?, fail_reason='' WHERE id=?", (now(), mid))
        return True
    except Exception as e:  # 优雅降级：无外网/配置缺失都记录待发，不影响主流程
        if ctype in ("wecom", "dingtalk", "email", "webhook"):
            _fail_cache[m["channel_id"]] = now()
        rc = get_setting("notify_retry", RETRY_DEFAULT) or RETRY_DEFAULT
        next_try = now() + int(rc.get("backoff", 300) or 0) * (m["retries"] + 1)  # 线性退避排期
        x("""UPDATE notify_messages SET status='DEGRADED', fail_reason=?, retries=retries+1,
             deliver_after=? WHERE id=?""", (str(e)[:200], next_try, mid))
        return False


# ---------------------------------------------------------------- 事件产生与分发

def notify_emit(event_type, vars_):
    """按订阅矩阵为一个业务事件生成通知消息。返回新建消息数（被聚合/无订阅则为 0）。"""
    et = EVENT_TYPES.get(event_type)
    if not et:
        return 0
    title_tpl, body_tpl = _tpl(event_type)
    title, body = _render(title_tpl, vars_), _render(body_tpl, vars_)
    level = et["level"]
    win = int(get_setting("notify_agg_window", AGG_WINDOW_DEFAULT) or 0)
    dnd_on, dnd_until = _dnd_state()
    t, created = now(), 0
    subs = q("""SELECT s.channel_id, s.receiver, c.ctype, c.enabled cen, c.config_json ccfg
                FROM notify_subs s JOIN notify_channels c ON c.id=s.channel_id
                WHERE s.event_type=? AND s.enabled=1""", (event_type,))
    for s in subs:
        if not s["cen"]:
            continue  # 渠道停用：不产生消息
        key = f"{event_type}:{s['channel_id']}:{s['receiver']}"
        if win > 0:
            prev = q("""SELECT id FROM notify_messages WHERE dedup_key=? AND ts>? AND status!='FAILED'
                        ORDER BY id DESC LIMIT 1""", (key, t - win * 60), one=True)
            if prev:  # 聚合窗口内已有同事件消息：只累加计数，不再发新的
                x("UPDATE notify_messages SET agg_count=agg_count+1 WHERE id=?", (prev["id"],))
                continue
        if dnd_on and level != "HIGH":  # 免打扰：非高危延迟到时段结束
            x("""INSERT INTO notify_messages(ts,event_type,level,channel_id,ctype,receiver,title,body,
                 status,dedup_key,deliver_after) VALUES(?,?,?,?,?,?,?,?,'DELAYED',?,?)""",
              (t, event_type, level, s["channel_id"], s["ctype"], s["receiver"], title, body, key, dnd_until))
            created += 1
            continue
        try:
            rate = int((json.loads(s["ccfg"] or "{}") or {}).get("max_per_min", 0) or 0)
        except (ValueError, TypeError):
            rate = 0
        if rate > 0:  # 渠道级限流：每分钟超额部分延迟 60 秒平滑发送
            recent = q("SELECT COUNT(*) n FROM notify_messages WHERE channel_id=? AND ts>?",
                       (s["channel_id"], t - 60), one=True)["n"]
            if recent >= rate:
                x("""INSERT INTO notify_messages(ts,event_type,level,channel_id,ctype,receiver,title,body,
                     status,fail_reason,dedup_key,deliver_after) VALUES(?,?,?,?,?,?,?,?,'DELAYED','渠道限流，延迟平滑发送',?,?)""",
                  (t, event_type, level, s["channel_id"], s["ctype"], s["receiver"], title, body, key, t + 60))
                created += 1
                continue
        mid = x("""INSERT INTO notify_messages(ts,event_type,level,channel_id,ctype,receiver,title,body,
                   status,dedup_key) VALUES(?,?,?,?,?,?,?,?,'QUEUED',?)""",
                (t, event_type, level, s["channel_id"], s["ctype"], s["receiver"], title, body, key))
        _deliver(mid)
        created += 1
    return created


def _scan_alerts():
    n = 0
    for a in q("""SELECT * FROM alerts WHERE id NOT IN (SELECT ref_id FROM notify_seen WHERE src='alert')
                  ORDER BY id LIMIT ?""", (SCAN_BATCH,)):
        _mark("alert", a["id"])
        et = "alert_high" if a["level"] == "HIGH" else "alert_med"
        n += notify_emit(et, {"title": a["title"], "detail": a["detail"] or "",
                              "level": a["level"], "atype": a["atype"]})
    return n


def _scan_exceptions():
    n = 0
    for o in q("""SELECT * FROM orders WHERE status='EXCEPTION'
                  AND id NOT IN (SELECT ref_id FROM notify_seen WHERE src='ex_order')
                  ORDER BY id LIMIT ?""", (SCAN_BATCH,)):
        _mark("ex_order", o["id"])
        n += notify_emit("exception_order", {"platform_no": o["platform_no"], "buyer": o["buyer"],
                                             "amount": o["amount"], "reason": o["exception_reason"] or "未知"})
    return n


def _scan_purchases():
    n = 0
    for p in q("""SELECT po.*, s.name supplier FROM purchase_orders po
                  LEFT JOIN suppliers s ON s.id=po.supplier_id
                  WHERE po.status='SUGGESTED'
                  AND po.id NOT IN (SELECT ref_id FROM notify_seen WHERE src='po')
                  ORDER BY po.id LIMIT ?""", (SCAN_BATCH,)):
        _mark("po", p["id"])
        n += notify_emit("po_pending", {"po_id": p["id"], "supplier": p["supplier"] or "默认供应商",
                                        "total_cost": round(p["total_cost"] or 0, 2)})
    return n


def _scan_recons():
    n = 0
    for r in q("""SELECT r.*, o.platform_no FROM recons r LEFT JOIN orders o ON o.id=r.order_id
                  WHERE r.status='DIFF'
                  AND r.id NOT IN (SELECT ref_id FROM notify_seen WHERE src='recon')
                  ORDER BY r.id LIMIT ?""", (SCAN_BATCH,)):
        _mark("recon", r["id"])
        n += notify_emit("recon_diff", {"platform_no": r["platform_no"] or f"#{r['order_id']}",
                                        "diff": round(r["diff"] or 0, 2), "expected": round(r["expected"] or 0, 2),
                                        "actual": round(r["actual"] or 0, 2), "category": r["category"] or "未归类"})
    return n


def _scan_loss_orders():
    n = 0
    for o in q("""SELECT * FROM orders WHERE profit IS NOT NULL AND profit<0
                  AND id NOT IN (SELECT ref_id FROM notify_seen WHERE src='loss')
                  ORDER BY id LIMIT ?""", (SCAN_BATCH,)):
        _mark("loss", o["id"])
        n += notify_emit("loss_order", {"platform_no": o["platform_no"], "amount": o["amount"],
                                        "profit": round(o["profit"], 2), "loss": round(-o["profit"], 2)})
    return n


def _scan_stock_adjust():
    n = 0
    for l in q("""SELECT sl.*, p.sku, w.name wh_name FROM stock_logs sl
                  LEFT JOIN products p ON p.id=sl.product_id
                  LEFT JOIN warehouses w ON w.id=sl.warehouse_id
                  WHERE sl.type='ADJ'
                  AND sl.id NOT IN (SELECT ref_id FROM notify_seen WHERE src='stkadj')
                  ORDER BY sl.id LIMIT ?""", (SCAN_BATCH,)):
        _mark("stkadj", l["id"])
        delta = l["delta"] or 0
        n += notify_emit("stocktake_diff", {"sku": l["sku"] or f"#{l['product_id']}",
                                            "delta": f"{'+' if delta > 0 else ''}{delta}",
                                            "wh": l["wh_name"] or "-", "ref": l["ref"] or "手工调整"})
    return n


def _flush_delayed():
    """免打扰时段结束 / 限流窗口过后补发延迟消息。"""
    n = 0
    for m in q("SELECT id FROM notify_messages WHERE status='DELAYED' AND deliver_after<=? LIMIT 100", (now(),)):
        if _deliver(m["id"]):
            n += 1
    return n


def _auto_retry():
    """降级消息自动重试：按线性退避排期（deliver_after），最多 max 次，退避期渠道跳过。"""
    rc = get_setting("notify_retry", RETRY_DEFAULT) or RETRY_DEFAULT
    t, n = now(), 0
    try:
        rmax = int(rc.get("max", 3))  # 0 = 关闭自动重试
    except (TypeError, ValueError):
        rmax = 3
    rows = q("""SELECT id, channel_id FROM notify_messages
                WHERE status='DEGRADED' AND retries<? AND COALESCE(deliver_after,0)<=?
                ORDER BY id LIMIT 50""", (rmax, t))
    for m in rows:
        if _fail_cache.get(m["channel_id"], 0) > t - FAIL_BACKOFF:
            continue  # 渠道仍在退避期，等下一轮
        if _deliver(m["id"]):
            n += 1
    return n


def _digest_vars():
    """汇总近 24 小时通知运行数据，作为每日摘要模板变量。"""
    t0 = now() - 86400
    sent = q("SELECT COUNT(*) n FROM notify_messages WHERE status='SENT' AND ts>=? AND event_type!='digest'",
             (t0,), one=True)["n"]
    degraded = q("SELECT COUNT(*) n FROM notify_messages WHERE status='DEGRADED' AND ts>=?", (t0,), one=True)["n"]
    agg = q("SELECT COALESCE(SUM(agg_count-1),0) v FROM notify_messages WHERE agg_count>1 AND ts>=?",
            (t0,), one=True)["v"]
    unread = q("""SELECT COUNT(*) n FROM notify_messages WHERE ctype='inbox' AND status='SENT'
                  AND read_at IS NULL""", one=True)["n"]
    top = q("""SELECT event_type, COUNT(*) n FROM notify_messages WHERE ts>=? AND event_type!='digest'
               GROUP BY event_type ORDER BY n DESC LIMIT 1""", (t0,), one=True)
    top_label = EVENT_TYPES.get(top["event_type"], {}).get("label", top["event_type"]) if top else "无"
    ch = q("""SELECT c.name, COUNT(*) n FROM notify_messages m
              JOIN notify_channels c ON c.id=m.channel_id
              WHERE m.ts>=? AND m.status='SENT' GROUP BY m.channel_id ORDER BY n DESC""", (t0,))
    return {"date": time.strftime("%Y-%m-%d"), "sent": sent, "degraded": degraded,
            "agg": agg, "unread": unread,
            "channels": "、".join(f"{r['name']} {r['n']}" for r in ch) or "无",
            "top_event": f"{top_label}（{top['n']} 条）" if top else "无"}


def run_digest(force=False):
    """每日摘要：每天最多生成一次（force 可手工重发），走订阅矩阵正常分发。"""
    today = time.strftime("%Y-%m-%d")
    if not force and get_setting("notify_last_digest") == today:
        return {"created": 0, "skipped": "今日摘要已生成"}
    n = notify_emit("digest", _digest_vars())
    set_setting("notify_last_digest", today)
    if n:
        log_event("notify", f"每日摘要已生成并分发 {n} 条")
    return {"created": n}


def _escalate():
    """升级提醒：HIGH 级别站内信超时未读，按「升级提醒」事件的订阅矩阵再次通知（每条只升级一次）。"""
    cfg = get_setting("notify_escalate", ESCALATE_DEFAULT) or ESCALATE_DEFAULT
    if not cfg.get("enabled"):
        return 0
    try:
        mins = int(cfg.get("minutes", 30))  # 0 是合法值（立即升级），不能用 or 兜底
    except (TypeError, ValueError):
        mins = 30
    n = 0
    rows = q("""SELECT * FROM notify_messages WHERE ctype='inbox' AND status='SENT' AND level='HIGH'
                AND read_at IS NULL AND event_type NOT IN ('escalation','test') AND ts<=?
                AND id NOT IN (SELECT ref_id FROM notify_seen WHERE src='escalate')
                ORDER BY id LIMIT 20""", (now() - mins * 60,))
    for m in rows:
        _mark("escalate", m["id"])
        n += notify_emit("escalation", {"title": m["title"], "body": m["body"], "msg_id": m["id"],
                                        "time": _fmt(m["ts"]), "minutes": mins})
    if n:
        log_event("notify", f"HIGH 通知超时未读，触发升级提醒 {n} 条")
    return n


def _cleanup():
    """流水保留策略：消息保留最近 N 条（默认 2000），事件游标保留最近 5000 条。"""
    keep = int(get_setting("notify_retention", 2000) or 2000)
    x("""DELETE FROM notify_messages WHERE id NOT IN
         (SELECT id FROM notify_messages ORDER BY id DESC LIMIT ?)""", (keep,))
    x("""DELETE FROM notify_seen WHERE rowid NOT IN
         (SELECT rowid FROM notify_seen ORDER BY ts DESC LIMIT 5000)""")


def run_dispatch():
    """通知分发主循环（定时任务 & 手工触发共用）：扫描新事件 → 补发延迟 → 日摘要 → 清理。"""
    created = (_scan_alerts() + _scan_exceptions() + _scan_purchases()
               + _scan_recons() + _scan_loss_orders() + _scan_stock_adjust())
    flushed = _flush_delayed()
    retried = _auto_retry()
    escalated = _escalate()
    dg = get_setting("notify_digest", DIGEST_DEFAULT) or DIGEST_DEFAULT
    try:
        dg_hour = int(dg.get("hour", 9))  # 0 点也是合法配置
    except (TypeError, ValueError):
        dg_hour = 9
    if dg.get("enabled") and time.localtime().tm_hour >= dg_hour:
        run_digest()
    _cleanup()
    if created or flushed or retried:
        log_event("notify", f"通知分发：新增 {created} 条"
                            + (f"，补发延迟 {flushed} 条" if flushed else "")
                            + (f"，重试成功 {retried} 条" if retried else ""))
    return {"created": created, "flushed": flushed, "retried": retried, "escalated": escalated}


JOBS = [("通知分发", 10, run_dispatch)]


# ---------------------------------------------------------------- API：总览与收件箱

@bp.get("/overview")
def overview():
    u = _user()
    t0 = now()
    lt = time.localtime(t0)
    midnight = t0 - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
    unread = q("""SELECT COUNT(*) n FROM notify_messages WHERE ctype='inbox' AND status='SENT'
                  AND read_at IS NULL AND receiver IN (?,'all')""", (u,), one=True)["n"]
    today_sent = q("SELECT COUNT(*) n FROM notify_messages WHERE status='SENT' AND sent_at>=?",
                   (midnight,), one=True)["n"]
    degraded = q("SELECT COUNT(*) n FROM notify_messages WHERE status='DEGRADED'", one=True)["n"]
    delayed = q("SELECT COUNT(*) n FROM notify_messages WHERE status='DELAYED'", one=True)["n"]
    agg = q("SELECT COALESCE(SUM(agg_count-1),0) v FROM notify_messages WHERE agg_count>1", one=True)["v"]
    high_unread = q("""SELECT COUNT(*) n FROM notify_messages WHERE ctype='inbox' AND status='SENT'
                       AND read_at IS NULL AND level='HIGH' AND receiver IN (?,'all')""", (u,), one=True)["n"]
    escalated_today = q("SELECT COUNT(*) n FROM notify_messages WHERE event_type='escalation' AND ts>=?",
                        (midnight,), one=True)["n"]
    dnd_on, dnd_until = _dnd_state()
    return jsonify(unread=unread, today_sent=today_sent, degraded=degraded, delayed=delayed,
                   agg_blocked=agg, high_unread=high_unread, escalated_today=escalated_today,
                   dnd_active=dnd_on, dnd_until=_fmt(dnd_until))


@bp.get("/unread_count")
def unread_count():
    u = _user()
    n = q("""SELECT COUNT(*) n FROM notify_messages WHERE ctype='inbox' AND status='SENT'
             AND read_at IS NULL AND receiver IN (?,'all')""", (u,), one=True)["n"]
    return jsonify(unread=n)


@bp.get("/inbox")
def inbox():
    u = _user()
    tab = request.args.get("tab", "unread")
    page = max(1, int(request.args.get("page", 1) or 1))
    size = 12
    cond, args = "ctype='inbox' AND status='SENT' AND receiver IN (?,'all')", [u]
    if tab == "unread":
        cond += " AND read_at IS NULL"
    elif tab == "read":
        cond += " AND read_at IS NOT NULL"
    kw = (request.args.get("kw") or "").strip()
    if kw:
        cond += " AND (title LIKE ? OR body LIKE ?)"
        args += [f"%{kw}%", f"%{kw}%"]
    total = q(f"SELECT COUNT(*) n FROM notify_messages WHERE {cond}", args, one=True)["n"]
    rows = q(f"""SELECT * FROM notify_messages WHERE {cond}
                 ORDER BY id DESC LIMIT ? OFFSET ?""", args + [size, (page - 1) * size])
    for r in rows:
        r["time"] = _fmt(r["ts"])
        r["event_label"] = EVENT_TYPES.get(r["event_type"], {}).get("label", r["event_type"])
        r["unread"] = r["read_at"] is None
    base = q("""SELECT SUM(CASE WHEN read_at IS NULL THEN 1 ELSE 0 END) n_unread,
                       SUM(CASE WHEN read_at IS NOT NULL THEN 1 ELSE 0 END) n_read, COUNT(*) n_all
                FROM notify_messages WHERE ctype='inbox' AND status='SENT' AND receiver IN (?,'all')""",
             (u,), one=True)
    counts = {"unread": base["n_unread"] or 0, "read": base["n_read"] or 0, "all": base["n_all"] or 0}
    return jsonify(rows=rows, total=total, size=size, counts=counts)


@bp.post("/inbox/<int:mid>/read")
def inbox_read(mid):
    u = _user()
    n = x("""UPDATE notify_messages SET read_at=? WHERE id=? AND ctype='inbox'
             AND receiver IN (?,'all') AND read_at IS NULL""", (now(), mid, u))
    return jsonify(ok=True, id=n)


@bp.post("/inbox/read_all")
def inbox_read_all():
    u = _user()
    x("""UPDATE notify_messages SET read_at=? WHERE ctype='inbox' AND status='SENT'
         AND receiver IN (?,'all') AND read_at IS NULL""", (now(), u))
    log_event("notify", f"{u} 一键已读全部站内信")
    return jsonify(ok=True)


@bp.post("/inbox/clear_read")
def inbox_clear_read():
    """清空已读：从收件箱移除当前用户全部已读消息（发送日志中仍可追溯自己发出的渠道流水）。"""
    u = _user()
    n = q("""SELECT COUNT(*) n FROM notify_messages WHERE ctype='inbox' AND status='SENT'
             AND receiver IN (?,'all') AND read_at IS NOT NULL""", (u,), one=True)["n"]
    x("""DELETE FROM notify_messages WHERE ctype='inbox' AND status='SENT'
         AND receiver IN (?,'all') AND read_at IS NOT NULL""", (u,))
    log_event("notify", f"{u} 清空已读站内信 {n} 条")
    return jsonify(ok=True, removed=n)


# ---------------------------------------------------------------- API：渠道管理

@bp.get("/channels")
def channels():
    rows = q("SELECT * FROM notify_channels ORDER BY id")
    for r in rows:
        r["type_label"] = CHANNEL_TYPES.get(r["ctype"], r["ctype"])
        r["created"] = _fmt(r["created_at"])
        r["sent"] = q("SELECT COUNT(*) n FROM notify_messages WHERE channel_id=? AND status='SENT'",
                      (r["id"],), one=True)["n"]
        r["degraded"] = q("SELECT COUNT(*) n FROM notify_messages WHERE channel_id=? AND status='DEGRADED'",
                          (r["id"],), one=True)["n"]
    return jsonify(rows=rows, types=CHANNEL_TYPES)


@bp.post("/channels")
def channel_create():
    d = request.get_json(force=True) or {}
    ctype, name = d.get("ctype", ""), (d.get("name") or "").strip()
    if ctype not in CHANNEL_TYPES:
        return jsonify(ok=False, msg="渠道类型无效"), 400
    if not name:
        return jsonify(ok=False, msg="渠道名称必填"), 400
    try:
        cfg = json.loads(d.get("config_json") or "{}")
        assert isinstance(cfg, dict)
    except (ValueError, AssertionError):
        return jsonify(ok=False, msg="config_json 必须是合法 JSON 对象"), 400
    cid = x("INSERT INTO notify_channels(ctype,name,config_json,enabled,created_at) VALUES(?,?,?,1,?)",
            (ctype, name, json.dumps(cfg, ensure_ascii=False), now()))
    log_event("notify", f"新建通知渠道「{name}」({CHANNEL_TYPES[ctype]})")
    return jsonify(ok=True, id=cid)


@bp.post("/channels/<int:cid>")
def channel_update(cid):
    c = q("SELECT * FROM notify_channels WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="渠道不存在"), 404
    d = request.get_json(force=True) or {}
    name = (d.get("name") or c["name"]).strip()
    try:
        cfg = json.loads(d.get("config_json", c["config_json"]) or "{}")
        assert isinstance(cfg, dict)
    except (ValueError, AssertionError):
        return jsonify(ok=False, msg="config_json 必须是合法 JSON 对象"), 400
    x("UPDATE notify_channels SET name=?, config_json=? WHERE id=?",
      (name, json.dumps(cfg, ensure_ascii=False), cid))
    _fail_cache.pop(cid, None)  # 配置变更后清退避，允许立即重试
    log_event("notify", f"更新渠道「{name}」配置")
    return jsonify(ok=True)


@bp.post("/channels/<int:cid>/toggle")
def channel_toggle(cid):
    c = q("SELECT * FROM notify_channels WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="渠道不存在"), 404
    en = 0 if c["enabled"] else 1
    x("UPDATE notify_channels SET enabled=? WHERE id=?", (en, cid))
    log_event("notify", f"渠道「{c['name']}」已{'启用' if en else '停用'}")
    return jsonify(ok=True, enabled=en)


@bp.post("/channels/<int:cid>/test")
def channel_test(cid):
    """发送测试：站内信真发到当前用户收件箱；外部渠道真实尝试，失败降级记录待发。"""
    c = q("SELECT * FROM notify_channels WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="渠道不存在"), 404
    u = _user()
    title_tpl, body_tpl = _tpl("test")
    vars_ = {"channel": c["name"], "user": u, "time": time.strftime("%H:%M:%S")}
    receiver = u if c["ctype"] == "inbox" else "all"
    mid = x("""INSERT INTO notify_messages(ts,event_type,level,channel_id,ctype,receiver,title,body,status,dedup_key)
               VALUES(?,?,?,?,?,?,?,?,'QUEUED','')""",
            (now(), "test", "LOW", cid, c["ctype"], receiver,
             _render(title_tpl, vars_), _render(body_tpl, vars_)))
    _fail_cache.pop(cid, None)
    ok = _deliver(mid, force=True)
    m = q("SELECT status, fail_reason FROM notify_messages WHERE id=?", (mid,), one=True)
    log_event("notify", f"渠道「{c['name']}」发送测试 → {m['status']}")
    return jsonify(ok=ok, status=m["status"], msg=m["fail_reason"] or ("测试消息已投递" if ok else ""))


# ---------------------------------------------------------------- API：订阅矩阵

@bp.get("/subs")
def subs():
    receiver = (request.args.get("receiver") or _user()).strip() or _user()
    events = [{"key": k, "label": v["label"], "level": v["level"]}
              for k, v in EVENT_TYPES.items() if k != "test"]
    chans = q("SELECT id, ctype, name, enabled FROM notify_channels ORDER BY id")
    rows = q("SELECT event_type, channel_id, enabled FROM notify_subs WHERE receiver=?", (receiver,))
    active = {f"{r['event_type']}:{r['channel_id']}": r["enabled"] for r in rows}
    receivers = [r["receiver"] for r in q("SELECT DISTINCT receiver FROM notify_subs ORDER BY receiver")]
    return jsonify(events=events, channels=chans, active=active, receiver=receiver, receivers=receivers)


@bp.post("/subs/toggle")
def subs_toggle():
    d = request.get_json(force=True) or {}
    et, cid = d.get("event_type", ""), int(d.get("channel_id", 0) or 0)
    receiver = (d.get("receiver") or _user()).strip() or _user()
    if et not in EVENT_TYPES or et == "test":
        return jsonify(ok=False, msg="事件类型无效"), 400
    if not q("SELECT id FROM notify_channels WHERE id=?", (cid,), one=True):
        return jsonify(ok=False, msg="渠道不存在"), 404
    r = q("SELECT * FROM notify_subs WHERE event_type=? AND channel_id=? AND receiver=?",
          (et, cid, receiver), one=True)
    if r:
        en = 0 if r["enabled"] else 1
        x("UPDATE notify_subs SET enabled=? WHERE id=?", (en, r["id"]))
    else:
        en = 1
        x("INSERT INTO notify_subs(event_type,channel_id,receiver,enabled,created_at) VALUES(?,?,?,1,?)",
          (et, cid, receiver, now()))
    log_event("notify", f"订阅调整：{receiver} × {EVENT_TYPES[et]['label']} × 渠道#{cid} → {'开' if en else '关'}")
    return jsonify(ok=True, enabled=en)


# ---------------------------------------------------------------- API：模板

@bp.get("/templates")
def templates():
    rows = q("SELECT * FROM notify_templates ORDER BY id")
    for r in rows:
        r["label"] = EVENT_TYPES.get(r["event_type"], {}).get("label", r["event_type"])
    return jsonify(rows=rows)


@bp.post("/templates/<int:tid>")
def template_save(tid):
    r = q("SELECT * FROM notify_templates WHERE id=?", (tid,), one=True)
    if not r:
        return jsonify(ok=False, msg="模板不存在"), 404
    d = request.get_json(force=True) or {}
    title_tpl = (d.get("title_tpl") or "").strip() or r["title_tpl"]
    body_tpl = (d.get("body_tpl") or "").strip() or r["body_tpl"]
    x("UPDATE notify_templates SET title_tpl=?, body_tpl=? WHERE id=?", (title_tpl, body_tpl, tid))
    log_event("notify", f"更新消息模板：{r['event_type']}")
    return jsonify(ok=True)


# ---------------------------------------------------------------- API：接收人通讯录

@bp.get("/contacts")
def contacts():
    rows = q("SELECT * FROM notify_contacts ORDER BY id")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["subs"] = q("SELECT COUNT(*) n FROM notify_subs WHERE receiver=? AND enabled=1",
                      (r["name"],), one=True)["n"]
    return jsonify(rows=rows)


@bp.post("/contacts")
def contact_create():
    d = request.get_json(force=True) or {}
    name = (d.get("name") or "").strip()
    if not name or name == "all":
        return jsonify(ok=False, msg="联系人名称必填且不能为保留字 all"), 400
    if q("SELECT id FROM notify_contacts WHERE name=?", (name,), one=True):
        return jsonify(ok=False, msg="联系人已存在"), 400
    email = (d.get("email") or "").strip()
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return jsonify(ok=False, msg="邮箱格式不正确"), 400
    cid = x("""INSERT INTO notify_contacts(name,email,mobile,wecom_uid,note,created_at)
               VALUES(?,?,?,?,?,?)""",
            (name, email, (d.get("mobile") or "").strip(),
             (d.get("wecom_uid") or "").strip(), (d.get("note") or "").strip(), now()))
    log_event("notify", f"新增通知联系人「{name}」")
    return jsonify(ok=True, id=cid)


@bp.post("/contacts/<int:cid>")
def contact_update(cid):
    c = q("SELECT * FROM notify_contacts WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="联系人不存在"), 404
    d = request.get_json(force=True) or {}
    email = (d.get("email", c["email"]) or "").strip()
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return jsonify(ok=False, msg="邮箱格式不正确"), 400
    x("UPDATE notify_contacts SET email=?, mobile=?, wecom_uid=?, note=? WHERE id=?",
      (email, (d.get("mobile", c["mobile"]) or "").strip(),
       (d.get("wecom_uid", c["wecom_uid"]) or "").strip(),
       (d.get("note", c["note"]) or "").strip(), cid))
    log_event("notify", f"更新通知联系人「{c['name']}」")
    return jsonify(ok=True)


@bp.post("/contacts/<int:cid>/delete")
def contact_delete(cid):
    c = q("SELECT * FROM notify_contacts WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="联系人不存在"), 404
    x("DELETE FROM notify_contacts WHERE id=?", (cid,))
    x("DELETE FROM notify_subs WHERE receiver=?", (c["name"],))  # 级联清理其订阅
    log_event("notify", f"删除通知联系人「{c['name']}」及其订阅")
    return jsonify(ok=True)


# ---------------------------------------------------------------- API：统计 / 摘要 / 导出

@bp.get("/stats")
def stats():
    """近 7 天发送趋势 + 渠道/事件维度汇总（发送日志页图表用）。"""
    t0 = now()
    lt = time.localtime(t0)
    midnight = t0 - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
    days = []
    for i in range(6, -1, -1):
        d0 = midnight - i * 86400
        row = q("""SELECT SUM(CASE WHEN status='SENT' THEN 1 ELSE 0 END) sent,
                          SUM(CASE WHEN status='DEGRADED' THEN 1 ELSE 0 END) degraded
                   FROM notify_messages WHERE ts>=? AND ts<?""", (d0, d0 + 86400), one=True)
        days.append({"date": time.strftime("%m-%d", time.localtime(d0)),
                     "sent": row["sent"] or 0, "degraded": row["degraded"] or 0})
    by_channel = q("""SELECT c.name, m.ctype, COUNT(*) n,
                      SUM(CASE WHEN m.status='SENT' THEN 1 ELSE 0 END) sent
                      FROM notify_messages m LEFT JOIN notify_channels c ON c.id=m.channel_id
                      GROUP BY m.channel_id ORDER BY n DESC""")
    by_event = q("SELECT event_type, COUNT(*) n FROM notify_messages GROUP BY event_type ORDER BY n DESC")
    for r in by_event:
        r["label"] = EVENT_TYPES.get(r["event_type"], {}).get("label", r["event_type"])
    return jsonify(days=days, by_channel=by_channel, by_event=by_event)


@bp.post("/digest/run")
def digest_run():
    """手工生成每日摘要（每天一次，force=1 强制重发）。"""
    force = bool((request.get_json(silent=True) or {}).get("force"))
    return jsonify(ok=True, **run_digest(force))


@bp.get("/logs/export")
def logs_export():
    """导出发送日志 CSV（返回 csv 文本，前端 Blob 下载，遵守接口统一 jsonify 约定）。"""
    import csv as _csv
    import io as _io
    status = request.args.get("status", "")
    cond, args = ("m.status=?", [status]) if status else ("1=1", [])
    rows = q(f"""SELECT m.*, c.name cname FROM notify_messages m
                 LEFT JOIN notify_channels c ON c.id=m.channel_id
                 WHERE {cond} ORDER BY m.id DESC LIMIT 2000""", args)
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["时间", "事件", "级别", "渠道", "接收人", "标题", "状态", "聚合数", "重试", "失败原因"])
    for m in rows:
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["ts"])),
                    EVENT_TYPES.get(m["event_type"], {}).get("label", m["event_type"]),
                    m["level"], m["cname"] or "-", m["receiver"], m["title"],
                    m["status"], m["agg_count"], m["retries"], m["fail_reason"] or ""])
    log_event("notify", f"导出发送日志 CSV：{len(rows)} 条")
    return jsonify(ok=True, filename=f"notify_logs_{time.strftime('%Y%m%d_%H%M')}.csv",
                   count=len(rows), csv=buf.getvalue())


# ---------------------------------------------------------------- API：发送日志 / 设置 / 手工分发

@bp.get("/logs")
def logs():
    status = request.args.get("status", "")
    page = max(1, int(request.args.get("page", 1) or 1))
    size = 15
    cond, args = "1=1", []
    if status:
        cond, args = "m.status=?", [status]
    level = request.args.get("level", "")
    if level in ("HIGH", "MED", "LOW"):
        cond += " AND m.level=?"
        args.append(level)
    kw = (request.args.get("kw") or "").strip()
    if kw:
        cond += " AND (m.title LIKE ? OR m.body LIKE ? OR m.receiver LIKE ?)"
        args += [f"%{kw}%", f"%{kw}%", f"%{kw}%"]
    total = q(f"SELECT COUNT(*) n FROM notify_messages m WHERE {cond}", args, one=True)["n"]
    rows = q(f"""SELECT m.*, c.name cname FROM notify_messages m
                 LEFT JOIN notify_channels c ON c.id=m.channel_id
                 WHERE {cond} ORDER BY m.id DESC LIMIT ? OFFSET ?""", args + [size, (page - 1) * size])
    for r in rows:
        r["time"] = _fmt(r["ts"])
        r["sent_time"] = _fmt(r["sent_at"])
        r["event_label"] = EVENT_TYPES.get(r["event_type"], {}).get("label", r["event_type"])
        r["type_label"] = CHANNEL_TYPES.get(r["ctype"], r["ctype"])
    return jsonify(rows=rows, total=total, size=size)


@bp.post("/logs/<int:mid>/retry")
def log_retry(mid):
    m = q("SELECT * FROM notify_messages WHERE id=?", (mid,), one=True)
    if not m:
        return jsonify(ok=False, msg="消息不存在"), 404
    if m["status"] not in ("DEGRADED", "FAILED", "DELAYED", "QUEUED"):
        return jsonify(ok=False, msg=f"状态 {m['status']} 无需重试"), 400
    _fail_cache.pop(m["channel_id"], None)
    ok = _deliver(mid, force=True)
    st = q("SELECT status, fail_reason FROM notify_messages WHERE id=?", (mid,), one=True)
    log_event("notify", f"手工重试消息 #{mid} → {st['status']}")
    return jsonify(ok=ok, status=st["status"], msg=st["fail_reason"])


@bp.get("/settings")
def settings_get():
    return jsonify(dnd=get_setting("notify_dnd", DND_DEFAULT),
                   digest=get_setting("notify_digest", DIGEST_DEFAULT),
                   retry=get_setting("notify_retry", RETRY_DEFAULT),
                   escalate=get_setting("notify_escalate", ESCALATE_DEFAULT),
                   agg_window=int(get_setting("notify_agg_window", AGG_WINDOW_DEFAULT)))


@bp.post("/settings")
def settings_save():
    d = request.get_json(force=True) or {}
    dnd = d.get("dnd") or {}
    hhmm = re.compile(r"^\d{1,2}:\d{2}$")
    start, end = str(dnd.get("start", "22:00")), str(dnd.get("end", "08:00"))
    if not hhmm.match(start) or not hhmm.match(end):
        return jsonify(ok=False, msg="时间格式应为 HH:MM"), 400
    try:
        win = max(0, min(120, int(d.get("agg_window", AGG_WINDOW_DEFAULT))))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="聚合窗口必须是数字（分钟）"), 400
    dg = d.get("digest")
    if dg is not None:
        try:
            hour = max(0, min(23, int(dg.get("hour", 9))))
        except (TypeError, ValueError, AttributeError):
            return jsonify(ok=False, msg="摘要小时必须是 0-23 的数字"), 400
        set_setting("notify_digest", {"enabled": bool(dg.get("enabled")), "hour": hour})
    rt = d.get("retry")
    if rt is not None:
        try:
            set_setting("notify_retry", {"max": max(0, min(10, int(rt.get("max", 3)))),
                                         "backoff": max(0, min(3600, int(rt.get("backoff", 300))))})
        except (TypeError, ValueError, AttributeError):
            return jsonify(ok=False, msg="重试参数必须是数字"), 400
    es = d.get("escalate")
    if es is not None:
        try:
            set_setting("notify_escalate", {"enabled": bool(es.get("enabled")),
                                            "minutes": max(0, min(1440, int(es.get("minutes", 30))))})
        except (TypeError, ValueError, AttributeError):
            return jsonify(ok=False, msg="升级时限必须是数字（分钟）"), 400
    set_setting("notify_dnd", {"enabled": bool(dnd.get("enabled")), "start": start, "end": end})
    set_setting("notify_agg_window", win)
    log_event("notify", f"通知设置更新：免打扰 {'开' if dnd.get('enabled') else '关'} "
                        f"{start}-{end}，聚合窗口 {win} 分钟")
    return jsonify(ok=True)


@bp.get("/channels/health")
def channels_health():
    """渠道健康面板：启停状态、最近成功、近 1 小时降级数、退避剩余秒数。"""
    t = now()
    rows = []
    for c in q("SELECT * FROM notify_channels ORDER BY id"):
        last_sent = q("SELECT MAX(sent_at) v FROM notify_messages WHERE channel_id=? AND status='SENT'",
                      (c["id"],), one=True)["v"]
        recent_fail = q("SELECT COUNT(*) n FROM notify_messages WHERE channel_id=? AND status='DEGRADED' AND ts>?",
                        (c["id"], t - 3600), one=True)["n"]
        state = "disabled" if not c["enabled"] else ("degraded" if recent_fail else "ok")
        rows.append({"id": c["id"], "name": c["name"], "ctype": c["ctype"], "state": state,
                     "last_sent": _fmt(last_sent), "recent_fail": recent_fail,
                     "backoff_left": max(0, int(_fail_cache.get(c["id"], 0) + FAIL_BACKOFF - t))})
    return jsonify(rows=rows)


@bp.get("/messages/<int:mid>")
def message_detail(mid):
    """单条消息详情：完整正文/报文/失败原因 + 同聚合键的近期同类消息（追溯聚合来源）。"""
    m = q("""SELECT m.*, c.name cname FROM notify_messages m
             LEFT JOIN notify_channels c ON c.id=m.channel_id WHERE m.id=?""", (mid,), one=True)
    if not m:
        return jsonify(ok=False, msg="消息不存在"), 404
    m["time"] = _fmt(m["ts"])
    m["sent_time"] = _fmt(m["sent_at"])
    m["read_time"] = _fmt(m["read_at"])
    m["event_label"] = EVENT_TYPES.get(m["event_type"], {}).get("label", m["event_type"])
    m["type_label"] = CHANNEL_TYPES.get(m["ctype"], m["ctype"])
    related = []
    if m["dedup_key"]:
        related = q("""SELECT id, ts, title, status, agg_count FROM notify_messages
                       WHERE dedup_key=? AND id!=? ORDER BY id DESC LIMIT 10""",
                    (m["dedup_key"], mid))
        for r in related:
            r["time"] = _fmt(r["ts"])
    return jsonify(ok=True, row=m, related=related)


@bp.post("/simulate")
def simulate():
    """事件模拟台：手工构造一个业务事件走完整分发管道（联调渠道/模板/订阅时使用）。"""
    d = request.get_json(force=True) or {}
    et = d.get("event_type", "")
    if et not in EVENT_TYPES:
        return jsonify(ok=False, msg="事件类型无效"), 400
    v = d.get("vars")
    if isinstance(v, str):
        try:
            v = json.loads(v or "{}")
        except ValueError:
            return jsonify(ok=False, msg="vars 必须是合法 JSON 对象"), 400
    if not isinstance(v, dict):
        v = {}
    n = notify_emit(et, v)
    log_event("notify", f"模拟事件 {EVENT_TYPES[et]['label']} → 生成 {n} 条通知")
    return jsonify(ok=True, created=n)


@bp.post("/scan")
def scan_now():
    """手工触发一轮分发扫描（页面「立即扫描」按钮 / 测试用）。"""
    return jsonify(ok=True, **run_dispatch())


# ---------------------------------------------------------------- 演示数据

def seed_demo():
    if q("SELECT id FROM notify_channels LIMIT 1", one=True):
        return
    t = now()
    inbox_id = x("INSERT INTO notify_channels(ctype,name,config_json,enabled,created_at) VALUES(?,?,?,1,?)",
                 ("inbox", "站内信", "{}", t))
    wecom_id = x("INSERT INTO notify_channels(ctype,name,config_json,enabled,created_at) VALUES(?,?,?,1,?)",
                 ("wecom", "企业微信 · 运营群机器人",
                  json.dumps({"webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=请替换为真实KEY"},
                             ensure_ascii=False), t))
    x("INSERT INTO notify_channels(ctype,name,config_json,enabled,created_at) VALUES(?,?,?,0,?)",
      ("dingtalk", "钉钉 · 管理群机器人",
       json.dumps({"webhook": "https://oapi.dingtalk.com/robot/send?access_token=请替换", "secret": ""},
                  ensure_ascii=False), t))
    x("INSERT INTO notify_channels(ctype,name,config_json,enabled,created_at) VALUES(?,?,?,0,?)",
      ("email", "邮件 · 运营组",
       json.dumps({"host": "smtp.example.com", "port": 465, "ssl": True, "user": "erp@example.com",
                   "password": "", "to": "ops@example.com"}, ensure_ascii=False), t))
    for et in EVENT_TYPES:
        if et == "test":
            continue
        x("INSERT OR IGNORE INTO notify_subs(event_type,channel_id,receiver,enabled,created_at) VALUES(?,?,?,1,?)",
          (et, inbox_id, "admin", t))
    for et in ("alert_high", "loss_order"):  # 高危事件同步推运营群
        x("INSERT OR IGNORE INTO notify_subs(event_type,channel_id,receiver,enabled,created_at) VALUES(?,?,?,1,?)",
          (et, wecom_id, "all", t))
    for et, (tt, bt) in DEFAULT_TEMPLATES.items():
        x("INSERT OR IGNORE INTO notify_templates(event_type,title_tpl,body_tpl) VALUES(?,?,?)", (et, tt, bt))
    x("""INSERT OR IGNORE INTO notify_contacts(name,email,mobile,wecom_uid,note,created_at)
         VALUES('admin','ops@example.com','','','系统管理员（默认接收人）',?)""", (t,))
    set_setting("notify_dnd", dict(DND_DEFAULT))
    set_setting("notify_digest", dict(DIGEST_DEFAULT))
    set_setting("notify_retry", dict(RETRY_DEFAULT))
    set_setting("notify_escalate", dict(ESCALATE_DEFAULT))
    set_setting("notify_agg_window", AGG_WINDOW_DEFAULT)
    x("""INSERT INTO notify_messages(ts,event_type,level,channel_id,ctype,receiver,title,body,status,dedup_key,sent_at)
         VALUES(?,?,?,?,?,?,?,?,'SENT','',?)""",
      (t, "test", "LOW", inbox_id, "inbox", "admin", "【欢迎】通知中心已就绪",
       "订阅规则页可配置「事件 × 渠道 × 接收人」矩阵；渠道配置页可接入企业微信/钉钉/邮件；"
       "免打扰与聚合策略在渠道配置页底部设置。", t))
    log_event("notify", "通知中心演示数据初始化：4 渠道 / 默认订阅矩阵 / 消息模板")
