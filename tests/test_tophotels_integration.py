import json
import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from requests.exceptions import ReadTimeout, SSLError

from core.api import HotelAnalyticsService
from core.parser.extractors import extract_hotel_info, extract_rating_summary, extract_review_page_meta
from core.parser.hotel_parser import TopHotelsParser

from tests.test_manual_acceptance_regressions import ACTUAL_LAYOUT, BASE, DETAIL_URL, FixtureFetcher, TERMINAL, listing, response
from turbox.demo_data import save_demo_job
from turbox.jobs import read_json, write_json
from turbox.research import Fetcher, SourceError, collect_hotel, parse_items, read_reviews, resolve, review_links, verified_review
from turbox.research_results import finish_reason, result_rows
from turbox_web import create_app


def card(identity, name):
    return f'<section class="search"><a class="search__link" href="/hotel/{identity}">{name}</a></section>'


class CoreIntegrationTests(unittest.TestCase):
    def test_explicit_former_name_resolves_to_current_hotel(self):
        html = card("al42", "Blue Wave Comfort Collection (ex. Blue Wave Resort & Spa) 5* 4.40")
        html += card("al5", "Blue Wave Resort Hotel 4* 4.3")
        identity, choices = resolve(parse_items("Blue Wave Resort & Spa 5*")["items"][0],
                                    FixtureFetcher({"/search/": html}), {})
        self.assertEqual(identity, "al42")
        self.assertIn("Comfort Collection", choices[0]["name"])

    def test_core_request_ranking_and_resolution_on_same_html(self):
        names = [("al13", "Aqua Park"), ("al42", "Blue-Wave Aqua Park"), ("al17", "Blue Wave Hotel")]
        html = "".join(card(*row) for row in names)
        old_fetcher, new_fetcher = (FixtureFetcher({"/search/": html}) for _ in range(2))
        old = HotelAnalyticsService(parser=TopHotelsParser(fetcher=old_fetcher)).search_hotels("Blue-Wave Aqua Park")
        selected, choices = resolve(parse_items("  Blue-Wave   Aqua Park 5* — 350000 ₽")["items"][0], new_fetcher, {})
        self.assertEqual(old_fetcher.calls, new_fetcher.calls)
        self.assertEqual((old[0].source_id, selected, choices[0]["source_id"]), ("al42", "al42", "al42"))
        self.assertEqual(old[0].score, choices[0]["score"])
        self.assertNotIn("350000", parse_qs(urlsplit(new_fetcher.calls[0]).query)["q"][0])

    def test_strips_rating_and_filters_unrelated_candidates(self):
        html = card("al4837", "Ulusoy Kemer Holiday Club 5* 4.50") + card("al99", "Holiday Club 4* 4.67")
        item = parse_items("Ulusoy Kemer Holiday Club 5* — 350000 ₽")["items"][0]
        identity, choices = resolve(item, FixtureFetcher({"/search/": html}), {})
        self.assertEqual(identity, "al4837")
        self.assertEqual([(row["name"], row["stars"], row["rating"]) for row in choices],
                         [("Ulusoy Kemer Holiday Club", 5, 4.5)])

    def test_second_spelling_uses_core_and_empty_requires_explicit_evidence(self):
        item = parse_items("L’Oceanica Beach Resort 5*")["items"][0]
        html = card("al20", "Labranda Sandy Beach Resort 4* 4.19")
        alternate = BASE + "/search/?q=LOceanica%20Beach%20Resort"
        fetcher = FixtureFetcher({"/search/": html, alternate: card("al28032", "L'Oceanica Beach Resort 5* 4.50")})
        identity, _ = resolve(item, fetcher, {})
        self.assertEqual(identity, "al28032")
        self.assertEqual(fetcher.calls[-1], alternate)
        self.assertEqual(resolve(item, FixtureFetcher({"/search/": html}), {}), (None, []))
        with self.assertRaises(SourceError):
            resolve(item, FixtureFetcher({"/search/": "<h1>Unknown source</h1>"}), {})

    def test_same_exact_names_are_ambiguous_even_with_different_ratings(self):
        html = card("al11", "Blue Wave 5* 3.80") + card("al42", "Blue Wave 5* 4.99")
        identity, options = resolve(parse_items("blue wave 5*")["items"][0],
                                    FixtureFetcher({"/search/": html}), {})
        self.assertIsNone(identity)
        self.assertEqual({row["source_id"] for row in options}, {"al11", "al42"})

    def test_card_ratings_and_numeric_pagination_use_core_metadata(self):
        data = '<h1>Пример</h1><script type="application/ld+json">{"@type":"Hotel","name":"Пример","aggregateRating":{"ratingValue":4.65,"ratingCount":12}}</script>'
        page = listing([10]) + '<a class="lsfw-pager__num active" href="?page=2">2</a>'
        url = BASE + "/hotel/al42"
        self.assertEqual(extract_review_page_meta(page).max_page, 2)
        self.assertTrue(review_links(page, url + "/reviews/list?page=2")[-1])
        fetcher = FixtureFetcher({"/hotel/al42": data, "/hotel/al42/reviews": data,
                                  "/hotel/al42/reviews/list": listing([10]) + TERMINAL,
                                  "/review/10": ACTUAL_LAYOUT})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            collect_hotel("al42", path / "out", path / "cache", {}, fetcher)
            record = read_json(path / "out/hotel.json")
            self.assertEqual(record["name"], extract_hotel_info(data, url).name)
            self.assertEqual(record["ratings"]["overall"], extract_rating_summary(data).overall)


