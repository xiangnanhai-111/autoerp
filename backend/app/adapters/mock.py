"""模拟平台适配器：无真实店铺时跑通全链路。
生成随机订单（含异常样本）、结算账单（含差异样本）、竞品价格行情。
"""
import random, time, json
from .base import PlatformAdapter
from ..db import q, now
from ..vault import dec_config

FIRST = "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗"
LAST = "伟芳娜敏静磊军洋勇艳杰娟涛明超秀兰霞平刚桂英"
REGIONS = {
    "华东": ["上海市浦东新区张江路{}号", "浙江省杭州市西湖区文一西路{}号", "江苏省南京市鼓楼区中山北路{}号"],
    "华南": ["广东省广州市天河区体育东路{}号", "广东省深圳市南山区科技园{}栋", "福建省厦门市思明区湖滨南路{}号"],
    "华北": ["北京市朝阳区建国路{}号院", "天津市和平区南京路{}号", "河北省石家庄市长安区中山东路{}号"],
    "西南": ["四川省成都市高新区天府大道{}号", "重庆市渝北区龙溪街道{}号"],
}
BLACKLIST = ["黄牛党", "刷单王"]  # 与默认审单规则联动的异常样本
_competitor = {}  # sku -> 竞品价随机游走


def competitor_price(sku, base):
    p = _competitor.get(sku, base * random.uniform(0.92, 1.08))
    p = max(base * 0.7, min(base * 1.3, p * random.uniform(0.97, 1.03)))
    _competitor[sku] = p
    return round(p, 2)


class MockAdapter(PlatformAdapter):
    platform = "mock"

    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    def fetch_new_orders(self):
        cfg = self._cfg()
        rate = cfg.get("order_rate", 2)  # 每次抓单平均生成单数
        n = max(0, int(random.gauss(rate, 1)))
        # 只对"平台上有货"的商品生成订单（库存同步后的真实行为）
        prods = q("""SELECT p.sku, p.price, COALESCE(SUM(s.qty-s.locked),0) avail
                     FROM products p LEFT JOIN stocks s ON s.product_id=p.id
                     GROUP BY p.id HAVING avail >= 3""")
        if not prods:
            return []
        out = []
        for _ in range(n):
            name = random.choice(FIRST) + random.choice(LAST)
            region = random.choice(list(REGIONS))
            addr = random.choice(REGIONS[region]).format(random.randint(1, 999))
            roll = random.random()
            if roll < 0.04:
                name = random.choice(BLACKLIST)          # 黑名单买家
            elif roll < 0.07:
                addr = "详见备注"                          # 地址异常
            items, amount = [], 0.0
            for _ in range(random.choice([1, 1, 1, 2, 2, 3])):
                p = random.choice(prods)
                qty = random.choices([1, 2, 3, 30], weights=[70, 20, 8, 2])[0]  # 少量大单触发审单
                qty = min(qty, max(1, p["avail"]))  # 不超过平台可售量（30件疑似批发单样本仅在有货时出现）
                items.append({"sku": p["sku"], "qty": qty, "price": p["price"]})
                amount += p["price"] * qty
            out.append({
                "platform_no": f"{self.shop['code']}-{int(time.time()*1000)}-{random.randint(100,999)}",
                "buyer": name, "receiver": name, "address": addr, "region": region,
                "paid_at": now(), "amount": round(amount, 2), "items": items,
            })
        return out

    def push_inventory(self, sku_qty_map):
        return {"ok": True, "count": len(sku_qty_map)}

    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        return {"ok": True}

    def fetch_cancellations(self):
        rows = q("SELECT platform_no FROM orders WHERE shop_id=? AND status IN ('NEW','AUDITED') "
                 "ORDER BY RANDOM() LIMIT 1", (self.shop["id"],))
        return [r["platform_no"] for r in rows] if random.random() < 0.06 else []

    def fetch_settlement(self, order_rows):
        cfg = self._cfg()
        cr = cfg.get("commission_rate", 0.05)
        lines = []
        for o in order_rows:
            amt, comm = o["amount"], round(o["amount"] * cr, 2)
            fee = round(random.uniform(0.5, 2.0), 2)
            if random.random() < 0.05:      # 5% 差异样本：平台多扣费
                comm = round(comm + random.uniform(1, 8), 2)
            lines.append({"platform_no": o["platform_no"], "amount": amt, "commission": comm, "fee": fee})
        return {"period": time.strftime("%Y-%m-%d %H:%M"), "lines": lines,
                "ad_fee": round(random.uniform(20, 120), 2) if lines else 0}
