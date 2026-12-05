"""Run against tests/ui_fixture.py. Requires Playwright and system Chromium."""

import argparse
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

SCREENS = {
    "overview": "Обзор",
    "payments": "Платежи",
    "economics": "Экономика AI",
    "journal": "Журнал",
    "benchmark": "Бенчмарк",
    "integrations": "Интеграции",
}


def exercise(base, output, *, demo=False):
    if urlparse(base).hostname not in ("127.0.0.1", "localhost"):
        raise ValueError("Требуется локальная фикстура")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium")
        page = browser.new_page(
            viewport={"width": 1440, "height": 960},
            locale="ru-RU",
            device_scale_factor=1,
        )
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        if demo:
            page.on(
                "request",
                lambda r: (
                    errors.append("Внешний запрос в демо")
                    if urlparse(r.url).hostname not in ("127.0.0.1", "localhost")
                    else None
                ),
            )
        page.goto(base)
        expect(page.locator(".mode")).to_have_text(
            "Демо · синтетические данные" if demo else "Синтетическая фикстура"
        )
        print("Chromium", browser.version, flush=True)
        nav = page.get_by_role("navigation", name="Основная навигация")

        def visit(label):
            nav.get_by_role("link", name=label, exact=True).click()
            expect(nav.locator("[aria-current=page]")).to_have_text(label)
            expect(page.locator("main h1")).to_be_visible()

        for days in (7, 30, 14):
            page.locator("select[name=days]").select_option(str(days))
            page.get_by_role("button", name="Показать").click()
            line = page.locator(".chart polyline")
            assert line.evaluate(
                "(e) => [e.points.numberOfItems, e.getBBox().width, e.getBBox().height]"
            ) == [days, 690, 105]
        more = page.locator("details").filter(has=page.locator(".transaction"))
        expect(page.locator(".transaction:visible")).to_have_count(4)
        more.locator("summary").click()
        expect(more.locator(".transaction").first).to_be_visible()
        more.locator("summary").click()
        # Refresh the local provider fixture before capturing its independent balance.
        visit(SCREENS["economics"])
        page.get_by_role("button", name="Обновить баланс и каталог").click()
        expect(page.locator("#notice")).to_have_text("Баланс и каталог обновлены")
        expect(page.locator(".balances section").nth(1)).to_contain_text("3 000")
        visit(SCREENS["integrations"])
        page.get_by_role("button", name="Проверить подключения").click()
        expect(page.locator("#status-router-rest")).to_contain_text(
            "Проверено на фикстуре"
        )
        expect(page.locator("#status-yoo-rest")).to_have_text("Ключ отсутствует")

        for theme in ("light", "dark"):
            if theme == "dark":
                page.locator("#theme").click()
            for code, label in SCREENS.items():
                visit(label)
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                page.evaluate("window.scrollTo(0,0)")
                if output:
                    page.screenshot(
                        path=output / f"{code}-{theme}.png", animations="disabled"
                    )
        for w, h in ((1366, 768), (1920, 1080), (1024, 768), (1440, 960)):
            page.set_viewport_size({"width": w, "height": h})
            for label in SCREENS.values():
                visit(label)
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= innerWidth"
                ), (w, label)
                assert page.evaluate("""() => [...document.querySelectorAll('.rail a,.page-action a,.page-action button')].every(e=>{
                    const r=e.getBoundingClientRect();return r.left>=0 && r.right<=innerWidth+1;})"""), (
                    w,
                    label,
                )
                covered = page.evaluate("""() => [...document.querySelectorAll('button:not(:disabled), select, input, textarea, a[href], summary')]
                  .filter(e=>e.checkVisibility({contentVisibilityAuto:true,visibilityProperty:true}) && !e.closest('.skip'))
                  .filter(e=>!e.closest('details:not([open])') || e.matches('summary') && e.parentElement===e.closest('details:not([open])'))
                  .filter(e=>{ const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
                    if(x<0 || y<0 || x>=innerWidth || y>=innerHeight) return false;
                    const top=document.elementFromPoint(x,y); return !e.contains(top) && !top?.closest('label')?.contains(e);
                  }).map(e=>e.id || e.textContent.trim().slice(0,40))""")
                assert not covered, (w, label, covered)
        visit("Платежи")
        page.locator(".filters summary").click()
        expect(page.get_by_role("button", name="Применить")).to_be_visible()
        page.get_by_role("button", name="Применить").click()
        page.locator("aside a[href^='/payments?order=']").click()
        # Open the investigation before refreshing the payment, which would itself credit the fixture.
        page.get_by_role("link", name="Открыть расследование #1").click()
        page.locator("aside details summary").first.click()
        expect(page.locator("aside details[open]")).to_be_visible()
        page.get_by_role("button", name="Подтвердить", exact=True).click()
        page.get_by_role("button", name="Исполнить и проверить").click()
        expect(page.locator("aside")).to_contain_text(
            "Повторная сверка подтвердила исправление"
        )
        expect(page.get_by_role("button", name="Исполнить и проверить")).to_have_count(
            0
        )
        page.locator("aside a[href^='/payments?order=']").click()
        expect(page.locator("aside")).to_contain_text("Начисление · 500,00 ₽")
        page.get_by_role("button", name="Проверить статус и чек").click()
        expect(page.locator("#feedback")).to_contain_text("verified")
        expect(page.locator("aside")).to_contain_text("Оплата ·")
        page.locator("#order-form input[name=customer]").fill("C-TEST")
        page.locator("#order-form input[name=rubles]").fill("7,50")
        page.get_by_role("button", name="Создать заказ", exact=True).click()
        expect(page.locator("#checkout")).to_be_visible()
        page.locator("#checkout input[name=email]").fill("fixture@example.invalid")
        page.locator("#checkout input[name=confirmed]").check()
        page.get_by_role("button", name="Получить ссылку", exact=True).click()
        expect(page.locator("#checkout")).to_have_count(0)
        if demo:
            expect(page.get_by_role("link", name="Платёжная ссылка")).to_have_count(0)
            page.get_by_role("button", name="Проверить статус и чек").click()
            expect(page.locator("#feedback")).to_contain_text("verified")
            expect(page.locator("aside")).to_contain_text("Начисление · 7,50 ₽")
        else:
            expect(page.get_by_role("link", name="Платёжная ссылка")).to_be_visible()
        visit("Журнал")
        expect(page.locator(".trace-row")).not_to_have_count(0)
        expect(page.locator(".journal-grid")).to_contain_text("Исполнено")

        visit("Экономика AI")
        expect(page.locator("#calls")).to_contain_text("openai/gpt-4o-mini")
        for cust in ("C-041", "C-042"):
            page.locator("select[name=customer]").select_option(cust)
            page.get_by_role("button", name="Открыть", exact=True).click()
            expect(page.locator("main")).to_have_attribute("data-customer", cust)
            new_key = page.locator("#create").get_attribute("data-key")
            page.locator("#create textarea").fill(
                "Синтетический запрос о возврате: refund"
            )
            page.locator("#create [name=markup]").fill("12")
            page.get_by_role("button", name="Создать задачу", exact=True).click()
            expect(page.locator("main")).to_have_attribute("data-task", new_key)
            page.get_by_role("button", name="Оценить", exact=True).click()
            expect(page.locator(".task-panel .status")).to_have_text(
                "Нужно пополнение" if cust == "C-042" else "Оценена"
            )
            expect(page.locator(".task-panel")).to_contain_text("наценка 12%")
            if cust == "C-042":
                expect(page.locator(".task-panel")).to_contain_text("Нужно пополнение")
                expect(
                    page.get_by_role("button", name="Выполнить в пределах лимита")
                ).to_have_count(0)
                page.get_by_role("button", name="Подготовить предложение").click()
                expect(page.locator("#funding .authorize")).to_be_visible()
            elif demo:
                page.once("dialog", lambda dialog: dialog.accept())
                page.get_by_role("button", name="Выполнить в пределах лимита").click()
                expect(page.locator(".task-panel .status")).to_have_text("Выполнено")
                visit("Журнал")
                expect(page.locator('a[href*="' + new_key + '"]')).to_have_count(1)
                visit("Экономика AI")
        visit("Бенчмарк")
        page.get_by_label("Premium", exact=True).uncheck()
        page.reload()
        expect(page.locator("#strategy-count")).to_have_text("4")
        expect(page.get_by_role("button", name="Запустить серию")).to_be_disabled()
        page.keyboard.press("Control+Home")
        page.locator(".skip").focus()
        page.keyboard.press("Enter")
        expect(page.locator("#content")).to_be_focused()
        assert not errors, errors
        print(
            "PASS • 6 screens × 2 themes, 24 responsive checks, policy, checkout receipt, journal, economics, funding, connectors, keyboard"
        )
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:18505")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--demo", action="store_true", help="Проверить интерактивный автономный режим"
    )
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    exercise(args.base, args.output, demo=args.demo)
