"""Loopback-only interface for the TurBox scripts."""
from __future__ import annotations

import hmac
import json
import os
import secrets
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, render_template, request, send_from_directory

from turbox.hotel_config import parse_hotel_params_from_url, validate_hotel_url
from turbox.jobs import Jobs, read_json, write_json
from turbox.paths import CONFIG_DIR, PROJECT_ROOT
from turbox.query_generation import generate_query_groups, render_search_config
from turbox.search_config import parse_config_links


def collection_input(data, *, future=True):
    groups = data.get("templates")
    if not isinstance(groups, list) or not groups or any(not isinstance(group, dict) for group in groups):
        raise ValueError("Добавьте хотя бы одну группу запросов")
    for group in groups:
        for field in ("cities", "countries"):
            if not isinstance(group.get(field), list) or not group[field] or not all(isinstance(v, str) and v.strip() for v in group[field]):
                raise ValueError("Для каждой группы задайте города и направления")
        if not all(str(group.get(field, "")).strip() for field in ("date_range", "nights", "adults")):
            raise ValueError("Укажите дату, ночи и число взрослых")
    result = generate_query_groups(groups)
    flat = [item for group in result for item in group]
    parse_config_links({"ЗАПРОСЫ": flat}, earliest=date.today() if future else None)
    header = f"ПАРАМЕТРЫ\nsearchMinPriceData={str(bool(data.get('cheapest'))).lower()}\n\nЗАПРОСЫ\n"
    return render_search_config(header, result), flat


def hotel_input(data, *, future=True):
    urls = list(dict.fromkeys(u.strip() for u in data.get("urls", "").splitlines() if u.strip()))
    cities = {}
    lines = [city.strip() for city in data.get("cities", "").splitlines() if city.strip()]
    for city in lines:
        cities.setdefault(city.casefold(), city)
    if not urls or not cities:
        raise ValueError("Укажите ссылки отелей и города вылета")
    for url in urls:
        validate_hotel_url(url, earliest=date.today() if future else None)
    return urls, list(cities.values()), len(lines) - len(cities)


