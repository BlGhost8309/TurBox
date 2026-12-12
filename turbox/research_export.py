"""Portable exports built from the same structured records used by analytics."""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
import zipfile
from datetime import datetime
from uuid import uuid4

from turbox.jobs import now, write_json
from turbox.research_results import FINISH_LABELS, hotel_reason

MONTHS = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август",
          "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
LABELS = {
    "winter": "Зима", "spring": "Весна", "summer": "Лето", "autumn": "Осень",
    "insufficient": "Недостаточно данных", "insufficient_data": "Недостаточно данных",
    "low": "Низкая", "medium": "Средняя", "high": "Высокая",
    "improving": "Рост", "declining": "Снижение", "stable": "Стабильный",
    "explicit_empty": "Отзывов нет", "end_confirmed": "Конец списка подтверждён",
    "pagination_unconfirmed": "Конец списка не подтверждён", "review_limit": "Достигнут заданный лимит",
    "access_restricted": "Доступ ограничен", "partial": "Неполный сбор", "stopped": "Остановлен",
    "synthetic_demo": "Синтетический пример", "ambiguous": "Требуется выбор отеля",
    "not_found": "Отель не найден", "error": "Ошибка", "success": "Завершён",
    "repeated_parse_error": "Повторяющаяся ошибка разбора",
    "repeated_network_error": "Повторяющаяся сетевая ошибка",
}


def hotel_directory(name, identity):
    cleaned = re.sub(r"[^\w]+", "_", unicodedata.normalize("NFKC", name)).strip("_")
    return f"hotels/{cleaned[:80] or 'Hotel'}_{identity}"


def label(value):
    return FINISH_LABELS.get(value, LABELS.get(value, value))


def table(headers, rows):
    return "\n".join([
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(md(value).replace("|", "&#124;").replace("\n", " ") for value in row) + " |"
          for row in rows),
    ])


def hotel_info_md(info, item, report):
    ratings = info.get("ratings") or {}
    price = item.get("user_price")
    fields = [
        ("TopHotels ID", info["source_id"]), ("Страна", info.get("country")),
        ("Регион", info.get("region")), ("Курорт", info.get("resort")), ("Звёзды", info.get("stars")),
        ("Цена пользователя", " ".join(str(x) for x in (price, item.get("currency")) if x is not None)
         if price is not None else None),
        ("Официальный рейтинг", ratings.get("overall")), ("Количество оценок", ratings.get("rating_count")),
        ("Сохранено отзывов при сборе", report.get("full", 0) + report.get("incomplete", 0)
         if "full" in report or "incomplete" in report else None),
        ("Рекомендуют, % по данным источника", ratings.get("recommend_percent")),
        ("Данные получены", info.get("fetched_at")), ("Окончание сбора", label(report.get("stop_reason"))),
        ("Источник", info["url"]),
    ]
    parts = [f"# {md(info['name'])}", "\n".join(f"- {title}: {md(value)}" for title, value in fields if value is not None)]
    categories = ratings.get("categories") or {}
    for key, title in (("food", "Питание"), ("service", "Обслуживание"), ("accommodation", "Размещение")):
        if categories.get(key) is not None:
            parts[1] += f"\n- {title}: {md(categories[key])}"
    if yearly := ratings.get("yearly"):
        parts += ["## Официальные годовые оценки", table(("Год", "Рейтинг", "Оценок"),
                   ((row["year"], row["rating"], row["count"]) for row in yearly))]
    for key, title in (("description", "Описание"), ("characteristics", "Характеристики"), ("infrastructure", "Инфраструктура")):
        value = info.get(key)
        if value:
            parts += [f"## {title}", "\n".join(f"- {md(entry)}" for entry in value) if isinstance(value, list) else md(value)]
    return "\n\n".join(parts)


def md(value):
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value if value is not None else "—").replace("<", "&lt;").replace(">", "&gt;")


def cell(value):
    if value is None:
        return ""
    value = str(value)
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value


