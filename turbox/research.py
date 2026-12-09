"""Local input, acquisition and offline statistics for the hotel research mode."""
from __future__ import annotations

import csv
import io
import json
import re
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path
from statistics import median
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from turbox.jobs import now, read_json, stop_requested, write_json
from turbox.reviews import deduplicate, extract_reviews, filter_reviews, normalized, search_reviews

BASE = "https://tophotels.ru"
HOTEL_ID = re.compile(r"al\d+", re.I)
REVIEW_PATH = re.compile(r"/review/(\d+)/?")


class SourceError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def public_url(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in {"tophotels.ru", "www.tophotels.ru"}:
        raise ValueError("Допустимы только HTTPS-ссылки TopHotels")
    return url


def hotel_id(value):
    value = value.strip()
    if HOTEL_ID.fullmatch(value):
        return value.lower()
    if value.startswith(("http://", "https://")):
        match = re.fullmatch(r"/hotel/(al\d+)(?:/.*)?", urlsplit(public_url(value)).path, re.I)
        if match:
            return match[1].lower()
        raise ValueError("Ссылка должна вести на отель TopHotels")
    return None


def parse_items(text):
    """Accept saved JSON/CSV plus name, website URL or ID on each line."""
    text = text.lstrip("\ufeff \n\t")
    rows = []
    if text.startswith(("[", "{")):
        value = json.loads(text)
        rows = value if isinstance(value, list) else value.get("items", value.get("hotels", []))
        if not isinstance(rows, list):
            raise ValueError("В JSON нужен массив отелей")
    elif re.match(r"(?i)^(name|hotel_name|hotel_id|название|отель)[,;\t]", text):
        delimiter = next(sep for sep in (";", "\t", ",") if sep in text.splitlines()[0])
        rows = list(csv.DictReader(io.StringIO(text), delimiter=delimiter))
    else:
        for line in text.splitlines():
            line = re.sub(r"^\s*(?:\d+[.)]\s+|[-•]\s+)", "", line).strip()
            if not line:
                continue
            match = re.fullmatch(r"(.+?)[\s,;|–—-]+(?:от\s+)?([\d .\u00a0]+)\s*(₽|руб\.?|RUB|USD|EUR|€|\$)", line, re.I)
            rows.append({"name": match[1].strip(), "price": match[2].strip(), "currency": match[3]} if match else line)
    items, errors = [], []
    for index, row in enumerate(rows, 1):
        if isinstance(row, str):
            row = {"name": row}
        if not isinstance(row, dict):
            errors.append({"row": index, "reason": "Ожидается строка или объект"})
            continue
        name = str(row.get("name") or row.get("hotel_name") or row.get("название") or row.get("отель") or "").strip()
        ref = str(row.get("hotel_id") or row.get("url") or name).strip()
        try:
            identity = hotel_id(ref)
            if not identity and (not name or not any(c.isalpha() for c in name) or re.search(r"https?://|[<>]", name)):
                raise ValueError("Не удалось определить название или TopHotels ID")
        except ValueError as error:
            errors.append({"row": index, "reason": str(error)})
            continue
        items.append({"name": name or identity, "hotel_id": identity, "country": row.get("country"),
                      "resort": row.get("resort"), "user_price": row.get("user_price", row.get("price")),
                      "currency": row.get("currency"), "price_source": "user" if row.get("user_price", row.get("price")) is not None else None,
                      "note": row.get("note"), "input_index": index})
    return {"items": items, "errors": errors}


def filters(options):
    result = {}
    for start, end in (("stay_from", "stay_to"), ("published_from", "published_to")):
        for key in (start, end):
            result[key] = date.fromisoformat(options[key]).isoformat() if options.get(key) else None
        if result[start] and result[end] and result[start] > result[end]:
            raise ValueError("Начало периода не может быть позже конца")
    for key in ("rating_min", "rating_max"):
        value = options.get(key)
        result[key] = float(value) if value not in (None, "") else None
        if result[key] is not None and not 0 <= result[key] <= 5:
            raise ValueError("Оценка должна быть от 0 до 5")
    if result["rating_min"] is not None and result["rating_max"] is not None and result["rating_min"] > result["rating_max"]:
        raise ValueError("Границы оценки заданы в обратном порядке")
    months = options.get("months") or ""
    result["stay_months"] = [int(x) for x in re.split(r"[,;\s]+", months.strip())] if months.strip() else None
    if result["stay_months"] and any(not 1 <= month <= 12 for month in result["stay_months"]):
        raise ValueError("Месяцы должны быть в диапазоне от 1 до 12")
    result["include_unknown_dates"] = result["include_unknown_ratings"] = bool(options.get("include_unknown"))
    return result


class Fetcher:
    """Polite bounded HTTP fetches. Stop on access restrictions."""
    def __init__(self, timeout=20, pause=1.5):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "TurBox/1.0 (permitted TopHotels data collection)"
        self.timeout, self.pause, self.last = timeout, pause, 0.0

    def get(self, url):
        for attempt in range(2):
            time.sleep(max(0, self.pause - (time.monotonic() - self.last)))
            try:
                for _ in range(5):
                    response = self.session.get(public_url(url), timeout=self.timeout, allow_redirects=False)
                    self.last = time.monotonic()
                    if not response.is_redirect:
                        break
                    url = public_url(urljoin(url, response.headers["Location"]))
                    time.sleep(self.pause)
                else:
                    raise SourceError("network_error", "Слишком много перенаправлений")
                low = response.text[:10000].casefold()
                if response.status_code in {401, 403, 429} or any(x in low for x in (
                    "verify you are human", "<title>captcha", "js-challenge-loader", "проверка, что вы не робот")):
                    raise SourceError("access_restricted", f"Источник ограничил доступ (HTTP {response.status_code})")
                if response.status_code == 404:
                    raise SourceError("not_found", "Источник вернул 404")
                if response.status_code >= 500 and not attempt:
                    continue
                if response.status_code >= 400 or not response.text.strip():
                    raise SourceError("network_error", f"Не удалось загрузить страницу (HTTP {response.status_code})")
                if self._needs_rendering(response.text):
                    return self._render(response.url)
                return response
            except requests.RequestException:
                self.last = time.monotonic()
                if attempt:
                    raise SourceError("network_error", "Сетевое соединение не установлено") from None

    def close(self):
        self.session.close()

    @staticmethod
    def _needs_rendering(html):
        soup = BeautifulSoup(html, "html.parser")
        notice = soup.find("noscript")
        return bool(notice and re.search(r"enable javascript|включите javascript", notice.get_text(" ", strip=True), re.I)
                    and not soup.select_one("main h1, .hreview, [itemprop=reviewBody]"))

    def _render(self, url):
        """Рендерит публичную страницу после обычного HTTP-ответа с явным требованием JS."""
        from types import SimpleNamespace

        from selenium import webdriver
        from selenium.common.exceptions import WebDriverException
        from selenium.webdriver.support.ui import WebDriverWait

        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        driver = None
        try:
            driver = webdriver.Chrome(options=options)
            driver.set_page_load_timeout(self.timeout)
            driver.get(public_url(url))
            WebDriverWait(driver, self.timeout).until(
                lambda page: page.execute_script("return document.readyState") == "complete")
            source = driver.page_source
            if re.search(r"verify you are human|js-challenge-loader|проверка, что вы не робот|<title>captcha",
                         source[:10000], re.I):
                raise SourceError("access_restricted", "При отображении страницы источник запросил проверку")
            return SimpleNamespace(text=source, url=public_url(driver.current_url))
        except WebDriverException as error:
            raise SourceError("network_error", "Не удалось отобразить публичную страницу") from error
        finally:
            if driver is not None:
                driver.quit()


def resolve(item, fetcher, confirmed):
    if item["hotel_id"]:
        return item["hotel_id"], []
    key = normalized("|".join(str(item.get(k) or "") for k in ("name", "country", "resort")))
    if key in confirmed:
        return confirmed[key], []
    from core.parser.hotel_parser import TopHotelsParser
    from urllib.parse import urlencode

    query = " ".join(str(item[k]) for k in ("name", "country", "resort") if item.get(k))
    response = fetcher.get(BASE + "/search/?" + urlencode({"q": query}))
    parsed = TopHotelsParser()._extract_search_candidates(response.text, item["name"], item.get("country"))
    candidates = [asdict(candidate) for candidate in parsed]
    exact = [row for row in candidates if normalized(row["name"]) == normalized(item["name"])
             and all(not item.get(k) or normalized(str(item[k])) == normalized(str(row.get(k) or ""))
                     for k in ("country", "resort"))]
    if len(exact) == 1 and (len(candidates) == 1 or item.get("country") or item.get("resort")):
        return hotel_id(exact[0]["url"]), candidates
    return None, candidates


def review_links(html, source):
    soup = BeautifulSoup(html, "html.parser")
    links = {}
    for anchor in soup.select('.hreview a[href], article a[href], [data-review-id] a[href]'):
        url = urljoin(source, anchor["href"])
        match = REVIEW_PATH.fullmatch(urlsplit(url).path)
        if match and urlsplit(url).hostname in {"tophotels.ru", "www.tophotels.ru"}:
            links[match[1]] = BASE + "/review/" + match[1]
    page = int(parse_qs(urlsplit(source).query).get("page", ["1"])[0])
    next_link = soup.select_one('a[rel="next"][href], .pagination-next a[href], a.pagination__next[href]')
    numbered = {}
    for anchor in soup.select('a[href*="page="]'):
        number = parse_qs(urlsplit(anchor['href']).query).get("page", [""])[0]
        if number.isdigit():
            numbered[int(number)] = anchor["href"]
    next_path = next_link["href"] if next_link else numbered.get(page + 1)
    next_url = urljoin(source, next_path) if next_path else None
    explicit_empty = bool(re.search(r"отзывов пока нет|нет отзывов", soup.get_text(" ", strip=True), re.I))
    terminal = bool(soup.select_one('.pagination-next.disabled, [rel="next"][aria-disabled="true"], .pagination__next[aria-disabled="true"]'))
    return links, next_url, any(number > page for number in numbered), explicit_empty, terminal


def verified_review(response, identity, rid):
    soup = BeautifulSoup(response.text, "html.parser")
    # Identity must come from the review's heading/breadcrumb, not arbitrary recommendations.
    anchor_nodes = soup.select('h1 a[href], .rev-grid__hotel a[href], .rev-hotel a[href], '
                               '.bth__breadcrumbs a[href], .breadcrumb a[href], [itemprop="itemReviewed"] a[href], '
                               '.rev-ip a[href*="/hotel/"]')
    identities = {match[1].lower() for a in anchor_nodes
                  if (match := re.match(r"/hotel/(al\d+)(?:/|$)", urlsplit(urljoin(response.url, a['href'])).path, re.I))}
    if identities != {identity}:
        raise SourceError("parse_error", "Принадлежность страницы отелю не подтверждена")
    items = extract_reviews(response.text, response.url, identity, detail=True)
    result = next((row for row in items if row["id"] == rid), None)
    if not result:
        raise SourceError("parse_error", "Текст отзыва не распознан")
    return result


def read_reviews(path):
    if not path.is_file():
        return []
    return deduplicate(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line)


def append_review(path, row):
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row, ensure_ascii=False) + "\n")


