#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import re
import time
import random
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Tuple, List
import argparse
import json
from hashlib import sha256

import browser
from browser import init_selenium
from turbox.affiliate_formatting import (
    extract_hotel_name_from_file,
    format_output_line,
    generate_sub_id_fallback,
    generate_sub_id_for_collection,
    parse_collection_line,
    parse_hotel_city_line,
    parse_russian_date,
    transliterate,
)
from turbox.paths import CONFIG_DIR, DEBUG_DIR, POSTS_COLLECTIONS_DIR
from turbox.collection_io import read_collection_urls_file
from turbox.jobs import stop_requested
from link_converter import AuthorizationRequired

# === КОНФИГУРАЦИЯ ===
INPUT_FILE = CONFIG_DIR / "collection_urls.txt"
OUTPUT_DIR = POSTS_COLLECTIONS_DIR
DEBUG_MODE = False  # ВАЖНО: False для продакшена. Включи только при отладке.

# === БЕЗОПАСНОСТЬ (для тебя) ===
# Этот скрипт использует логин в Travelpayouts (через login() из link_converter).
# Учётные данные сейчас берутся из configs/travelpayoutsSetup.txt (Email / Password).
# Это чувствительно! Не давай доступ к этой папке посторонним.
# DEBUG_MODE=False — дебаг-паки не должны сохранять куки.
# Если будешь отлаживать — временно поставь True, но потом верни обратно.

# === ЛОГИРОВАНИЕ ===
log_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

console_handler = logging.StreamHandler()
console_handler.setFormatter(log_fmt)
console_handler.setLevel(logging.INFO)

logger = logging.getLogger("collection_link_converter")
logger.setLevel(logging.DEBUG)
logger.addHandler(console_handler)
logger.propagate = False

# Форматирование и SubID вынесены в turbox.affiliate_formatting.


def convert_link(driver, source, sub_id, cache, get_link):
    try:
        partner = get_link(driver, source, sub_id, cache)
    except AuthorizationRequired:
        raise
    except Exception as error:
        logger.warning("Ошибка Travelpayouts: %s", type(error).__name__)
        return None
    return partner if partner and partner != source else None


def convert_collection_urls(driver, items: List[Tuple], cache: Dict, get_link, statuses, previous=None) -> List[Tuple[int, str, str]]:
    """
    Конвертирует URL в партнёрские ссылки.
    Возвращает список (index, formatted_line, partner_url or "ЦЕНА НЕ УКАЗАНА")
    """
    results = []
    for idx, (index, city, country, nights, adults, new_date_range, price, meal, original_url) in enumerate(items, 1):
        if stop_requested():
            break
        logger.info(f"\n[{idx}/{len(items)}] Обработка подборки #{index}")
        logger.info(f"Город: {city}, Страна: {country}")
        logger.info(f"Новая дата: {new_date_range}, Цена: {price if price > 0 else 'НЕ УКАЗАНА'}, Питание: {meal or 'не указано'}")
        formatted_line = format_output_line(index, city, country, nights, adults, new_date_range, price, meal)
        try:
            sub_id = generate_sub_id_for_collection(city, country, new_date_range, price)
        except ValueError:
            sub_id = generate_sub_id_fallback(city, country, price)
        prior = (previous or {}).get(str(index), {})
        partner_url = prior.get("partner_url") if prior.get("source_url") == original_url else None
        if not partner_url or prior.get("sub_id") != sub_id:
            partner_url = convert_link(driver, original_url, sub_id, cache, get_link)
        statuses.append({"key": str(index), "source_url": original_url, "partner_url": partner_url,
                         "city": city, "country": country, "sub_id": sub_id,
                         "status": "CONVERTED" if partner_url else "CONVERSION_ERROR"})
        results.append((index, formatted_line, partner_url or original_url))
        logger.info("Сохранён #%s: %s", index, statuses[-1]["status"])

        if idx < len(items):
            # Небольшая пауза между подборками, чтобы не долбить сервис
            time.sleep(random.uniform(1.0, 2.5))

    return results

