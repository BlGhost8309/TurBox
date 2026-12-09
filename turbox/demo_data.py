"""Вымышленные данные для локальной ручной приёмки."""
from __future__ import annotations

import json
from datetime import date
from uuid import uuid4

from turbox.jobs import now, write_json


def demo_hotels():
    current_year = date.today().year
    for number, name, count in ((1, "Лазурный берег", 72), (2, "Сосновая бухта", 9), (3, "Северный сад", 2)):
        identity = f"al{number}"
        info = {
            "name": name, "source_id": identity, "source": "synthetic",
            "country": "Вымышленная страна", "resort": "Учебный курорт", "stars": 4,
            "url": f"https://example.invalid/hotel/{identity}", "fetched_at": now(),
            "description": "Вымышленный отель для проверки TurBox.",
            "characteristics": ["Семейный отдых", "Пляж"], "infrastructure": ["Бассейн", "Ресторан"],
            "ratings": {
                "overall": 4.2 + number / 10, "rating_count": 180 if number == 1 else count,
                "categories": {"food": 4.2, "service": 4.1, "accommodation": 4.4},
                "yearly": [{"year": year, "rating": round(3.9 + index * .12, 2), "count": 35}
                           for index, year in enumerate(range(current_year - 5, current_year))]
                if number == 1 else [],
            },
        }
        reviews = []
        for i in range(count):
            year = current_year - 1 - i // 18
            month = i % 12 + 1
            text = (f"Вымышленный отзыв {i+1}. Подогрев воды работал.\n\nО ремонте номера узнали при заселении."
                    if i % 3 == 0 else f"Вымышленный отзыв {i+1}. Хороший пляж и спокойное место.")
            if i == 0:
                month, year = 8, current_year - 1
                text += "\n\nЁлка украшала холл."
            reviews.append({
                "id": f"demo-{number}-{i+1}", "hotel_id": identity, "source": "synthetic",
                "url": f"https://example.invalid/review/{number}-{i+1}", "title": f"Вымышленный отзыв {i+1}",
                "text": text, "text_complete": not (number == 3 and i == 1),
                "rating": None if number == 3 and i == 1 else (2.5, 3.5, 4.5, 5.0)[i % 4],
                "food_rating": 4.0, "accommodation_rating": 4.5, "service_rating": 3.5 + (i % 3) / 2,
                "recommended": i % 4 != 0, "tourist_category": ("Семья", "Пара", "Один")[i % 3],
                "stay_month": f"{year}-{month:02d}", "published_at": f"{year+1}-01-05",
                "review_kind": "mini-review" if i == 1 else "review", "affects_hotel_rating": i != 1,
                "advantages": "Близко к пляжу." if i == 0 else None,
                "disadvantages": "Долго ждали номер." if i == 0 else None,
                "comments": [
                    {"kind": "user_comment", "text": "Вымышленный комментарий. Есть ли горка?"},
                    {"kind": "hotel_response", "text": "Вымышленный ответ. Горка работает утром."},
                ] if i == 0 else [],
            })
        if number == 3:
            reviews[-1].update(stay_month=None, published_at=None, recommended=None)
        item = {"hotel_id": identity, "name": name, "user_price": (89500, 76000, None)[number-1],
                "currency": "RUB" if number < 3 else None,
                "price_source": "user" if number < 3 else None}
        report = {"complete": number < 3, "stop_reason": "synthetic_demo" if number < 3 else "pagination_unconfirmed",
                  "source": "synthetic", "full": sum(row["text_complete"] for row in reviews),
                  "incomplete": sum(not row["text_complete"] for row in reviews)}
        yield item, info, reviews, report


def save_demo_job(jobs_root):
    """Создаёт завершённый офлайн-пример в обычном формате локального задания."""
    key = uuid4().hex
    path = jobs_root / key
    outcomes = []
    for item, info, reviews, report in demo_hotels():
        hotel = path / "hotels" / info["source_id"]
        write_json(hotel / "hotel.json", info)
        write_json(hotel / "collection.json", report)
        (hotel / "reviews.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in reviews),
                                             encoding="utf-8")
        outcomes.append({**item, "status": "success" if report["complete"] else "partial", "collection": report})
    write_json(path / "collection.json", outcomes)
    write_json(path / "request.json", {"synthetic": True})
    write_json(path / "job.json", {"id": key, "kind": "research", "status": "completed", "created": now(),
                                  "stage": "Синтетический набор", "parameters": {"synthetic": True},
                                  "completed": len(outcomes), "total": len(outcomes), "counts": {}})
    return key