def fresh(record, ttl):
    import datetime
    return bool(record and time.time() - datetime.datetime.fromisoformat(record["saved"]).timestamp() < ttl)


def collect_hotel(identity, directory, cache, options, fetcher):
    from core.parser.extractors import extract_hotel_info, extract_rating_summary

    directory.mkdir(parents=True, exist_ok=True)
    cache = cache / identity
    cache.mkdir(parents=True, exist_ok=True)
    url = f"{BASE}/hotel/{identity}"
    info_path = cache / "hotel.json"
    cached = read_json(info_path, {})
    refresh = bool(options.get("refresh"))
    if not refresh and fresh(cached, int(options.get("hotel_ttl", 604800))):
        info = cached["data"]
    else:
        response = fetcher.get(url)
        soup = BeautifulSoup(response.text, "html.parser")
        info = asdict(extract_hotel_info(response.text, url))
        if not info.get("name") or not soup.select_one('h1, [itemtype$="/Hotel"]'):
            raise SourceError("parse_error", "Карточка отеля не распознана")
        summary = asdict(extract_rating_summary(response.text))
        if not summary["yearly"]:
            try:
                summary_page = fetcher.get(url + "/rating")
                official = asdict(extract_rating_summary(summary_page.text))
                summary.update({key: value for key, value in official.items() if value is not None and value != []})
            except SourceError as error:
                if error.status == "access_restricted":
                    raise
        description = soup.select_one('[itemprop="description"], .hotel-description, .hotel-info__description')
        info.update(source_id=identity, url=url, fetched_at=now(), ratings=summary,
                    description=description.get_text("\n", strip=True) if description else None,
                    characteristics=[part.get_text(" ", strip=True) for part in soup.select('[itemprop="amenityFeature"]')])
        write_json(info_path, {"saved": now(), "data": info})
    write_json(directory / "hotel.json", info)
    target = directory / "reviews.jsonl"
    existing = {row["id"]: row for row in read_reviews(target)}
    selection = filters(options)
    limit = int(options["limit"]) if options.get("limit") else None
    if limit is not None and limit < 1:
        raise ValueError("Лимит отзывов должен быть положительным")
    report = {"hotel_id": identity, "pages": 0, "discovered": 0, "attempted": 0, "downloaded": 0, "cache_hits": 0,
              "filtered": 0, "duplicates": 0, "full": 0, "incomplete": 0, "errors": [], "complete": False}
    page_url = url + "/reviews/list?sort=-visitdate"
    pages, seen_ids = set(), set()
    stop = "pagination_unconfirmed"
    while page_url and not stop_requested():
        if page_url in pages or not urlsplit(page_url).path.startswith(f"/hotel/{identity}/reviews"):
            break
        pages.add(page_url)
        try:
            response = fetcher.get(page_url)
        except SourceError as error:
            report["errors"].append({"status": error.status, "message": str(error)})
            stop = error.status
            break
        report["pages"] += 1
        links, next_url, later, empty, terminal = review_links(response.text, response.url)
        if not links and empty and len(pages) == 1:
            stop = "explicit_empty"
            break
        report["duplicates"] += len(set(links) & seen_ids)
        new_links = {rid: link for rid, link in links.items() if rid not in seen_ids}
        seen_ids.update(new_links)
        if not new_links:
            if terminal and not later:
                stop = "end_confirmed"
                break
            if not links or not next_url:
                break
            page_url = next_url
            continue
        report["discovered"] = len(seen_ids)
        for rid, link in new_links.items():
            if stop_requested():
                break
            if rid in existing and existing[rid].get("text_complete"):
                continue
            if rid not in existing and limit is not None and len(existing) >= limit:
                continue
            report["attempted"] += 1
            item_path = cache / f"review_{rid}.json"
            stored = read_json(item_path, {})
            try:
                if not refresh and stored.get("data", {}).get("text_complete") and fresh(stored, int(options.get("review_ttl", 1209600))):
                    row = stored["data"]
                    report["cache_hits"] += 1
                else:
                    row = verified_review(fetcher.get(link), identity, rid)
                    if row["text_complete"] or not stored.get("data", {}).get("text_complete"):
                        write_json(item_path, {"saved": now(), "data": row})
                    report["downloaded"] += 1
            except SourceError as error:
                report["errors"].append({"review_id": rid, "status": error.status, "message": str(error)})
                if error.status == "access_restricted":
                    stop = error.status
                    break
                continue
            if not filter_reviews([row], **selection):
                report["filtered"] += 1
                continue
            row = {**row, "comments": [c for c in row.get("comments", []) if options.get(
                "replies" if c.get("kind") == "hotel_response" else "comments")]}
            if any(old["id"] != rid and normalized(old.get("text") or "") == normalized(row.get("text") or "")
                   and old.get("stay_month") == row.get("stay_month") and row.get("text")
                   for old in existing.values()):
                report["duplicates"] += 1
                continue
            previous = existing.get(rid)
            if previous is None or row["text_complete"] or len(row["text"]) > len(previous["text"]):
                append_review(target, row)
                existing[rid] = row
        if stop == "access_restricted":
            break
        if limit is not None and len(existing) >= limit:
            stop = "review_limit"
            break
        if not next_url:
            # Terminal page without an explicit total cannot certify exhaustiveness.
            stop = "end_confirmed" if terminal and not later else "pagination_unconfirmed"
            break
        page_url = next_url
    rows = deduplicate(existing.values())
    report["duplicates"] += len(existing) - len(rows)
    report["full"] = sum(bool(row["text_complete"]) for row in rows)
    report["incomplete"] = len(rows) - report["full"]
    stop = "stopped" if stop_requested() else stop
    report.update(stop_reason=stop, complete=stop in {"explicit_empty", "end_confirmed"}
                  and not report["errors"] and not report["incomplete"])
    write_json(directory / "collection.json", report)
    return report


