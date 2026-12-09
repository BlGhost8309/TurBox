"""Parsing of the human-readable collection search configuration.

This module deliberately contains no Selenium code. It can be unit-tested
without opening a browser or touching OnlineTours.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

logger = logging.getLogger(__name__)

DEFAULT_CONFIG = {
    "search_min_price_data": False,
}


def smart_split(line: str, delimiter: str = "|") -> List[str]:
    """Split by delimiter while ignoring delimiters inside parentheses."""
    result: List[str] = []
    current: List[str] = []
    depth = 0
    for char in line:
        if char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("Лишняя закрывающая скобка")
            current.append(char)
        elif char == delimiter and depth == 0:
            result.append("".join(current))
            current = []
        else:
            current.append(char)
    if depth:
        raise ValueError("Не закрыта скобка")
    result.append("".join(current))
    return result


def split_filters_aware(filter_str: str) -> List[str]:
    """Split filter text by | while preserving | inside parentheses."""
    return smart_split(filter_str, "|")


def read_sections(path: Path) -> Dict[str, List[str]]:
    if not path.exists():
        raise FileNotFoundError(f"Не найден {path}")

    sections: Dict[str, List[str]] = {}
    current = None

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.upper() in ("ПАРАМЕТРЫ", "ЗАПРОСЫ"):
            current = line.upper()
            sections[current] = []
            continue
        if current:
            sections[current].append(line)

    return sections


def parse_config_parameters(sections: Dict[str, List[str]]) -> Dict[str, Any]:
    params = sections.get("ПАРАМЕТРЫ", [])
    config = DEFAULT_CONFIG.copy()

    for line in params:
        if line.startswith("searchMinPriceData="):
            val = line.split("=", 1)[1].strip().lower()
            if val not in {"true", "false"}:
                raise ValueError("searchMinPriceData принимает true или false")
            config["search_min_price_data"] = val == "true"
        else:
            raise ValueError(f"Неизвестный параметр: {line.split('=', 1)[0]}")

    return config


def parse_extra_filters(filter_str: str) -> Dict[str, Any]:
    """Parse price, rating, meal and sorting filters from the legacy text DSL."""
    result: Dict[str, Any] = {
        "price_min": None,
        "price_max": None,
        "rating": None,
        "meal_ids": [],
        "sort": "popularity",
    }

    if not filter_str:
        return result

    meal_map = {
        "Всё включено": "739",
        "Ультра всё включено": "740",
        "3-разовое": "3",
        "2-разовое": "731",
        "Завтраки": "730",
    }

    for part in split_filters_aware(filter_str):
        part = part.strip()
        if part.startswith("цена:"):
            price_part = part[5:].strip()
            if price_part in {"", "-"}:
                raise ValueError("Укажите нижнюю или верхнюю границу цены")
            if "-" in price_part:
                min_str, max_str = price_part.split("-", 1)
                if min_str:
                    result["price_min"] = int(min_str)
                if max_str:
                    result["price_max"] = int(max_str)
            elif price_part:
                result["price_min"] = int(price_part)
        elif part.startswith("рейтинг:"):
            rating_val = int(part[8:].strip())
            if 5 <= rating_val <= 9:
                result["rating"] = rating_val
            else:
                raise ValueError("Рейтинг должен быть целым числом от 5 до 9")
        elif part.startswith("сортировка:"):
            sort_val = part[11:].strip().lower()
            if sort_val == "цена":
                result["sort"] = "price"
            elif sort_val == "популярность":
                result["sort"] = "popularity"
            else:
                raise ValueError("Сортировка должна быть по цене или популярности")
        elif part.startswith("питание:"):
            meal_part = part[8:].strip()
            if meal_part.startswith("(") and meal_part.endswith(")"):
                meal_part = meal_part[1:-1]
                for meal in meal_part.split("|"):
                    meal = meal.strip()
                    if meal in meal_map:
                        result["meal_ids"].append(meal_map[meal])
                    elif meal:
                        raise ValueError(f"Неизвестный тип питания: {meal}")
            else:
                raise ValueError("Перечислите типы питания в скобках")
        else:
            raise ValueError(f"Неизвестный фильтр: {part}")

    low, high = result["price_min"], result["price_max"]
    if any(n is not None and n <= 0 for n in (low, high)) or (
        low is not None and high is not None and low > high
    ):
        raise ValueError("Неверные границы цены")

    return result


def parse_config_links(sections: Dict[str, List[str]], *, earliest: date | None = None) -> List[Tuple]:
    """Parse all entries from the ЗАПРОСЫ section preserving legacy tuple shape."""
    links = sections.get("ЗАПРОСЫ", [])
    requests: List[Tuple] = []

    for row, line in enumerate(links, 1):
        line = line.strip()
        if not line:
            continue

        extra_filters: Dict[str, Any] = {}
        parts = smart_split(line)

        if len(parts) < 5:
            raise ValueError(f"Запрос #{row}: требуется не менее пяти полей")

        if len(parts) > 5:
            try:
                extra_filters = parse_extra_filters("|".join(parts[5:]))
            except ValueError as error:
                raise ValueError(f"Запрос #{row}: {error}") from error

        city, country = (value.strip() for value in parts[:2])
        if any(not value or ',' in value for value in (city, country)):
            raise ValueError(f"Запрос #{row}: укажите город и направление без запятых")
        date_range_str = parts[2]
        nights_part = parts[3]
        adults_part = parts[4]

        if "-" in date_range_str:
            start_str, end_str = date_range_str.split("-", 1)
            start_date = datetime.strptime(start_str.strip(), "%d.%m.%Y")
            end_date = datetime.strptime(end_str.strip(), "%d.%m.%Y")
        else:
            start_date = datetime.strptime(date_range_str.strip(), "%d.%m.%Y")
            end_date = start_date

        if start_date > end_date or (earliest is not None and start_date.date() < earliest):
            raise ValueError(f"Запрос #{row}: даты должны идти по порядку и не начинаться в прошлом")

        nights_match = re.fullmatch(r"ночей:(\d+)(?:-(\d+))?", nights_part.strip(), re.IGNORECASE)
        if not nights_match:
            raise ValueError(f"Запрос #{row}: неверный формат ночей")
        nights_min = int(nights_match.group(1))
        nights_max = int(nights_match.group(2)) if nights_match.group(2) else nights_min
        if not 1 <= nights_min <= nights_max:
            raise ValueError(f"Запрос #{row}: укажите положительный диапазон ночей по порядку")

        adults_match = re.fullmatch(r"взрослых:(\d+)", adults_part.strip(), re.IGNORECASE)
        if not adults_match:
            raise ValueError(f"Запрос #{row}: неверный формат числа взрослых")
        adults = int(adults_match.group(1))
        if adults != 2:
            raise ValueError(f"Запрос #{row}: обычный поиск поддерживает только 2 взрослых")

        requests.append(
            (city, country, start_date, end_date, nights_min, nights_max, adults, extra_filters)
        )

    return requests


def build_filtered_url(base_url: str, filters: Dict[str, Any]) -> str:
    """Apply OnlineTours filter query parameters without browser interaction."""
    parsed = urlparse(base_url)
    overrides = {}
    for field, query_key in (("sort", "sort"), ("price_min", "price_from"),
                             ("price_max", "price_to"), ("rating", "rating")):
        if filters.get(field) is not None:
            overrides[query_key] = filters[field]
    pairs = [
        (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in overrides and not (key.startswith("meal_type") and "meal_ids" in filters)
    ]
    pairs.extend(overrides.items())
    pairs.extend(("meal_type[]", meal) for meal in filters.get("meal_ids", []))
    # Keep bracketed parameter names compatible with existing OnlineTours links.
    return urlunparse(parsed._replace(query=urlencode(pairs, safe="[]")))
