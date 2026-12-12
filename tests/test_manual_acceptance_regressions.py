"""Offline cases derived from the manual acceptance failures."""
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import link_converter
from collection_link_converter import convert_collection_urls
from collection_url_generator import format_date_label, format_date_range
from research_job import acquire
from tests.test_research_web import CARD, DETAIL
from turbox.affiliate_formatting import generate_sub_id_for_collection, parse_russian_date
from turbox.demo_data import demo_hotels
from turbox.hotel_config import hotel_search_url
from turbox.jobs import Jobs, read_json, write_json
from turbox.research import Fetcher, SourceError, collect_hotel, parse_items, read_reviews, resolve, select_reviews, statistics, verified_review
from turbox.research_export import statistics_md
from turbox_web import create_app


BASE = "https://tophotels.ru"
SEARCH_SHELL = '<div id="searchItemsPanel"><h3 id="hotelCount">Идёт поиск ...</h3><div id="items"><div class="suggest__result"></div></div></div>'
SEARCH_EMPTY = '<div id="searchItemsPanel"><h3 id="hotelCount">Ничего не найдено</h3></div>'
TERMINAL = '<span class="pagination-next disabled"></span>'
DETAIL_URL = BASE + "/review/10"
ACTUAL_LAYOUT = '''
<nav class="breadcrumbs"><a class="breadcrumbs__link" href="/hotel/al42/reviews">Все отзывы</a></nav>
<section class="topline-hotel"><div class="topline-hotel__head">
<a href="/hotel/al42" class="bth__ttl-h1"><h1>Вымышленный отель</h1></a></div></section>
<article class="js-review-show-fixed-top rev-grid">
<section class="time-block"><span>Отдыхал С семьёй</span><span class="hint-parent">в августе 2025</span></section>
<section class="rating"><div class="rating__bb">4.7</div><ul class="rating__detail">
<li><b>4</b><span>размещение</span></li><li><b>5</b><span>сервис</span></li><li><b>5</b><span>питание</span></li>
</ul><div class="rating__check"><div class="bold">Корректный отзыв</div></div></section>
<section class="title"><h1>Отзыв</h1></section>
<div class="js-review-text"><p>Первый абзац.</p><p>Второй абзац.</p></div>
<section class="pros-cons"><ul class="green"><li>Вид</li></ul><ul class="red"><li>Шум</li></ul></section>
<section class="rev-ip--border"><span class="mr20"><b>18.09.2025</b></span></section>
</article>
<section class="comment" data-id="1"><span class="comment__user">Отельер</span><div class="js-comment-text">Принято.</div></section>
<section class="comment" data-id="2"><div class="js-comment-text">Уточнение туриста.</div></section>
<section><a href="/hotel/al99">Рекомендации</a></section>
'''


def response(url, text):
    return SimpleNamespace(url=url, text=text)


def listing(ids):
    return "".join(f'<section class="hreview"><a href="/review/{rid}">Отзыв</a></section>' for rid in ids)


class FixtureFetcher:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.progress = None

    def get(self, url):
        self.calls.append(url)
        path = urlsplit(url).path
        if self.progress:
            self.progress.network(True)
        try:
            value = self.pages.get(url, self.pages.get(path, CARD))
            if isinstance(value, Exception):
                raise value
            return response(url, value)
        finally:
            if self.progress:
                self.progress.network(False)

    def close(self):
        pass


