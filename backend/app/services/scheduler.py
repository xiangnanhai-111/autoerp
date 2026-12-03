"""自动化调度器：后台线程循环驱动各自动化任务，可暂停/恢复（设置页控制）。"""
import threading, time, traceback
from ..db import get_setting, set_setting, log_event

JOBS = []        # (name, interval_sec, fn)
EXTRA_JOBS = []  # 插件模块注册的任务
_started = False


def register_jobs():
    from . import orders, inventory, purchasing, finance, ai
    JOBS.clear()
    JOBS.extend([
        ("抓单", 8, orders.pull_orders),
        ("履约流水线", 5, orders.run_pipeline),
        ("库存渠道同步", 12, inventory.sync_channels),
        ("采购补货检查", 20, purchasing.check_reorder),
        ("采购到货入库", 10, purchasing.receive_due),
        ("财务对账", 25, finance.pull_and_reconcile),
        ("定价扫描", 30, ai.pricing_scan),
        ("经营哨兵", 15, ai.sentinel),
        ("历史数据保洁", 300, housekeeping),
    ])
    JOBS.extend(EXTRA_JOBS)


def housekeeping():
    """长跑稳定性：核心大表滚动清理（保留近期明细，防止无限增长；生产可改为归档）。"""
    from ..db import x
    x("DELETE FROM stock_logs WHERE id NOT IN (SELECT id FROM stock_logs ORDER BY id DESC LIMIT 50000)")
    x("DELETE FROM alerts WHERE status='ACKED' AND id NOT IN "
      "(SELECT id FROM alerts WHERE status='ACKED' ORDER BY id DESC LIMIT 1000)")
    x("DELETE FROM price_suggestions WHERE status!='PENDING' AND id NOT IN "
      "(SELECT id FROM price_suggestions WHERE status!='PENDING' ORDER BY id DESC LIMIT 1000)")


def _loop(name, interval, fn):
    while True:
        try:
            if get_setting("automation_paused", False):
                time.sleep(2)
                continue
            fn()
        except Exception:
            log_event("error", f"任务[{name}]异常：{traceback.format_exc(limit=1)}")
        time.sleep(interval)


def start():
    global _started
    if _started:
        return
    _started = True
    register_jobs()
    for name, interval, fn in JOBS:
        threading.Thread(target=_loop, args=(name, interval, fn), daemon=True).start()
    # 记账失败不能连带任务线程不启动：线程已经起来了，这里只是写一条启动日志
    try:
        log_event("system", f"自动化调度器启动（{len(JOBS)} 个任务）")
    except Exception:
        traceback.print_exc(limit=1)


def pause(flag=True):
    set_setting("automation_paused", bool(flag))
    log_event("system", "自动化已暂停" if flag else "自动化已恢复")
