"""Loopback-only interface for the TurBox scripts."""
from __future__ import annotations

import hmac
import json
import os
import secrets
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, render_template, request, send_file, send_from_directory

from turbox.affiliate_formatting import parse_hotel_city_line
from turbox.collection_io import read_collection_urls_file
from turbox.hotel_config import parse_hotel_params_from_url, validate_hotel_url
from turbox.jobs import Jobs, read_json, write_json
from turbox.paths import CONFIG_DIR, PROJECT_ROOT
from turbox.query_generation import generate_query_groups, render_search_config
from turbox.research_results import FINISH_LABELS, finish_reason, history_summary, result_rows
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


def source_summary(path, state):
    """Describe the links actually present in a saved search."""
    params = state.get("parameters", {})
    if state["kind"] == "search" and (path / "search.txt").is_file():
        rows = read_collection_urls_file(path / "search.txt")
        cities = dict.fromkeys(row[1] for row in rows)
        destinations = dict.fromkeys(row[2] for row in rows)
        return {"cities": list(cities), "destinations": list(destinations), "hotels": [], "links": len(rows)}
    if state["kind"] == "hotel" and (path / "hotel.txt").is_file():
        rows = (path / "hotel.txt").read_text(encoding="utf-8").splitlines()
        hotels = [row.split(": ", 1)[1] for row in rows if row.startswith("Отель ") and ": " in row]
        cities = (path / "cities.txt").read_text(encoding="utf-8").splitlines() if (path / "cities.txt").is_file() else []
        destinations = dict.fromkeys(parse_hotel_params_from_url(url)["country"] for url in params.get("urls", "").splitlines() if url)
        links = sum(bool(parsed[3]) for row in rows if (parsed := parse_hotel_city_line(row)))
        return {"cities": cities, "destinations": list(destinations), "hotels": hotels, "links": links}
    return None


