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


async def parse_alerts_energy(context, player_name: str, url: str) -> tuple[list[int], list[int], bool]:
    """Парсер для alerts.energy (num, abetka та фолбек для Stanee)."""
    today_slots = [1] * 24
    tomorrow_slots = [1] * 24
    has_tomorrow = False

    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(3000)
        body_text = await page.inner_text("body")
        m_block = re.search(r"Інтервали відключень\s*([\s\S]{0,300})", body_text)
        if m_block:
            pairs = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", m_block.group(1))
            today_slots = intervals_to_slots(pairs)
        print(f"[OK] {player_name} today parsed: {sum(today_slots)}/24 online slots")

        tomorrow_tab = page.locator("text=на завтра").first
        if await tomorrow_tab.is_visible():
            await tomorrow_tab.click()
            await page.wait_for_timeout(1500)
            t_text = await page.inner_text("body")
            if "ще не опубліковано" not in t_text.lower():
                m_t = re.search(r"Інтервали відключень\s*([\s\S]{0,300})", t_text)
                if m_t:
                    pairs_t = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", m_t.group(1))
                    tomorrow_slots = intervals_to_slots(pairs_t)
                    has_tomorrow = True
    except Exception as e:
        print(f"[WARN] {player_name} failed: {e}")
    finally:
        await page.close()

    return today_slots, tomorrow_slots, has_tomorrow


async def select_toe_field(page, label_text: str, search_text: str, match_text: str):
    """Клікає по видимому полю форми під лейблом на poweron.toe.com.ua і вибирає опцію."""
    field_box = page.locator(f"xpath=//*[contains(normalize-space(text()), '{label_text}')]/following::div[contains(@class, 'control')][1]").first
    await field_box.wait_for(state="visible", timeout=15000)
    for _ in range(20):
        if await field_box.get_attribute("aria-disabled") != "true":
            break
        await page.wait_for_timeout(500)
    await field_box.click(force=True)
    await page.wait_for_timeout(400)
    await page.keyboard.type(search_text, delay=80)
    await page.wait_for_timeout(1500)
    opt = page.locator(f"[id*='-option-']:has-text('{match_text}'), [role='option']:has-text('{match_text}')").first
    if await opt.count() > 0:
        await opt.click(force=True)
    else:
        await page.keyboard.press("ArrowDown")
        await page.keyboard.press("Enter")
    await page.wait_for_timeout(1200)


