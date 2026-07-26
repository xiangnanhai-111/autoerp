"""通道 C：文件摆渡适配器（零门槛接入的兜底通道，永不失效）。

把「发 HTTP 请求」换成「读文件」：ferry 模块把用户上传的平台后台导出文件
（订单 / 结算 / 取消）暂存进 ferry_files 表，本适配器按 PlatformAdapter 五方法
契约消费它们，业务层零改动、完整复用 ordersvc 流水线与幂等保障。

- fetch_new_orders     消费 kind=orders 的待处理文件，按列名映射解析成标准订单
- fetch_cancellations  消费 kind=cancel 的待处理文件（一列平台单号）
- fetch_settlement     消费 kind=settlement 的待处理文件，生成账单勾对输入
- notify_shipment      写入 ferry_outbox 出箱队列，由导出端点渲染成平台批量发货模板
- push_inventory       文件通道无法主动推送：返回提示，由导出端点提供库存表下载

列名映射存 settings 表（key = ferry.mapping.<platform>），内置 ozon / amazon /
tiktok / generic 四套预设，新平台只需加一行配置，不用改代码。
"""
import csv
import io
from .base import PlatformAdapter
from ..db import q, x, now, get_setting
from ..vault import dec_config

# ---------------- 内置列名映射预设（可被 settings: ferry.mapping.<key> 覆盖） ----------------
# 逻辑字段 -> 各平台导出文件可能出现的表头别名（大小写不敏感，命中即用）
DEFAULT_MAPPINGS = {
    "ozon": {
        "platform_no": ["Номер отправления", "Номер заказа", "posting_number", "order_number", "订单号"],
        "buyer": ["Покупатель", "Имя покупателя", "buyer", "customer"],
        "receiver": ["Получатель", "recipient"],
        "address": ["Адрес доставки", "address", "delivery_address"],
        "sku": ["Артикул", "offer_id", "sku", "артикул продавца"],
        "qty": ["Количество", "quantity", "qty"],
        "price": ["Ваша цена", "Цена", "price", "unit_price"],
        "amount": ["Сумма отправления", "Сумма", "total", "order_amount"],
    },
    "amazon": {
        "platform_no": ["order-id", "amazon-order-id", "订单编号"],
        "buyer": ["buyer-name", "buyer-username"],
        "receiver": ["recipient-name", "ship-to-name"],
        "address": ["ship-address-1", "ship-address", "shipping-address"],
        "sku": ["sku", "seller-sku"],
        "qty": ["quantity-purchased", "quantity", "qty"],
        "price": ["item-price", "unit-price", "price"],
        "amount": ["order-total", "total"],
    },
    "tiktok": {
        "platform_no": ["Order ID", "order_id", "订单号"],
        "buyer": ["Buyer Username", "buyer", "用户名"],
        "receiver": ["Recipient", "Consignee", "收件人"],
        "address": ["Detail Address", "Address", "详细地址"],
        "sku": ["Seller SKU", "SKU ID", "sku"],
        "qty": ["Quantity", "qty", "数量"],
        "price": ["SKU Unit Original Price", "Unit Price", "price", "单价"],
        "amount": ["Order Amount", "Total", "订单金额"],
    },
    "generic": {
        "platform_no": ["platform_no", "订单号", "单号", "order_no"],
        "buyer": ["buyer", "买家"],
        "receiver": ["receiver", "收件人"],
        "address": ["address", "地址", "收货地址"],
        "sku": ["sku", "SKU", "商品编码"],
        "qty": ["qty", "数量", "quantity"],
        "price": ["price", "单价"],
        "amount": ["amount", "金额", "总额"],
    },
}

# 结算文件的逻辑字段（各平台账单结构差异大，统一到勾对所需最小集）
SETTLE_FIELDS = {
    "platform_no": ["platform_no", "订单号", "Номер отправления", "order-id", "Order ID", "order_id"],
    "amount": ["amount", "金额", "Сумма", "order-total", "Order Amount", "结算金额"],
    "commission": ["commission", "佣金", "Комиссия", "commission-fee", "Commission", "平台佣金"],
    "fee": ["fee", "其他费用", "Сервисный сбор", "other-fee", "Fee", "手续费"],
}