class ResearchLifecycleTests(unittest.TestCase):
    def test_photoguide_message_is_confirmed_absence_not_an_extraction_failure(self):
        html = ACTUAL_LAYOUT.replace('<div class="js-review-text"><p>Первый абзац.</p><p>Второй абзац.</p></div>',
                                     '<section class="bth__txt rev-txt"><p>Автор отзыва не дал развернутого описания об отдыхе в отеле.</p></section>')
        html = html.replace("</article>", '<section class="rev-ip"><b>Статус отзыва: Фотогид - Не влияет на рейтинг отеля</b></section></article>')
        row = verified_review(response(DETAIL_URL, html), "al42", "10")
        self.assertEqual((row["text_status"], row["text_complete"], row["rating"]), ("absent", False, 4.7))
        self.assertEqual(len(row["comments"]), 2)
        self.assertIs(row["affects_hotel_rating"], False)

    def test_missing_text_keeps_verified_fields_and_is_distinct_from_absence(self):
        no_body = ACTUAL_LAYOUT.replace('<div class="js-review-text"><p>Первый абзац.</p><p>Второй абзац.</p></div>', '')
        for html, expected in ((no_body, "extraction_error"),
                               (no_body.replace("</article>", "<p>0 символов в тексте</p></article>"), "absent")):
            row = verified_review(response(DETAIL_URL, html), "al42", "10")
            self.assertEqual((row["text_status"], row["text_complete"], row["advantages"], row["rating"]),
                             (expected, False, "Вид", 4.7))
            self.assertEqual([item["kind"] for item in row["comments"]], ["hotel_response", "user_comment"])

    def test_resume_skips_three_known_errors_and_retry_repairs_them(self):
        original_ids = range(100, 110)
        failures = range(110, 113)
        new_ids = range(113, 115)
        suffix = "/hotel/al42/reviews/list"
        pages = {suffix: listing([*original_ids, *failures, *new_ids]) + TERMINAL}
        for rid in [*failures, *new_ids]:
            pages[f"/review/{rid}"] = ACTUAL_LAYOUT.replace("Первый абзац.", f"Уникальный текст {rid}.")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "hotel"
            target.mkdir()
            old_rows = [{"source": "tophotels", "hotel_id": "al42", "id": str(rid), "text_complete": True,
                         "text": f"Сохранённый отзыв {rid}"} for rid in original_ids]
            (target / "reviews.jsonl").write_text("".join(json.dumps(row) + "\n" for row in old_rows), encoding="utf-8")
            write_json(target / "collection.json", {"errors": [
                {"review_id": str(rid), "status": "parse_error", "message": "Текст отзыва не распознан"} for rid in failures]})
            fetcher = FixtureFetcher(pages)
            collected = collect_hotel("al42", target, root / "cache",
                                      {"defer_previous_attempts": True}, fetcher)
            self.assertEqual((collected["full"], collected["deferred"], collected["retryable"]), (12, 3, 3))
            self.assertEqual(collected["stop_reason"], "review_errors")
            self.assertTrue(all(f"{BASE}/review/{rid}" not in fetcher.calls for rid in failures))
            retried = collect_hotel("al42", target, root / "cache", {"retry_reviews": True}, FixtureFetcher(pages))
            self.assertEqual((retried["full"], retried["retryable"], retried["stop_reason"]), (15, 0, "retry_batch_finished"))
            self.assertEqual(len(read_reviews(target / "reviews.jsonl")), 15)
            attempts = read_json(target / "review_attempts.json")
            self.assertTrue(all(attempts[str(rid)]["attempts"] == 2 and attempts[str(rid)]["last_attempt"] for rid in failures))

    def test_local_missing_text_does_not_stop_and_changed_filters_define_limit(self):
        incomplete = ACTUAL_LAYOUT.replace('<div class="js-review-text"><p>Первый абзац.</p><p>Второй абзац.</p></div>', '')
        pages = {"/hotel/al42/reviews/list": listing(range(10, 15)) + TERMINAL}
        for rid in range(10, 15):
            pages[f"/review/{rid}"] = incomplete if rid < 13 else ACTUAL_LAYOUT.replace("Первый абзац.", f"Текст {rid}.")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = collect_hotel("al42", root / "out", root / "cache", {"limit": 1, "months": [8]}, FixtureFetcher(pages))
            self.assertEqual((report["attempted"], report["full"], report["incomplete"], report["matched"]), (4, 1, 3, 1))
            self.assertEqual(report["stop_reason"], "review_limit")
            new = collect_hotel("al42", root / "out", root / "cache", {"limit": 1, "months": [9]}, FixtureFetcher(pages))
            self.assertEqual((new["matched"], new["full"]), (0, 1))

    def test_old_user_stop_is_independent_of_review_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_json(root / "collection.json", [{"name": "al42", "hotel_id": "al42", "status": "partial",
                      "message": "Сбор остановлен: Текст отзыва не распознан",
                      "collection": {"stop_reason": "stopped", "errors": [{"review_id": "10"}]}}])
            rows = result_rows(root)
            self.assertNotIn("message", rows[0])
            self.assertEqual(rows[0]["collection"]["error_count"], 1)
            self.assertEqual(finish_reason(root, "stopped"), rows[0]["reason"])

    def test_three_unrecognized_detail_layouts_do_not_hide_next_good_review(self):
        unknown = ACTUAL_LAYOUT.split("<article", 1)[0]
        pages = {"/hotel/al42/reviews/list": listing(range(10, 14)) + TERMINAL,
                 **{f"/review/{rid}": unknown for rid in range(10, 13)}, "/review/13": ACTUAL_LAYOUT}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = collect_hotel("al42", root / "out", root / "cache", {}, FixtureFetcher(pages))
        self.assertEqual((report["attempted"], report["full"], report["retryable"]), (4, 1, 3))
        self.assertEqual(report["stop_reason"], "review_errors")