def save_results(results: List[Tuple[int, str, str]], output_dir: Path, output_file=None) -> Path:
    """Сохраняет результаты в файл"""
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    output_file = output_file or output_dir / f"collection_{timestamp}.txt"
    output_file.parent.mkdir(parents=True, exist_ok=True)

    with open(output_file, "w", encoding="utf-8") as f:
        for index, formatted_line, url in results:
            f.write(f"{formatted_line}\n")
            f.write(f"{url}\n")

    logger.info(f"Сохранено {len(results)} подборок в {output_file}")
    return output_file

# ============================================================
# НОВЫЕ ФУНКЦИИ ДЛЯ РЕЖИМА HOTEL CITIES
# ============================================================



def run_hotel_city_converter_mode(input_file: Path, driver, cache: Dict, get_link, statuses,
                                  output_file=None, retry_keys=None, previous=None) -> Path:
    """Обрабатывает файл hotel_cities_*.txt и заменяет ссылки на партнёрские."""
    logger.info(f"Обработка файла отелей: {input_file}")

    with open(input_file, "r", encoding="utf-8") as f:
        lines = [line.rstrip('\n') for line in f.readlines()]

    hotel_name = extract_hotel_name_from_file(lines)
    # Ограничиваем длину названия отеля в sub_id, чтобы не превысить лимиты
    hotel_number = 1

    output_lines = []
    processed_count = 0

    for line in lines:
        header = re.fullmatch(r"Отель\s+(\d+):\s*(.+)", line)
        if header:
            hotel_number = int(header[1])
            hotel_name = header[2]
        parsed = parse_hotel_city_line(line)
        if parsed:
            idx, city, price, url = parsed
            key = f"{hotel_number}:{idx}"
            prior = (previous or {}).get(key, {})
            partner_url = prior.get("partner_url") if prior.get("source_url") == url else None
            if price > 0 and url and not stop_requested() and (retry_keys is None or key in retry_keys or partner_url):
                city_lat = transliterate(city)
                # Формат sub_id: город_отель_цена (например: moskva_semt_luna_beach_108446)
                sub_id = f"{city_lat}_{transliterate(hotel_name)[:30]}_{price}"
                sub_id = re.sub(r'[^a-z0-9_]', '_', sub_id)
                sub_id = re.sub(r'_+', '_', sub_id).strip('_')

                logger.info(f"[{idx}] Конвертация: {city} | Цена: {price} | sub_id: {sub_id}")
                reused = bool(partner_url and prior.get("sub_id") == sub_id)
                if not reused:
                    partner_url = convert_link(driver, url, sub_id, cache, get_link)
                statuses.append({"key": key, "status": "CONVERTED" if partner_url else "CONVERSION_ERROR",
                                 "hotel": hotel_name, "city": city, "sub_id": sub_id,
                                 "source_url": url, "partner_url": partner_url})
                logger.info("Сохранён #%s: %s", idx, statuses[-1]["status"])

                if partner_url:
                    new_line = f"{idx}. {city} - от {price} р | {partner_url}"
                    output_lines.append(new_line)
                    processed_count += 1
                    logger.info(f"✓ Получена партнёрская ссылка")
                    if not reused:
                        time.sleep(random.uniform(1.0, 2.0))
                else:
                    logger.error("Не удалось получить ссылку для записи %s", key)
                    output_lines.append(line)  # Оставляем оригинал при ошибке
            else:
                output_lines.append(line)  # NO_RESULTS или нет URL
        else:
            output_lines.append(line)  # Заголовки и пустые строки оставляем как есть

    # Сохранение результата
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    output_file = output_file or OUTPUT_DIR / f"hotel_cities_PARTNERS_{timestamp}.txt"
    output_file.parent.mkdir(parents=True, exist_ok=True)

    with open(output_file, "w", encoding="utf-8") as f:
        f.write("\n".join(output_lines))

    logger.info(f"Сохранено {processed_count} партнёрских ссылок в {output_file}")
    return output_file

# ============================================================
# КОНЕЦ НОВЫХ ФУНКЦИЙ
# ============================================================