class TopHotelsAcceptance(unittest.TestCase):
    def test_js_search_and_spelling(self):
        for name in ("L'Oceanica Beach Resort 5*", "l’oceanica  Beach Resort", "Loceanica Beach Resort"):
            with self.subTest(name=name):
                fetcher = Mock()
                fetcher.get.return_value = response(BASE + "/al/search?text=example", SEARCH_SHELL)
                result = '<div id="searchItemsPanel"><a class="suggest__result" href="/hotel/al42"><span class="suggest__ttl">L’Oceanica Beach Resort 5*</span></a></div>'
                fetcher.render_search.side_effect = lambda url, ready: response(url, result if ready(result) else SEARCH_SHELL)
                identity, rows = resolve(parse_items(name)["items"][0], fetcher, {})
                self.assertEqual((identity, len(rows)), ("al42", 1))
                self.assertNotIn("5*", parse_qs(urlsplit(fetcher.get.call_args.args[0]).query)["q"][0])

    def test_ambiguous_search_needs_confirmation(self):
        name = "Пример отеля"
        card = '<section class="search"><a class="search__link" href="/hotel/{}">{}</a></section>'
        fetcher = Mock()
        fetcher.get.return_value = response(BASE + "/search/", card.format("al1", name) + card.format("al2", name))
        identity, candidates = resolve(parse_items(name)["items"][0], fetcher, {})
        self.assertIsNone(identity)
        self.assertEqual({row["source_id"] for row in candidates}, {"al1", "al2"})

    def test_empty_unknown_and_access_states(self):
        item = parse_items("Пример отеля")["items"][0]
        fetcher = Mock()
        for html in (SEARCH_EMPTY, SEARCH_SHELL):
            fetcher.get.return_value = response(BASE + "/al/search", html)
            fetcher.render_search.return_value = response(BASE + "/al/search", SEARCH_EMPTY)
            self.assertEqual(resolve(item, fetcher, {}), (None, []))
        fetcher.get.return_value = response(BASE + "/search/", "<h1>Другая страница</h1>")
        with self.assertRaises(SourceError) as error:
            resolve(item, fetcher, {})
        self.assertEqual(error.exception.status, "parse_error")
        for status in ("network_error", "access_restricted"):
            fetcher.render_search.reset_mock()
            fetcher.get.side_effect = SourceError(status, "fixture")
            with self.assertRaises(SourceError) as error:
                resolve(item, fetcher, {})
            self.assertEqual(error.exception.status, status)
            fetcher.render_search.assert_not_called()

    def test_detail_identity_and_all_source_fields(self):
        row = verified_review(response(DETAIL_URL, ACTUAL_LAYOUT), "al42", "10")
        self.assertEqual((row["id"], row["hotel_id"], row["url"]), ("10", "al42", DETAIL_URL))
        self.assertEqual(row["text"], "Первый абзац.\nВторой абзац.")
        self.assertTrue(row["text_complete"])
        self.assertEqual((row["advantages"], row["disadvantages"]), ("Вид", "Шум"))
        self.assertEqual((row["published_at"], row["stay_month"], row["tourist_category"]), ("2025-09-18", "2025-08", "С семьёй"))
        self.assertEqual([row[key] for key in ("rating", "accommodation_rating", "food_rating", "service_rating")],
                         [4.7, 4, 5, 5])
        self.assertEqual([item["kind"] for item in row["comments"]], ["hotel_response", "user_comment"])

    def test_foreign_ambiguous_and_missing_detail_identity(self):
        for html in (ACTUAL_LAYOUT.replace("al42", "al11"),
                     ACTUAL_LAYOUT.replace('al42/reviews', 'al11/reviews'),
                     ACTUAL_LAYOUT.replace('/hotel/al42', '/something')):
            with self.assertRaisesRegex(SourceError, "Принадлежность"):
                verified_review(response(DETAIL_URL, html), "al42", "10")
        with self.assertRaisesRegex(SourceError, "другого отзыва"):
            verified_review(response(BASE + "/review/11", ACTUAL_LAYOUT), "al42", "10")

    def test_repeated_error_stops_before_hundreds_of_downloads(self):
        fetcher = FixtureFetcher({"/hotel/al42/reviews/list": listing(range(10, 438)),
                                  **{f"/review/{rid}": "<h1>Неожиданная разметка</h1>" for rid in range(10, 13)}})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = collect_hotel("al42", root / "hotel", root / "cache", {}, fetcher)
        self.assertEqual((report["attempted"], report["downloaded"], len(report["errors"])), (3, 0, 3))
        self.assertEqual(report["stop_reason"], "repeated_parse_error")
        self.assertFalse(report["complete"])

    def test_local_error_followed_by_success_filters_limit_and_cache(self):
        page = listing([9]) + '''
        <section class="hreview"><div class="hreview__year-date">Июнь 2025</div>
        <div class="hreview__content"><a href="/review/8" class="bth__txt">Текст</a></div></section>
        ''' + listing([10, 11]) + TERMINAL
        pages = {"/hotel/al42/reviews/list": page, "/review/10": ACTUAL_LAYOUT}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("one", "two"):
                fetcher = FixtureFetcher(pages)
                report = collect_hotel("al42", root / name, root / "cache", {
                    "months": [8], "rating_min": 4, "limit": 1, "replies": True}, fetcher)
                self.assertFalse(any(url.endswith(("/review/8", "/review/11")) for url in fetcher.calls))
                self.assertEqual((report["attempted"], report["matched"], report["filtered"], len(report["errors"])), (2, 1, 1, 1))
                self.assertEqual(report["stop_reason"], "review_limit")
                stored = read_reviews(root / name / "reviews.jsonl")[0]
                self.assertEqual([item["kind"] for item in stored["comments"]], ["hotel_response"])
                self.assertEqual(report["cache_hits"], int(name == "two"))

    def test_independent_unknown_flags_and_legacy_months(self):
        base = verified_review(response(DETAIL_URL, DETAIL), "al42", "10")
        base["stay_date"] = None
        undated = {**base, "id": "1", "stay_month": None}
        unrated = {**base, "id": "2", "rating": None}
        for dates, ratings, expected in ((True, False, ["1"]), (False, True, ["2"]), (False, False, [])):
            records, _ = select_reviews([undated, unrated], {"months": "8, 9", "rating_min": 2,
                                                            "include_unknown": True, "include_unknown_dates": dates,
                                                            "include_unknown_ratings": ratings})
            self.assertEqual([row["id"] for row in records], expected)

    def test_stop_save_and_resume_single_review_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "jobs" / ("a" * 32), root / "jobs" / ("b" * 32)
            marker = first / "stop"
            pages = {"/hotel/al42/reviews/list": listing([10, 11]) + TERMINAL, "/review/10": DETAIL,
                     "/review/11": DETAIL.replace('data-review-id="10"', 'data-review-id="11"').replace("Полный текст.", "Новый текст.")}
            request = {"items": parse_items("al42")["items"], "options": {}}
            write_json(first / "request.json", request)
            fetcher = FixtureFetcher(pages)
            get = fetcher.get

            def stop_after_first_review(url):
                result = get(url)
                if url == DETAIL_URL:
                    marker.touch()
                return result

            fetcher.get = stop_after_first_review
            with patch.dict(os.environ, {"TURBOX_STOP_FILE": str(marker)}), patch("research_job.Fetcher", return_value=fetcher):
                self.assertEqual(acquire(first, request), 130)
            self.assertEqual(len(read_reviews(first / "hotels/al42/reviews.jsonl")), 1)
            self.assertEqual(read_json(first / "progress.json")["matched"], 1)
            fetcher = FixtureFetcher(pages)
            with patch("research_job.Fetcher", return_value=fetcher):
                self.assertEqual(acquire(second, {**request, "resume": first.name}), 0)
            self.assertNotIn(DETAIL_URL, fetcher.calls)
            self.assertEqual([row["id"] for row in read_reviews(second / "hotels/al42/reviews.jsonl")], ["10", "11"])
            self.assertEqual(len(read_reviews(first / "hotels/al42/reviews.jsonl")), 1)

    def test_network_wait_cancels_before_second_request(self):
        fetcher = Fetcher(pause=2)
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "stop"
            with patch.dict(os.environ, {"TURBOX_STOP_FILE": str(marker)}), patch.object(fetcher.session, "get") as get:
                def stop(*args, **kwargs):
                    marker.touch()
                    return Mock(is_redirect=False, status_code=502, text="retry")
                get.side_effect = stop
                with self.assertRaises(SourceError) as error:
                    fetcher.get(BASE)
                self.assertEqual(error.exception.status, "stopped")
                get.assert_called_once()
        fetcher.close()


