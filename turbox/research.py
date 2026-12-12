"""Local input, acquisition and offline statistics for the hotel research mode."""
from __future__ import annotations

import csv
import io
import json
import re
import time
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from statistics import median
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from turbox.jobs import now, read_json, stop_requested, write_json
from turbox.research_attempts import ReviewAttempts
from turbox.reviews import deduplicate, extract_reviews, filter_reviews, normalized, search_reviews

BASE = "https://tophotels.ru"
HOTEL_ID = re.compile(r"al\d+", re.I)
REVIEW_PATH = re.compile(r"/review/(\d+)/?")
ACCESS_MARKERS = ("verify you are human", "<title>captcha", "js-challenge-loader",
                  "проверка, что вы не робот", "servicepipe.tech/static/checkjs", "<title>access denied")



class SourceError(RuntimeError):
    def __init__(self, status, message, *, kind=None):
        super().__init__(message)
        self.status = status
        self.kind = kind or status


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
    text = text.lstrip("\ufeff")
    content = text.lstrip()
    rows = []
    line_numbers = None
    if content.startswith(("[", "{")):
        value = json.loads(content)
        rows = value if isinstance(value, list) else value.get("items", value.get("hotels", []))
        if not isinstance(rows, list):
            raise ValueError("В JSON нужен массив отелей")
    elif re.match(r"(?i)^(name|hotel_name|hotel_id|название|отель)[,;\t]", content):
        delimiter = next(sep for sep in (";", "\t", ",") if sep in content.splitlines()[0])
        reader = csv.DictReader(io.StringIO(content), delimiter=delimiter)
        line_numbers = []
        for row in reader:
            rows.append(row)
            line_numbers.append(reader.line_num + text[:len(text) - len(content)].count("\n"))
    else:
        line_numbers = []
        for line_number, line in enumerate(text.splitlines(), 1):
            line = re.sub(r"^\s*(?:\d+[.)]\s+|[-•]\s+)", "", line).strip()
            if not line:
                continue
            line_numbers.append(line_number)
            match = re.fullmatch(r"(.+?)[\s,;|–—-]+(?:от\s+)?([\d .\u00a0]+)\s*(₽|руб\.?|RUB|USD|EUR|€|\$)", line, re.I)
            rows.append({"name": match[1].strip(), "price": match[2].strip(), "currency": match[3]} if match else line)
    if line_numbers is None:
        line_numbers = range(1, len(rows) + 1)
    items, errors = [], []
    for index, (line_number, row) in enumerate(zip(line_numbers, rows), 1):
        if isinstance(row, str):
            row = {"name": row}
        if not isinstance(row, dict):
            errors.append({"row": line_number, "reason": "Ожидается строка или объект"})
            continue
        name = str(row.get("name") or row.get("hotel_name") or row.get("название") or row.get("отель") or "").strip()
        ref = str(row.get("hotel_id") or row.get("url") or name).strip()
        try:
            identity = hotel_id(ref)
            if not identity and (not name or not any(c.isalpha() for c in name) or re.search(r"https?://|[<>]", name)):
                raise ValueError("Не удалось определить название или TopHotels ID")
        except ValueError as error:
            errors.append({"row": line_number, "reason": str(error)})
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
    months = options.get("months") or []
    if isinstance(months, str):
        months = re.split(r"[,;\s]+", months.strip()) if months.strip() else []
    result["stay_months"] = sorted({int(month) for month in months}) or None
    if result["stay_months"] and any(not 1 <= month <= 12 for month in result["stay_months"]):
        raise ValueError("Месяцы должны быть в диапазоне от 1 до 12")
    for key in ("include_unknown_dates", "include_unknown_ratings"):
        result[key] = bool(options.get(key, options.get("include_unknown")))
    return result


