"""Свежие скриншоты для подробной PPTX-презентации по всем ролям."""
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8095"
OUT = Path(__file__).resolve().parents[1] / "docs" / "presentation" / "pptx_screens"
OUT.mkdir(parents=True, exist_ok=True)
VIEWPORT = {"width": 1440, "height": 900}


def hide_toasts(page):
    page.add_style_tag(content="#ss-toast-stack{display:none!important}")


def shot(page, name: str, full_page: bool = False):
    hide_toasts(page)
    path = OUT / f"{name}.png"
    page.screenshot(path=str(path), full_page=full_page)
    print("OK", path.name)


def login(page, email: str, password: str):
    page.goto(f"{BASE}/logout", wait_until="domcontentloaded")
    page.goto(f"{BASE}/login", wait_until="networkidle")
    page.locator("#form-personal input[name=email]").fill(email)
    page.locator("#form-personal input[name=password]").fill(password)
    page.locator("#form-personal button[type=submit]").click()
    page.wait_for_load_state("networkidle")


def safe_goto(page, path: str):
    page.goto(BASE + path, wait_until="networkidle")
    page.wait_for_timeout(400)
    if "view=gantt" in path:
        today = page.get_by_role("button", name="Сегодня")
        if today.count():
            today.first.click()
            page.wait_for_timeout(700)
    hide_toasts(page)


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport=VIEWPORT, locale="ru-RU")
        page = context.new_page()

        # --- Общий вход ---
        page.goto(f"{BASE}/login", wait_until="networkidle")
        shot(page, "01-login")

        # --- Заказчик ---
        login(page, "kozlov@brestenergo.by", "customer123")
        for url, name in [
            ("/cabinet/", "10-customer-cabinet"),
            ("/cabinet/plugins", "11-customer-plugins"),
            ("/cabinet/tutorials", "12-customer-kb"),
            ("/cabinet/videos", "13-customer-videos"),
            ("/tickets/", "14-customer-tickets"),
            ("/tickets/new", "15-customer-ticket-new"),
        ]:
            safe_goto(page, url)
            shot(page, name)

        # --- Администратор ---
        login(page, "admin@belnipi.by", "admin123")
        for url, name in [
            ("/admin/", "20-admin-dashboard"),
            ("/admin/contracts", "21-admin-contracts"),
            ("/admin/routing", "22-admin-routing"),
            ("/admin/users", "23-admin-users"),
            ("/admin/plugins", "24-admin-plugins"),
            ("/admin/audit", "25-admin-audit"),
            ("/tickets/?view=kanban", "26-admin-tickets-kanban"),
            ("/tickets/staff?view=kanban", "27-admin-my-tickets-kanban"),
            ("/tickets/1", "28-admin-ticket-detail"),
            ("/projects/arm?view=gantt", "29-admin-gantt"),
            ("/projects/arm?view=kanban", "30-admin-projects-kanban"),
            ("/cabinet/tutorials", "31-admin-kb"),
        ]:
            safe_goto(page, url)
            shot(page, name)
        # уведомления
        try:
            page.locator("#ss-notify-btn-ticket, button[aria-label='Уведомления по заявкам']").first.click(timeout=2000)
            page.wait_for_timeout(500)
            shot(page, "32-admin-notifications")
        except Exception as e:
            print("skip notifications:", e)

        # --- Аудитор ---
        login(page, "auditor@belnipi.by", "auditor123")
        for url, name in [
            ("/tickets/staff?view=list", "40-auditor-queue"),
            ("/tickets/staff?view=kanban", "41-auditor-kanban"),
            ("/tickets/?view=kanban", "42-auditor-all-tickets"),
            ("/tickets/1", "43-auditor-ticket-detail"),
            ("/projects/arm?view=gantt", "44-auditor-gantt"),
            ("/projects/arm?view=kanban", "45-auditor-projects-kanban"),
        ]:
            safe_goto(page, url)
            shot(page, name)

        # --- Исполнитель ---
        login(page, "executor@belnipi.by", "executor123")
        for url, name in [
            ("/tickets/staff?view=list", "50-executor-queue"),
            ("/tickets/staff?view=kanban", "51-executor-kanban"),
            ("/projects/arm?view=kanban", "52-executor-projects-kanban"),
            ("/projects/arm?view=calendar", "53-executor-calendar"),
            ("/cabinet/tutorials", "54-executor-kb"),
        ]:
            safe_goto(page, url)
            shot(page, name)

        # Открыть первую доступную заявку исполнителя, если есть
        safe_goto(page, "/tickets/staff?view=list")
        link = page.locator("a[href*='/tickets/']").filter(has_text="Т-").first
        if link.count():
            href = link.get_attribute("href")
            if href:
                safe_goto(page, href if href.startswith("/") else "/tickets/staff")
                if href.startswith("/"):
                    safe_goto(page, href)
                    shot(page, "55-executor-ticket-detail")

        browser.close()
        print("Done →", OUT)


if __name__ == "__main__":
    main()
