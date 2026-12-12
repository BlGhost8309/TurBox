"""Isolated local jobs. A single worker owns external browser activity."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from turbox.paths import PROJECT_ROOT


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def stop_requested():
    marker = os.getenv("TURBOX_STOP_FILE")
    return bool(marker and Path(marker).is_file())


class Jobs:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.mkdir(parents=True, exist_ok=True)
        self.guard = threading.RLock()
        self.active = None
        for state in self.list():
            if state["status"] in {"queued", "running", "stopping"}:
                path = self.directory(state["id"])
                (path / "stop").touch()
                self.update(path, status="interrupted", reason="interrupted", finished=now())

    def directory(self, key):
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            raise ValueError("Некорректный ID задания")
        path = self.path / key
        if not (path / "job.json").is_file():
            raise ValueError("Задание не найдено")
        return path

    def list(self):
        rows = [read_json(path) for path in self.path.glob("*/job.json")]
        return sorted(rows, key=lambda row: row["created"], reverse=True)

    def update(self, path, **changes):
        with self.guard:
            state = read_json(path / "job.json")
            state.update(changes)
            write_json(path / "job.json", state)

    def start(self, kind, inputs, steps, files=None, *, env=None, total=None):
        with self.guard:
            if self.active is not None:
                raise ValueError("Уже выполняется задание. Дождитесь окончания или остановите его")
            key = uuid4().hex
            directory = self.path / key
            directory.mkdir()
            for name, value in (files or {}).items():
                (directory / name).write_text(value, encoding="utf-8")
            write_json(directory / "job.json", {"id": key, "kind": kind, "created": now(),
                       "status": "queued", "parameters": inputs, "completed": 0, "total": total, "counts": {}})
            self.active = key
            threading.Thread(target=self._run, args=(directory, steps, env), daemon=True).start()
            return key

    def stop(self, key):
        with self.guard:
            if key != self.active:
                raise ValueError("Задание уже завершено")
            path = self.directory(key)
            (path / "stop").touch()
            self.update(path, status="stopping")

    def _run(self, path, steps, options):
        marker = path / "stop"
        env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1",
                   TURBOX_STOP_FILE=str(marker))
        env.update(options or {})
        failed = False
        counts = {}
        completed = 0
        status = "interrupted"
        try:
            with (path / "job.log").open("a", encoding="utf-8") as log:
                for label, script, args in steps(path):
                    with self.guard:
                        if marker.exists():
                            break
                        self.update(path, status="running", stage=label)
                    process = subprocess.Popen([sys.executable, "-B", str(PROJECT_ROOT / script), *map(str, args)],
                                               cwd=PROJECT_ROOT, env=env, stdin=subprocess.DEVNULL,
                                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                               encoding="utf-8", errors="replace")
                    with process:
                        for line in process.stdout:
                            log.write(line)
                            log.flush()
                            if match := re.search(r"Сохранён #\d+: ([A-Z_]+)", line):
                                completed += 1
                                outcome = match[1]
                                counts[outcome] = counts.get(outcome, 0) + 1
                            changes = {"completed": completed, "counts": counts, "current": line.strip()[:400]}
                            if line.startswith("Ожидается ручной вход Travelpayouts"):
                                changes["stage"] = "Ожидается вход в Chrome"
                            elif line.startswith("Ручной вход Travelpayouts подтверждён"):
                                changes["stage"] = label
                            self.update(path, **changes)
                        code = process.wait()
                    if code == 3:
                        status = "authorization_required"
                        break
                    if code not in {0, 130}:
                        failed = True
                else:
                    status = ("partial" if completed else "failed") if failed else "completed"
                if marker.exists():
                    status = "stopped"
        except Exception as error:
            self.update(path, current=f"Ошибка выполнения: {type(error).__name__}")
            status = "failed"
        finally:
            with self.guard:
                try:
                    state = read_json(path / "job.json")
                    final = ("interrupted" if state["status"] == "interrupted" else
                             "stopped" if marker.exists() else status)
                    changes = {}
                    if state.get("kind") == "research":
                        from turbox.research_results import finish_reason

                        changes["reason"] = finish_reason(path, final)
                    self.update(path, status=final, finished=now(), **changes)
                finally:
                    self.active = None