def partner_records(path, jobs, state):
    rows = read_json(path / "partners.json", {}).get("records", [])
    if not rows or rows[0].get("city"):
        return rows
    source_id = state.get("parameters", {}).get("source")
    try:
        source = jobs.directory(source_id) if source_id else path
    except ValueError:
        return rows
    locations = {}
    if (source / "hotel.txt").is_file():
        hotel, group = "", 1
        for line in (source / "hotel.txt").read_text(encoding="utf-8").splitlines():
            if line.startswith("Отель ") and ": " in line:
                prefix, hotel = line.split(": ", 1)
                group = prefix.removeprefix("Отель ")
            elif parsed := parse_hotel_city_line(line):
                locations[f"{group}:{parsed[0]}"] = {"hotel": hotel, "city": parsed[1]}
    elif (source / "search.txt").is_file():
        locations = {str(row[0]): {"city": row[1], "country": row[2]}
                     for row in read_collection_urls_file(source / "search.txt")}
    return [{**locations.get(row["key"], {}), **row} for row in rows]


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
            parsed = parse_config_links({"ЗАПРОСЫ": rows})
            past_dates = sum(start.date() < date.today() for _, _, start, *_ in parsed)
            return jsonify(rows=rows, count=len(rows), past_dates=past_dates)
        if kind == "hotel":
            urls, cities, duplicates = hotel_input(data, future=False)
            return jsonify(count=len(urls)*len(cities), duplicates=duplicates, cities=cities,
                           hotels=[{**parse_hotel_params_from_url(url), "url": url,
                                    "slug": urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]} for url in urls])
        if kind == "research":
            from turbox.research import filters, parse_items

            filters(data.get("options", {}))
            return jsonify(parse_items(data.get("text", "")))
        abort(404)

    @app.get("/api/jobs")
    def list_jobs():
        states = jobs.list()
        by_id = {state["id"]: state for state in states}
        conversions = {}
        for state in states:
            if state["kind"] == "affiliate":
                conversions.setdefault(state.get("parameters", {}).get("source"), []).append(state)
            elif state["kind"] in {"search", "hotel"} and (jobs.path / state["id"] / "partners.json").is_file():
                conversions.setdefault(state["id"], []).append(state)
        for state in states:
            source = state
            if state["kind"] == "affiliate":
                source = by_id.get(state.get("parameters", {}).get("source"), {})
            if source and source["kind"] in {"search", "hotel"}:
                # Only scan completed, immutable output files, once per source per response.
                if "affiliate_source" not in source:
                    summary = None if source["status"] in {"queued", "running", "stopping"} else source_summary(jobs.path / source["id"], source)
                    source["affiliate_source"] = ({**summary, "kind": source["kind"],
                                                   "converted": bool(conversions.get(source["id"]))}
                                                  if summary is not None else None)
                state["affiliate_source"] = source["affiliate_source"]
            if state["kind"] == "research":
                state["result_summary"] = history_summary(jobs.path / state["id"], state)
            elif state["kind"] == "stats":
                result_path = jobs.path / state["id"]
                rows = read_json(result_path / "statistics.json", [])
                if rows:
                    state["result_summary"] = {
                        "names": [row["name"] for row in rows], "hotel_count": len(rows),
                        "review_count": sum(row["sample"]["reviews"] for row in rows),
                        "complete": all(row.get("coverage_confirmed") for row in rows),
                        "export": any(result_path.glob("*.zip")),
                    }
        return jsonify(states)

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
            if retry and not (source / "partners.json").is_file():
                raise ValueError("Для повтора неудачных записей выберите задание с результатом конвертации")

            def steps(path):
                args = ["--noninteractive", "--input", search_file, "--output", path / "partners.txt"]
                if manual_login:
                    args += ["--manual-login", "--wait-for-browser-login"]
                if search_file.name == "hotel.txt":
                    args.append("--hotel-mode")
                if retry:
                    args += ["--retry", source / "partners.json"]
                elif not manual_login:
                    candidates = [job for job in jobs.list() if job["id"] == original.name or (
                        job["kind"] == "affiliate" and job["parameters"].get("source") == original.name)]
                    report = next((jobs.path / job["id"] / "partners.json" for job in candidates
                                   if (jobs.path / job["id"] / "partners.json").is_file()), None)
                    if report is not None:
                        args += ["--reuse", report]
                yield "Партнёрские ссылки", "collection_link_converter.py", args

            files = {}
            data["source"] = original.name
            if manual_login:
                env["TURBOX_HEADLESS"] = "0"
        elif kind == "research":
            from turbox.research import HOTEL_ID, confirmation_key, filters, hotel_id, parse_items
            network = settings()["network"]
            previous = data.get("resume")
            if previous:
                original = jobs.directory(previous)
                previous_state = read_json(original / "job.json")
                if previous_state["kind"] != "research":
                    raise ValueError("Для продолжения выберите задание сбора отзывов")
                if previous_state["status"] in {"queued", "running", "stopping"}:
                    raise ValueError("Дождитесь завершения исходного задания")
                previous_request = read_json(original / "request.json", {})
                if previous_request.get("synthetic"):
                    raise ValueError("Синтетический пример предназначен для локального анализа")
                network = {key: previous_request.get("options", {}).get(key, value)
                           for key, value in network.items()}
            options = {**data.get("options", {}), **network}
            options["retry_reviews"] = bool(data.get("retry_reviews"))
            if options["retry_reviews"] and not previous:
                raise ValueError("Для повтора укажите исходное задание сбора")
            filters(options)
            if options.get("limit") and int(options["limit"]) < 1:
                raise ValueError("Лимит отзывов должен быть положительным")
            parsed = parse_items(data.get("text", ""))
            if parsed["errors"] or not parsed["items"]:
                raise ValueError("Проверьте список отелей и исправьте нераспознанные строки")
            total = len(parsed["items"])
            confirmations = data.get("confirmations", {})
            overrides = {}
            direct = data.get("direct_references", {})
            if confirmations or direct:
                original = jobs.directory(data.get("confirmation_source", ""))
                outcomes = read_json(original / "collection.json", [])
                known = read_json(root / "research_cache" / "confirmed.json", {})
                for row in outcomes:
                    key = str(row["input_index"])
                    if reference := str(direct.get(key) or "").strip():
                        identity = hotel_id(reference)
                        if not identity:
                            raise ValueError("Уточните отель прямой ссылкой TopHotels или ID")
                        overrides[key] = identity
                        known[confirmation_key(row)] = identity
                        continue
                    identity = confirmations.get(key)
                    if not identity:
                        continue
                    if not HOTEL_ID.fullmatch(identity) or not any(c.get("source_id") == identity for c in row.get("candidates", [])):
                        raise ValueError("Подтверждённый отель отсутствует в списке кандидатов")
                    known[confirmation_key(row)] = identity
                write_json(root / "research_cache" / "confirmed.json", known)

            def steps(path):
                yield "Сбор отзывов TopHotels", "research_job.py", ("acquire", path)

            files = {"request.json": json.dumps({"items": parsed["items"], "options": options,
                                                  "resume": previous, "overrides": overrides}, ensure_ascii=False)}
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
        state["exports"] = sorted((p.name for p in (path / "exports").glob("*.zip")), reverse=True)
        log = path / "job.log"
        if log.exists():
            with log.open("rb") as source:
                source.seek(max(0, log.stat().st_size - 24000))
                state["log"] = source.read().decode("utf-8", errors="replace")
        state["partners"] = partner_records(path, jobs, state)
        state["research"] = result_rows(path)
        if state["kind"] == "research":
            state["reason"] = state.get("reason") or finish_reason(path, state["status"])
            state["reason_label"] = FINISH_LABELS.get(state["reason"])
            state["complete"] = bool(state["research"]) and all(
                row.get("collection", {}).get("complete") for row in state["research"])
        state["statistics"] = read_json(path / "statistics.json", [])
        state["progress"] = read_json(path / "progress.json")
        state["search_rows"] = []
        for name in ("search.txt", "hotel.txt"):
            artifact = path / name
            if artifact.is_file():
                lines = artifact.read_text(encoding="utf-8").splitlines()
                state["search_rows"] = lines[-300:]
        return jsonify(state)

    def review_hotel(key, identity):
        from turbox.research import HOTEL_ID

        source = jobs.directory(key)
        if not HOTEL_ID.fullmatch(identity) or not any(row.get("hotel_id") == identity for row in result_rows(source)):
            abort(404)
        path = source / "hotels" / identity
        if not (path / "hotel.json").is_file():
            abort(404)
        return source, path

    @app.get("/api/jobs/reviews/<key>/<identity>")
    def show_reviews(key, identity):
        from turbox.research import read_reviews

        _, path = review_hotel(key, identity)
        page = max(1, request.args.get("page", 1, type=int))
        rows = read_reviews(path / "reviews.jsonl")
        start = (page - 1) * 20
        return jsonify(hotel=read_json(path / "hotel.json")["name"], rows=rows[start:start + 20],
                       page=page, total=len(rows), page_size=20)

    @app.get("/api/jobs/reviews/<key>/<identity>/<format>")
    def download_reviews(key, identity, format):
        from turbox.research import read_reviews
        from turbox.research_export import hotel_directory, reviews_md
        from io import BytesIO

        if format not in {"md", "jsonl", "json"}:
            abort(404)
        _, path = review_hotel(key, identity)
        info = read_json(path / "hotel.json")
        rows = read_reviews(path / "reviews.jsonl")
        if format == "md":
            content = reviews_md(info, rows)
        elif format == "json":
            content = json.dumps({"hotel": info, "collection": read_json(path / "collection.json", {}),
                                  "review_attempts": read_json(path / "review_attempts.json", {}),
                                  "reviews": rows}, ensure_ascii=False, indent=2)
        else:
            content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        filename = hotel_directory(info["name"], identity).split("/", 1)[1]
        return send_file(BytesIO(content.encode("utf-8")), as_attachment=True,
                         download_name=f"{filename}.{format}")

    @app.post("/api/jobs/export/<key>")
    def export_collection(key):
        from research_job import export_results

        source = jobs.directory(key)
        state = read_json(source / "job.json")
        if state["kind"] != "research" or state["status"] in {"queued", "running", "stopping"}:
            raise ValueError("Выберите сохранённый результат сбора")
        identity = request.get_json().get("hotel_id")
        if identity:
            review_hotel(key, identity)
        options = {"hotel_ids": [identity]} if identity else {}
        archive = export_results(source, source / "exports", options, quiet=True)
        if isinstance(archive, int):
            raise ValueError("В выбранном задании нет сохранённых карточек")
        return jsonify(file=archive.name), 201

    @app.get("/api/jobs/export/<key>/<name>")
    def download_collection(key, name):
        if Path(name).name != name or not name.endswith(".zip"):
            abort(404)
        return send_from_directory(jobs.directory(key) / "exports", name, as_attachment=True)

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