def create_app(root=None):
    app = Flask(__name__, template_folder="web/templates", static_folder="web/static")
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    root = Path(root or PROJECT_ROOT / "local_workspace")
    jobs = Jobs(root / "jobs")
    settings_path = root / "settings.json"
    token = secrets.token_urlsafe(32)

    @app.before_request
    def local_only():
        if urlsplit(request.host_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
            abort(400)
        if request.method == "POST" and not hmac.compare_digest(request.headers.get("X-TurBox-Token", ""), token):
            abort(403)

    @app.errorhandler(ValueError)
    @app.errorhandler(TypeError)
    @app.errorhandler(KeyError)
    def invalid(error):
        return jsonify(error=str(error)), 400

    @app.get("/")
    def index():
        return render_template("index.html", token=token)

    def settings():
        defaults = read_json(CONFIG_DIR / "query_generator_config.json", {})
        hotel = {"urls": "\n".join(line for line in (CONFIG_DIR / "hotel_urls.txt").read_text(encoding="utf-8").splitlines()
                                  if line.strip().startswith("http")),
                 "cities": "\n".join(line.strip() for line in (CONFIG_DIR / "departure_cities.txt").read_text(encoding="utf-8").splitlines()
                                     if line.strip() and not line.startswith("#"))}
        return {"search": {"templates": defaults.get("templates", []), "cheapest": True},
                "hotel": hotel, "profiles": {}, "headless": False,
                "network": {"timeout": 20, "pause": 1.5, "hotel_ttl": 604800, "review_ttl": 1209600},
                **read_json(settings_path, {})}

    @app.route("/api/settings", methods=["GET", "POST"])
    def configuration():
        current = settings()
        if request.method == "POST":
            data = request.get_json()
            if not isinstance(data, dict):
                raise ValueError("Ожидается объект настроек")
            if "network" in data:
                network = data["network"]
                if not (1 <= float(network["timeout"]) <= 120 and 1 <= float(network["pause"]) <= 30
                        and 0 <= int(network["hotel_ttl"]) and 0 <= int(network["review_ttl"])):
                    raise ValueError("Проверьте таймаут, интервал запросов и сроки кэша")
            for key in ("search", "hotel", "profiles", "headless", "research", "network"):
                if key in data:
                    current[key] = data[key]
            write_json(settings_path, current)
        return jsonify(settings=current, results_path=str(jobs.path), travelpayouts=bool(
            (os.getenv("TRAVELPAYOUTS_EMAIL") and os.getenv("TRAVELPAYOUTS_PASSWORD"))
            or (CONFIG_DIR / "travelpayoutsSetup.txt").is_file() or (PROJECT_ROOT / ".env").is_file()))

    @app.post("/api/preview/<kind>")
    def preview(kind):
        data = request.get_json()
        if kind == "search":
            _, rows = collection_input(data, future=False)
            return jsonify(rows=rows, count=len(rows))
        if kind == "hotel":
            urls, cities, duplicates = hotel_input(data, future=False)
            return jsonify(count=len(urls)*len(cities), duplicates=duplicates, cities=cities,
                           hotels=[parse_hotel_params_from_url(url) for url in urls])
        if kind == "research":
            from turbox.research import filters, parse_items

            filters(data.get("options", {}))
            return jsonify(parse_items(data.get("text", "")))
        abort(404)

    @app.get("/api/jobs")
    def list_jobs():
        return jsonify(jobs.list())

    @app.post("/api/demo")
    def demo():
        from turbox.demo_data import save_demo_job

        return jsonify(id=save_demo_job(jobs.path)), 201

    @app.post("/api/jobs/<kind>")
    def start(kind):
        data = request.get_json()
        env = {"TURBOX_HEADLESS": "1"} if settings()["headless"] else {}
        total = None
        if kind == "search":
            config, rows = collection_input(data)
            if not data.get("convert"):
                total = len(rows)

            def steps(path):
                yield "Поиск туров", "collection_url_generator.py", ("--config", path / "input.txt", "--output", path / "search.txt")
                if data.get("convert") and (path / "search.txt").is_file():
                    yield "Партнёрские ссылки", "collection_link_converter.py", ("--noninteractive", "--input", path / "search.txt", "--output", path / "partners.txt")

            files = {"input.txt": config}
        elif kind == "hotel":
            urls, cities, _ = hotel_input(data)
            total = len(urls) * len(cities)

            def steps(path):
                yield "Поиск по отелям", "collection_url_generator.py", ("--hotel-mode", "--hotel-file", path / "hotels.txt",
                                                "--cities-file", path / "cities.txt", "--output", path / "hotel.txt")

            files = {"hotels.txt": "\n".join(urls), "cities.txt": "\n".join(cities)}
            # В живой проверке OnlineTours не отдавал форму отеля в headless Chrome.
            env["TURBOX_HEADLESS"] = "0"
        elif kind == "affiliate":
            source = jobs.directory(data.get("source", ""))
            state = read_json(source / "job.json")
            if state["status"] in {"queued", "running", "stopping"}:
                raise ValueError("Дождитесь сохранения результатов поиска")
            retry = bool(data.get("retry"))
            manual_login = bool(data.get("manual_login"))
            if state["kind"] == "affiliate":
                original = jobs.directory(state["parameters"]["source"])
            else:
                original = source
            search_file = next((original / name for name in ("search.txt", "hotel.txt") if (original / name).is_file()), None)
            if search_file is None:
                raise ValueError("В выбранном задании нет сохранённого поиска")

            def steps(path):
                args = ["--noninteractive", "--input", search_file, "--output", path / "partners.txt"]
                if manual_login:
                    args += ["--manual-login", "--wait-for-browser-login"]
                if search_file.name == "hotel.txt":
                    args.append("--hotel-mode")
                if retry:
                    args += ["--retry", source / "partners.json"]
                yield "Партнёрские ссылки", "collection_link_converter.py", args

            files = {}
            data["source"] = original.name
            if manual_login:
                env["TURBOX_HEADLESS"] = "0"
        elif kind == "research":
            from turbox.research import filters, parse_items
            network = settings()["network"]
            options = {**data.get("options", {}), **network}
            filters(options)
            if options.get("limit") and int(options["limit"]) < 1:
                raise ValueError("Лимит отзывов должен быть положительным")
            parsed = parse_items(data.get("text", ""))
            if parsed["errors"] or not parsed["items"]:
                raise ValueError("Проверьте список отелей и исправьте нераспознанные строки")
            total = len(parsed["items"])
            previous = data.get("resume")
            if previous:
                original = jobs.directory(previous)
                if read_json(original / "job.json")["kind"] != "research":
                    raise ValueError("Для продолжения выберите задание сбора отзывов")
                if read_json(original / "request.json", {}).get("synthetic"):
                    raise ValueError("Синтетический пример предназначен для локального анализа")
            confirmations = data.get("confirmations", {})
            if confirmations:
                from turbox.research import HOTEL_ID
                from turbox.reviews import normalized

                original = jobs.directory(data.get("confirmation_source", ""))
                outcomes = read_json(original / "collection.json", [])
                known = read_json(root / "research_cache" / "confirmed.json", {})
                for row in outcomes:
                    identity = confirmations.get(str(row["input_index"]))
                    if not identity:
                        continue
                    if not HOTEL_ID.fullmatch(identity) or not any(c.get("source_id") == identity for c in row.get("candidates", [])):
                        raise ValueError("Подтверждённый отель отсутствует в списке кандидатов")
                    key = normalized("|".join(str(row.get(k) or "") for k in ("name", "country", "resort")))
                    known[key] = identity
                write_json(root / "research_cache" / "confirmed.json", known)

            def steps(path):
                yield "Сбор отзывов TopHotels", "research_job.py", ("acquire", path)

            files = {"request.json": json.dumps({"items": parsed["items"], "options": options,
                                                  "resume": previous}, ensure_ascii=False)}
        elif kind == "stats":
            from turbox.research import filters

            filters(data)
            if data.get("month") and not 1 <= int(data["month"]) <= 12:
                raise ValueError("Укажите месяц от 1 до 12")
            source = jobs.directory(data.get("source", ""))
            if not (source / "collection.json").is_file():
                raise ValueError("В выбранном задании ещё нет сохранённых данных")
            if data.get("fragments") and not data.get("groups"):
                raise ValueError("Для выгрузки фрагментов задайте хотя бы одну тему")

            def steps(path):
                yield "Расчёт и экспорт", "research_job.py", ("analyze", path)

            files = {"request.json": json.dumps(data, ensure_ascii=False)}
        else:
            abort(404)
        return jsonify(id=jobs.start(kind, data, steps, files, env=env, total=total)), 202

    @app.get("/api/jobs/detail/<key>")
    def detail(key):
        path = jobs.directory(key)
        state = read_json(path / "job.json")
        state["files"] = [p.name for p in path.iterdir() if p.is_file() and p.suffix in {".txt", ".md", ".json", ".csv", ".zip"}]
        log = path / "job.log"
        if log.exists():
            with log.open("rb") as source:
                source.seek(max(0, log.stat().st_size - 24000))
                state["log"] = source.read().decode("utf-8", errors="replace")
        state["partners"] = read_json(path / "partners.json", {}).get("records", [])
        state["research"] = read_json(path / "collection.json", [])
        state["statistics"] = read_json(path / "statistics.json", [])
        state["search_rows"] = []
        for name in ("search.txt", "hotel.txt"):
            artifact = path / name
            if artifact.is_file():
                lines = artifact.read_text(encoding="utf-8").splitlines()
                state["search_rows"] = lines[-300:]
        return jsonify(state)

    @app.post("/api/jobs/stop/<key>")
    def stop(key):
        jobs.stop(key)
        return jsonify(ok=True)

    @app.get("/api/jobs/file/<key>/<name>")
    def download(key, name):
        if not name or Path(name).name != name or Path(name).suffix not in {".txt", ".md", ".json", ".csv", ".zip", ".log"}:
            abort(404)
        return send_from_directory(jobs.directory(key), name, as_attachment=True)

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=8765, debug=False)
