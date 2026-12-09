"""Worker entry point used by the local TurBox web application."""
from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

from turbox.jobs import read_json, stop_requested, write_json
from turbox.research import Fetcher, SourceError, collect_hotel, read_reviews, resolve, select_reviews, statistics
from turbox.research_export import export


def acquire(path, request):
    options = request["options"]
    cache = path.parent.parent / "research_cache"
    confirmed = read_json(cache / "confirmed.json", {})
    fetcher = Fetcher(timeout=float(options.get("timeout", 20)), pause=float(options.get("pause", 1.5)))
    previous = request.get("resume")
    if previous and re.fullmatch(r"[0-9a-f]{32}", previous):
        root = path.parent / previous
        old_request = read_json(root / "request.json", {})
        if old_request.get("options") == options and old_request.get("items") == request["items"]:
            if (root / "hotels").is_dir():
                shutil.copytree(root / "hotels", path / "hotels", dirs_exist_ok=True)
            if (root / "collection.json").is_file():
                shutil.copyfile(root / "collection.json", path / "collection.json")
    outcomes = read_json(path / "collection.json", [])
    processed = {row["input_index"] for row in outcomes if row["status"] == "success"}
    by_id = {}
    try:
        for i, item in enumerate(request["items"], 1):
            if stop_requested():
                return 130
            if item["input_index"] in processed:
                print(f"Сохранён #{i}: REUSED", flush=True)
                continue
            print(f"Отель {i} из {len(request['items'])}: {item['name']}", flush=True)
            row = {**item}
            try:
                identity, candidates = resolve(item, fetcher, confirmed)
                row.update(hotel_id=identity, candidates=candidates)
                if identity is None:
                    row["status"] = "ambiguous" if candidates else "not_found"
                else:
                    if identity not in by_id:
                        by_id[identity] = collect_hotel(identity, path / "hotels" / identity, cache, options, fetcher)
                    row["collection"] = by_id[identity]
                    row["status"] = "success" if row["collection"]["complete"] else "partial"
                    if row["collection"]["stop_reason"] == "access_restricted":
                        row["status"] = "access_restricted"
            except SourceError as error:
                row.update(status=error.status, message=str(error))
            except Exception as error:
                row.update(status="error", message=type(error).__name__)
            outcomes = [prior for prior in outcomes if prior["input_index"] != item["input_index"]]
            outcomes.append(row)
            write_json(path / "collection.json", outcomes)
            print(f"Сохранён #{i}: {row['status'].upper()}", flush=True)
            if row["status"] == "access_restricted":
                return 2
    finally:
        fetcher.close()
    return 130 if stop_requested() else (0 if all(row["status"] == "success" for row in outcomes) else 2)


def analyze(path, request):
    source = path.parent / request["source"]
    source_request = read_json(source / "request.json", {})
    outcomes = read_json(source / "collection.json", [])
    selected_ids = request.get("hotel_ids") or []
    materials = []
    seen = set()
    for row in outcomes:
        identity = row.get("hotel_id")
        if not identity or identity in seen or (selected_ids and identity not in selected_ids):
            continue
        if stop_requested():
            return 130
        seen.add(identity)
        directory = source / "hotels" / identity
        info = read_json(directory / "hotel.json")
        report = read_json(directory / "collection.json", {})
        if not info:
            continue
        rows = read_reviews(directory / "reviews.jsonl")
        selected, mentions = select_reviews(rows, request)
        stats = statistics(info, selected, request, complete=bool(report.get("complete")))
        stats["synthetic"] = bool(source_request.get("synthetic"))
        if mentions:
            stats["mentions"] = {key: value for key, value in mentions.items() if key != "items"}
        materials.append((row, info, selected, report, stats))
        print(f"Сохранён #{len(materials)}: ANALYZED", flush=True)
    if not materials:
        print("Нет сохранённых карточек для выбранного экспорта")
        return 2
    export_parameters = {
        **request,
        "synthetic": bool(source_request.get("synthetic")),
        "collection_filters": source_request.get("options", {}),
    }
    archive = export(path, source.name, export_parameters, materials, outcomes)
    print(f"Создан архив {archive.name}", flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["acquire", "analyze"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    request = read_json(args.directory / "request.json")
    return (acquire if args.mode == "acquire" else analyze)(args.directory, request)


if __name__ == "__main__":
    raise SystemExit(main())
