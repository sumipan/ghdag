"""ghdag.io.queue — queue directory scan / result lookup."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ghdag.core.vocabulary import QUEUE_FILE_RE
from ghdag.io.done import load_done_from_dir


@dataclass(frozen=True)
class QueueTask:
    """A single task in the queue directory. Links order/result/stderr keyed by UUID."""

    uuid: str
    timestamp: str
    engine: str
    order_path: Path | None
    result_path: Path | None
    final_path: Path | None
    stderr_path: Path | None
    is_done: bool


class QueueTaskStore:
    def __init__(self, queue_dir: Path, done_dir: Path) -> None:
        self._queue_dir = queue_dir
        self._done_dir = done_dir

    def _scan(self) -> dict[str, dict]:
        by_uuid: dict[str, dict] = {}
        for path in self._queue_dir.iterdir():
            if not path.is_file() or path.suffix != ".md":
                continue
            m = QUEUE_FILE_RE.match(path.name)
            if not m:
                continue
            ts, engine, kind, uuid_raw = m.groups()
            uuid = uuid_raw.lower()
            entry = by_uuid.setdefault(uuid, {"ts": ts, "engine": engine})
            entry[kind] = path.resolve()
        return by_uuid

    def _done_uuids(self) -> set[str]:
        return {uuid.lower() for uuid in load_done_from_dir(self._done_dir)}

    def read_result(self, uuid: str) -> str | None:
        """Return the text of the result file for the UUID. None if it does not exist."""
        path = self.get_result_path(uuid)
        if path is None:
            return None
        return path.read_text(encoding="utf-8")

    def get_result_path(self, uuid: str) -> Path | None:
        """Return the Path of the result file for the UUID. None if it does not exist."""
        by_uuid = self._scan()
        entry = by_uuid.get(uuid.lower())
        if entry is None:
            return None
        return entry.get("result")

    def get_final_path(self, uuid: str) -> Path | None:
        """Return the Path of the canonical final artifact for the UUID, if present."""
        by_uuid = self._scan()
        entry = by_uuid.get(uuid.lower())
        if entry is None:
            return None
        return entry.get("final")

    def list_tasks(self) -> list[QueueTask]:
        """Scan all files in queue_dir and return a QueueTask per UUID."""
        by_uuid = self._scan()
        done = self._done_uuids()
        tasks: list[QueueTask] = []
        for uuid, entry in by_uuid.items():
            tasks.append(
                QueueTask(
                    uuid=uuid,
                    timestamp=entry["ts"],
                    engine=entry["engine"],
                    order_path=entry.get("order"),
                    result_path=entry.get("result"),
                    final_path=entry.get("final"),
                    stderr_path=entry.get("stderr"),
                    is_done=uuid in done,
                )
            )
        return tasks
