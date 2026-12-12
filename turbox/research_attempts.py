"""Persist per-review outcomes, including failures from older local jobs."""
from turbox.jobs import now, read_json, write_json


class ReviewAttempts:
    def __init__(self, path, previous_report):
        self.path = path
        self.rows = read_json(path, {})
        for error in previous_report.get("errors", []):
            if rid := error.get("review_id"):
                self.rows.setdefault(rid, {
                    "id": rid, "url": f"https://tophotels.ru/review/{rid}",
                    "status": error["status"], "kind": error.get("kind", error["status"]),
                    "message": error["message"], "attempts": 1,
                    "last_attempt": error.get("last_attempt") or previous_report.get("finished_at"),
                })

    def record(self, rid, link, status, *, kind=None, message=None):
        previous = self.rows.get(rid, {})
        event = {"status": status, "kind": kind or status, "message": message, "last_attempt": now()}
        history = previous.get("history", [])
        if previous and not history:
            history = [{key: previous.get(key) for key in event}]
        row = {"id": rid, "url": link, **event, "attempts": previous.get("attempts", 0) + 1,
               "history": [*history, event]}
        self.rows[rid] = row
        write_json(self.path, self.rows)
        return row

    def pending(self):
        return {rid: row for rid, row in self.rows.items() if row["status"] not in {"complete", "absent"}}
