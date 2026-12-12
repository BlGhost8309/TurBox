import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from core.analyzer import analyze_hotel
from core.models import HotelData

from research_job import analyze
from turbox.demo_data import demo_hotels, save_demo_job
from turbox.jobs import Jobs, read_json, write_json
from turbox.research import SourceError, collect_hotel, parse_items, select_reviews, statistics, verified_review
from turbox.research_export import cell
from turbox_web import create_app


CARD = '<h1>Пример отеля</h1>'
LIST = '<section class="hreview"><a href="/review/10">Отзыв</a></section>'
DETAIL = '''<div class="breadcrumb"><a href="/hotel/al42">Отель</a></div>
<article data-review-id="10" data-review-kind="review" data-recommended="true">
<h1>Отзыв</h1><time datetime="2026-03-15"></time><i data-stay-date="2025-08-03"></i>
<meta itemprop="ratingValue" content="4.5"><i data-food-rating="4.2"></i>
<section itemprop="reviewBody"><p>Бассейн с подогревом.</p><p>Полный текст.</p></section>
<div class="comment" data-comment-id="12"><span class="comment-text">Комментарий о пляже.</span></div>
</article>'''


class ResearchTests(unittest.TestCase):
    def test_core_comparison_over_multiple_years_and_seasons_without_network(self):
        from unittest.mock import patch
        from statistics import mean, median
        from turbox.reviews import deduplicate

        _, info, reviews, _ = next(demo_hotels())
        reviews = deduplicate(reviews)
        hotel = {key: info[key] for key in ("name", "source_id", "country", "resort", "stars", "url")}
        observations = []
        for row in reviews:
            year, month = row["stay_month"].split("-")
            observations.append({
                "review_id": row["id"], "stay_year": int(year), "stay_month": int(month),
                "published_at": row["published_at"], "rating": row["rating"],
                "recommendation": "recommend" if row["recommended"] else "not_recommend",
                "categories": {key: row[f"{key}_rating"] for key in ("food", "service", "accommodation")},
                "review_kind": row["review_kind"], "affects_hotel_rating": row["affects_hotel_rating"],
            })
        expected = analyze_hotel(HotelData.from_dict({
            "hotel": hotel, "ratings": info["ratings"], "stays": observations,
            "source": {"reviews_complete": False, "rating_sample_validated": None,
                       "rating_sample_warnings": ["Пользовательская выборка отзывов, не официальный охват"]},
        }), target_month=8).to_dict()
        with patch("requests.Session.request", side_effect=AssertionError("Анализ не должен обращаться к сети")):
            actual = statistics(info, reviews, {"month": 8})
            selected, _ = select_reviews(reviews, {"rating_min": "4", "groups": [["пляж"]]})
        self.assertEqual(actual["core"], expected)
        ratings = [row["rating"] for row in reviews]
        self.assertAlmostEqual(actual["sample"]["mean"], mean(ratings))
        self.assertEqual(actual["sample"]["median"], median(ratings))
        self.assertEqual(sum(actual["sample"]["distribution"].values()), len(reviews))
        self.assertTrue(selected)
        self.assertTrue(all(row["rating"] >= 4 for row in selected))
    def test_shortlist_preserves_prices_and_rejects_unrecognized_rows(self):
        result = parse_items("1. Example Hotel — 91 200 ₽\nal42\nhttps://tophotels.ru/hotel/al50\n123")
        self.assertEqual(len(result["items"]), 3)
        self.assertEqual(result["items"][0]["user_price"], "91 200")
        self.assertEqual(result["items"][1]["hotel_id"], "al42")
        self.assertEqual(result["errors"][0]["row"], 4)

    def test_review_identity_independent_dates_and_comments(self):
        response = SimpleNamespace(text=DETAIL, url="https://tophotels.ru/review/10")
        row = verified_review(response, "al42", "10")
        self.assertTrue(row["text_complete"])
        self.assertEqual(row["stay_month"], "2025-08")
        self.assertEqual(row["published_at"], "2026-03-15")
        self.assertEqual(row["food_rating"], 4.2)
        self.assertNotIn("пляже", row["text"])
        with self.assertRaises(SourceError):
            verified_review(response, "al43", "10")
        selected, mentions = select_reviews([row], {"groups": [["подогревом"], ["пляже"]], "match_all": True,
                                                    "include_comments": True, "published_from": "2026-01-01"})
        self.assertEqual(mentions["matched_reviews"], 1)
        self.assertEqual(len(selected[0]["fragments"]), 2)

    def test_pagination_fetches_unparsed_card_and_uses_cache(self):
        class FixtureFetcher:
            def __init__(self):
                self.calls = []

            def get(self, url):
                self.calls.append(url)
                if url.endswith("/review/10"):
                    html = DETAIL
                elif url.endswith("page=2"):
                    html = LIST + '<span class="pagination-next disabled"></span>'
                elif "/reviews/list" in url:
                    html = LIST + '<a rel="next" href="?page=2">Далее</a>'
                else:
                    html = CARD
                return SimpleNamespace(text=html, url=url)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = FixtureFetcher()
            report = collect_hotel("al42", root / "one", root / "cache", {"comments": True}, first)
            self.assertEqual((report["pages"], report["full"], report["duplicates"]), (2, 1, 1))
            second = FixtureFetcher()
            collect_hotel("al42", root / "two", root / "cache", {}, second)
            self.assertFalse(any(url.endswith("/review/10") for url in second.calls))

    def test_partial_review_is_repaired_on_repeat_using_the_same_results_directory(self):
        partial = DETAIL.replace("Полный текст.", "Обрезано…")

        class FixtureFetcher:
            def __init__(self, detail):
                self.detail = detail

            def get(self, url):
                html = self.detail if url.endswith("/review/10") else (
                    LIST + '<span class="pagination-next disabled"></span>' if "/reviews/list" in url else CARD)
                return SimpleNamespace(text=html, url=url)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            opts = {"limit": 1}
            target = root / "hotel"
            first = collect_hotel("al42", target, root / "cache", opts, FixtureFetcher(partial))
            second = collect_hotel("al42", target, root / "cache", opts, FixtureFetcher(DETAIL))
            self.assertEqual((first["incomplete"], second["incomplete"], second["full"]), (1, 0, 1))
            self.assertFalse(second["complete"], "Достижение пользовательского лимита сохраняет неполный статус")

    def test_offline_core_and_zip(self):
        response = SimpleNamespace(text=DETAIL, url="https://tophotels.ru/review/10")
        row = verified_review(response, "al42", "10")
        info = {"name": "Тест", "source_id": "al42", "url": "https://tophotels.ru/hotel/al42",
                "ratings": {"overall": 4.7, "yearly": [{"year": 2025, "rating": 4.7, "count": 30}]}}
        direct = analyze_hotel(HotelData.from_dict({"hotel": {k: info[k] for k in ("name", "source_id", "url")}, "ratings": info["ratings"]}), target_month=8)
        derived = statistics(info, [row], {"month": 8})
        self.assertEqual(direct.to_dict()["trend_3y"], derived["core"]["trend_3y"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); source = root / ("a" * 32); output = root / "output"
            hotel = source / "hotels" / "al42"
            write_json(hotel / "hotel.json", info)
            write_json(hotel / "collection.json", {"complete": False, "stop_reason": "fixture"})
            (hotel / "reviews.jsonl").write_text(json.dumps(row, ensure_ascii=False)+"\n", encoding="utf-8")
            write_json(source / "collection.json", [{"hotel_id": "al42", "name": "Тест", "status": "partial"}])
            self.assertEqual(analyze(output, {"source": source.name, "month": 8}), 0)
            with zipfile.ZipFile(next(output.glob("*.zip"))) as archive:
                self.assertIsNone(archive.testzip())
                manifest = json.loads(archive.read("manifest.json"))
                prefix = manifest["hotels"][0]["directory"]
                self.assertEqual(prefix, "hotels/Тест_al42")
                jsonl = json.loads(archive.read(f"{prefix}/reviews.jsonl"))
                self.assertIn(jsonl["text"], archive.read(f"{prefix}/reviews.md").decode())
                self.assertEqual(set(manifest["files"]), set(archive.namelist()))
        self.assertTrue(cell(" =HYPERLINK() ").startswith("'"))

    def test_demo_selected_hotel_export_counts_and_modes(self):
        import csv
        import io
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = save_demo_job(root)
            for name, options, expected in (
                ("full", {"months": [8]}, 3),
                ("one", {"hotel_ids": ["al1"], "months": [8]}, 1),
                ("theme", {"hotel_ids": ["al1"], "groups": [["елка"]], "fragments": True}, 1),
                ("stats", {"hotel_ids": ["al1"], "statistics_only": True}, 1),
            ):
                with self.subTest(mode=name):
                    target = root / name
                    with patch("requests.Session.request", side_effect=AssertionError("Unexpected network request")):
                        self.assertEqual(analyze(target, {"source": job, **options}), 0)
                    with zipfile.ZipFile(next(target.glob("*.zip"))) as archive:
                        manifest = json.loads(archive.read("manifest.json"))
                        csv_text = archive.read("hotels.csv").decode("utf-8-sig")
                        hotel_rows = list(csv.DictReader(io.StringIO(csv_text), delimiter=";"))
                        self.assertTrue(manifest["parameters"]["synthetic"])
                        self.assertEqual(len(hotel_rows), expected)
                        self.assertEqual(len(manifest["hotels"]), expected)
                        self.assertEqual(len(archive.namelist()), {"full": 26, "one": 12, "theme": 12, "stats": 10}[name])
                        summary = archive.read("SUMMARY.md").decode("utf-8")
                        if name == "one":
                            contents, original = summary.split("## Состояние исходного задания по сбору")
                            self.assertNotIn("Северный сад", contents)
                            self.assertIn("Северный сад (вне выгрузки)", original)
                        all_stats = json.loads(archive.read("statistics.json"))
                        for hotel, collected in zip(manifest["hotels"], all_stats):
                            folder = hotel["directory"]
                            stats = json.loads(archive.read(f"{folder}/statistics.json"))
                            self.assertEqual(stats["sample"], collected["sample"])
                            reviews_path = f"{folder}/reviews.jsonl"
                            if name == "stats":
                                self.assertNotIn(reviews_path, archive.namelist())
                                self.assertEqual(hotel["exported_reviews"], 0)
                            else:
                                reviews = [json.loads(line) for line in archive.read(reviews_path).splitlines()]
                                self.assertEqual(int(hotel_rows[all_stats.index(collected)]["Отзывов"]), len(reviews))
                                if name == "theme":
                                    self.assertEqual(len(reviews), 1)
                                    self.assertNotIn("text", reviews[0])
                                    self.assertTrue(reviews[0]["fragments"])
                        self.assertIsNone(archive.testzip())


class WebTests(unittest.TestCase):
    def test_isolated_jobs_stop_and_survive_ui_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = Jobs(root)
            # Use a real local worker with an intentionally malformed queue. No browser starts.
            def steps(path):
                yield "Проверка", "collection_url_generator.py", ("--config", path / "input.txt", "--output", path / "out.txt")

            key = runner.start("search", {"marker": "one"}, steps, {"input.txt": "ЗАПРОСЫ\ninvalid\n"})
            deadline = time.monotonic() + 10
            while runner.active is not None and time.monotonic() < deadline:
                time.sleep(0.03)
            first = read_json(root / key / "job.json")
            self.assertEqual(first["status"], "failed")
            second = runner.start("search", {"marker": "two"}, steps, {"input.txt": "ЗАПРОСЫ\nother\n"})
            runner.stop(second)
            deadline = time.monotonic() + 10
            while runner.active is not None and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertEqual(read_json(root / second / "job.json")["status"], "stopped")
            self.assertEqual(read_json(root / key / "job.json"), first)
            runner.update(root / second, status="running")
            restored = Jobs(root)
            self.assertEqual(read_json(restored.directory(second) / "job.json")["status"], "interrupted")

    def test_settings_validate_preview_and_claim_jobs(self):
        import re

        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Path(directory))
            client = app.test_client()
            homepage = client.get("/")
            token = re.search(rb'name="turbox-token" content="([^"]+)"', homepage.data)[1].decode()
            headers = {"X-TurBox-Token": token}
            self.assertEqual(client.post("/api/settings", json={"headless": True}).status_code, 403)
            self.assertEqual(client.get("/", headers={"Host": "outside.test"}).status_code, 400)
            self.assertEqual(client.post("/api/settings", json={"headless": True}, headers=headers).status_code, 200)
            self.assertTrue(client.get("/api/settings").json["settings"]["headless"])
            body = {"templates": [{"cities": ["Москва", "Казань"], "countries": ["Турция"], "nights": "7", "adults": "2", "date_range": "10.01.2099"}]}
            self.assertEqual(client.post("/api/preview/search", json=body, headers=headers).json["count"], 2)
            self.assertEqual(client.post("/api/jobs/affiliate", json={"source": "../../foo"}, headers=headers).status_code, 400)
            self.assertEqual(client.get("/api/jobs").json, [])

    def test_manual_affiliate_uses_visible_chrome_and_explicit_job_input(self):
        import re
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "a" * 32
            search = root / "jobs" / key
            write_json(search / "job.json", {"id": key, "status": "completed", "kind": "search", "created": "2026-12-09"})
            (search / "search.txt").write_text("synthetic", encoding="utf-8")
            client = create_app(root).test_client()
            token = re.search(rb'name="turbox-token" content="([^"]+)"', client.get("/").data)[1].decode()
            with patch.object(Jobs, "start", return_value="b" * 32) as start:
                result = client.post("/api/jobs/affiliate", json={"source": key, "manual_login": True},
                                     headers={"X-TurBox-Token": token})
            self.assertEqual(result.status_code, 202)
            self.assertEqual(start.call_args.kwargs["env"]["TURBOX_HEADLESS"], "0")
            _, _, args = next(start.call_args.args[2](root / "result"))
            self.assertIn("--wait-for-browser-login", args)
            self.assertEqual(args[args.index("--input") + 1], search / "search.txt")