class ResultDownloadTests(unittest.TestCase):
    def test_old_job_history_paginated_reviews_and_direct_downloads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = create_app(root)
            client = app.test_client()
            key = save_demo_job(root / "jobs")
            initial = client.get("/api/jobs").get_json()[0]["result_summary"]
            self.assertEqual((initial["hotel_count"], initial["review_count"], initial["export"]), (3, 83, False))
            path = f"/api/jobs/reviews/{key}/al1"
            pages = [client.get(f"{path}?page={page}").get_json() for page in (1, 2)]
            self.assertEqual(len(pages[0]["rows"]), 20)
            self.assertTrue(pages[1]["rows"])
            self.assertFalse({row["id"] for row in pages[0]["rows"]} & {row["id"] for row in pages[1]["rows"]})
            self.assertIn("Лазурный берег", client.get(f"{path}/md").get_data(as_text=True))
            self.assertEqual(client.get(f"{path}/json").get_json()["hotel"]["source_id"], "al1")
            self.assertTrue(client.get(f"{path}/jsonl").get_data(as_text=True).startswith("{"))
            self.assertEqual(client.get(f"/api/jobs/reviews/{key}/al999").status_code, 404)
            token = client.get("/").get_data(as_text=True).split('name="turbox-token" content="')[1].split('"')[0]
            names = []
            for selection, expected in [({"hotel_id": "al1"}, 1), ({"hotel_id": "al1"}, 1), ({}, 3)]:
                download = client.post(f"/api/jobs/export/{key}", headers={"X-TurBox-Token": token}, json=selection)
                self.assertEqual(download.status_code, 201)
                name = download.get_json()["file"]
                names.append(name)
                file = client.get(f"/api/jobs/export/{key}/{name}")
                with zipfile.ZipFile(BytesIO(file.data)) as archive:
                    self.assertIsNone(archive.testzip())
                    self.assertEqual(len(json.loads(archive.read("manifest.json"))["hotels"]), expected)
                file.close()
            self.assertEqual(len(set(names)), len(names))
            self.assertIn("3_Hotels", names[-1])
            self.assertTrue(client.get("/api/jobs").get_json()[0]["result_summary"]["export"])


class TransportTests(unittest.TestCase):
    def test_retry_restarts_redirect_chain_and_logs_timeout_without_query(self):
        fetcher = Fetcher()
        self.addCleanup(fetcher.close)
        url = BASE + "/search/?token=do-not-log"
        redirection = Mock(is_redirect=True, status_code=302, headers={"Location": "/al/search?token=do-not-log"})
        final = Mock(is_redirect=False, status_code=200, text="<h1>Result</h1>", url=BASE + "/al/search")
        with patch.object(fetcher, "wait") as wait, patch.object(fetcher.session, "get") as get, patch("builtins.print") as log:
            get.side_effect = [redirection, ReadTimeout("Read timed out. url: /al/search?token=do-not-log"),
                               redirection, final]
            self.assertIs(fetcher.get(url), final)
        self.assertEqual([call.args[0] for call in get.call_args_list], [url, BASE + "/al/search?token=do-not-log"] * 2)
        self.assertEqual(wait.call_count, 2)
        message = log.call_args.args[0]
        self.assertIn("ReadTimeout", message)
        self.assertIn("попытка=1", message)
        self.assertNotIn("do-not-log", message)

    def test_access_denial_and_tls_error_are_not_retried(self):
        for result in (SSLError("Certificate verification failed"),
                       Mock(is_redirect=False, status_code=403, text="<title>Access denied</title>")):
            fetcher = Fetcher()
            self.addCleanup(fetcher.close)
            with patch.object(fetcher.session, "get") as get, patch("builtins.print"):
                get.side_effect = [result]
                with self.assertRaises(SourceError) as raised:
                    fetcher.get(BASE)
                self.assertEqual(raised.exception.status, "network_error" if isinstance(result, SSLError) else "access_restricted")
                get.assert_called_once()
