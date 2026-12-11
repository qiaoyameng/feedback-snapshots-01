import typing
from datetime import date, datetime
from typing import List, Optional

from databases import Database

from .model import (
    CoverageReceipt,
    ReadGrant,
    ReportEvent,
    ReportStatus,
    ShiftCode,
    ShiftReport,
    ShiftWindow,
)


class ReportStore:
    """
    持久化层。

    所有状态都落在同一组业务表中，进程重启后可完整重建：
      - shift_report_versions：每个视图下各班各版本的报告（含试算/签准/发布状态）
      - shift_report_events：逐笔业务数据，带事件时间，用于窗口外校验
      - shift_coverage_receipts：整班覆盖回执
      - shift_read_grants：正式读口授权（只有拿到完整授权的新版本才会被读取）

    状态机更新一律在事务内完成，发布中断不会留下“有新视图、无完整授权”的半成品。
    """

    SCHEMA_STATEMENTS = [
        """
        CREATE TABLE IF NOT EXISTS shift_report_versions (
            view_name VARCHAR(128) NOT NULL,
            shift_date DATE NOT NULL,
            shift_code VARCHAR(16) NOT NULL,
            version INTEGER NOT NULL,
            status VARCHAR(16) NOT NULL,
            window_start DATETIME NOT NULL,
            window_end DATETIME NOT NULL,
            payload VARCHAR(255) NOT NULL,
            PRIMARY KEY (view_name, shift_date, shift_code, version)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS shift_report_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            view_name VARCHAR(128) NOT NULL,
            shift_date DATE NOT NULL,
            shift_code VARCHAR(16) NOT NULL,
            version INTEGER NOT NULL,
            event_time DATETIME NOT NULL,
            payload VARCHAR(255) NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS shift_coverage_receipts (
            view_name VARCHAR(128) NOT NULL,
            shift_date DATE NOT NULL,
            shift_code VARCHAR(16) NOT NULL,
            version INTEGER NOT NULL,
            window_start DATETIME NOT NULL,
            window_end DATETIME NOT NULL,
            actual_start DATETIME NOT NULL,
            actual_end DATETIME NOT NULL,
            row_count INTEGER NOT NULL,
            out_of_window_rows INTEGER NOT NULL,
            issued_at DATETIME NOT NULL,
            PRIMARY KEY (view_name, shift_date, shift_code, version)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS shift_read_grants (
            view_name VARCHAR(128) NOT NULL,
            shift_date DATE NOT NULL,
            shift_code VARCHAR(16) NOT NULL,
            version INTEGER NOT NULL,
            granted_at DATETIME NOT NULL,
            PRIMARY KEY (view_name, shift_date, shift_code, version)
        )
        """,
    ]

    def __init__(self, database: Database) -> None:
        self.database = database

    async def create_schema(self) -> None:
        for statement in self.SCHEMA_STATEMENTS:
            await self.database.execute(statement)

    async def upsert_report(self, report: ShiftReport) -> None:
        query = """
            INSERT INTO shift_report_versions
                (view_name, shift_date, shift_code, version, status,
                 window_start, window_end, payload)
            VALUES
                (:view_name, :shift_date, :shift_code, :version, :status,
                 :window_start, :window_end, :payload)
            ON CONFLICT(view_name, shift_date, shift_code, version)
            DO UPDATE SET status = :status,
                          window_start = :window_start,
                          window_end = :window_end,
                          payload = :payload
            """
        await self.database.execute(
            query,
            values={
                "view_name": report.view_name,
                "shift_date": report.shift_date.isoformat(),
                "shift_code": report.shift_code.value,
                "version": report.version,
                "status": report.status.value,
                "window_start": report.window.start.isoformat(),
                "window_end": report.window.end.isoformat(),
                "payload": report.payload,
            },
        )

    async def append_event(self, event: ReportEvent) -> None:
        query = """
            INSERT INTO shift_report_events
                (view_name, shift_date, shift_code, version,
                 event_time, payload)
            VALUES
                (:view_name, :shift_date, :shift_code, :version,
                 :event_time, :payload)
            """
        await self.database.execute(
            query,
            values={
                "view_name": event.view_name,
                "shift_date": event.shift_date.isoformat(),
                "shift_code": event.shift_code.value,
                "version": event.version,
                "event_time": event.event_time.isoformat(),
                "payload": event.payload,
            },
        )

    async def save_coverage(self, receipt: CoverageReceipt) -> None:
        query = """
            INSERT INTO shift_coverage_receipts
                (view_name, shift_date, shift_code, version,
                 window_start, window_end, actual_start, actual_end,
                 row_count, out_of_window_rows, issued_at)
            VALUES
                (:view_name, :shift_date, :shift_code, :version,
                 :window_start, :window_end, :actual_start, :actual_end,
                 :row_count, :out_of_window_rows, :issued_at)
            ON CONFLICT(view_name, shift_date, shift_code, version)
            DO UPDATE SET actual_start = :actual_start,
                          actual_end = :actual_end,
                          row_count = :row_count,
                          out_of_window_rows = :out_of_window_rows,
                          issued_at = :issued_at
            """
        await self.database.execute(
            query,
            values={
                "view_name": receipt.view_name,
                "shift_date": receipt.shift_date.isoformat(),
                "shift_code": receipt.shift_code.value,
                "version": receipt.version,
                "window_start": receipt.expected_window.start.isoformat(),
                "window_end": receipt.expected_window.end.isoformat(),
                "actual_start": receipt.actual_window.start.isoformat(),
                "actual_end": receipt.actual_window.end.isoformat(),
                "row_count": receipt.row_count,
                "out_of_window_rows": receipt.out_of_window_rows,
                "issued_at": receipt.issued_at.isoformat(),
            },
        )

    async def save_grant(self, grant: ReadGrant) -> None:
        query = """
            INSERT INTO shift_read_grants
                (view_name, shift_date, shift_code, version, granted_at)
            VALUES
                (:view_name, :shift_date, :shift_code, :version, :granted_at)
            ON CONFLICT(view_name, shift_date, shift_code, version)
            DO NOTHING
            """
        await self.database.execute(
            query,
            values={
                "view_name": grant.view_name,
                "shift_date": grant.shift_date.isoformat(),
                "shift_code": grant.shift_code.value,
                "version": grant.version,
                "granted_at": grant.granted_at.isoformat(),
            },
        )

    async def get_report(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
        version: int,
    ) -> Optional[ShiftReport]:
        query = """
            SELECT view_name, shift_date, shift_code, version, status,
                   window_start, window_end, payload
            FROM shift_report_versions
            WHERE view_name = :view_name
              AND shift_date = :shift_date
              AND shift_code = :shift_code
              AND version = :version
            """
        row = await self.database.fetch_one(
            query,
            values={
                "view_name": view_name,
                "shift_date": shift_date.isoformat(),
                "shift_code": shift_code.value,
                "version": version,
            },
        )
        return None if row is None else self._row_to_report(row)

    async def list_events(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
        version: int,
    ) -> List[ReportEvent]:
        query = """
            SELECT view_name, shift_date, shift_code, version,
                   event_time, payload
            FROM shift_report_events
            WHERE view_name = :view_name
              AND shift_date = :shift_date
              AND shift_code = :shift_code
              AND version = :version
            ORDER BY event_time, id
            """
        rows = await self.database.fetch_all(
            query,
            values={
                "view_name": view_name,
                "shift_date": shift_date.isoformat(),
                "shift_code": shift_code.value,
                "version": version,
            },
        )
        return [
            ReportEvent(
                view_name=row["view_name"],
                shift_date=date.fromisoformat(row["shift_date"]),
                shift_code=ShiftCode(row["shift_code"]),
                version=row["version"],
                event_time=datetime.fromisoformat(row["event_time"]),
                payload=row["payload"],
            )
            for row in rows
        ]

    async def get_coverage(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
        version: int,
    ) -> Optional[CoverageReceipt]:
        query = """
            SELECT view_name, shift_date, shift_code, version,
                   window_start, window_end, actual_start, actual_end,
                   row_count, out_of_window_rows, issued_at
            FROM shift_coverage_receipts
            WHERE view_name = :view_name
              AND shift_date = :shift_date
              AND shift_code = :shift_code
              AND version = :version
            """
        row = await self.database.fetch_one(
            query,
            values={
                "view_name": view_name,
                "shift_date": shift_date.isoformat(),
                "shift_code": shift_code.value,
                "version": version,
            },
        )
        if row is None:
            return None
        return CoverageReceipt(
            view_name=row["view_name"],
            shift_date=date.fromisoformat(row["shift_date"]),
            shift_code=ShiftCode(row["shift_code"]),
            version=row["version"],
            expected_window=ShiftWindow(
                start=datetime.fromisoformat(row["window_start"]),
                end=datetime.fromisoformat(row["window_end"]),
            ),
            actual_window=ShiftWindow(
                start=datetime.fromisoformat(row["actual_start"]),
                end=datetime.fromisoformat(row["actual_end"]),
            ),
            row_count=row["row_count"],
            out_of_window_rows=row["out_of_window_rows"],
            issued_at=datetime.fromisoformat(row["issued_at"]),
        )

    async def get_granted_version(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
    ) -> Optional[int]:
        query = """
            SELECT version
            FROM shift_read_grants
            WHERE view_name = :view_name
              AND shift_date = :shift_date
              AND shift_code = :shift_code
            ORDER BY version DESC
            LIMIT 1
            """
        row = await self.database.fetch_one(
            query,
            values={
                "view_name": view_name,
                "shift_date": shift_date.isoformat(),
                "shift_code": shift_code.value,
            },
        )
        return None if row is None else typing.cast(int, row["version"])

    async def update_status(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
        version: int,
        status: ReportStatus,
    ) -> None:
        query = """
            UPDATE shift_report_versions
            SET status = :status
            WHERE view_name = :view_name
              AND shift_date = :shift_date
              AND shift_code = :shift_code
              AND version = :version
            """
        await self.database.execute(
            query,
            values={
                "status": status.value,
                "view_name": view_name,
                "shift_date": shift_date.isoformat(),
                "shift_code": shift_code.value,
                "version": version,
            },
        )

    @staticmethod
    def _row_to_report(row: typing.Mapping) -> ShiftReport:
        return ShiftReport(
            view_name=row["view_name"],
            shift_date=date.fromisoformat(row["shift_date"]),
            shift_code=ShiftCode(row["shift_code"]),
            version=row["version"],
            status=ReportStatus(row["status"]),
            window=ShiftWindow(
                start=datetime.fromisoformat(row["window_start"]),
                end=datetime.fromisoformat(row["window_end"]),
            ),
            payload=row["payload"],
        )
