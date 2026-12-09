"""Inventory read service: exact total + stable preview at one proven version.

The service is the single place where the scenario's guarantees are enforced:

* the exact filtered count and both preview pages run inside ONE snapshot
  session/version, so a listing inserted between reads cannot mix an old
  total with new preview rows;
* every page uses the total-order sort ``(sort_rank, _id)``, so equal sort
  values never make page two repeat page one's first row;
* no preview cache exists: a zero-match shop at a proven version is returned
  as ``EMPTY`` (a real answer), never as a stale preview;
* when the same-version view cannot be established or verified, the result
  is tagged ``EVIDENCE_UNAVAILABLE`` with a structured gap and carries no
  partial pages, so callers distinguish 缺证 from 真实零件;
* historical preview reopening pins a read to the issued version token;
* the unfiltered dashboard uses :meth:`ReadPort.estimated_count` and keeps
  its approximate, metadata-backed contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from inventory.contract import (
    DEFAULT_DISPLAY_FIELDS,
    DEFAULT_PAGE_SIZE,
    DEFAULT_SORT_FIELD,
    ByteReport,
    ConsistencyStatus,
    EstimateReport,
    EvidenceGap,
    EvidenceReason,
    InventorySnapshot,
    PagePreview,
    VersionToken,
)
from inventory.errors import (
    ConsistencyEvidenceUnavailable,
    InventoryError,
    SnapshotVersionUnavailable,
    snapshot_gap_from_any,
)
from inventory.spec import count_spec, page_spec, stable_sort, store_filter
from pymongo.errors import PyMongoError

if TYPE_CHECKING:
    from inventory.ports import ReadPort


class InventoryService:
    """Facade for the store inventory page and the estimate dashboard."""

    def __init__(
        self,
        port: ReadPort,
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
        page_count: int = 2,
        sort_field: str = DEFAULT_SORT_FIELD,
        display_fields: tuple[str, ...] = DEFAULT_DISPLAY_FIELDS,
    ) -> None:
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        if page_count < 1:
            raise ValueError("page_count must be >= 1")
        self.port = port
        self.page_size = page_size
        self.page_count = page_count
        self.sort_field = sort_field
        self.display_fields = tuple(display_fields)

    # -- the together read -------------------------------------------------

    def load_store_preview(
        self,
        shop_id: str,
        *,
        page_count: int | None = None,
        page_size: int | None = None,
        status: str | None = None,
    ) -> InventorySnapshot:
        """Return exact filtered total and the first preview pages together.

        The returned :class:`InventorySnapshot` always has an explicit
        :attr:`~InventorySnapshot.status`.  Callers should branch on it:

        * ``CONSISTENT`` — ``total`` and ``pages`` are proven at one version;
        * ``EMPTY`` — the version is proven and the filtered shop has zero rows;
        * ``EVIDENCE_UNAVAILABLE`` — no trustworthy same-version result; inspect
          :attr:`InventorySnapshot.evidence` (``total`` is ``None``).
        """
        number_of_pages = page_count if page_count is not None else self.page_count
        size = page_size if page_size is not None else self.page_size
        if number_of_pages < 1:
            raise ValueError("page_count must be >= 1")
        if size < 1:
            raise ValueError("page_size must be >= 1")
        query_filter = store_filter(shop_id, status=status)
        byte_report = ByteReport()
        snapshot = self.port.open_snapshot()
        try:
            count_result = self.port.exact_count(count_spec(shop_id, status=status), snapshot)
            byte_report.add(count_result.bytes)
            version = count_result.version

            pages: list[PagePreview] = []
            for page_number in range(1, number_of_pages + 1):
                spec = page_spec(
                    shop_id,
                    page_number,
                    size,
                    sort_field=self.sort_field,
                    fields=self.display_fields,
                    status=status,
                )
                page_result = self.port.find_page(spec, snapshot)
                byte_report.add(page_result.bytes)

                if (
                    version.is_proven()
                    and page_result.version.is_proven()
                    and not version.same_version(page_result.version)
                ):
                    count_version = version.encode()
                    page_version = page_result.version.encode()
                    gap = EvidenceGap(
                        reason=EvidenceReason.VERSION_MISMATCH,
                        message=(
                            f"count version {count_version} differs from page "
                            f"{page_number} version {page_version}"
                        ),
                        operation=spec.label,
                    )
                    return self._unavailable_snapshot(shop_id, query_filter, byte_report, gap)

                if page_result.version.is_proven():
                    version = page_result.version
                pages.append(
                    PagePreview(
                        shop_id=shop_id,
                        page=page_number,
                        page_size=size,
                        items=page_result.value,
                        version=page_result.version,
                        sort=stable_sort(self.sort_field),
                        projection=self.display_fields,
                        bytes=page_result.bytes,
                    )
                )

            if (
                snapshot.token is not None
                and version is not None
                and not version.same_version(snapshot.token)
            ):
                gap = EvidenceGap(
                    reason=EvidenceReason.VERSION_MISMATCH,
                    message="snapshot handle token disagrees with observed read version",
                    operation="load_store_preview",
                )
                return self._unavailable_snapshot(shop_id, query_filter, byte_report, gap)

            status = (
                ConsistencyStatus.EMPTY if count_result.value == 0 else ConsistencyStatus.CONSISTENT
            )
            issued_handle = (
                version.encode() if version is not None and version.is_proven() else None
            )
            return InventorySnapshot(
                shop_id=shop_id,
                filter=query_filter,
                total=count_result.value,
                pages=tuple(pages),
                version=version,
                status=status,
                byte_report=byte_report,
                evidence=None,
                issued_handle=issued_handle,
            )
        except SnapshotVersionUnavailable as exc:
            return self._unavailable_snapshot(shop_id, query_filter, byte_report, exc.as_gap())
        except (InventoryError, PyMongoError, OSError) as exc:
            gap = snapshot_gap_from_any(exc, operation="load_store_preview")
            return self._unavailable_snapshot(shop_id, query_filter, byte_report, gap)
        finally:
            self.port.close_snapshot(snapshot)

    # -- historical reopen ------------------------------------------------

    def reopen_preview(
        self,
        version: VersionToken | str,
        shop_id: str,
        *,
        page: int = 1,
        page_size: int | None = None,
        status: str | None = None,
    ) -> PagePreview:
        """Re-open one preview page at a previously issued version handle.

        :param version: a :class:`VersionToken` or the opaque
            ``issued_handle`` from an earlier :class:`InventorySnapshot`.
        :raises ConsistencyEvidenceUnavailable: if the version can no longer
            be read (for example snapshot history expired) or the pinned
            version is not honored.
        """
        token = version if isinstance(version, VersionToken) else VersionToken.decode(version)
        size = page_size if page_size is not None else self.page_size
        if page < 1:
            raise ValueError("page is 1-based and must be >= 1")
        if size < 1:
            raise ValueError("page_size must be >= 1")
        snapshot = None
        try:
            snapshot = self.port.open_version_snapshot(token)
            spec = page_spec(
                shop_id,
                page,
                size,
                sort_field=self.sort_field,
                fields=self.display_fields,
                status=status,
            )
            result = self.port.find_page(spec, snapshot)
            if result.version.is_proven() and not token.same_version(result.version):
                raise ConsistencyEvidenceUnavailable(
                    EvidenceGap(
                        reason=EvidenceReason.VERSION_MISMATCH,
                        message=(
                            "reopened page was served from a different version "
                            "than the issued token"
                        ),
                        operation=spec.label,
                    )
                )
            return PagePreview(
                shop_id=shop_id,
                page=page,
                page_size=size,
                items=result.value,
                version=result.version,
                sort=stable_sort(self.sort_field),
                projection=self.display_fields,
                bytes=result.bytes,
            )
        except ConsistencyEvidenceUnavailable:
            raise
        except SnapshotVersionUnavailable as exc:
            raise ConsistencyEvidenceUnavailable(exc.as_gap()) from exc
        except (InventoryError, PyMongoError, OSError) as exc:
            raise ConsistencyEvidenceUnavailable(
                snapshot_gap_from_any(exc, operation=f"reopen-page-{page}")
            ) from exc
        finally:
            if snapshot is not None:
                self.port.close_snapshot(snapshot)

    # -- estimate dashboard ----------------------------------------------

    def estimate_catalog_total(self) -> EstimateReport:
        """Return the unfiltered approximate dashboard total.

        This deliberately uses the metadata-backed
        :meth:`ReadPort.estimated_count` contract: it is fast and loose and
        must not be presented as the exact filtered shop total.
        """
        result = self.port.estimated_count()
        return EstimateReport(estimated_total=result.value, bytes=result.bytes)

    # -- internal helpers -------------------------------------------------

    @staticmethod
    def _unavailable_snapshot(
        shop_id: str,
        query_filter: dict[str, Any],
        byte_report: ByteReport,
        gap: EvidenceGap,
    ) -> InventorySnapshot:
        return InventorySnapshot(
            shop_id=shop_id,
            filter=query_filter,
            total=None,
            pages=(),
            version=None,
            status=ConsistencyStatus.EVIDENCE_UNAVAILABLE,
            byte_report=byte_report,
            evidence=gap,
            issued_handle=None,
        )


__all__ = ["InventoryService"]