# 平台批量发货回传模板（导出发货单用：表头 + 逻辑字段序）
SHIPMENT_TEMPLATES = {
    "ozon": (["Номер отправления", "Трек-номер", "Служба доставки"],
             ["platform_no", "waybill", "carrier"]),
    "amazon": (["order-id", "carrier-code", "tracking-number", "ship-date"],
               ["platform_no", "carrier", "waybill", "ship_date"]),
    "tiktok": (["Order ID", "Tracking ID", "Shipping Provider"],
               ["platform_no", "waybill", "carrier"]),
    "generic": (["订单号", "运单号", "承运商"], ["platform_no", "waybill", "carrier"]),
}


def ferry_platform(shop):
    """店铺归属的映射预设 key：config_json.ferry_platform 优先，否则按 adapter/platform 猜。"""
    try:
        cfg = dec_config(shop.get("config_json"))
    except ValueError:
        cfg = {}
    key = (cfg.get("ferry_platform") or "").lower()
    if key:
        return key
    guess = (shop.get("platform") or "").lower()
    for k in DEFAULT_MAPPINGS:
        if k in guess:
            return k
    return "generic"


def get_mapping(platform):
    saved = get_setting(f"ferry.mapping.{platform}")
    if isinstance(saved, dict) and saved:
        return saved
    return DEFAULT_MAPPINGS.get(platform, DEFAULT_MAPPINGS["generic"])


def _resolve(fieldnames, aliases):
    """在 CSV 表头中找出第一个命中的别名（大小写/空白不敏感），返回原始表头名。"""
    norm = {(f or "").strip().lower(): f for f in fieldnames or []}
    for a in aliases:
        hit = norm.get(a.strip().lower())
        if hit is not None:
            return hit
    return None


def parse_orders(text, mapping):
    """CSV 文本 → (订单列表, 逐行错误列表)。同单号多行自动合并为多商品行订单。"""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    cols = {f: _resolve(reader.fieldnames, aliases) for f, aliases in mapping.items()}
    missing = [f for f in ("platform_no", "sku", "qty") if not cols.get(f)]
    if missing:
        return [], [{"line": 1, "ok": False,
                     "msg": f"表头缺少必要列：{','.join(missing)}（可在列名映射中补别名）"}]
    orders, errors = {}, []
    for i, row in enumerate(reader, 2):
        pno = (row.get(cols["platform_no"]) or "").strip()
        sku = (row.get(cols["sku"]) or "").strip()
        if not pno:
            errors.append({"line": i, "ok": False, "msg": "订单号为空"})
            continue
        try:
            qty = int(float(row.get(cols["qty"]) or 1))
            price = float(row.get(cols["price"]) or 0) if cols.get("price") else 0.0
        except (TypeError, ValueError):
            errors.append({"line": i, "ok": False, "platform_no": pno, "msg": "数量/单价不是数字"})
            continue
        if qty <= 0:
            errors.append({"line": i, "ok": False, "platform_no": pno, "msg": f"数量非法：{qty}"})
            continue
        if not q("SELECT id FROM products WHERE sku=?", (sku,), one=True):
            errors.append({"line": i, "ok": False, "platform_no": pno,
                           "msg": f"SKU {sku} 未在商品中心登记，先导入商品资料"})
            continue
        o = orders.setdefault(pno, {
            "platform_no": pno,
            "buyer": (row.get(cols["buyer"]) or "").strip() if cols.get("buyer") else "",
            "receiver": (row.get(cols["receiver"]) or "").strip() if cols.get("receiver") else "",
            "address": (row.get(cols["address"]) or "").strip() if cols.get("address") else "",
            "region": "跨境", "paid_at": now(), "amount": 0.0, "items": [],
            "_amount_col": 0.0,
        })
        o["items"].append({"sku": sku, "qty": qty, "price": price})
        o["amount"] = round(o["amount"] + price * qty, 2)
        if cols.get("amount"):
            try:
                o["_amount_col"] = float(row.get(cols["amount"]) or 0)
            except (TypeError, ValueError):
                pass
        if not o["receiver"]:
            o["receiver"] = o["buyer"]
        if not o["buyer"]:
            o["buyer"] = o["receiver"] or "文件导入买家"
    out = []
    for o in orders.values():
        if o["_amount_col"]:  # 平台给了订单总额列则以平台为准（含运费/优惠）
            o["amount"] = round(o["_amount_col"], 2)
        o.pop("_amount_col")
        if not o["address"]:
            o["address"] = "文件导入·地址见平台后台"
        out.append(o)
    return out, errors


