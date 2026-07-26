"""初始化演示数据：仓库、商品、店铺、供应商、默认规则。幂等：已有数据则跳过。"""
import json
from .db import q, x, log_event
from .vault import enc_config

PRODUCTS = [
    ("SKU-T001", "纯棉基础款T恤 白色", "服饰", 18.0, 49.9),
    ("SKU-T002", "重磅落肩卫衣 黑色", "服饰", 45.0, 129.0),
    ("SKU-H101", "陶瓷马克杯 350ml", "家居", 8.5, 29.9),
    ("SKU-H102", "香薰蜡烛 大豆蜡", "家居", 12.0, 39.9),
    ("SKU-D201", "无线蓝牙耳机 Pro", "数码", 68.0, 199.0),
    ("SKU-D202", "65W 氮化镓充电器", "数码", 32.0, 89.0),
    ("SKU-B301", "玻尿酸补水面膜 10片", "美妆", 15.0, 59.9),
    ("SKU-B302", "氨基酸洁面乳 120g", "美妆", 13.5, 49.9),
]
SHOPS = [
    ("TB01", "淘宝旗舰店", "淘宝/天猫", {"order_rate": 3, "commission_rate": 0.05}),
    ("JD01", "京东自营店", "京东", {"order_rate": 2, "commission_rate": 0.06}),
    ("PDD01", "拼多多官店", "拼多多", {"order_rate": 3, "commission_rate": 0.03}),
    ("DY01", "抖音小店", "抖音", {"order_rate": 2, "commission_rate": 0.05}),
    ("AMZ01", "Amazon US", "Amazon", {"order_rate": 1, "commission_rate": 0.15}),
]
RULES = [
    ("AUDIT", "默认审单规则", {"blacklist_buyers": ["黄牛党", "刷单王"], "max_amount": 2000,
                               "max_qty_per_item": 20, "min_address_len": 8}),
    ("ROUTING", "区域就近分仓", {"region_map": {"华东": "WH-SH", "华南": "WH-GZ", "华北": "WH-SH", "西南": "WH-GZ"}}),
    ("PURCHASE", "自动补货策略", {"velocity_window_min": 30, "cover_target_min": 120, "auto_po_limit_amount": 50000}),
    ("PRICING", "定价约束", {"min_margin_pct": 15, "max_change_pct": 10}),
]


def seed():
    if q("SELECT id FROM products LIMIT 1", one=True):
        return
    x("INSERT INTO warehouses(code,name,region,priority) VALUES('WH-SH','上海中心仓','华东',1)")
    x("INSERT INTO warehouses(code,name,region,priority) VALUES('WH-GZ','广州分仓','华南',2)")
    x("INSERT INTO suppliers(name,lead_time_min) VALUES('通用供应链（默认）', 2)")
    for sku, name, cat, cost, price in PRODUCTS:
        pid = x("INSERT INTO products(sku,name,category,cost,price,safety_stock) VALUES(?,?,?,?,?,60)",
                (sku, name, cat, cost, price))
        x("INSERT INTO stocks(product_id,warehouse_id,qty) VALUES(?,1,?)", (pid, 400))
        x("INSERT INTO stocks(product_id,warehouse_id,qty) VALUES(?,2,?)", (pid, 200))
    for code, name, platform, cfg in SHOPS:
        x("INSERT INTO shops(code,name,platform,adapter,config_json) VALUES(?,?,?,'mock',?)",
          (code, name, platform, enc_config(cfg)))
    for rtype, name, params in RULES:
        x("INSERT INTO rules(rtype,name,params_json) VALUES(?,?,?)", (rtype, name, json.dumps(params, ensure_ascii=False)))
    log_event("system", "演示数据初始化完成：2 仓 / 8 SKU / 5 店铺 / 4 组规则")
