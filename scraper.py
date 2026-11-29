import os
import re
import json
import asyncio
import datetime
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

KYIV_TZ = ZoneInfo("Europe/Kyiv")


def intervals_to_slots(outage_intervals: list[tuple[str, str]]) -> list[int]:
    """
    Перетворює список інтервалів відключень [('13:30', '19:00'), ...]
    у масив із 24 слотів (12:00 - 00:00 по 30 хв), де 1 = світло є, 0 = немає.
    """
    slots = [1] * 24

    def to_minutes(t_str: str) -> int:
        t_str = t_str.strip().replace(".", ":")
        if ":" not in t_str:
            h, m = int(t_str), 0
        else:
            h, m = map(int, t_str.split(":"))
        return h * 60 + m

    for start_s, end_s in outage_intervals:
        try:
            s_min = to_minutes(start_s)
            e_min = to_minutes(end_s)
            if e_min == 0:
                e_min = 24 * 60
            for idx in range(24):
                slot_start = 12 * 60 + idx * 30
                slot_end = slot_start + 30
                if slot_start >= s_min and slot_end <= e_min:
                    slots[idx] = 0
        except Exception:
            continue
    return slots


def parse_d1msk_tg(today_str: str, tomorrow_str: str) -> tuple[list[int], list[int], bool]:
    """Парсить ТГК Кропивницького для Черги 3.1 на сьогодні та завтра."""
    url = "https://t.me/s/SvitloKropyvnytskyiMisto"
    resp = requests.get(url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    messages = soup.find_all("div", class_="tgme_widget_message_text")
    posts = [m.get_text(separator="\n").strip() for m in messages[-10:]]

    def find_for_date(date_s: str) -> list[tuple[str, str]] | None:
        for post in reversed(posts):
            if date_s in post and "Черга 3.1" in post:
                m = re.search(r"Черга\s*3\.1:\s*([^\n]+)", post)
                if m:
                    raw = m.group(1)
                    pairs = re.findall(r"(\d{1,2}(?::\d{2})?)\s*[-–—]+\s*(\d{1,2}(?::\d{2})?)", raw)
                    return [(a, b) for a, b in pairs]
        return None

    today_intervals = find_for_date(today_str)
    tomorrow_intervals = find_for_date(tomorrow_str)

    today_slots = intervals_to_slots(today_intervals or [])
    tomorrow_slots = intervals_to_slots(tomorrow_intervals or [])
    return today_slots, tomorrow_slots, (tomorrow_intervals is not None)


async def parse_all_sites(today_str: str, tomorrow_str: str) -> tuple[dict, dict, bool]:
    """Збирає дані з усіх 4 сайтів напряму через DOM/текст у Playwright."""
    today_res = {"dr1mer": [1]*24, "num": [1]*24, "abetka": [1]*24, "Stanee": [1]*24}
    tomorrow_res = {"dr1mer": [1]*24, "num": [1]*24, "abetka": [1]*24, "Stanee": [1]*24}
    tomorrow_flags = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-http2", "--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 1000},
            locale="uk-UA",
            timezone_id="Europe/Kyiv",
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )

        # 1. num (4.2) — Київська обл. (alerts.energy)
        page = await context.new_page()
        try:
            await page.goto(
                "https://alerts.energy/kyivska-oblast/brovarskij-rayon/barishivska-terytorialna-hromada/schedule/kyivska-oblast-oblenergo/4.2",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await page.wait_for_timeout(3000)
            body_text = await page.inner_text("body")
            m_block = re.search(r"Інтервали відключень\s*([\s\S]{0,250})", body_text)
            if m_block:
                pairs = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", m_block.group(1))
                today_res["num"] = intervals_to_slots(pairs)
            print(f"[OK] num today parsed: {sum(today_res['num'])}/24 online slots")

            tomorrow_tab = page.locator("text=на завтра").first
            if await tomorrow_tab.is_visible():
                await tomorrow_tab.click()
                await page.wait_for_timeout(1500)
                t_text = await page.inner_text("body")
                if "ще не опубліковано" not in t_text.lower():
                    m_t = re.search(r"Інтервали відключень\s*([\s\S]{0,250})", t_text)
                    if m_t:
                        pairs_t = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", m_t.group(1))
                        tomorrow_res["num"] = intervals_to_slots(pairs_t)
                        tomorrow_flags.append(True)
        except Exception as e:
            print(f"[WARN] num failed: {e}")
        finally:
            await page.close()

        # 2. abetka (3.2) — Полтавська обл. (energy-ua.info)
        page = await context.new_page()
        try:
            await page.goto("https://energy-ua.info/cherga/3-2", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(3000)

            async def extract_energy_ua(p_obj) -> list[int]:
                text = await p_obj.inner_text("body")
                pairs = re.findall(r"(\d{2}:\d{2})\s*[–-]+\s*(\d{2}:\d{2})\s*\n\s*Немає світла", text)
                return intervals_to_slots(pairs)

            today_res["abetka"] = await extract_energy_ua(page)
            print(f"[OK] abetka today parsed: {sum(today_res['abetka'])}/24 online slots")

            tomorrow_btn = page.locator("button:has-text('Завтра'), a:has-text('Завтра')").first
            if await tomorrow_btn.count() > 0 and await tomorrow_btn.is_enabled():
                await tomorrow_btn.click(timeout=3000)
                await page.wait_for_timeout(1500)
                tomorrow_res["abetka"] = await extract_energy_ua(page)
                tomorrow_flags.append(True)
        except Exception as e:
            print(f"[WARN] abetka failed: {e}")
        finally:
            await page.close()

        # 3. dr1mer (2.2) — Прикарпаттяобленерго (svitlo.oe.if.ua)
        page = await context.new_page()
        try:
            await page.goto("https://svitlo.oe.if.ua", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(3000)

            await page.locator("input").nth(1).click()
            await page.wait_for_timeout(500)
            await page.keyboard.type("2.2", delay=100)
            await page.wait_for_timeout(1000)

            dropdown_opt = page.locator("li:has-text('2.2'), div[role='option']:has-text('2.2'), span:has-text('2.2')").last
            if await dropdown_opt.is_visible():
                await dropdown_opt.click()
            else:
                await page.keyboard.press("Enter")
            await page.wait_for_timeout(800)

            submit_btn = page.locator("button:has-text('Отримати інформацію')").first
            if await submit_btn.is_visible():
                await submit_btn.click()
                await page.wait_for_timeout(2500)

            modal_text = await page.inner_text("body")
            if "Графік погодинних вимкнень" in modal_text:
                modal_text = modal_text.split("Графік погодинних вимкнень", 1)[1]

            if today_str in modal_text:
                part_today = modal_text.split(today_str, 1)[1]
                if tomorrow_str in part_today:
                    part_today, part_tom = part_today.split(tomorrow_str, 1)
                    pairs_tom = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", part_tom)
                    if pairs_tom:
                        tomorrow_res["dr1mer"] = intervals_to_slots(pairs_tom)
                        tomorrow_flags.append(True)
                pairs_tod = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", part_today)
                today_res["dr1mer"] = intervals_to_slots(pairs_tod)
            else:
                pairs = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", modal_text)
                today_res["dr1mer"] = intervals_to_slots(pairs)

            print(f"[OK] dr1mer today parsed: {sum(today_res['dr1mer'])}/24 online slots")
        except Exception as e:
            print(f"[WARN] dr1mer failed: {e}")
        finally:
            await page.close()

        # 4. Stanee (4.1) — Тернопіль, вул. Олександра Смакули, 5 (poweron.toe.com.ua)
        page = await context.new_page()
        try:
            await page.goto("https://poweron.toe.com.ua", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(3000)
            inputs = page.locator("input[type='text']")
            if await inputs.count() >= 3:
                # 1. Населений пункт
                await inputs.nth(0).click()
                await inputs.nth(0).fill("Тернопіль")
                await page.wait_for_timeout(1200)
                city_opt = page.locator("text=Тернопіль (Тернопільська ОТГ)").first
                if await city_opt.is_visible():
                    await city_opt.click()
                else:
                    await page.keyboard.press("ArrowDown")
                    await page.keyboard.press("Enter")
                await page.wait_for_timeout(1000)

                # 2. Вулиця
                await inputs.nth(1).click()
                await inputs.nth(1).fill("Олександра Смакули")
                await page.wait_for_timeout(1200)
                street_opt = page.locator("li:has-text('Смакули'), div[role='option']:has-text('Смакули')").first
                if await street_opt.is_visible():
                    await street_opt.click()
                else:
                    await page.keyboard.press("ArrowDown")
                    await page.keyboard.press("Enter")
                await page.wait_for_timeout(1000)

                # 3. Будинок
                await inputs.nth(2).click()
                await inputs.nth(2).fill("5")
                await page.wait_for_timeout(1200)
                house_opt = page.locator("li:has-text('5'), div[role='option']:has-text('5')").first
                if await house_opt.is_visible():
                    await house_opt.click()
                else:
                    await page.keyboard.press("ArrowDown")
                    await page.keyboard.press("Enter")
                await page.wait_for_timeout(1000)

                find_btn = page.locator("button:has-text('Знайти')").first
                if await find_btn.is_visible():
                    await find_btn.click()
                    await page.wait_for_selector(".queue-card", timeout=10000)
                    await page.wait_for_timeout(2000)

            stanee_parsed = await page.evaluate("""(params) => {
                const { todayStr, tomorrowStr } = params;

                function hasDarkBg(el) {
                    if (!el) return false;
                    const inlineBg = el.style?.backgroundColor || '';
                    const compBg = window.getComputedStyle(el).backgroundColor || '';
                    return inlineBg.includes('31, 23, 85') || compBg.includes('31, 23, 85');
                }

                function parseQueueCard(targetDate) {
                    const cards = Array.from(document.querySelectorAll('.queue-card'));
                    const card = cards.find(c => c.innerText && c.innerText.includes(targetDate));
                    if (!card) return null;

                    // Беремо всі 24 годинні клітинки по порядку (0..23 -> 00:00..23:00)
                    const colorCells = Array.from(card.querySelectorAll('.queue-hour.color'));
                    if (colorCells.length < 24) return null;

                    const slots = new Array(24).fill(1);
                    for (let h = 12; h <= 23; h++) {
                        const cell = colorCells[h];
                        if (!cell) continue;

                        const s00 = cell.querySelector('.queue-hour__half.s00');
                        const s30 = cell.querySelector('.queue-hour__half.s30');
                        const hasOffIcon = Boolean(cell.querySelector('img[src*="light-off"], img[alt*="light-off"]'));
                        const idx1 = (h - 12) * 2;
                        const idx2 = idx1 + 1;

                        if (hasDarkBg(s00)) slots[idx1] = 0;
                        if (hasDarkBg(s30)) slots[idx2] = 0;
                        if (hasOffIcon && slots[idx1] === 1 && slots[idx2] === 1) {
                            slots[idx1] = 0;
                            slots[idx2] = 0;
                        }
                    }
                    return slots;
                }

                return {
                    today: parseQueueCard(todayStr),
                    tomorrow: parseQueueCard(tomorrowStr)
                };
            }""", {"todayStr": today_str, "tomorrowStr": tomorrow_str})

            if stanee_parsed.get("today"):
                today_res["Stanee"] = stanee_parsed["today"]
            if stanee_parsed.get("tomorrow"):
                tomorrow_res["Stanee"] = stanee_parsed["tomorrow"]
                tomorrow_flags.append(True)
            print(f"[OK] Stanee today parsed: {sum(today_res['Stanee'])}/24 online slots")
        except Exception as e:
            print(f"[WARN] Stanee failed: {e}")
        finally:
            await page.close()

        await browser.close()

    return today_res, tomorrow_res, any(tomorrow_flags)


def format_windows_summary(day_data: dict, date_label: str) -> str:
    slots = [
        "12:00", "12:30", "13:00", "13:30", "14:00", "14:30",
        "15:00", "15:30", "16:00", "16:30", "17:00", "17:30",
        "18:00", "18:30", "19:00", "19:30", "20:00", "20:30",
        "21:00", "21:30", "22:00", "22:30", "23:00", "23:30", "00:00"
    ]
    players = ["dr1mer", "num", "d1msk", "abetka", "Stanee"]
    full_indices = [i for i in range(24) if sum(day_data[p][i] for p in players) == 5]

    if not full_indices:
        return f"📅 <b>{date_label}</b>: 🔴 Вікон 5/5 (Є ЗБІР) немає."

    windows = []
    start = full_indices[0]
    prev = full_indices[0]
    for idx in full_indices[1:]:
        if idx == prev + 1:
            prev = idx
        else:
            windows.append((start, prev + 1))
            start = idx
            prev = idx
    windows.append((start, prev + 1))

    lines = [f"📅 <b>{date_label}</b> — вікна 5/5 (Є ЗБІР):"]
    for s, e in windows:
        hours = (e - s) * 0.5
        lines.append(f"🟢 <b>{slots[s]} – {slots[e]}</b> ({hours:g} год)")
    return "\n".join(lines)


def send_notifications(data: dict):
    site_url = os.environ.get("PAGES_URL", "")
    msg_parts = [
        f"⚡ <b>Оновлено розклад праків та світла CS2</b> ({data['updated_at']})\n",
        format_windows_summary(data["today"], f"Сьогодні ({data['today']['date']})"),
    ]
    if data["tomorrow"].get("available"):
        msg_parts.append("\n" + format_windows_summary(data["tomorrow"], f"Завтра ({data['tomorrow']['date']})"))
    if site_url:
        msg_parts.append(f"\n🔗 <a href='{site_url}'>Відкрити повну таблицю</a>")

    html_text = "\n".join(msg_parts)

    tg_token = os.environ.get("TG_BOT_TOKEN")
    tg_chat = os.environ.get("TG_CHAT_ID")
    if tg_token and tg_chat:
        requests.post(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            json={"chat_id": tg_chat, "text": html_text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=15,
        )

    discord_webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if discord_webhook:
        md_text = html_text.replace("<b>", "**").replace("</b>", "**").replace(
            f"<a href='{site_url}'>Відкрити повну таблицю</a>", f"[Відкрити повну таблицю]({site_url})"
        )
        requests.post(discord_webhook, json={"content": md_text}, timeout=15)


async def main():
    now = datetime.datetime.now(KYIV_TZ)
    today_str = now.strftime("%d.%m.%Y")
    tomorrow_str = (now + datetime.timedelta(days=1)).strftime("%d.%m.%Y")

    d1_today, d1_tomorrow, d1_tom_ok = parse_d1msk_tg(today_str, tomorrow_str)
    print(f"[OK] d1msk TG parsed: {sum(d1_today)}/24 online slots")

    sites_today, sites_tomorrow, sites_tom_ok = await parse_all_sites(today_str, tomorrow_str)

    new_payload = {
        "updated_at": now.strftime("%d.%m.%Y %H:%M"),
        "today": {
            "date": today_str,
            "available": True,
            "dr1mer": sites_today["dr1mer"],
            "num": sites_today["num"],
            "d1msk": d1_today,
            "abetka": sites_today["abetka"],
            "Stanee": sites_today["Stanee"],
        },
        "tomorrow": {
            "date": tomorrow_str,
            "available": bool(d1_tom_ok or sites_tom_ok),
            "dr1mer": sites_tomorrow["dr1mer"],
            "num": sites_tomorrow["num"],
            "d1msk": d1_tomorrow,
            "abetka": sites_tomorrow["abetka"],
            "Stanee": sites_tomorrow["Stanee"],
        },
    }

    old_payload = None
    if os.path.exists("schedule.json"):
        with open("schedule.json", "r", encoding="utf-8") as f:
            old_payload = json.load(f)

    with open("schedule.json", "w", encoding="utf-8") as f:
        json.dump(new_payload, f, ensure_ascii=False, indent=2)

    changed = (
        old_payload is None
        or old_payload.get("today") != new_payload["today"]
        or old_payload.get("tomorrow") != new_payload["tomorrow"]
    )
    if changed:
        send_notifications(new_payload)
        print("Schedule updated and notification sent.")
    else:
        print("No changes detected.")


if __name__ == "__main__":
    asyncio.run(main())(venv)