def review_md(review, fragments=False):
    fields = (("Период отдыха", review.get("stay_date") or review.get("stay_month")),
              ("Публикация", review.get("published_at")), ("Оценка", review.get("rating")),
              ("Питание", review.get("food_rating")), ("Сервис", review.get("service_rating")),
              ("Размещение", review.get("accommodation_rating")), ("Категория", review.get("tourist_category")),
              ("Рекомендует", {True: "Да", False: "Нет"}.get(review.get("recommended"))),
              ("Полный текст", "да" if review.get("text_complete") else {
                  "absent": "отсутствие подтверждено", "extraction_error": "ошибка извлечения",
              }.get(review.get("text_status"), "не подтверждён")))
    chunks = [f"## Отзыв {md(review['id'])}", md(review.get("title") or ""),
              *(f"- {label}: {md(value)}" for label, value in fields if value is not None)]
    if fragments:
        for fragment in review.get("fragments", []):
            kind = {"review": "отзыв", "user_comment": "комментарий", "hotel_response": "ответ отеля"}.get(fragment["kind"], "текст")
            chunks += [f"### Фрагмент ({kind})", md(fragment["text"])]
    else:
        for title, field in (("Текст", "text"), ("Достоинства", "advantages"), ("Недостатки", "disadvantages")):
            if review.get(field):
                chunks += [f"### {title}", md(review[field])]
        for comment in review.get("comments", []):
            chunks += ["### Ответ отеля" if comment.get("kind") == "hotel_response" else "### Комментарий", md(comment.get("text"))]
    chunks.append(f"Источник: {review['url']}")
    return "\n\n".join(chunks)


def reviews_md(info, reviews, fragments=False):
    return f"# {md(info['name'])}\n\nИсточник: {info['url']}\n\n" + "\n\n---\n\n".join(
        review_md(row, fragments) for row in reviews)


def archive_name(hotels, parameters):
    single = len(hotels) == 1
    title = hotels[0][1]["name"] if single else f"{len(hotels)}_Hotels"
    safe = re.sub(r"[^\w]+", "_", unicodedata.normalize("NFKC", title)).strip("_")[:65] or "Hotel"
    mode = "_Statistics" if parameters.get("statistics_only") else "_Fragments" if parameters.get("fragments") else "_Reviews"
    return f"TurBox_{safe}{mode}_{datetime.now():%Y-%m-%d_%H%M}_{uuid4().hex[:12]}.zip"


