"""Persist live collection counters separately from the durable review results."""
from time import monotonic

from turbox.jobs import now, write_json


class ResearchProgress:
    def __init__(self, path, total):
        self.path = path
        self.started = monotonic()
        self.state = {"hotel_total": total, "retries": 0, "last_success": None, "waiting": False}
        self.report = {}
        self.last_write = 0

    def hotel(self, index, name):
        self.report = {}
        self.state.update(hotel_index=index, hotel_name=name, retries=0)
        self.stage("Идентификация", log=True, force=True)

    def stage(self, label, *, log=False, force=False):
        changed = self.state.get("stage") != label
        self.state["stage"] = label
        self.publish(force=force or changed and log)
        if log and (changed or force):
            print(f"{now()} — {label}: {self.state['hotel_name']}", flush=True)

    def network(self, waiting):
        self.state["waiting"] = waiting
        self.publish(force=True)

    def retry(self):
        self.state["retries"] += 1
        self.publish(force=True)

    def success(self):
        self.state["last_success"] = now()
        self.publish()

    def publish(self, *, force=False):
        current = monotonic()
        if not force and current - self.last_write < 0.5:
            return
        counts = {key: self.report.get(key, 0) for key in (
            "pages", "discovered", "attempted", "downloaded", "matched", "filtered", "cache_hits")}
        write_json(self.path, {**self.state, **counts, "errors": len(self.report.get("errors", [])),
                               "reason": self.report.get("stop_reason"), "complete": self.report.get("complete"),
                               "elapsed_seconds": int(current - self.started), "updated": now()})
        self.last_write = current
