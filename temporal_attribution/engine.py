"""视图引擎：把原始件重算为某一关系的双时态归属段。

规则
----
1. 只有乙件（``GroupWarrant``）能派生授权；甲件只界定被观测的业务时段。
2. 局部更正在自身有效期内裁掉被更正件的授权，被更正件在区间外原样保留，
   因此更正永远不会盖掉它不涉及的旧时段。
3. 同一业务时刻上：
   - 没有任何授权 -> ``UNSUPPORTED``（绝不生成无批准文件支持的归属）；
   - 授权全部指向同一具名组 -> ``ATTRIBUTED``；
   - 存在两个及以上不同具名组的同权证据 -> 仅在真实相撞的区间
     ``FROZEN_DISPUTE``，相邻非冲突时段照常归属。
4. ``as_of`` 限定知会时间：只使用该时刻之前已签发的资料，从而复现“当时所知”。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from temporal_attribution.model import (
    Authorization,
    GroupWarrant,
    RelationReport,
    Segment,
    SegmentStatus,
)


def _subtract_interval(
    pieces: list[Authorization], cut_from: datetime, cut_to: Optional[datetime]
) -> list[Authorization]:
    """从授权碎片集合中挖掉半开区间 ``[cut_from, cut_to)``。

    ``cut_to`` 为 ``None`` 表示更正开放至无穷远，此时只保留左侧碎片。
    """
    remaining: list[Authorization] = []
    for piece in pieces:
        piece_end = piece.valid_to
        if piece_end is not None and piece_end <= cut_from:
            remaining.append(piece)
            continue
        if cut_to is not None and cut_to <= piece.valid_from:
            remaining.append(piece)
            continue
        if piece.valid_from < cut_from:
            remaining.append(
                Authorization(
                    doc_id=piece.doc_id,
                    relation_id=piece.relation_id,
                    group_name=piece.group_name,
                    valid_from=piece.valid_from,
                    valid_to=cut_from,
                    issued_at=piece.issued_at,
                    supersedes=piece.supersedes,
                )
            )
        if cut_to is not None and (
            piece_end is None or piece_end > cut_to
        ):
            remaining.append(
                Authorization(
                    doc_id=piece.doc_id,
                    relation_id=piece.relation_id,
                    group_name=piece.group_name,
                    valid_from=cut_to,
                    valid_to=piece_end,
                    issued_at=piece.issued_at,
                    supersedes=piece.supersedes,
                )
            )
    return remaining


def derive_authorizations(
    warrants: tuple[GroupWarrant, ...],
) -> tuple[Authorization, ...]:
    """把乙件（含局部更正）派生为业务区间互不越界的授权碎片。"""
    ordered = sorted(warrants, key=lambda w: (w.issued_at, w.doc_id))
    pieces_by_doc: dict[str, list[Authorization]] = {}
    pending = list(ordered)

    while pending:
        progressed = False
        leftover: list[GroupWarrant] = []
        for warrant in pending:
            own = Authorization(
                doc_id=warrant.doc_id,
                relation_id=warrant.relation_id,
                group_name=warrant.group_name,
                valid_from=warrant.valid_from,
                valid_to=warrant.valid_to,
                issued_at=warrant.issued_at,
                supersedes=warrant.corrects_doc_id,
            )
            if not warrant.is_correction:
                pieces_by_doc[warrant.doc_id] = [own]
                progressed = True
                continue
            target_pieces = pieces_by_doc.get(warrant.corrects_doc_id)
            if target_pieces is None:
                leftover.append(warrant)
                continue
            pieces_by_doc[warrant.corrects_doc_id] = _subtract_interval(
                target_pieces, warrant.valid_from, warrant.valid_to
            )
            pieces_by_doc[warrant.doc_id] = [own]
            progressed = True
        if not progressed:  # 理论上被台账的悬空校验挡住，这里保底
            raise ValueError("correction chain cannot be resolved")
        pending = leftover

    all_pieces = [piece for pieces in pieces_by_doc.values() for piece in pieces]
    return tuple(sorted(all_pieces, key=lambda a: (a.valid_from, a.doc_id)))


def _measurement_points(
    measured_points: list[datetime],
) -> tuple[datetime, ...]:
    return tuple(sorted(set(measured_points)))


def _active_at(
    authorizations: tuple[Authorization, ...], moment: datetime
) -> tuple[Authorization, ...]:
    return tuple(auth for auth in authorizations if auth.covers(moment))


def _classify(active: tuple[Authorization, ...]) -> tuple[
    SegmentStatus,
    Optional[str],
    tuple[str, ...],
]:
    doc_ids = tuple(sorted(auth.doc_id for auth in active))
    groups = frozenset(auth.group_name for auth in active)
    if not groups:
        return SegmentStatus.UNSUPPORTED, None, doc_ids
    if len(groups) == 1:
        return SegmentStatus.ATTRIBUTED, next(iter(groups)), doc_ids
    return SegmentStatus.FROZEN_DISPUTE, None, doc_ids


def _merge(segments: list[Segment]) -> tuple[Segment, ...]:
    merged: list[Segment] = []
    for segment in segments:
        if merged and merged[-1].valid_to == segment.valid_from:
            previous = merged[-1]
            if (
                previous.status == segment.status
                and previous.group_name == segment.group_name
                and previous.supporting_doc_ids == segment.supporting_doc_ids
                and previous.measured == segment.measured
            ):
                merged[-1] = Segment(
                    valid_from=previous.valid_from,
                    valid_to=segment.valid_to,
                    status=previous.status,
                    group_name=previous.group_name,
                    supporting_doc_ids=previous.supporting_doc_ids,
                    measured=previous.measured,
                    terminal=previous.terminal or segment.terminal,
                )
                continue
        merged.append(segment)
    return tuple(merged)


def materialize_relation(
    reports: tuple[RelationReport, ...],
    warrants: tuple[GroupWarrant, ...],
    as_of: Optional[datetime] = None,
) -> tuple[Segment, ...]:
    """重算单个关系在给定知会时刻下的完整归属段。

    视图域闭合在首次与末次测量之间：没有任何授权覆盖的业务时刻标为
    ``UNSUPPORTED``，但不会凭空延伸出无依据的开放长段。
    """
    visible_reports = tuple(
        report
        for report in reports
        if as_of is None or report.issued_at <= as_of
    )
    visible_warrants = tuple(
        warrant
        for warrant in warrants
        if as_of is None or warrant.issued_at <= as_of
    )
    points = _measurement_points(
        [report.measured_at for report in visible_reports]
    )
    if not points:
        return ()

    domain_start, domain_end = points[0], points[-1]
    authorizations = derive_authorizations(visible_warrants)
    boundaries = {domain_start}
    for auth in authorizations:
        if domain_start < auth.valid_from < domain_end:
            boundaries.add(auth.valid_from)
        if auth.valid_to is not None and domain_start < auth.valid_to < domain_end:
            boundaries.add(auth.valid_to)
    ordered_boundaries = sorted(boundaries)

    raw_segments: list[Segment] = []
    last_index = len(ordered_boundaries) - 1
    for index, start in enumerate(ordered_boundaries):
        is_last = index == last_index
        end = domain_end if is_last else ordered_boundaries[index + 1]
        status, group_name, doc_ids = _classify(
            _active_at(authorizations, start)
        )
        if is_last and start != domain_end:
            endpoint = _classify(_active_at(authorizations, domain_end))
            if endpoint != (status, group_name, doc_ids):
                raw_segments.append(
                    Segment(
                        valid_from=start,
                        valid_to=domain_end,
                        status=status,
                        group_name=group_name,
                        supporting_doc_ids=doc_ids,
                    )
                )
                raw_segments.append(
                    Segment(
                        valid_from=domain_end,
                        valid_to=domain_end,
                        status=endpoint[0],
                        group_name=endpoint[1],
                        supporting_doc_ids=endpoint[2],
                        terminal=True,
                    )
                )
                continue
        raw_segments.append(
            Segment(
                valid_from=start,
                valid_to=end,
                status=status,
                group_name=group_name,
                supporting_doc_ids=doc_ids,
                terminal=is_last,
            )
        )
    return _merge(raw_segments)