class Fetcher:
    """Polite bounded HTTP fetches. Stop on access restrictions."""
    def __init__(self, timeout=20, pause=1.5):
        from core.fetchers.http_fetcher import HttpFetcher

        self.session = HttpFetcher().session
        self.timeout, self.pause, self.last = timeout, pause, 0.0
        self.progress = None

    def network_log(self, url, attempt, started, *, http=None, error=None, retry=False, outcome=None):
        parsed = urlsplit(url)
        safe_url = f"{parsed.scheme}://{parsed.hostname}{parsed.path}"
        stage = self.progress.state.get("stage", "TopHotels") if self.progress else "TopHotels"
        details = [f"этап={stage}", f"url={safe_url}", f"попытка={attempt}", f"время={time.monotonic()-started:.2f} с"]
        if http is not None:
            details.append(f"HTTP={http}")
        if error is not None:
            if isinstance(error, requests.exceptions.ConnectTimeout):
                details.append("таймаут=подключение")
            elif isinstance(error, requests.exceptions.ReadTimeout):
                details.append("таймаут=чтение")
            message = re.sub(r"https?://[^\s'\")]+", "[URL]", str(error))
            message = re.sub(r"(?i)(url:\s*)[^\s)]+", r"\1[путь]", message)
            message = re.sub(r"(?i)(password|token|key|cookie|authorization|signature)\s*[=:]\s*[^\s&]+",
                             r"\1=[скрыто]", message)
            details.extend((type(error).__name__, " ".join(message.split())[:350]))
        if outcome:
            details.append(f"итог={outcome}")
        if retry:
            details.append("повтор: временная сетевая ошибка")
        print(f"{now()} — HTTP TopHotels · " + " · ".join(details), flush=True)

    @staticmethod
    def check_stop():
        if stop_requested():
            raise SourceError("stopped", "Сбор остановлен пользователем")

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        self.check_stop()
        while (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(remaining, 0.2))
            self.check_stop()

    def get(self, url):
        for attempt in (1, 2):
            if attempt == 2 and self.progress:
                self.progress.retry()
            self.wait(max(0, self.pause - (time.monotonic() - self.last)))
            if self.progress:
                self.progress.network(True)
            target = url
            started = time.monotonic()
            response = None
            try:
                for _ in range(5):
                    response = None
                    response = self.session.get(public_url(target), timeout=self.timeout, allow_redirects=False)
                    self.last = time.monotonic()
                    if not response.is_redirect:
                        break
                    try:
                        target = public_url(urljoin(target, response.headers["Location"]))
                    except (KeyError, ValueError) as error:
                        raise SourceError("network_error", "Некорректное перенаправление TopHotels") from error
                    self.check_stop()
                else:
                    raise SourceError("network_error", "Слишком много перенаправлений")
                low = response.text[:10000].casefold()
                if response.status_code in {401, 403, 429} or any(marker in low for marker in ACCESS_MARKERS):
                    raise SourceError("access_restricted", f"Источник ограничил доступ (HTTP {response.status_code})")
                if response.status_code == 404:
                    raise SourceError("not_found", "Источник вернул 404")
                if 500 <= response.status_code < 600 and attempt == 1:
                    self.network_log(target, attempt, started, http=response.status_code, retry=True)
                    continue
                if response.status_code >= 400 or not response.text.strip():
                    raise SourceError("network_error", f"Не удалось загрузить страницу (HTTP {response.status_code})")
                self.check_stop()
                if self._needs_rendering(response.text, response.url):
                    return self._render(response.url)
                return response
            except requests.RequestException as error:
                self.last = time.monotonic()
                retry = attempt == 1 and not isinstance(error, requests.exceptions.SSLError)
                self.network_log(target, attempt, started, error=error, retry=retry, outcome=None if retry else "network_error")
                if not retry:
                    if isinstance(error, requests.exceptions.ConnectTimeout):
                        message = "Истекло время подключения к TopHotels"
                    elif isinstance(error, requests.exceptions.ReadTimeout):
                        message = "TopHotels не ответил в установленный срок"
                    elif isinstance(error, requests.exceptions.SSLError):
                        message = "Не удалось проверить TLS-соединение с TopHotels"
                    else:
                        message = "Не удалось соединиться с TopHotels"
                    raise SourceError("network_error", message) from error
            except SourceError as error:
                self.network_log(target, attempt, started, http=response.status_code if response is not None else None,
                                 error=error, outcome=error.status)
                raise
            finally:
                if self.progress:
                    self.progress.network(False)

    def close(self):
        self.session.close()

    @staticmethod
    def _needs_rendering(html, url=""):
        soup = BeautifulSoup(html, "html.parser")
        notice = soup.find("noscript")
        detail = REVIEW_PATH.fullmatch(urlsplit(url).path)
        content = soup.select_one(".js-review-text, [itemprop=reviewBody], .review__text" if detail
                                  else "main h1, .hreview, [itemprop=reviewBody]")
        return bool(notice and re.search(r"enable javascript|включите javascript", notice.get_text(" ", strip=True), re.I)
                    and not (content and content.get_text(strip=True)))

    def _render(self, url, ready=None):
        """Рендерит публичную страницу после обычного HTTP-ответа с явным требованием JS."""
        from types import SimpleNamespace

        from selenium import webdriver
        from selenium.common.exceptions import TimeoutException, WebDriverException
        from selenium.webdriver.support.ui import WebDriverWait

        options = webdriver.ChromeOptions()
        options.page_load_strategy = "eager"
        options.add_argument("--headless=new")
        driver = None
        started = time.monotonic()
        try:
            driver = webdriver.Chrome(options=options)
            driver.set_page_load_timeout(self.timeout)
            driver.get(public_url(url))
            def rendered(page):
                self.check_stop()
                self._check_rendered_access(page.page_source)
                return ready(page.page_source) if ready else page.execute_script(
                    "return document.readyState") == "complete"

            try:
                WebDriverWait(driver, self.timeout).until(rendered)
            except TimeoutException as error:
                if not ready:
                    self.network_log(url, 1, started, error=error, outcome="browser_timeout")
                    raise SourceError("network_error", "Истекло ожидание отображения страницы") from error
            source = driver.page_source
            self._check_rendered_access(source)
            return SimpleNamespace(text=source, url=public_url(driver.current_url))
        except WebDriverException as error:
            self.network_log(url, 1, started, error=error, outcome="browser_error")
            raise SourceError("network_error", "Не удалось отобразить публичную страницу") from error
        finally:
            if driver is not None:
                driver.quit()

    @staticmethod
    def _check_rendered_access(source):
        if any(marker in source[:10000].casefold() for marker in ACCESS_MARKERS):
            raise SourceError("access_restricted", "При отображении страницы источник запросил проверку")

    def render_search(self, url, ready):
        self.check_stop()
        if self.progress:
            self.progress.network(True)
        try:
            return self._render(url, ready)
        finally:
            if self.progress:
                self.progress.network(False)


