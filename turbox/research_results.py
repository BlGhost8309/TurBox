"""Summaries of original and current local research jobs."""
import re

from turbox.jobs import read_json


FINISH_LABELS = {
    "stopped": "Остановлено пользователем",
    "interrupted": "Прервано при перезапуске приложения",
    "review_limit": "Достигнут заданный лимит",
    "end_confirmed": "Все доступные отзывы обработаны",
    "explicit_empty": "У отеля нет отзывов",
    "review_errors": "Сбор завершён с ошибками отдельных отзывов",
    "repeated_parse_error": "Систематическая ошибка разбора",
    "repeated_network_error": "Систематическая сетевая ошибка",
    "network_error": "Сетевая ошибка",
    "parse_error": "Ошибка разбора страницы",
    "access_restricted": "Источник ограничил доступ",
    "pagination_unconfirmed": "Конец списка не подтверждён",
    "retry_batch_finished": "Повторная обработка завершена",
    "ambiguous": "Требуется уточнить отель",
    "not_found": "Подходящий отель не найден",
    "synthetic_demo": "Синтетический пример",
    "error": "Ошибка выполнения",
}


def hotel_reason(row):
    collection = row.get("collection", {})
    return collection.get("stop_reason") or row.get("reason") or row.get("status")


def finish_reason(path, status):
    if status in {"stopped", "interrupted"}:
        return status
    outcomes = read_json(path / "collection.json", [])
    reasons = {hotel_reason(row) for row in outcomes}
    for reason in ("access_restricted", "repeated_network_error", "repeated_parse_error", "network_error",
                   "parse_error", "error", "ambiguous", "not_found", "pagination_unconfirmed",
                   "review_errors", "retry_batch_finished", "review_limit", "end_confirmed", "explicit_empty"):
        if reason in reasons:
            return reason
    return "error" if status == "failed" else None


def result_rows(path, *, include_errors=False):
    results = []
    for row in read_json(path / "collection.json", []):
        display = dict(row)
        identity = row.get("hotel_id")
        if identity and re.fullmatch(r"al\d+", identity):
            directory = path / "hotels" / identity
            info = read_json(directory / "hotel.json", {})
            if info.get("name"):
                display["name"] = info["name"]
            if collection := read_json(directory / "collection.json", row.get("collection")):
                report = dict(collection)
                report["error_count"] = len(report.get("errors", []))
                report["retryable"] = report.get("retryable", len({error["review_id"] for error in report.get("errors", []) if error.get("review_id")}))
                if not include_errors:
                    report.pop("errors", None)
                display["collection"] = report
        reason = hotel_reason(display)
        display["reason"] = reason
        display["reason_label"] = FINISH_LABELS.get(reason)
        legacy_stop_message = str(display.get("message") or "").startswith("Сбор остановлен:")
        if reason == "stopped" or (reason in {"repeated_parse_error", "repeated_network_error"} and legacy_stop_message):
            display.pop("message", None)
        results.append(display)
    return results


def history_summary(path, state):
    rows = result_rows(path)
    if not rows:
        request = read_json(path / "request.json", {})
        rows = request.get("items", [])
    identities = {}
    for row in rows:
        identities.setdefault(row.get("hotel_id") or row["name"], row)
    reviews = sum(row.get("collection", {}).get("full", 0) + row.get("collection", {}).get("incomplete", 0)
                  for row in identities.values())
    return {"names": [row["name"] for row in identities.values()], "hotel_count": len(identities),
            "review_count": reviews, "complete": bool(rows) and all(row.get("collection", {}).get("complete") for row in rows),
            "reason": FINISH_LABELS.get(state.get("reason") or finish_reason(path, state["status"])),
            "export": any(path.glob("*.zip")) or any((path / "exports").glob("*.zip"))}