def export(output, source_job, parameters, hotels, outcomes, *, sidecars=True):
    manifest = {"format_version": 1, "job_id": source_job, "generated": now(),
                "parameters": parameters, "sources": ["synthetic"] if parameters.get("synthetic") else ["https://tophotels.ru/"],
                "outcomes": outcomes, "hotels": [], "files": []}
    comparison = ["# Статистика отелей", "Официальный рейтинг и пользовательская выборка приведены отдельно.",
                  "| Отель | Официальный рейтинг | Отзывов в выборке | Оценок | Средняя выборки |", "| --- | --- | --- | --- | --- |"]
    csv_buffer = io.StringIO(newline="")
    csv_out = csv.writer(csv_buffer, delimiter=";")
    csv_out.writerow(["Отель", "TopHotels ID", "Цена пользователя", "Валюта", "Официальный рейтинг", "Отзывов", "Статус", "Источник"])
    output.mkdir(parents=True, exist_ok=True)
    filename = "TurBox_Reviews_SYNTHETIC_DEMO.zip" if source_job == "SYNTHETIC_DEMO" else archive_name(hotels, parameters)
    archive_path = output / filename
    stats_rows = []
    selection_scope = "statistics" if parameters.get("statistics_only") else ("fragments" if parameters.get("fragments") else "reviews")
    manifest["payload"] = selection_scope
    filters_applied = {key: value for key, value in parameters.items()
                       if key in {"groups", "match_all", "hotel_ids", "stay_from", "stay_to", "published_from",
                                  "published_to", "months", "rating_min", "rating_max", "category", "month",
                                  "statistics_only", "fragments", "collection_filters", "include_unknown",
                                  "include_unknown_dates", "include_unknown_ratings", "include_comments"}
                       and value is not False and value not in (None, "", [], {})}
    manifest["selection"] = filters_applied
    exported_count = 0 if selection_scope == "statistics" else sum(len(group[2]) for group in hotels)
    summary = ["# Сводка TurBox", f"Исходное задание `{source_job}`", f"Дата выгрузки {manifest['generated']}",
               "## Состав выгрузки",
               f"Отелей в выгрузке {len(hotels)}. Отзывов в выборке {sum(len(group[2]) for group in hotels)}. "
               f"Отзывов с текстом или фрагментами в архиве {exported_count}."]
    if parameters.get("synthetic"):
        summary.append("Все отели, цены, отзывы и рейтинги вымышлены.")
    if filters_applied:
        summary.append("Параметры исходного сбора и экспорта записаны в manifest.json.")
        filter_titles = {"groups": "Темы", "match_all": "Все группы", "hotel_ids": "Отели", "stay_from": "Отдых с",
                         "stay_to": "Отдых до", "published_from": "Публикация с", "published_to": "Публикация до",
                         "months": "Месяцы отдыха", "rating_min": "Оценка от", "rating_max": "Оценка до",
                         "category": "Категория туриста", "fragments": "Экспорт фрагментов",
                         "statistics_only": "Только статистика", "include_unknown": "Неизвестные даты и оценки",
                         "include_unknown_dates": "Неизвестные даты", "include_unknown_ratings": "Неизвестные оценки",
                         "include_comments": "Поиск в обсуждениях"}
        visible_filters = [(filter_titles[key], json.dumps(value, ensure_ascii=False))
                           for key, value in filters_applied.items() if key in filter_titles]
        if visible_filters:
            summary.extend(["### Ограничения выгрузки", table(("Параметр", "Значение"), visible_filters)])
    mode = "w" if source_job == "SYNTHETIC_DEMO" else "x"
    with zipfile.ZipFile(archive_path, mode, compression=zipfile.ZIP_DEFLATED) as archive:
        def put(name, content):
            archive.writestr(name, content)
            manifest["files"].append(name)

        summary.append("### Полнота сбора по отелям в выгрузке")
        for item, info, reviews, report, statistics in hotels:
            identity = info["source_id"]
            if not re.fullmatch(r"al\d+", identity):
                raise ValueError("Некорректный ID отеля в данных выгрузки")
            directory = hotel_directory(info["name"], identity)
            summary.append(f"- {md(info['name'])} ({identity}) · в выборке {len(reviews)} · "
                           f"{md(label(report.get('stop_reason')))} · "
                           f"полнота сбора {'подтверждена' if report.get('complete') else 'не подтверждена'}.")
            exported_reviews = 0 if selection_scope == "statistics" else len(reviews)
            manifest["hotels"].append({"hotel_id": identity, "reviews": len(reviews),
                                       "exported_reviews": exported_reviews, "collection": report, "directory": directory})
            official = statistics["official"].get("overall")
            sample = statistics["sample"]
            csv_out.writerow(map(cell, [info["name"], identity, item.get("user_price"), item.get("currency"),
                                       official, len(reviews), label(report.get("stop_reason")), info["url"]]))
            comparison.append("| " + " | ".join(md(value).replace("|", "\\|") for value in (
                info["name"], official, sample["reviews"], sample["rating_count"], sample["mean"])) + " |")
            stats_rows.append({"hotel_id": identity, "name": info["name"], **statistics})
            put(f"{directory}/hotel_info.json", json.dumps({**info, "user_input": item}, ensure_ascii=False, indent=2))
            put(f"{directory}/hotel_info.md", hotel_info_md(info, item, report))
            put(f"{directory}/collection_info.json", json.dumps(report, ensure_ascii=False, indent=2))
            put(f"{directory}/statistics.json", json.dumps(statistics, ensure_ascii=False, indent=2))
            put(f"{directory}/statistics.md", statistics_md(info["name"], statistics))
            if not parameters.get("statistics_only"):
                fragments = parameters.get("fragments")
                rows = [{key: value for key, value in row.items() if not fragments or key not in {"text", "advantages", "disadvantages", "comments"}} for row in reviews]
                put(f"{directory}/reviews.jsonl", "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
                put(f"{directory}/reviews.md", reviews_md(info, reviews, fragments))
        summary.extend(["## Состояние исходного задания по сбору", f"Строк в исходном списке {len(outcomes)}."])
        included = {info["source_id"] for _, info, _, _, _ in hotels}
        for row in outcomes:
            if row.get("status") != "success":
                scope = "в выгрузке" if row.get("hotel_id") in included else "вне выгрузки"
                reason = hotel_reason(row)
                summary.append(f"- {md(row.get('name'))} ({scope}) · {md(label(reason))}"
                               + (f" · {md(row['message'])}" if row.get("message") and reason != "stopped" else ""))
        summary += ["", "Форматы: `hotels.csv` — сводка, `statistics.*` — статистика, `hotels/` — материалы по идентификаторам.",
                    "Полнота и причины остановки хранятся в `manifest.json` и в `collection_info.json` каждого отеля."]
        statistics_text = "\n".join(comparison) + "\n\n" + "\n\n".join(statistics_md(row["name"], row) for row in stats_rows)
        put("hotels.csv", csv_buffer.getvalue().encode("utf-8-sig"))
        put("statistics.json", json.dumps(stats_rows, ensure_ascii=False, indent=2))
        put("statistics.md", statistics_text)
        put("SUMMARY.md", "\n".join(summary))
        manifest["files"].append("manifest.json")
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    if sidecars:
        write_json(output / "statistics.json", stats_rows)
        (output / "statistics.md").write_text(statistics_text, encoding="utf-8")
        (output / "SUMMARY.md").write_text("\n".join(summary), encoding="utf-8")
    return archive_path


def statistics_md(name, result):
    sample = result["sample"]
    core = result["core"]
    official = result.get("official") or {}
    official_heading = ("### Вымышленный пример официальных данных"
                        if result.get("synthetic") else "### Официальные данные TopHotels")
    lines = [f"## {md(name)}", official_heading,
             f"Общий рейтинг: {md(official.get('overall'))}. Количество оценок: {md(official.get('rating_count'))}."]
    if yearly := official.get("yearly"):
        lines += [table(("Год публикации", "Рейтинг", "Оценок"),
                        ((row["year"], row["rating"], row["count"]) for row in yearly))]
    lines += ["### Статистика выбранных отзывов",
             f"Оценок: {sample['rating_count']} из {sample['reviews']} отзывов.",
             f"Средняя оценка выборки {md(sample['mean'])}. Медиана {md(sample['median'])}.",
             "Охват исходного сбора: " + ("подтверждён." if result["coverage_confirmed"] else "не подтверждён."),
             "Распределение оценок: " + (", ".join(f"{rating} — {count}" for rating, count in sample["distribution"].items()) or "данных нет")]
    lines.append(f"Рекомендуют: {sample.get('recommended', 0)} из {sample.get('recommendation_count', 0)} отзывов с указанием рекомендации.")
    categories = sample.get("categories", {})
    if any(value["count"] for value in categories.values()):
        lines += [table(("Категория", "Оценок", "Средняя"), (
            (title, categories[key]["count"], categories[key]["mean"])
            for key, title in (("food", "Питание"), ("service", "Обслуживание"), ("accommodation", "Размещение"))))]
    if period := result.get("period"):
        start, end = period["stay_from"], period["stay_to"]
        span = f"{start} … {end}" if start else "даты отдыха неизвестны"
        years = ", ".join(map(str, period["core_years"]))
        lines += [f"Период отдыха в общей выборке {span}. Отзывов {sample['reviews']}, "
                  f"без даты отдыха {period['unknown_stay_dates']}.",
                  f"Период месячной и сезонной аналитики Core {years}. Оценок в расчёте {period['core_review_count']}."]
        if sample["reviews"] != period["core_review_count"]:
            lines.append("Core учитывает отзывы с датой отдыха и оценкой, влияющие на рейтинг, в сопоставимых годах.")
    for heading, section in (("По месяцам отдыха", "months"), ("По сезонам отдыха", "seasons")):
        slices = core.get(section, {})
        if slices:
            lines += [f"### {heading}", table(("Период", "Оценок", "Рейтинг", "Достаточность"), (
                (MONTHS[int(key) - 1] if section == "months" else label(key),
                 value["count"], value["rating"], label(value["confidence"])) for key, value in slices.items()))]
    for years in (3, 5):
        trend = core.get(f"trend_{years}y", {})
        lines.append(f"- Динамика за {years} {'года' if years == 3 else 'лет'}: {md(label(trend.get('direction')))}.")
    for finding in core.get("findings", []):
        lines.append(f"- {md(finding.get('text') or finding.get('message') or finding)}")
    return "\n\n".join(lines)
