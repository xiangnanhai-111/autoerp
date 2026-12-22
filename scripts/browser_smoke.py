"""Run business UI smoke tests against a temporary, seeded database.

Requires Flask dependencies and playwright. Set ERP_BROWSER_EXE to use a
locally installed Chrome or Edge executable.
"""
import os
import pathlib
import sys
import tempfile
import threading


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def main():
    with tempfile.TemporaryDirectory(prefix="erp-ui-", ignore_cleanup_errors=True) as temp:
        os.environ["ERP_DB"] = str(pathlib.Path(temp) / "ui.db")
        os.environ["ERP_NO_SCHED"] = "1"
        os.environ["ERP_ADMIN_PASS"] = "ui-test-password"
        from app import create_app
        from playwright.sync_api import sync_playwright
        from werkzeug.serving import make_server

        app = create_app(start_scheduler=False)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        failures = []
        try:
            with sync_playwright() as playwright:
                options = {"headless": True}
                if os.environ.get("ERP_BROWSER_EXE"):
                    options["executable_path"] = os.environ["ERP_BROWSER_EXE"]
                browser = playwright.chromium.launch(**options)
                page = browser.new_page()
                page.set_default_timeout(20000)
                page.on("pageerror", lambda error: failures.append(f"JS: {error}"))
                page.on("response", lambda response: failures.append(
                    f"HTTP {response.status}: {response.url}") if response.status >= 500 else None)
                page.on("dialog", lambda dialog: dialog.accept(
                    "ui-test-password-2") if dialog.type == "prompt" else dialog.accept())
                page.goto(f"http://127.0.0.1:{server.server_port}/")
                page.locator("#lg-pass").fill("ui-test-password")
                page.locator(".btn-login").click()
                page.locator("#app").wait_for(state="visible")
                page.wait_for_function("() => currentPage === 'dash'")
                keys = page.locator("#nav a").evaluate_all(
                    "links => links.map(a => a.dataset.p)")

                def open_nav(key):
                    link = page.locator(f'#nav a[data-p="{key}"]')
                    if not link.is_visible():
                        link.locator("xpath=ancestor::section").locator("button").click()
                    link.click()

                for key in keys:
                    try:
                        open_nav(key)
                        page.wait_for_function("key => currentPage === key", arg=key)
                        content = page.locator("#main").inner_text().strip()
                        if not content or "页面加载失败" in content:
                            raise AssertionError("page load failed")
                        print(f"PAGE PASS {key}", flush=True)
                    except Exception as error:
                        failures.append(f"PAGE {key}: {error}")
                open_nav("ai")
                page.get_by_role("button", name="自动化任务").click()
                page.wait_for_function("() => currentPage === 'aiagent'")
                open_nav("orders")
                page.locator("#main .tabs button").nth(1).click()
                page.wait_for_function("() => state.tab === 'EXCEPTION'")
                open_nav("products")
                page.locator("#pd-kw").fill("SKU-T001")
                page.locator('#main button').get_by_text("搜索", exact=True).click()
                page.wait_for_function("() => state.pKw === 'SKU-T001'")
                print("FORM PASS orders filter and product search", flush=True)
                open_nav("listing_publish")
                page.locator("#ali-offer").fill("123456789")
                page.get_by_role("button", name="预览转换").click()
                page.locator("#ali-preview b").wait_for(state="visible")
                print("FORM PASS 1688 mock preview", flush=True)
                open_nav("workbench")
                for label in ("关联单据", "采购匹配", "采购计划", "商品资料"):
                    page.get_by_role("button", name=label, exact=True).click()
                    page.wait_for_function("label => document.querySelector('#main .tabs button.on')?.textContent.trim() === label", arg=label)
                page.locator("#wb-product-select").select_option(index=1)
                page.locator("#wb-title").fill("Browser test title")
                page.get_by_role("button", name="保存新版本").click()
                page.get_by_text("Browser test title", exact=True).wait_for(state="visible")
                print("FORM PASS workbench tabs and product content version", flush=True)
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
        for failure in failures:
            print(failure, flush=True)
        print(f"Pages: {len(keys)}, failures: {len(failures)}", flush=True)
        return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