def confirmation_key(item):
    from turbox.tophotels_search import name_key, title_parts

    name, stars, _ = title_parts(str(item.get("name") or ""))
    return "|".join((name_key(name), str(stars or ""), *(normalized(str(item.get(key) or ""))
                                                        for key in ("country", "resort"))))


def resolve(item, fetcher, confirmed):
    from turbox.tophotels_search import resolve_name

    if item["hotel_id"]:
        return item["hotel_id"], []
    legacy_key = normalized("|".join(str(item.get(key) or "") for key in ("name", "country", "resort")))
    identity = confirmed.get(confirmation_key(item)) or confirmed.get(legacy_key)
    if identity and HOTEL_ID.fullmatch(identity):
        return identity.lower(), []
    return resolve_name(item, fetcher, SourceError)


def review_links(html, source):
    from core.parser.extractors import extract_review_page_meta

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
    meta = extract_review_page_meta(html)
    selected = soup.select_one(".lsfw-pager__num.active")
    terminal = bool(soup.select_one('.pagination-next.disabled, [rel="next"][aria-disabled="true"], .pagination__next[aria-disabled="true"]') or (
        selected and selected.get_text(strip=True) == str(page) and meta.max_page == page))
    return links, next_url, any(number > page for number in numbered), explicit_empty, terminal


def verified_review(response, identity, rid):
    soup = BeautifulSoup(response.text, "html.parser")
    if urlsplit(public_url(response.url)).path.rstrip("/") != f"/review/{rid}":
        raise SourceError("parse_error", "Источник вернул страницу другого отзыва", kind="review_identity")
    canonical = soup.select_one('link[rel="canonical"][href]')
    if canonical:
        target = urlsplit(urljoin(response.url, canonical["href"]))
        if target.hostname not in {"tophotels.ru", "www.tophotels.ru"} or target.path.rstrip("/") != f"/review/{rid}":
            raise SourceError("parse_error", "Канонический адрес не совпадает с запрошенным отзывом", kind="review_identity")
    # Identity must come from the review's heading/breadcrumb, not arbitrary recommendations.
    anchor_nodes = soup.select('h1 a[href], .topline-hotel__head a.bth__ttl-h1[href], '
                               'nav.breadcrumbs a.breadcrumbs__link[href], .rev-grid__hotel a[href], .rev-hotel a[href], '
                               '.bth__breadcrumbs a[href], .breadcrumb a[href], [itemprop="itemReviewed"] a[href], '
                               '.rev-ip a[href*="/hotel/"]')
    identities = set()
    for anchor in anchor_nodes:
        url = urlsplit(urljoin(response.url, anchor["href"]))
        if url.hostname in {"tophotels.ru", "www.tophotels.ru"}:
            match = re.match(r"/hotel/(al\d+)(?:/|$)", url.path, re.I)
            if match:
                identities.add(match[1].lower())
    if identities != {identity}:
        raise SourceError("parse_error", "Принадлежность страницы отелю не подтверждена", kind="hotel_identity")
    items = extract_reviews(response.text, response.url, identity, detail=True)
    result = next((row for row in items if row["id"] == rid), None)
    if not result:
        raise SourceError("parse_error", "Разметка полного отзыва не распознана", kind="review_layout")
    return result