def main(argv=None):
    parser = argparse.ArgumentParser(description="Конвертация ссылок из collection_urls.txt в партнёрские")
    parser.add_argument("--force-login", action="store_true", help="Принудительный вход (игнорировать куки)")
    parser.add_argument("--manual-login", action="store_true", help="Открыть форму для ручного входа в Travelpayouts")
    parser.add_argument("--wait-for-browser-login", action="store_true", help="Дождаться входа в Chrome без консольного Enter")
    parser.add_argument("--input", "-i", type=Path, help="Входной TXT с результатами поиска")
    parser.add_argument("--hotel-mode", action="store_true", help="Режим конвертации файлов hotel_cities_*.txt")
    parser.add_argument("--output", type=Path, help="Выходной TXT")
    parser.add_argument("--retry", type=Path, help="JSON отчёт предыдущей конвертации того же входа")
    parser.add_argument("--reuse", type=Path, help="Использовать подтверждённые ссылки из предыдущего отчёта")
    parser.add_argument("--noninteractive", action="store_true", help="Вернуть ошибку, если вход требует участия пользователя")
    args = parser.parse_args(argv)
    if args.manual_login and args.noninteractive and not args.wait_for_browser_login:
        parser.error("Для входа в Chrome без консоли добавьте --wait-for-browser-login")
    driver = None
    try:
        if args.input:
            input_file = args.input
        elif args.hotel_mode:
            files = sorted(p for p in OUTPUT_DIR.glob("hotel_cities_*.txt") if "PARTNERS" not in p.name)
            if not files:
                raise ValueError("Не найден входной файл гостиничного поиска")
            input_file = files[-1]
        else:
            input_file = INPUT_FILE
        if args.output and (args.output.suffix.lower() != ".txt" or args.output.resolve() == input_file.resolve()):
            raise ValueError("Укажите отдельный выходной файл с расширением .txt")
        source_digest = sha256(input_file.read_bytes()).hexdigest()
        converted = {}
        if previous_path := args.retry or args.reuse:
            previous = json.loads(previous_path.read_text(encoding="utf-8"))
            if (previous["input"] != str(input_file.resolve()) or previous["hotel_mode"] != args.hotel_mode
                    or previous.get("source_sha256") != source_digest):
                raise ValueError("Отчёт повторной обработки относится к другому входу или режиму")
            converted = {item["key"]: item for item in previous["records"]
                         if item["status"] == "CONVERTED" and item.get("partner_url")}
        if args.hotel_mode:
            rows = input_file.read_text(encoding="utf-8").splitlines()
            has_input = any(parsed and parsed[3] for parsed in map(parse_hotel_city_line, rows))
        else:
            items = read_collection_urls_file(input_file)
            has_input = bool(items)
        if not has_input:
            logger.error("Нет URL для конвертации")
            return 2
        from link_converter import get_partner_link, login, manual_login

        def link_for_row(_driver, source, sub_id, cache):
            nonlocal driver
            if driver is None:
                init_selenium()
                driver = browser.build_driver(eager=True)
                if args.manual_login:
                    manual_login(driver, wait_for_browser=args.wait_for_browser_login)
                else:
                    login(driver, force_login=args.force_login, interactive=not args.noninteractive)
            return get_partner_link(driver, source, sub_id, cache)

        statuses = []
        if args.hotel_mode:
            output_file = run_hotel_city_converter_mode(input_file, driver, {}, link_for_row, statuses,
                                                        args.output, previous=converted)
        else:
            results = convert_collection_urls(driver, items, {}, link_for_row, statuses, converted)
            output_file = save_results(results, OUTPUT_DIR, args.output)
        report_path = output_file.with_suffix(".json")
        report_path.write_text(json.dumps({"input": str(input_file.resolve()), "hotel_mode": args.hotel_mode,
                                           "source_sha256": source_digest,
                                           "records": statuses}, ensure_ascii=False, indent=2), encoding="utf-8")
        succeeded = sum(row["status"] == "CONVERTED" for row in statuses)
        logger.info("Партнёрских ссылок: %s из %s. Статусы: %s", succeeded, len(statuses), report_path)
        return 130 if stop_requested() else (0 if statuses and succeeded == len(statuses) else 2)
    except AuthorizationRequired as error:
        logger.error("Требуется ручной вход Travelpayouts: %s", error)
        return 3
    except Exception as error:
        logger.error("Конвертация не завершена: %s", type(error).__name__)
        if isinstance(error, ValueError):
            logger.error("%s", error)
        return 2
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception as error:
                logger.warning("Не удалось закрыть браузер: %s", type(error).__name__)

if __name__ == "__main__":
    raise SystemExit(main())
