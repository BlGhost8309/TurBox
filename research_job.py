"""Worker entry point used by the local TurBox web application."""
from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

from turbox.jobs import now, read_json, stop_requested, write_json
from turbox.research import HOTEL_ID, Fetcher, SourceError, collect_hotel, read_reviews, resolve, select_reviews, statistics
from turbox.research_export import export
from turbox.research_progress import ResearchProgress
from turbox.research_results import FINISH_LABELS


def acquire(path, request):
    options = request["options"]
    cache = path.parent.parent / "research_cache"
    confirmed = read_json(cache / "confirmed.json", {})
    fetcher = Fetcher(timeout=float(options.get("timeout", 20)), pause=float(options.get("pause", 1.5)))
    progress = ResearchProgress(path / "progress.json", len(request["items"]))
    fetcher.progress = progress
    previous = request.get("resume")
    old_request = {}
    if previous and re.fullmatch(r"[0-9a-f]{32}", previous):
        root = path.parent / previous
        old_request = read_json(root / "request.json", {})
        if old_request.get("items") == request["items"]:
            if (root / "hotels").is_dir():
                shutil.copytree(root / "hotels", path / "hotels", dirs_exist_ok=True)
            if (root / "collection.json").is_file():
                shutil.copyfile(root / "collection.json", path / "collection.json")
    outcomes = read_json(path / "collection.json", [])
    overrides = request.get("overrides", {})
    unchanged = bool(previous and old_request.get("options") == options)
    processed = {row["input_index"] for row in outcomes if row["status"] == "success"
                 and str(row["input_index"]) not in overrides} if unchanged else set()
    previous_rows = {row["input_index"]: row for row in outcomes}
    by_id = {}
    try:
        for i, item in enumerate(request["items"], 1):
            if stop_requested():
                return 130
            if item["input_index"] in processed:
                print(f"Сохранён #{i}: REUSED", flush=True)
                continue
            previous_row = previous_rows.get(item["input_index"], {})
            if options.get("retry_reviews") and not previous_row.get("hotel_id"):
                continue
            progress.hotel(i, item["name"])
            row = {**item}
            outcomes = [prior for prior in outcomes if prior["input_index"] != item["input_index"]]
            try:
                old_identity = previous_row.get("hotel_id")
                override = overrides.get(str(item["input_index"]))
                identity, candidates = resolve({**item, "hotel_id": override or old_identity or item["hotel_id"]},
                                               fetcher, confirmed)
                row.update(hotel_id=identity, candidates=candidates)
                progress.success()
                if identity is None:
                    row["status"] = "ambiguous" if candidates else "not_found"
                else:
                    if card := read_json(path / "hotels" / identity / "hotel.json", {}):
                        progress.state["hotel_name"] = card.get("name") or item["name"]
                    if identity not in by_id:
                        # Make the hotel discoverable even if the worker exits during its first collection.
                        write_json(path / "collection.json", [*outcomes, {**row, "status": "partial"}])
                        collection_options = {**options, "defer_previous_attempts": bool(previous)}
                        by_id[identity] = collect_hotel(identity, path / "hotels" / identity, cache,
                                                        collection_options, fetcher, progress)
                    row["collection"] = by_id[identity]
                    row["status"] = "success" if row["collection"]["complete"] else "partial"
                    if row["collection"]["stop_reason"] == "access_restricted":
                        row["status"] = "access_restricted"
                    row["reason"] = row["collection"]["stop_reason"]
                    if card := read_json(path / "hotels" / identity / "hotel.json", {}):
                        row["name"] = card.get("name") or row["name"]
            except SourceError as error:
                row.update(status=error.status, reason=error.status, message=str(error))
            except Exception as error:
                row.update(status="error", message=type(error).__name__)
            outcomes.append(row)
            write_json(path / "collection.json", outcomes)
            if row.get("message"):
                print(f"{now()} — {item['name']}: {row['message']}", flush=True)
            elif row.get("reason"):
                print(f"{now()} — {FINISH_LABELS.get(row['reason'], row['reason'])}", flush=True)
            print(f"{now()} — Сохранён #{i}: {row['status'].upper()}", flush=True)
            if row["status"] == "access_restricted":
                return 2
    finally:
        fetcher.close()
    return 130 if stop_requested() else (0 if all(row["status"] == "success" for row in outcomes) else 2)


def export_results(source, output, request, *, quiet=False):
    source_request = read_json(source / "request.json", {})
    outcomes = read_json(source / "collection.json", [])
    selected_ids = request.get("hotel_ids") or []
    materials = []
    seen = set()
    for row in outcomes:
        identity = row.get("hotel_id")
        if not identity or not HOTEL_ID.fullmatch(identity) or identity in seen or (selected_ids and identity not in selected_ids):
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
        if not quiet:
            print(f"Сохранён #{len(materials)}: ANALYZED", flush=True)
    if not materials:
        print("Нет сохранённых карточек для выбранного экспорта")
        return 2
    export_parameters = {
        **request,
        "synthetic": bool(source_request.get("synthetic")),
        "collection_filters": source_request.get("options", {}),
    }
    return export(output, source.name, export_parameters, materials, outcomes, sidecars=not quiet)


def analyze(path, request):
    archive = export_results(path.parent / request["source"], path, request)
    if isinstance(archive, int):
        return archive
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
