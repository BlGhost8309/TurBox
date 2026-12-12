"""Site-independent helpers for hotel-by-city mode."""
from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List
from urllib.parse import parse_qs, unquote, urlparse

from turbox.paths import CONFIG_DIR

logger = logging.getLogger(__name__)

def hotel_search_url(url: str) -> str:
    """Keep search inputs and drop the previous response's price and polling state."""
    parsed = urlparse(url)
    derived = {"cheapest_price", "last_polling_time", "status"}
    query = "&".join(pair for pair in parsed.query.split("&")
                     if unquote(pair.partition("=")[0]) not in derived)
    return parsed._replace(query=query).geturl()


def validate_hotel_url(url: str, *, earliest: date | None = None) -> None:
    parsed = urlparse(url)
    if (parsed.scheme not in {"http", "https"} or parsed.netloc.lower() not in
            {"onlinetours.ru", "www.onlinetours.ru"} or not parsed.path.startswith("/oteli/")
            or not parsed.path.removeprefix("/oteli/").strip("/")):
        raise ValueError("Укажите ссылку OnlineTours на конкретный отель (/oteli/…)")
    params = parse_qs(parsed.query, keep_blank_values=True)
    adults = int(params.get("adults", ["2"])[0])
    kids = int(params.get("kids", ["0"])[0])
    ages = [int(age) for age in params.get("kids_ages[]", []) if age]
    if adults < 1 or kids < 0 or len(ages) != kids or any(not 0 <= age < 18 for age in ages):
        raise ValueError("Некорректный состав туристов в URL отеля")
    nights = [int(params[k][0]) for k in ("duration_from", "duration_to") if k in params]
    if nights and (min(nights) < 1 or nights != sorted(nights)):
        raise ValueError("Некорректный диапазон ночей в URL отеля")
    dates = [date.fromisoformat(params[k][0]) for k in ("start_from", "start_to") if k in params]
    if (dates and dates != sorted(dates)) or (earliest is not None and (not dates or dates[0] < earliest)):
        raise ValueError("Для поиска по отелю укажите актуальные даты по порядку в URL")

def read_hotel_urls_config(path: Path = CONFIG_DIR / "hotel_urls.txt", *, earliest: date | None = None) -> List[str]:
    if not path.exists():
        raise FileNotFoundError(f"Не найден {path}")

    urls: List[str] = []
    for row, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            validate_hotel_url(line, earliest=earliest)
        except ValueError as error:
            raise ValueError(f"Ссылка на отель, строка {row}: {error}") from error
        if line not in urls:
            urls.append(line)

    if not urls:
        raise ValueError("В hotel_urls.txt не найдено ни одной ссылки на отель")
    return urls


def read_departure_cities(path: Path = CONFIG_DIR / "departure_cities.txt", *, unique: bool = False) -> List[str]:
    if not path.exists():
        raise FileNotFoundError(f"Не найден {path}")
    cities = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not unique:
        return cities
    distinct = {}
    for city in cities:
        if city.casefold() in distinct:
            logger.warning("Пропущен повтор города: %s", city)
        else:
            distinct[city.casefold()] = city
    return list(distinct.values())


def parse_hotel_params_from_url(url: str) -> Dict[str, object]:
    """Extract country, dates, nights and tourists from an OnlineTours hotel URL."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query)

    path_parts = parsed.path.strip("/").split("/")
    country_slug = path_parts[1] if len(path_parts) > 1 else "unknown"
    country_map = {
        "turkey": "Турция",
        "egipet": "Египет",
        "tailand": "Таиланд",
        "oae": "ОАЭ",
        "indiya": "Индия",
        "maldivy": "Мальдивы",
        "russia": "Россия",
        "abkhazia": "Абхазия",
    }
    country = country_map.get(country_slug, country_slug.capitalize())

    adults = int(params.get("adults", ["2"])[0])

    duration_from = params.get("duration_from", [None])[0]
    duration_to = params.get("duration_to", [None])[0]
    if duration_from and duration_to:
        nights = f"{duration_from}-{duration_to}" if duration_from != duration_to else duration_from
    else:
        nights = "N/A"

    start_from = params.get("start_from", [None])[0]
    start_to = params.get("start_to", [None])[0]
    if start_from:
        try:
            d_from = datetime.strptime(start_from, "%Y-%m-%d").strftime("%d.%m.%Y")
            d_to = (
                datetime.strptime(start_to, "%Y-%m-%d").strftime("%d.%m.%Y")
                if start_to
                else d_from
            )
            dates = f"{d_from} - {d_to}" if d_from != d_to else d_from
        except ValueError:
            dates = f"{start_from} - {start_to}" if start_to else start_from
    else:
        dates = "Даты не указаны"

    kids_count = int(params.get("kids", ["0"])[0])
    kids_info = f"детей: {kids_count}" if kids_count > 0 else ""

    return {
        "country": country,
        "adults": adults,
        "nights": nights,
        "dates": dates,
        "kids_info": kids_info,
    }