def statistics(info, reviews, options, complete=False):
    from core.analyzer import analyze_hotel
    from core.models import HotelData

    stays = []
    for review in reviews:
        month = review.get("stay_month")
        if month and review.get("rating") is not None:
            stays.append({"rating": review["rating"], "stay_year": int(month[:4]), "stay_month": int(month[5:7]),
                          "review_id": review["id"], "published_at": review.get("published_at"),
                          "review_kind": review.get("review_kind"), "affects_hotel_rating": review.get("affects_hotel_rating"),
                          "recommendation": {True: "recommend", False: "not_recommend"}.get(review.get("recommended"), "unknown"),
                          "stay_verified": review.get("stay_verified"), "categories": {key: review.get(f"{key}_rating")
                                                                  for key in ("food", "service", "accommodation")}})
    hotel = {key: info[key] for key in ("name", "source_id", "country", "region", "resort", "stars", "url", "opened_year", "renovated_year") if key in info}
    source = {"reviews_complete": complete, "rating_sample_validated": None,
              "rating_sample_warnings": ["Пользовательская выборка отзывов, не официальный охват"]}
    data = HotelData.from_dict({"hotel": hotel, "ratings": info.get("ratings"), "stays": stays, "source": source})
    report = analyze_hotel(data, target_month=int(options["month"]) if options.get("month") else None)
    scores = [row["rating"] for row in reviews if row.get("rating") is not None]
    distribution = {str(score): scores.count(score) for score in sorted(set(scores))}
    recommendations = [row["recommended"] for row in reviews if row.get("recommended") is not None]
    category_stats = {}
    for key in ("food", "service", "accommodation"):
        values = [row[f"{key}_rating"] for row in reviews if row.get(f"{key}_rating") is not None]
        category_stats[key] = {"count": len(values), "mean": sum(values) / len(values) if values else None}
    return {"official": info.get("ratings", {}), "core": report.to_dict(), "sample": {
        "reviews": len(reviews), "rating_count": len(scores), "distribution": distribution,
        "mean": sum(scores) / len(scores) if scores else None, "median": median(scores) if scores else None,
        "min": min(scores) if scores else None, "max": max(scores) if scores else None,
        "positive_ge_4": sum(score >= 4 for score in scores), "negative_lt_3": sum(score < 3 for score in scores),
        "recommended": sum(recommendations), "recommendation_count": len(recommendations), "categories": category_stats},
        "parameters": options, "coverage_confirmed": complete}


def select_reviews(rows, options):
    selected = filter_reviews(rows, **filters(options))
    if options.get("category"):
        selected = [row for row in selected if normalized(row.get("tourist_category") or "") == normalized(options["category"])]
    groups = {f"Тема {i+1}": list(words) for i, words in enumerate(options.get("groups", []))}
    if not groups:
        return selected, None
    report = search_reviews(selected, groups, "all" if options.get("match_all") else "any",
                            limit=len(selected), include_comments=bool(options.get("include_comments")))
    by_id = {row["id"]: row for row in report["items"]}
    return [{**row, "fragments": by_id[row["id"]]["fragments"]} for row in selected if row["id"] in by_id], report