async def parse_stanee_official(context, today_str: str, tomorrow_str: str) -> tuple[list[int] | None, list[int] | None]:
    """Парсить реальний стан світла напряму з офіційного сайту Тернопільобленерго."""
    page = await context.new_page()
    try:
        await page.goto("https://poweron.toe.com.ua", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(5000)

        # Якщо адреса вже збережена в профілі/кеші браузера — одразу тиснемо Знайти
        saved_card = page.locator("text=Олександра Смакули").first
        if await saved_card.count() == 0:
            await select_toe_field(page, "Населений пункт", "Тернопіль", "Тернопільська ОТГ")
            await select_toe_field(page, "Вулиця", "Смакули", "Олександра Смакули")
            await select_toe_field(page, "Будинок", "5", "5")

        find_btn = page.locator("button:has-text('Знайти')").first
        if await find_btn.is_visible():
            await find_btn.click()
            await page.wait_for_selector("text=Черга 4.1", timeout=25000)
            await page.wait_for_timeout(1500)

        parsed = await page.evaluate("""(params) => {
            const { todayStr, tomorrowStr } = params;

            function isDarkCell(el) {
                if (!el) return false;
                const bg = (el.style && el.style.backgroundColor) ? el.style.backgroundColor : window.getComputedStyle(el).backgroundColor;
                return bg === 'rgb(31, 23, 85)' || bg === 'rgb(28, 22, 78)';
            }

            function parseBlock(dateText) {
                const allBlocks = Array.from(document.querySelectorAll('div, section'));
                const candidates = allBlocks.filter(el =>
                    el.innerText &&
                    el.innerText.includes(dateText) &&
                    el.innerText.includes('Черга 4.1') &&
                    el.querySelectorAll('.queue-hour.color').length === 24
                );
                const container = candidates[candidates.length - 1];
                if (!container) return null;

                const cells = Array.from(container.querySelectorAll('.queue-hour.color'));
                const slots = new Array(24).fill(1);
                for (let h = 12; h <= 23; h++) {
                    const cell = cells[h];
                    if (!cell) continue;
                    const s00 = cell.querySelector('.queue-hour__half.s00');
                    const s30 = cell.querySelector('.queue-hour__half.s30');
                    const hasOffIcon = Boolean(cell.querySelector('img[src*="light-off"], img[alt*="light-off"]'));
                    const i1 = (h - 12) * 2;
                    const i2 = i1 + 1;
                    if (isDarkCell(s00)) slots[i1] = 0;
                    if (isDarkCell(s30)) slots[i2] = 0;
                    if (hasOffIcon && slots[i1] === 1 && slots[i2] === 1) {
                        slots[i1] = 0;
                        slots[i2] = 0;
                    }
                }
                return slots;
            }

            return {
                today: parseBlock(todayStr),
                tomorrow: parseBlock(tomorrowStr)
            };
        }""", {"todayStr": today_str, "tomorrowStr": tomorrow_str})

        return parsed.get("today"), parsed.get("tomorrow")
    except Exception as e:
        print(f"[WARN] Stanee official site failed: {e}")
        return None, None
    finally:
        await page.close()


async def parse_all_sites(today_str: str, tomorrow_str: str) -> tuple[dict, dict, bool]:
    """Збирає найактуальніші дані з усіх сайтів."""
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

        # 1. num (4.2) — Київська обл.
        num_t, num_tom, num_ok = await parse_alerts_energy(
            context,
            "num",
            "https://alerts.energy/kyivska-oblast/brovarskij-rayon/barishivska-terytorialna-hromada/schedule/kyivska-oblast-oblenergo/4.2",
        )
        today_res["num"] = num_t
        tomorrow_res["num"] = num_tom
        if num_ok:
            tomorrow_flags.append(True)

        # 2. abetka (3.2) — Полтавська обл.
        ab_cat << 'EOF' > scraper.py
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


async def parse_alerts_energy(context, player_name: str, url: str) -> tuple[list[int], list[int], bool]:
    """Парсер для alerts.energy (num, abetka та фолбек для Stanee)."""
    today_slots = [1] * 24
    tomorrow_slots = [1] * 24
    has_tomorrow = False

    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(3000)
        body_text = await page.inner_text("body")
        m_block = re.search(r"Інтервали відключень\s*([\s\S]{0,300})", body_text)
        if m_block:
            pairs = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", m_block.group(1))
            today_slots = intervals_to_slots(pairs)
        print(f"[OK] {player_name} today parsed: {sum(today_slots)}/24 online slots")

        tomorrow_tab = page.locator("text=на завтра").first
        if await tomorrow_tab.is_visible():
            await tomorrow_tab.click()
            await page.wait_for_timeout(1500)
            t_text = await page.inner_text("body")
            if "ще не опубліковано" not in t_text.lower():
                m_t = re.search(r"Інтервали відключень\s*([\s\S]{0,300})", t_text)
                if m_t:
                    pairs_t = re.findall(r"(\d{2}:\d{2})\s*[-–—]+\s*(\d{2}:\d{2})", m_t.group(1))
                    tomorrow_slots = intervals_to_slots(pairs_t)
                    has_tomorrow = True
    except Exception as e:
        print(f"[WARN] {player_name} failed: {e}")
    finally:
        await page.close()

    return today_slots, tomorrow_slots, has_tomorrow


async def select_toe_field(page, label_text: str, search_text: str, match_text: str):
    """Клікає по видимому полю форми під лейблом на poweron.toe.com.ua і вибирає опцію."""
    field_box = page.locator(f"xpath=//*[contains(normalize-space(text()), '{label_text}')]/following::div[contains(@class, 'control')][1]").first
    await field_box.wait_for(state="visible", timeout=15000)
    for _ in range(20):
        if await field_box.get_attribute("aria-disabled") != "true":
            break
        await page.wait_for_timeout(500)
    await field_box.click(force=True)
    await page.wait_for_timeout(400)
    await page.keyboard.type(search_text, delay=80)
    await page.wait_for_timeout(1500)
    opt = page.locator(f"[id*='-option-']:has-text('{match_text}'), [role='option']:has-text('{match_text}')").first
    if await opt.count() > 0:
        await opt.click(force=True)
    else:
        await page.keyboard.press("ArrowDown")
        await page.keyboard.press("Enter")
    await page.wait_for_timeout(1200)


async def parse_stanee_official(context, today_str: str, tomorrow_str: str) -> tuple[list[int] | None, list[int] | None]:
    """Парсить реальний стан світла напряму з офіційного сайту Тернопільобленерго."""
    page = await context.new_page()
    try:
        await page.goto("https://poweron.toe.com.ua", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(5000)

        # Якщо адреса вже збережена в профілі/кеші браузера — одразу тиснемо Знайти
        saved_card = page.locator("text=Олександра Смакули").first
        if await saved_card.count() == 0:
            await select_toe_field(page, "Населений пункт", "Тернопіль", "Тернопільська ОТГ")
            await select_toe_field(page, "Вулиця", "Смакули", "Олександра Смакули")
            await select_toe_field(page, "Будинок", "5", "5")

        find_btn = page.locator("button:has-text('Знайти')").first
        if await find_btn.is_visible():
            await find_btn.click()
            await page.wait_for_selector("text=Черга 4.1", timeout=25000)
            await page.wait_for_timeout(1500)

        parsed = await page.evaluate("""(params) => {
            const { todayStr, tomorrowStr } = params;

            function isDarkCell(el) {
                if (!el) return false;
                const bg = (el.style && el.style.backgroundColor) ? el.style.backgroundColor : window.getComputedStyle(el).backgroundColor;
                return bg === 'rgb(31, 23, 85)' || bg === 'rgb(28, 22, 78)';
            }

            function parseBlock(dateText) {
                const allBlocks = Array.from(document.querySelectorAll('div, section'));
                const candidates = allBlocks.filter(el =>
                    el.innerText &&
                    el.innerText.includes(dateText) &&
                    el.innerText.includes('Черга 4.1') &&
                    el.querySelectorAll('.queue-hour.color').length === 24
                );
                const container = candidates[candidates.length - 1];
                if (!container) return null;

                const cells = Array.from(container.querySelectorAll('.queue-hour.color'));
                const slots = new Array(24).fill(1);
                for (let h = 12; h <= 23; h++) {
                    const cell = cells[h];
                    if (!cell) continue;
                    const s00 = cell.querySelector('.queue-hour__half.s00');
                    const s30 = cell.querySelector('.queue-hour__half.s30');
                    const hasOffIcon = Boolean(cell.querySelector('img[src*="light-off"], img[alt*="light-off"]'));
                    const i1 = (h - 12) * 2;
                    const i2 = i1 + 1;
                    if (isDarkCell(s00)) slots[i1] = 0;
                    if (isDarkCell(s30)) slots[i2] = 0;
                    if (hasOffIcon && slots[i1] === 1 && slots[i2] === 1) {
                        slots[i1] = 0;
                        slots[i2] = 0;
                    }
                }
                return slots;
            }

            return {
                today: parseBlock(todayStr),
                tomorrow: parseBlock(tomorrowStr)
            };
        }""", {"todayStr": today_str, "tomorrowStr": tomorrow_str})

        return parsed.get("today"), parsed.get("tomorrow")
    except Exception as e:
        print(f"[WARN] Stanee official site failed: {e}")
        return None, None
    finally:
        await page.close()


async def parse_all_sites(today_str: str, tomorrow_str: str) -> tuple[dict, dict, bool]:
    """Збирає найактуальніші дані з усіх сайтів."""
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

        # 1. num (4.2) — Київська обл.
        num_t, num_tom, num_ok = await parse_alerts_energy(
            context,
            "num",
            "https://alerts.energy/kyivska-oblast/brovarskij-rayon/barishivska-terytorialna-hromada/schedule/kyivska-oblast-oblenergo/4.2",
        )
        today_res["num"] = num_t
        tomorrow_res["num"] = num_tom
        if num_ok:
            tomorrow_flags.append(True)

        # 2. abetka (3.2) — Полтавська обл.
        ab_t, ab_tom, ab_ok = await parse_alerts_energy(
            context,
            "abetka",
            "https://alerts.energy/poltavska-oblast/schedule/poltavska-oblast-oblenergo/3.2",
        )
        today_res["abetka"] = ab_t
        tomorrow_res["abetka"] = ab_tom
        if ab_ok:
            tomorrow_flags.append(True)

        # 3. Stanee (4.1) — спочатку офіційний poweron.toe.com.ua (живий статус), якщо недоступний — alerts.energy
        st_off_t, st_off_tom = await parse_stanee_official(context, today_str, tomorrow_str)
        if st_off_t is not None:
            today_res["Stanee"] = st_off_t
            if st_off_tom is not None:
                tomorrow_res["Stanee"] = st_off_tom
                tomorrow_flags.append(True)
            print(f"[OK] Stanee OFFICIAL today parsed: {sum(today_res['Stanee'])}/24 online slots")
        else:
            st_t, st_tom, st_ok = await parse_alerts_energy(
                context,
                "Stanee (fallback)",
                "https://alerts.energy/ternopilska-oblast/schedule/ternopilska-oblast-uz/4.1",
            )
            today_res["Stanee"] = st_t
            tomorrow_res["Stanee"] = st_tom
            if st_ok:
                tomorrow_flags.append(True)

        # 4. dr1mer (2.2) — офіційний Прикарпаттяобленерго (svitlo.oe.if.ua)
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
        print("No schedule changes, timestamp updated.")


if __name__ == "__main__":
    asyncio.run(main())