class OtherAcceptance(unittest.TestCase):
    def test_hotel_link_keeps_inputs_and_discards_previous_search_state(self):
        url = ("https://www.onlinetours.ru/oteli/turkey/example?depart_city_id=2&cheapest_price=119629"
               "&last_polling_time=12&status=success&cheapest_date=15.06.2027&meal_type%5B%5D=ai&meal_type[]=uai")
        query = parse_qs(urlsplit(hotel_search_url(url)).query)
        self.assertEqual(query, {"depart_city_id": ["2"], "cheapest_date": ["15.06.2027"], "meal_type[]": ["ai", "uai"]})

    def test_cheapest_date_label_and_subid(self):
        self.assertEqual(format_date_range(datetime(2027, 5, 18), datetime(2027, 5, 26)), "18–26 мая 2027 г.")
        self.assertEqual(format_date_label("18 - 26 май"), "18–26 мая")
        self.assertEqual(parse_russian_date("18–26 мая 2027 г."), "18-26_05_2027")

    def test_history_redirect_must_match_and_preserve_erid(self):
        source = "https://www.onlinetours.ru/oteli/example?depart_city_id=2&meal_type[]=ai"
        short = "https://onlinetours.tpx.gr/example?erid=original"
        redirect = Mock(is_redirect=True, headers={
            "Location": source + "&erid=original&utm_source=travelpayouts&sub_id=example"})
        with patch("link_converter.requests.get") as get:
            get.return_value.__enter__.return_value = redirect
            self.assertTrue(link_converter.partner_destination_matches(short, source))
            self.assertFalse(link_converter.partner_destination_matches(short, source.replace("city_id=2", "city_id=1")))
            self.assertFalse(link_converter.partner_destination_matches(short, source + "&erid=other"))
            self.assertFalse(link_converter.partner_destination_matches("https://elsewhere.test/partner", source))
            self.assertEqual(get.call_count, 3)
            redirect.headers["Location"] += "&adults=3"
            self.assertFalse(link_converter.partner_destination_matches(short, source))

    def test_repeat_reuses_success_and_retries_failed_record(self):
        first_url = "https://www.onlinetours.ru/tours/one"
        second_url = "https://www.onlinetours.ru/tours/two"
        first_partner = "https://onlinetours.tpx.gr/one?erid=first"
        second_partner = "https://onlinetours.tpx.gr/two?erid=second"
        items = [(i, "Москва", "Турция", "7", "2", "15.06.2027", 90000, "", url)
                 for i, url in enumerate([first_url, second_url], 1)]
        label = generate_sub_id_for_collection("Москва", "Турция", "15.06.2027", 90000)
        previous = {"1": {"source_url": first_url, "partner_url": first_partner, "sub_id": label}}
        get_link, statuses = Mock(return_value=second_partner), []
        with patch("collection_link_converter.time.sleep"):
            outputs = convert_collection_urls(None, items, {}, get_link, statuses, previous)
        get_link.assert_called_once_with(None, second_url, label, {})
        self.assertEqual([row[2] for row in outputs], [first_partner, second_partner])
        self.assertEqual([row["status"] for row in statuses], ["CONVERTED", "CONVERTED"])

    def test_restart_marks_job_and_keeps_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            jobs = Path(directory)
            root = jobs / ("c" * 32)
            write_json(root / "job.json", {"id": root.name, "created": "2026-12-09", "status": "running"})
            write_json(root / "progress.json", {"matched": 3})
            state = Jobs(jobs).list()[0]
            self.assertEqual(state["status"], "interrupted")
            self.assertTrue((root / "stop").exists())
            self.assertEqual(read_json(root / "progress.json")["matched"], 3)

    def test_august_statistics_and_thematic_example(self):
        expected = [("al1", 4.3, 4.64, 7), ("al2", 4.4, 3.75, 2), ("al3", 4.5, 2.50, 1)]
        actual = []
        for item, info, reviews, _ in demo_hotels():
            subset, _ = select_reviews(reviews, {"months": [8]})
            match, _ = select_reviews(reviews, {"months": [8], "groups": [["елка"], ["горка"]],
                                               "match_all": True, "include_comments": True,
                                               "rating_min": 2, "rating_max": 5})
            self.assertEqual(len(match), 1)
            stats = statistics(info, subset, {"month": 8})
            actual.append((item["hotel_id"], stats["official"]["overall"], round(stats["sample"]["mean"], 2), len(subset)))
            self.assertIn("Период месячной", statistics_md(info["name"], stats))
            if item["hotel_id"] == "al1":
                self.assertEqual(stats["period"]["core_review_count"], stats["core"]["months"][8]["count"])
                self.assertIn("4.64", statistics_md(info["name"], stats))
        self.assertEqual(actual, expected)

    def test_hotel_preview_and_old_dates(self):
        url = "https://www.onlinetours.ru/oteli/turkey/alanya/{}?adults=2&start_from=2099-06-15&start_to=2099-06-15"
        with tempfile.TemporaryDirectory() as directory:
            client = create_app(directory).test_client()
            page = client.get("/").get_data(as_text=True)
            token = page.split('name="turbox-token" content="')[1].split('"')[0]
            headers = {"X-TurBox-Token": token}
            preview = client.post("/api/preview/hotel", headers=headers, json={
                "urls": "\n".join(url.format(slug) for slug in ("barhan-hotel", "de-mare-family-hotel")),
                "cities": "Москва\nКазань\nМосква"}).get_json()
            self.assertEqual((preview["count"], preview["duplicates"]), (4, 1))
            self.assertEqual(preview["hotels"][1]["slug"], "de-mare-family-hotel")
            controls = {"templates": [{"cities": ["Москва"], "countries": ["Турция"], "date_range": "15.06.2025",
                                       "nights": "7-8", "adults": "2",
                                       "filters": "цена:40000-200000|рейтинг:6|питание:(Всё включено|Ультра всё включено)|сортировка:цена"}]}
            preview = client.post("/api/preview/search", headers=headers, json=controls).get_json()
            self.assertEqual((preview["count"], preview["past_dates"]), (1, 1))
            self.assertEqual(client.post("/api/jobs/search", headers=headers, json=controls).status_code, 400)

    def test_existing_hotel_conversion_gets_source_context(self):
        source_id, conversion_id = "a" * 32, "b" * 32
        url = "https://www.onlinetours.ru/oteli/turkey/example?depart_city_id=2"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, conversion = (root / "jobs" / key for key in (source_id, conversion_id))
            for path, kind, options in ((source, "hotel", {"urls": url}), (conversion, "affiliate", {"source": source_id})):
                write_json(path / "job.json", {"id": path.name, "kind": kind, "parameters": options,
                                              "created": "2026-12-09", "status": "completed"})
            (source / "cities.txt").write_text("Казань", encoding="utf-8")
            (source / "hotel.txt").write_text(f"Отель 1: Пример\n1. Казань - от 90 000 р | {url}", encoding="utf-8")
            write_json(conversion / "partners.json", {"records": [{"key": "1:1", "status": "CONVERTED", "source_url": url}]})
            client = create_app(root).test_client()
            states = {job["id"]: job for job in client.get("/api/jobs").get_json()}
            for job in states.values():
                self.assertEqual(job["affiliate_source"], {"cities": ["Казань"], "destinations": ["Турция"],
                                 "hotels": ["Пример"], "links": 1, "kind": "hotel", "converted": True})
            row = client.get(f"/api/jobs/detail/{conversion_id}").get_json()["partners"][0]
            self.assertEqual((row["hotel"], row["city"], row["source_url"]), ("Пример", "Казань", url))