def read_reviews(path):
    if not path.is_file():
        return []
    lines = path.read_bytes().splitlines(keepends=True)
    rows = []
    for index, line in enumerate(lines):
        try:
            if line.strip():
                rows.append(json.loads(line))
        except (json.JSONDecodeError, UnicodeDecodeError):
            if index != len(lines) - 1 or line.endswith(b"\n"):
                raise
    return deduplicate(rows)


def append_review(path, row):
    with path.open("a+b") as file:
        # A forced exit can interrupt the last write. Keep complete prior lines.
        original_end = end = file.tell()
        while end:
            file.seek(end - 1)
            if file.read(1) == b"\n":
                break
            end -= 1
        if end != original_end:
            file.seek(end)
            try:
                json.loads(file.read())
            except (json.JSONDecodeError, UnicodeDecodeError):
                file.truncate(end)
            else:
                file.write(b"\n")
        file.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))


def fresh(record, ttl):
    return bool(record and time.time() - datetime.fromisoformat(record["saved"]).timestamp() < ttl)


def collect_hotel(identity, directory, cache, options, fetcher, progress=None):
    from core.parser.extractors import extract_hotel_info, extract_rating_summary

    directory.mkdir(parents=True, exist_ok=True)
    cache = cache / identity
    cache.mkdir(parents=True, exist_ok=True)
    url = f"{BASE}/hotel/{identity}"
    info_path = cache / "hotel.json"
    cached = read_json(info_path, {})
    refresh = bool(options.get("refresh"))
    if progress:
        progress.stage("Карточка отеля", log=True)
    if not refresh and fresh(cached, int(options.get("hotel_ttl", 604800))):
        info = cached["data"]
    else:
        response = fetcher.get(url)
        soup = BeautifulSoup(response.text, "html.parser")
        info = asdict(extract_hotel_info(response.text, url))
        if not info.get("name") or not soup.select_one('h1, [itemtype$="/Hotel"]'):
            raise SourceError("parse_error", "Карточка отеля не распознана")
        if progress:
            progress.stage("Рейтинги", log=True)
        summary = asdict(extract_rating_summary(response.text))
        if not summary["yearly"]:
            try:
                summary_page = fetcher.get(url + "/reviews")
                official = asdict(extract_rating_summary(summary_page.text))
                summary.update({key: value for key, value in official.items() if value is not None and value != []})
            except SourceError as error:
                if error.status in {"access_restricted", "stopped"}:
                    raise
                print(f"{now()} — Рейтинги: {error}", flush=True)
        description = soup.select_one('[itemprop="description"], .hotel-description, .hotel-info__description')
        info.update(source_id=identity, url=url, fetched_at=now(), ratings=summary,
                    description=description.get_text("\n", strip=True) if description else None,
                    characteristics=[part.get_text(" ", strip=True) for part in soup.select('[itemprop="amenityFeature"]')])
        write_json(info_path, {"saved": now(), "data": info})
    write_json(directory / "hotel.json", info)
    if progress:
        progress.state["hotel_name"] = info.get("name") or progress.state["hotel_name"]
    target = directory / "reviews.jsonl"
    existing = {row["id"]: row for row in read_reviews(target)}
    previous_report = read_json(directory / "collection.json", {})
    if "finished_at" not in previous_report and (directory / "collection.json").is_file():
        modified = (directory / "collection.json").stat().st_mtime
        previous_report["finished_at"] = datetime.fromtimestamp(modified).astimezone().isoformat(timespec="seconds")
    attempts = ReviewAttempts(directory / "review_attempts.json", previous_report)
    if attempts.rows:
        write_json(attempts.path, attempts.rows)
    selection = filters(options)
    matched = {row["id"] for row in filter_reviews(existing.values(), **selection) if row.get("text_complete")}
    retry = bool(options.get("retry_reviews"))
    postponed = {rid: row for rid, row in attempts.pending().items() if rid not in existing or not existing[rid].get("text_complete")}
    limit = int(options["limit"]) if options.get("limit") else None
    if limit is not None and limit < 1:
        raise ValueError("Лимит отзывов должен быть положительным")
    report = {"hotel_id": identity, "pages": 0, "discovered": 0, "attempted": 0, "downloaded": 0, "cache_hits": 0,
              "filtered": 0, "matched": len(matched), "duplicates": 0, "full": 0, "incomplete": 0,
              "deferred": 0, "errors": [], "complete": False}
    if progress:
        progress.report = report
        progress.success()
        progress.stage("Список отзывов", log=True)
    page_url = url + "/reviews/list?sort=-visitdate"
    pages, seen_ids = set(), set()
    stop = "pagination_unconfirmed"
    previous_failure, identical_failures = None, 0
    verified_detail = False
    retry_queue = dict(sorted(postponed.items(), key=lambda entry: (entry[1].get("last_attempt") or "", entry[0]))[:10]) if retry else None
    if retry and not retry_queue:
        page_url = None
        stop = "retry_batch_finished"
    while (page_url or retry_queue) and not stop_requested():
        layout_errors = 0
        if retry_queue is not None:
            links = {rid: entry["url"] for rid, entry in retry_queue.items()}
            retry_queue.clear()
            page_url = None
            next_url, later, terminal = None, False, False
            stop = "retry_batch_finished"
        else:
            links = None
        if links is None:
            page_result = collect_list_page(identity, page_url, pages, fetcher, progress, report)
            if isinstance(page_result, str):
                stop = page_result
                break
            response, links, next_url, later, empty, terminal = page_result
            if not links and empty and len(pages) == 1:
                stop = "explicit_empty"
                break
        report["duplicates"] += len(set(links) & seen_ids)
        new_links = {rid: link for rid, link in links.items() if rid not in seen_ids}
        seen_ids.update(new_links)
        report["discovered"] = len(seen_ids)
        if progress:
            progress.success()
        if not new_links:
            if terminal and not later:
                stop = "end_confirmed"
                break
            if not links:
                report["errors"].append({"status": "parse_error", "message": "Список отзывов не распознан"})
                stop = "parse_error"
                break
            if not next_url:
                break
            page_url = next_url
            continue
        # Listing fields are used only when present and parseable. A missing
        # field can still be available in the full review.
        listing = {}
        date_filter = any(selection.get(key) for key in ("stay_from", "stay_to", "stay_months"))
        rating_filter = any(selection.get(key) is not None for key in ("rating_min", "rating_max"))
        if not retry and (date_filter or rating_filter):
            listing = {row["id"]: row for row in extract_reviews(response.text, response.url, identity)}
        known_only = {**selection, "include_unknown_dates": True, "include_unknown_ratings": True,
                      "published_from": None, "published_to": None}
        for rid, link in new_links.items():
            if stop_requested():
                break
            if rid in existing and existing[rid].get("text_complete"):
                continue
            if rid in postponed and options.get("defer_previous_attempts") and not retry:
                report["deferred"] += 1
                continue
            if not retry and rid not in existing and limit is not None and len(matched) >= limit:
                continue
            if rid in listing and not filter_reviews([listing[rid]], **known_only):
                report["filtered"] += 1
                continue
            report["attempted"] += 1
            item_path = cache / f"review_{rid}.json"
            stored = read_json(item_path, {})
            try:
                stored_row = stored.get("data", {})
                if (not refresh and stored_row.get("text_complete") and stored_row.get("id") == rid
                        and stored_row.get("hotel_id") == identity and fresh(stored, int(options.get("review_ttl", 1209600)))):
                    row = stored["data"]
                    report["cache_hits"] += 1
                    if rid in postponed:
                        attempts.record(rid, link, "complete")
                else:
                    if progress:
                        progress.stage(f"Загрузка отзыва {rid}")
                    row = verified_review(fetcher.get(link), identity, rid)
                    status = row.get("text_status", "complete" if row["text_complete"] else "partial")
                    if status == "extraction_error":
                        layout_errors += 1
                    else:
                        verified_detail = True
                    if row["text_complete"] or not stored.get("data", {}).get("text_complete"):
                        write_json(item_path, {"saved": now(), "data": row})
                    if row["text_complete"]:
                        report["downloaded"] += 1
                    message = "Текст отзыва не распознан" if status == "extraction_error" else None
                    operation = attempts.record(rid, link, status, message=message)
                    if message:
                        report["errors"].append({**operation, "review_id": rid})
                        print(f"{now()} — Отзыв {rid}: {message}", flush=True)
            except SourceError as error:
                if error.status != "stopped":
                    operation = attempts.record(rid, link, error.status, kind=error.kind, message=str(error))
                    report["errors"].append({**operation, "review_id": rid})
                failure = error.kind, str(error)
                identical_failures = identical_failures + 1 if failure == previous_failure else 1
                previous_failure = failure
                if identical_failures == 1 and error.status != "stopped":
                    print(f"{now()} — Отзыв {rid}: {error}", flush=True)
                if progress:
                    progress.publish(force=True)
                if error.status in {"access_restricted", "stopped"}:
                    stop = error.status
                    break
                if error.kind == "review_layout":
                    layout_errors += 1
                systematic = error.kind in {"hotel_identity", "review_identity", "network_error"}
                if systematic and identical_failures >= 3:
                    stop = f"repeated_{error.status}"
                    print(f"{now()} — {identical_failures} одинаковых ошибок подряд: {error}", flush=True)
                    break
                continue
            previous_failure, identical_failures = None, 0
            if progress:
                progress.success()
                progress.stage("Фильтрация")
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
                if progress:
                    progress.stage("Сохранение")
                append_review(target, row)
                existing[rid] = row
                if row["text_complete"]:
                    matched.add(rid)
                report["matched"] = len(matched)
                if progress:
                    progress.success()
        if stop in {"access_restricted", "stopped", "repeated_parse_error", "repeated_network_error"}:
            break
        if retry:
            break
        if layout_errors >= 3 and not verified_detail:
            stop = "repeated_parse_error"
            print(f"{now()} — Ни одна страница отзыва из списка не дала распознаваемый текст", flush=True)
            break
        if limit is not None and len(matched) >= limit:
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
    pending = attempts.pending()
    report["retryable"] = len(pending)
    if stop == "end_confirmed" and (report["errors"] or pending):
        stop = "review_errors"
    exhausted = stop in {"explicit_empty", "end_confirmed", "review_errors"}
    if retry and stop == "retry_batch_finished":
        exhausted = previous_report.get("exhausted", previous_report.get("stop_reason") in {
            "explicit_empty", "end_confirmed", "review_errors"})
    report.update(stop_reason=stop, finished_at=now(), exhausted=exhausted,
                  complete=exhausted and not report["errors"] and not report["incomplete"] and not pending)
    write_json(directory / "collection.json", report)
    if progress:
        progress.stage("Сохранено", log=True)
        progress.publish(force=True)
    return report