def parse_cancellations(text):
    """取消文件：取第一列非空值为平台单号（带不带表头都行）。"""
    out = []
    for i, line in enumerate(io.StringIO(text.lstrip("﻿"))):
        v = line.split(",")[0].strip().strip('"')
        if not v or (i == 0 and not any(ch.isdigit() for ch in v)):
            continue  # 跳过表头行（无数字的首行视为表头）
        out.append(v)
    return out


def parse_settlement(text):
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    cols = {f: _resolve(reader.fieldnames, aliases) for f, aliases in SETTLE_FIELDS.items()}
    if not cols.get("platform_no") or not cols.get("amount"):
        return []
    lines = []
    for row in reader:
        pno = (row.get(cols["platform_no"]) or "").strip()
        if not pno:
            continue
        try:
            lines.append({
                "platform_no": pno,
                "amount": round(float(row.get(cols["amount"]) or 0), 2),
                "commission": round(float(row.get(cols["commission"]) or 0), 2) if cols.get("commission") else 0.0,
                "fee": round(float(row.get(cols["fee"]) or 0), 2) if cols.get("fee") else 0.0,
            })
        except (TypeError, ValueError):
            continue
    return lines


class CsvFileAdapter(PlatformAdapter):
    platform = "csv"

    def _consume(self, kind, parser):
        """消费本店该类型的全部待处理文件；单个文件解析失败标 FAILED 不影响其他文件。"""
        out = []
        for f in q("SELECT * FROM ferry_files WHERE shop_id=? AND kind=? AND status='PENDING' "
                   "ORDER BY id", (self.shop["id"], kind)):
            try:
                rows = parser(f["content"])
                # 原子认领：并发两个线程消费同一文件时只有一个成功
                from ..db import xr
                if xr("UPDATE ferry_files SET status='CONSUMED', consumed_at=?, rows_ok=? "
                      "WHERE id=? AND status='PENDING'", (now(), len(rows), f["id"])) == 1:
                    out.extend(rows)
            except Exception as e:
                x("UPDATE ferry_files SET status='FAILED', note=? WHERE id=?",
                  (str(e)[:200], f["id"]))
        return out

    def fetch_new_orders(self):
        mapping = get_mapping(ferry_platform(self.shop))
        return self._consume("orders", lambda text: parse_orders(text, mapping)[0])

    def fetch_cancellations(self):
        return self._consume("cancel", parse_cancellations)

    def fetch_settlement(self, order_rows):
        lines = self._consume("settlement", parse_settlement)
        wanted = {o["platform_no"] for o in order_rows}
        lines = [l for l in lines if l["platform_no"] in wanted]
        if not lines:
            raise NotImplementedError("文件通道：暂无结算文件，上传后自动勾对")
        import time as _t
        return {"period": _t.strftime("%Y-%m-%d %H:%M"), "lines": lines, "ad_fee": 0}

    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        """写入出箱队列：由 /api/ferry/export/shipments.csv 渲染成平台批量发货模板。"""
        x("INSERT INTO ferry_outbox(shop_id,platform_no,waybill,carrier,created_at) "
          "VALUES(?,?,?,?,?)", (self.shop["id"], platform_no, waybill, carrier, now()))
        return {"ok": True, "queued": True}

    def push_inventory(self, sku_qty_map):
        return {"ok": True, "queued": False,
                "note": "文件通道：请在文件摆渡页导出库存表并上传到平台后台"}
