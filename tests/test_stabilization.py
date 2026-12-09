import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import collection_link_converter as converter
from collection_url_generator import append_result, get_cheapest_price_and_url, set_adults
from turbox.collection_io import read_collection_urls_file
from turbox.hotel_config import read_departure_cities, validate_hotel_url
from turbox.search_config import build_filtered_url, parse_config_links


class StabilizationTests(unittest.TestCase):
    def test_manual_login_wait_honors_cancel(self):
        import link_converter as converter

        driver = Mock(current_window_handle="login")
        wait = Mock()
        wait.until.side_effect = lambda condition: condition(driver)
        with patch.object(converter, "WebDriverWait", return_value=wait) as waiter, patch.object(
            converter, "stop_requested", return_value=True
        ):
            with self.assertRaisesRegex(converter.AuthorizationRequired, "отменён"):
                converter.wait_for_user_login(driver)
        self.assertEqual(waiter.call_args.args[1], 600)

    def test_partner_match_ignores_old_rows_and_other_tags(self):
        from link_converter import matching_new_partner_links

        def row(identifier, tag, url):
            result = Mock()
            result.get_attribute.return_value = identifier
            result.find_elements.side_effect = lambda _, selector: [Mock(text=tag if "subId" in selector else url)]
            return result

        source = "https://example.test/tours/start"
        target = "https://example.test/partner/link"
        driver = Mock()
        driver.find_elements.return_value = [row("old", "tag", "https://example.test/old"),
                                             row("other", "other-tag", "https://example.test/other"),
                                             row("unconverted", "tag", source), row("new", "tag", target)]
        self.assertEqual(matching_new_partner_links(driver, {"old"}, "tag", source), {target})

    def test_hotel_uses_lowest_visible_offer_price(self):
        import collection_url_generator as generator

        prices = [Mock(text="от 111 301 ₽ за 2-х"), Mock(text="от 95\u00a0899 ₽ за 2-х"), Mock(text="от 1 ₽")]
        for index, price in enumerate(prices):
            price.is_displayed.return_value = index != 2
        driver = Mock(current_url="https://www.onlinetours.ru/oteli/turkey/example?depart_city_id=1")
        driver.find_elements.side_effect = [[], prices]
        with patch.object(generator.browser, "By", Mock()), patch.object(generator.time, "sleep"):
            self.assertEqual(get_cheapest_price_and_url(driver), ("от 95 899 р", driver.current_url))

    def test_hotel_uses_explicit_empty_state(self):
        import collection_url_generator as generator

        notice = Mock()
        notice.is_displayed.return_value = True
        driver = Mock(current_url="https://www.onlinetours.ru/oteli/turkey/example?depart_city_id=2")
        driver.find_elements.return_value = [notice]
        with patch.object(generator.browser, "By", Mock()), patch.object(generator.time, "sleep"):
            self.assertEqual(get_cheapest_price_and_url(driver), ("NO_RESULTS", driver.current_url))
        self.assertIn("В этот день туров нет", driver.find_elements.call_args.args[1])

    def test_background_captcha_badge_does_not_trigger_manual_login(self):
        from link_converter import _has_captcha

        invisible, visible = Mock(), Mock()
        invisible.is_displayed.return_value = False
        visible.is_displayed.return_value = True
        driver = Mock(page_source="<script>recaptcha</script>")
        driver.find_elements.return_value = [invisible]
        self.assertFalse(_has_captcha(driver))
        driver.find_elements.return_value = [invisible, visible]
        self.assertTrue(_has_captcha(driver))
    def test_collection_writer_to_conversion_preserves_all_url_variants(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "results.txt"
            day = datetime(2099, 12, 14)
            rows = [("от 80000", "https://example.test/tours/one"),
                    ("Новая дата 16 дек | от 82000", "https://example.test/tours/two"),
                    (None, "https://example.test/tours/three"), (None, "NO_RESULTS")]
            for index, (details, url) in enumerate(rows, 1):
                append_result(index, "Москва", "Турция", day, day, 7, 8, 2, url, details, path)
            items = read_collection_urls_file(path)
        self.assertEqual([(item[0], item[5], item[6]) for item in items],
                         [(1, "14.12.2099", 80000), (2, "16 дек", 82000), (3, "14.12.2099", 0)])
        statuses = []
        get_link = Mock(side_effect=[None, "https://example.test/partner/two", RuntimeError("network")])
        with patch.object(converter.time, "sleep"):
            result = converter.convert_collection_urls(None, items, {}, get_link, statuses)
        self.assertEqual([r[2] for r in result], [rows[0][1], "https://example.test/partner/two", rows[2][1]])
        self.assertEqual([s["status"] for s in statuses], ["CONVERSION_ERROR", "CONVERTED", "CONVERSION_ERROR"])

    def test_hotel_conversion_uses_name_for_each_section(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.txt"
            target = Path(directory) / "partners.txt"
            source.write_text("Отель 1: Blue\n1. Санкт-Петербург - от 80000 р | https://example.test/1\n"
                              "Отель 2: Green\n1. Санкт-Петербург - от 81000 р | https://example.test/2\n",
                              encoding="utf-8")
            get_link = Mock(side_effect=["https://example.test/p1", "https://example.test/p2"])
            statuses = []
            with patch.object(converter.time, "sleep"):
                converter.run_hotel_city_converter_mode(source, None, {}, get_link, statuses, target)
            self.assertEqual([row["key"] for row in statuses], ["1:1", "2:1"])
            self.assertEqual([call.args[2] for call in get_link.call_args_list], ["spb_blue_80000", "spb_green_81000"])

    def test_filters_preserve_repeated_values(self):
        url = build_filtered_url("https://example.test/tours?q=A%26B%2BC&kids_ages[]=4&kids_ages[]=7&empty=",
                                 {"sort": "price"})
        self.assertEqual(parse_qs(urlparse(url).query, keep_blank_values=True),
                         {"q": ["A&B+C"], "kids_ages[]": ["4", "7"], "empty": [""], "sort": ["price"]})

    def test_invalid_requests_are_rejected(self):
        for line in ("Москва|Турция|10.12.2026|ночей:7|взрослых:3",
                     "Москва|Турция|10.12.2026|ночей:9-7|взрослых:2",
                     "Москва|Турция|01.12.2026|ночей:7|взрослых:2",
                     "Москва|Турция|10.12.2026|ночей:7|взрослых:2|неизвестно:да"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_config_links({"ЗАПРОСЫ": [line]}, earliest=date(2026, 12, 8))
        self.assertFalse(set_adults(None, 3))

    def test_hotel_validation_and_duplicate_cities(self):
        for url in ("https://example.test/oteli/turkey/one",
                    "https://www.onlinetours.ru/oteli/turkey/one?start_from=2026-01-01",
                    "https://www.onlinetours.ru/oteli/turkey/one?start_from=2026-12-10&kids=2&kids_ages[]=5"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_hotel_url(url, earliest=date(2026, 12, 8))
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "cities.txt"
            file.write_text("Казань\nказань\nМосква\n", encoding="utf-8")
            self.assertEqual(read_departure_cities(file, unique=True), ["Казань", "Москва"])

    def test_empty_conversion_exits_without_browser(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "empty.txt"
            source.touch()
            with patch.object(converter, "init_selenium") as selenium:
                self.assertEqual(converter.main(["--input", str(source)]), 2)
            selenium.assert_not_called()