def collect_list_page(identity, page_url, pages, fetcher, progress, report):
    path_prefix = f"/hotel/{identity}/reviews"
    if page_url in pages or not urlsplit(page_url).path.startswith(path_prefix):
        return "pagination_unconfirmed"
    pages.add(page_url)
    if progress:
        progress.stage("Список отзывов")
    try:
        response = fetcher.get(page_url)
    except SourceError as error:
        if error.status != "stopped":
            report["errors"].append({"status": error.status, "message": str(error)})
            print(f"{now()} — Список отзывов: {error}", flush=True)
        return error.status
    if not urlsplit(response.url).path.startswith(path_prefix):
        report["errors"].append({"status": "parse_error", "message": "Список отзывов перенаправлен на другую страницу"})
        return "parse_error"
    report["pages"] += 1
    return response, *review_links(response.text, response.url)


def statistics(info, reviews, options, complete=False):
    from core.analyzer import _baseline_years, analyze_hotel
    from core.config import DEFAULT_SETTINGS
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
    sample_dates = sorted(value for row in reviews
                          if (value := row.get("stay_date") or row.get("stay_month")))
    core_years = sorted(_baseline_years(data, DEFAULT_SETTINGS.analysis))
    period = {
        "stay_from": sample_dates[0] if sample_dates else None,
        "stay_to": sample_dates[-1] if sample_dates else None,
        "unknown_stay_dates": len(reviews) - len(sample_dates),
        "core_years": core_years,
        "core_review_count": sum(metric.count for metric in report.months.values()),
    }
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
        "period": period, "parameters": options, "coverage_confirmed": complete}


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
