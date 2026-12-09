"""MongoDB-backed store for the daily report service (PyMongo).

Collection layout (all in one database, default ``daily_report``):

- ``device_configs``      per-device timezone / shift anchor
- ``measurement_segments`` raw measurement intervals (the original intervals)
- ``downtime_records``    explicitly declared downtime intervals
- ``corrections``         signed corrections / late supplements
- ``report_versions``     immutable signed grid snapshots (accounts embedded)
- ``report_heads``        single-document atomic pointer to the current version
- ``report_drafts``       reopened working drafts

Publication is atomic without multi-document transactions: the complete
:class:`ReportVersion` document is inserted first, then the single
``report_heads`` pointer document is flipped with one update.  A reader
either resolves the old head (complete old version) or the new head
(complete new version); it can never see two days from different
versions of one cross-day revision.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pymongo
from pymongo.collection import Collection
from pymongo.database import Database

from .model import (
    CorrectionDocument,
    DeviceConfig,
    DowntimeRecord,
    ReportDraft,
    ReportVersion,
    SegmentRecord,
)
from .store import QueryLogEntry
from .timegrid import UTC, as_utc

HEAD_DOC_ID = "current"


class MongoStore:
    """Persistence adapter speaking the :class:`~daily_report.store.Store` protocol."""

    def __init__(
        self,
        client: pymongo.MongoClient | Any | None = None,
        database: Database | str | None = None,
        uri: str | None = None,
        db_name: str = "daily_report",
        ensure_indexes: bool = True,
    ) -> None:
        if client is None:
            if uri is None:
                uri = "mongodb://localhost:27017"
            client = pymongo.MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=5000)
        self.client = client
        if isinstance(database, Database):
            self.db = database
        elif isinstance(database, str):
            self.db = client[database]
        else:
            self.db = client[db_name]
        self.query_log: list[QueryLogEntry] = []
        self._ensure_indexes = ensure_indexes
        if ensure_indexes:
            self.create_indexes()

    # ---- collections ---------------------------------------------------
    @property
    def devices(self) -> Collection:
        return self.db.device_configs

    @property
    def segments(self) -> Collection:
        return self.db.measurement_segments

    @property
    def downtime(self) -> Collection:
        return self.db.downtime_records

    @property
    def corrections(self) -> Collection:
        return self.db.corrections

    @property
    def versions(self) -> Collection:
        return self.db.report_versions

    @property
    def heads(self) -> Collection:
        return self.db.report_heads

    @property
    def drafts(self) -> Collection:
        return self.db.report_drafts

    def create_indexes(self) -> None:
        self.devices.create_index("device_id", unique=True)
        self.segments.create_index([("device_id", 1), ("start_utc", 1)])
        self.segments.create_index([("device_id", 1), ("end_utc", 1)])
        self.segments.create_index([("device_id", 1), ("start_utc", 1), ("end_utc", 1)])
        self.downtime.create_index([("device_id", 1), ("start_utc", 1)])
        self.downtime.create_index([("device_id", 1), ("end_utc", 1)])
        self.corrections.create_index("correction_id", unique=True)
        self.corrections.create_index([("authority_at", 1)])
        self.corrections.create_index([("revision_id", 1)])
        self.corrections.create_index([("covers.device_id", 1), ("covers.shift_date", 1)])
        self.versions.create_index("version_id", unique=True)
        self.versions.create_index([("version_seq", 1)])
        self.versions.create_index([("revision_id", 1)])
        self.drafts.create_index("draft_id", unique=True)

    def ping(self) -> bool:
        self.client.admin.command("ping")
        return True

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass

    # ---- devices -------------------------------------------------------
    def upsert_device_config(self, config: DeviceConfig) -> None:
        self.devices.replace_one({"_id": config.device_id}, config.to_doc(), upsert=True)

    def get_device_config(self, device_id: str) -> DeviceConfig | None:
        doc = self.devices.find_one({"_id": device_id})
        return DeviceConfig.from_doc(doc) if doc else None

    def list_device_configs(self) -> list[DeviceConfig]:
        return [DeviceConfig.from_doc(doc) for doc in self.devices.find().sort("device_id", 1)]

    # ---- segments ------------------------------------------------------
    def insert_segment(self, segment: SegmentRecord) -> None:
        self.segments.insert_one(segment.to_doc())

    def insert_segments(self, segments: list[SegmentRecord]) -> int:
        if not segments:
            return 0
        self.segments.insert_many([segment.to_doc() for segment in segments])
        return len(segments)

    def all_segments(self, device_id: str | None = None) -> list[SegmentRecord]:
        predicate: dict[str, Any] = {}
        if device_id is not None:
            predicate["device_id"] = device_id
        docs = list(self.segments.find(predicate).sort([("device_id", 1), ("start_utc", 1)]))
        result = [SegmentRecord.from_doc(doc) for doc in docs]
        self.query_log.append(
            QueryLogEntry("measurement_segments", predicate or {"scope": "all"}, len(result))
        )
        return result

    def segments_overlapping(
        self, device_id: str, start_utc: datetime, end_utc: datetime
    ) -> list[SegmentRecord]:
        start_utc, end_utc = as_utc(start_utc), as_utc(end_utc)
        # Half-open overlap: [s,e) intersects [w0,w1) iff s < w1 and e > w0.
        predicate = {
            "device_id": device_id,
            "start_utc": {"$lt": end_utc},
            "end_utc": {"$gt": start_utc},
        }
        docs = list(self.segments.find(predicate).sort([("start_utc", 1), ("segment_id", 1)]))
        result = [SegmentRecord.from_doc(doc) for doc in docs]
        self.query_log.append(QueryLogEntry("measurement_segments", predicate, len(result)))
        return result

    def count_segments(self, device_id: str | None = None) -> int:
        predicate: dict[str, Any] = {}
        if device_id is not None:
            predicate["device_id"] = device_id
        return int(self.segments.count_documents(predicate))

    # ---- downtime ------------------------------------------------------
    def insert_downtime(self, record: DowntimeRecord) -> None:
        self.downtime.insert_one(record.to_doc())

    def insert_downtimes(self, records: list[DowntimeRecord]) -> int:
        if not records:
            return 0
        self.downtime.insert_many([record.to_doc() for record in records])
        return len(records)

    def all_downtime(self, device_id: str | None = None) -> list[DowntimeRecord]:
        predicate: dict[str, Any] = {}
        if device_id is not None:
            predicate["device_id"] = device_id
        docs = list(self.downtime.find(predicate).sort([("device_id", 1), ("start_utc", 1)]))
        return [DowntimeRecord.from_doc(doc) for doc in docs]

    def downtime_overlapping(
        self, device_id: str, start_utc: datetime, end_utc: datetime
    ) -> list[DowntimeRecord]:
        start_utc, end_utc = as_utc(start_utc), as_utc(end_utc)
        predicate = {
            "device_id": device_id,
            "start_utc": {"$lt": end_utc},
            "end_utc": {"$gt": start_utc},
        }
        docs = list(self.downtime.find(predicate).sort([("start_utc", 1)]))
        return [DowntimeRecord.from_doc(doc) for doc in docs]

    # ---- corrections ---------------------------------------------------
    def insert_correction(self, correction: CorrectionDocument) -> None:
        self.corrections.insert_one(correction.to_doc())

    def all_corrections(self, device_id: str | None = None) -> list[CorrectionDocument]:
        if device_id is None:
            docs = list(self.corrections.find().sort([("authority_at", 1), ("authority_seq", 1)]))
        else:
            predicate = {
                "$or": [
                    {"device_ids": device_id},
                    {"covers.device_id": device_id},
                ]
            }
            docs = list(
                self.corrections.find(predicate).sort([("authority_at", 1), ("authority_seq", 1)])
            )
        return [CorrectionDocument.from_doc(doc) for doc in docs]

    def corrections_for_day(self, device_id: str, shift_date: str) -> list[CorrectionDocument]:
        predicate = {
            "$or": [
                {"covers": {"$elemMatch": {"device_id": device_id, "shift_date": shift_date}}},
                {"$and": [{"device_ids": device_id}, {"covers": {"$size": 0}}]},
            ]
        }
        docs = list(
            self.corrections.find(predicate).sort([("authority_at", 1), ("authority_seq", 1)])
        )
        return [CorrectionDocument.from_doc(doc) for doc in docs]

    # ---- versions / atomic head ---------------------------------------
    def insert_version(self, version: ReportVersion) -> None:
        self.versions.insert_one(version.to_doc())

    def get_version(self, version_id: str) -> ReportVersion | None:
        doc = self.versions.find_one({"_id": version_id})
        return ReportVersion.from_doc(doc) if doc else None

    def list_versions(self) -> list[ReportVersion]:
        docs = list(self.versions.find().sort("version_seq", 1))
        return [ReportVersion.from_doc(doc) for doc in docs]

    def get_head_version_id(self) -> str | None:
        doc = self.heads.find_one({"_id": HEAD_DOC_ID})
        return str(doc["version_id"]) if doc and doc.get("version_id") else None

    def publish_head(self, version_id: str, revision_id: str | None = None) -> None:
        self.heads.update_one(
            {"_id": HEAD_DOC_ID},
            {
                "$set": {
                    "version_id": version_id,
                    "revision_id": revision_id,
                    "updated_at": datetime.now(tz=UTC),
                }
            },
            upsert=True,
        )

    def cas_head(
        self,
        expected_version_id: str | None,
        new_version_id: str,
        revision_id: str | None = None,
    ) -> bool:
        if expected_version_id is None:
            if self.get_head_version_id() is not None:
                return False
            self.publish_head(new_version_id, revision_id)
            return True
        result = self.heads.find_one_and_update(
            {"_id": HEAD_DOC_ID, "version_id": expected_version_id},
            {
                "$set": {
                    "version_id": new_version_id,
                    "revision_id": revision_id,
                    "updated_at": datetime.now(tz=UTC),
                }
            },
            return_document=pymongo.ReturnDocument.AFTER,
        )
        return result is not None

    def get_current_version(self) -> ReportVersion | None:
        version_id = self.get_head_version_id()
        if version_id is None:
            return None
        return self.get_version(version_id)

    # ---- drafts --------------------------------------------------------
    def save_draft(self, draft: ReportDraft) -> None:
        self.drafts.replace_one({"_id": draft.draft_id}, draft.to_doc(), upsert=True)

    def get_draft(self, draft_id: str) -> ReportDraft | None:
        doc = self.drafts.find_one({"_id": draft_id})
        return ReportDraft.from_doc(doc) if doc else None

    def reset_metrics(self) -> None:
        self.query_log.clear()
