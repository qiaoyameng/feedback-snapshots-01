"""Reconciliation engine: errata -> current sheet -> pair -> posting.

The rules encoded here are the operational ones:

* a coordinate in the TXT errata is a *published* coordinate, not necessarily
  the current coordinate after rows were inserted;
* an explicitly signed movement permit may retarget a cell;
* a same-number/same-old-value row on another sheet with the same name is a
  real candidate, never a guessed match;
* a paired debit/credit ticket is atomic: an old-value mismatch posts neither
  side;
* an approval that was already processed is accepted once and is not posted
  again;
* a genuinely issued ticket may be reopened, and re-issuing it does not add a
  second acceptance record.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .model import (
    Approval,
    Candidate,
    ErrataEntry,
    MovementPermit,
    OriginRecord,
    Page,
    Resolution,
    key_text,
    money_text,
    normalize_cell,
)
from .readers import group_pairs

FATAL_STATUSES = {
    "rejected_old_mismatch",
    "rejected_ambiguous",
    "rejected_page_missing",
    "rejected_coordinate_foreign",
    "rejected_invalid_pair",
    "rejected_unpermitted_move",
}

ADOPTED_STATUSES = {"adopted_in_place", "adopted_moved"}


@dataclasses.dataclass
class PairDecision:
    pair_id: str
    status: str
    reason: str
    entries: List[str]
    adopted: List[str]
    already_processed: List[str]
    rejected: List[str]
    can_post: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "status": self.status,
            "reason": self.reason,
            "entries": list(self.entries),
            "adopted": list(self.adopted),
            "already_processed": list(self.already_processed),
            "rejected": list(self.rejected),
            "can_post": self.can_post,
        }


@dataclasses.dataclass
class PostingPlan:
    ticket_id: str
    approval_key: str
    entries: List[Resolution]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "approval_key": self.approval_key,
            "reason": self.reason,
            "entries": [entry.to_dict() for entry in self.entries],
        }


class Reconciler:
    def __init__(
        self,
        pages: Sequence[Page],
        errata: Sequence[ErrataEntry],
        permits: Optional[Sequence[MovementPermit]] = None,
        approvals: Optional[Sequence[Approval]] = None,
        origins: Optional[Sequence[OriginRecord]] = None,
        *,
        permit_secret: Optional[str] = None,
        journal: Optional[Any] = None,
    ) -> None:
        self.pages = list(pages)
        self.errata = list(errata)
        self.permits = list(permits or [])
        self.approvals = list(approvals or [])
        self.origins = list(origins or [])
        self.permit_secret = permit_secret
        self.journal = journal
        self.resolutions: Dict[str, Resolution] = {}
        self.pair_decisions: Dict[str, PairDecision] = {}
        self.postings: List[PostingPlan] = []

    # ------------------------------------------------------------------
    # page selection
    # ------------------------------------------------------------------
    def _select_pages(self, entry: ErrataEntry) -> Tuple[List[Page], str]:
        page_hint = entry.page_id
        sheet_hint = entry.sheet
        if page_hint:
            selected = [
                page
                for page in self.pages
                if key_text(page.page_id) == key_text(page_hint)
                or key_text(page.sheet) == key_text(page_hint)
            ]
        elif sheet_hint:
            selected = [page for page in self.pages if key_text(page.sheet) == key_text(sheet_hint)]
        else:
            selected = list(self.pages)
        if selected:
            return selected, ""
        if page_hint or sheet_hint:
            hint = page_hint or sheet_hint
            return [], "page %r not present in published workbooks" % (hint,)
        return self.pages, ""

    def _permits_for(self, entry: ErrataEntry, page: Page, target_cell: str) -> List[MovementPermit]:
        matches = []
        for permit in self.permits:
            if normalize_cell(permit.from_cell) != normalize_cell(entry.cell):
                continue
            if normalize_cell(permit.to_cell) != normalize_cell(target_cell):
                continue
            if permit.page_id and key_text(permit.page_id) not in {
                key_text(page.page_id),
                key_text(page.sheet),
            }:
                continue
            if permit.sheet and key_text(permit.sheet) != key_text(page.sheet):
                continue
            if permit.txn and entry.txn and key_text(permit.txn) != key_text(entry.txn):
                continue
            if (
                permit.document
                and entry.document
                and key_text(permit.document) != key_text(entry.document)
            ):
                continue
            if permit.amount is not None and entry.old is not None and permit.amount != entry.old:
                continue
            matches.append(permit)
        return matches

    def _permit_is_signed(self, permit: MovementPermit) -> bool:
        verified = permit.verify(self.permit_secret)
        return verified is True or (verified is None and permit.signed)

    def _find_identity_matches(
        self, entry: ErrataEntry, pages: Sequence[Page]
    ) -> List[Tuple[Page, Any, Candidate]]:
        matches: List[Tuple[Page, Any, Candidate]] = []
        seen: set = set()
        for page in pages:
            for row in page.rows:
                identity_ok = False
                if entry.txn and key_text(row.txn) == key_text(entry.txn):
                    identity_ok = True
                if entry.document and key_text(row.document) == key_text(entry.document):
                    identity_ok = True
                if not identity_ok:
                    continue
                location = (page.page_id, row.amount_cell)
                if location in seen:
                    continue
                seen.add(location)
                matches.append(
                    (
                        page,
                        row,
                        Candidate(
                            page_id=page.page_id,
                            sheet=page.sheet,
                            cell=row.amount_cell,
                            row=row.row,
                            txn=row.txn,
                            document=row.document,
                            amount=row.amount,
                            source="identity",
                            detail="transaction/document match",
                        ),
                    )
                )
        return matches

    # ------------------------------------------------------------------
    # resolution
    # ------------------------------------------------------------------
    def resolve(self) -> Dict[str, Resolution]:
        for entry in self.errata:
            resolution = self._resolve_one(entry)
            self.resolutions[entry.errata_id] = resolution
        self._deduplicate_targets()
        self._decide_pairs()
        self._build_postings()
        return self.resolutions

    def _deduplicate_targets(self) -> None:
        """Keep one adoption per current cell; later duplicates lose cleanly.

        Two errata can point at the same transaction after a move.  They are
        only the same correction when their approval/ticket identity matches.
        Otherwise the one named by a signed permit's scope wins; if no permit
        names any of them, the first errata row is kept and the rest are
        rejected as duplicate targets rather than double-posted.
        """
        groups: Dict[Tuple[str, str], List[Resolution]] = {}
        for resolution in self.resolutions.values():
            if not resolution.adopted or resolution.current is None:
                continue
            key = (key_text(resolution.current.page_id), normalize_cell(resolution.current.cell))
            groups.setdefault(key, []).append(resolution)
        for group in groups.values():
            if len(group) < 2:
                continue
            identities = {
                (
                    key_text(r.entry.approval_id),
                    key_text(r.entry.ticket_id),
                    key_text(r.entry.pair_id),
                )
                for r in group
            }
            if len(identities) == 1:
                # Same approval re-sent: keep a single adoption.
                keeper = group[0]
                for duplicate in group[1:]:
                    duplicate.adopted = False
                    duplicate.status = "duplicate_same_approval"
                    duplicate.reason = "same approval as %s; only one acceptance is kept" % keeper.entry.errata_id
                continue
            permitted = []
            for resolution in group:
                if self._entry_named_by_permit(resolution.entry, resolution.current):
                    permitted.append(resolution)
            if len(permitted) == 1:
                keeper = permitted[0]
                naming_permit = self._permit_naming(keeper.entry, keeper.current)
                reason = "signed permit %s names %s" % (
                    naming_permit.permit_id if naming_permit else "scope",
                    keeper.entry.errata_id,
                )
            elif len(permitted) > 1:
                keeper = permitted[0]
                reason = "first errata among permit-scoped rows"
            else:
                keeper = group[0]
                reason = "first errata by source order; no permit disambiguates"
            for resolution in group:
                if resolution is keeper:
                    continue
                resolution.adopted = False
                resolution.status = "rejected_duplicate_target"
                resolution.reason = (
                    "another errata (%s) already resolves to %s (%s); no second posting"
                    % (
                        keeper.entry.errata_id,
                        keeper.current.cell,
                        reason,
                    )
                )

    def _permit_naming(self, entry: ErrataEntry, current: Candidate) -> Optional[MovementPermit]:
        for permit in self.permits:
            if not self._permit_is_signed(permit):
                continue
            if normalize_cell(permit.to_cell) != normalize_cell(current.cell):
                continue
            if permit.page_id and key_text(permit.page_id) not in {
                key_text(current.page_id),
                key_text(current.sheet),
            }:
                continue
            scope = {key_text(item) for item in permit.scope}
            keys = {
                key_text(entry.errata_id),
                key_text(entry.ticket_id),
                key_text(entry.pair_id),
                key_text(entry.approval_id),
            }
            if scope & keys:
                return permit
        return None

    def _entry_named_by_permit(self, entry: ErrataEntry, current: Candidate) -> bool:
        return self._permit_naming(entry, current) is not None

    def _resolve_one(self, entry: ErrataEntry) -> Resolution:
        pages, missing_reason = self._select_pages(entry)
        candidates: List[Candidate] = []
        if not pages:
            broad_matches = self._find_identity_matches(entry, self.pages)
            candidates = [match[2] for match in broad_matches]
            return Resolution(
                entry=entry,
                status="rejected_page_missing",
                adopted=False,
                reason=missing_reason,
                candidates=candidates,
                detail=(
                    "kept %d actual candidate(s) from other pages" % len(candidates)
                    if candidates
                    else "no actual candidate rows found"
                ),
            )

        anchor: Optional[Any] = None
        anchor_pages: List[Page] = []
        for page in pages:
            row = page.row_at_cell(entry.cell)
            if row is not None:
                anchor = row
                anchor_pages.append(page)
        anchor_candidate = None
        if anchor is not None:
            anchor_page = anchor_pages[0]
            anchor_candidate = Candidate(
                page_id=anchor_page.page_id,
                sheet=anchor_page.sheet,
                cell=anchor.amount_cell,
                row=anchor.row,
                txn=anchor.txn,
                document=anchor.document,
                amount=anchor.amount,
                source="errata_coordinate",
                detail="row currently occupying %s" % entry.cell,
            )
            candidates.append(anchor_candidate)

        identity_matches = self._find_identity_matches(entry, pages)
        if not identity_matches and anchor is not None and not entry.txn and not entry.document:
            identity_matches = [
                (
                    anchor_pages[0],
                    anchor,
                    anchor_candidate,
                )
            ]
        for page, row, candidate in identity_matches:
            if not any(
                c.page_id == candidate.page_id and c.cell == candidate.cell for c in candidates
            ):
                candidates.append(candidate)

        # A same-named page may carry the same transaction number and old
        # value.  Keep it visible as a lookalike candidate, but never let it
        # silently outvote the page named by the errata.
        selected_ids = {id(page) for page in pages}
        for page in self.pages:
            if id(page) in selected_ids:
                continue
            for row in page.rows:
                same_txn = bool(entry.txn and key_text(row.txn) == key_text(entry.txn))
                same_doc = bool(entry.document and key_text(row.document) == key_text(entry.document))
                same_old = bool(entry.old is not None and row.amount == entry.old)
                if not (same_doc or (same_txn and same_old)):
                    continue
                candidates.append(
                    Candidate(
                        page_id=page.page_id,
                        sheet=page.sheet,
                        cell=row.amount_cell,
                        row=row.row,
                        txn=row.txn,
                        document=row.document,
                        amount=row.amount,
                        source="same_name_page_candidate",
                        detail=(
                            "same-number same-old-value row on another page named %r"
                            % page.sheet
                        ),
                    )
                )

        if not identity_matches:
            if anchor is None:
                return Resolution(
                    entry=entry,
                    status="rejected_page_missing",
                    adopted=False,
                    reason="cell %s does not exist on page %s"
                    % (entry.cell, ", ".join(page.page_id for page in pages)),
                    candidates=candidates,
                    detail="no transaction/document match; coordinate has no row",
                )
            return Resolution(
                entry=entry,
                status="rejected_coordinate_foreign",
                adopted=False,
                reason="%s now belongs to transaction %r amount %s"
                % (
                    entry.cell,
                    anchor.txn,
                    money_text(anchor.amount),
                ),
                current=anchor_candidate,
                candidates=candidates,
                original=None,
                detail="the errata transaction/document was not found on the selected page",
            )

        # Remove the anchor itself from the "moved" set: a row at the errata
        # coordinate is only admissible when it is the same identity.
        identity_at = [
            match for match in identity_matches if match[1].amount_cell == normalize_cell(entry.cell)
        ]
        moved = [match for match in identity_matches if match[1].amount_cell != normalize_cell(entry.cell)]

        chosen = None
        chosen_permit = None
        reason = ""

        if identity_at:
            chosen = identity_at[0]
            reason = "errata coordinate still carries the original transaction"
        elif moved:
            if len(moved) > 1:
                # A movement permit can pick one candidate out of several.
                permitted = []
                for page, row, candidate in moved:
                    permits = self._permits_for(entry, page, candidate.cell)
                    if permits and any(self._permit_is_signed(p) for p in permits):
                        permitted.append((page, row, candidate, permits))
                if len(permitted) == 1:
                    chosen = permitted[0][:3]
                    chosen_permit = permitted[0][3][0]
                    reason = "single signed movement permit disambiguated %d candidates" % len(moved)
                else:
                    return Resolution(
                        entry=entry,
                        status="rejected_ambiguous",
                        adopted=False,
                        reason="%d current rows match transaction %r / old value %s"
                        % (len(moved), entry.txn or entry.document, money_text(entry.old)),
                        current=moved[0][2],
                        candidates=[match[2] for match in moved],
                        detail="no single signed movement permit identifies the intended row",
                    )
            else:
                chosen = moved[0]
                permits = self._permits_for(entry, moved[0][0], moved[0][2].cell)
                if permits:
                    chosen_permit = permits[0]
                    reason = "movement permit %s retargets %s to %s" % (
                        chosen_permit.permit_id,
                        entry.cell,
                        moved[0][2].cell,
                    )
                else:
                    reason = "transaction %r moved from %s to %s without a signed permit" % (
                        entry.txn or entry.document,
                        entry.cell,
                        moved[0][2].cell,
                    )

        if chosen is None:
            return Resolution(
                entry=entry,
                status="rejected_page_missing",
                adopted=False,
                reason="no current row for the errata transaction/document",
                candidates=candidates,
            )

        page, row, candidate = chosen
        current_amount = row.amount
        origin = self._origin_for(entry, row)

        if entry.old is not None and current_amount != entry.old:
            return Resolution(
                entry=entry,
                status="rejected_old_mismatch",
                adopted=False,
                reason="old value %s does not match current amount %s at %s"
                % (money_text(entry.old), money_text(current_amount), row.amount_cell),
                current=candidate,
                candidates=candidates,
                original=origin,
                detail="old value is the ticket's integrity check",
            )

        if chosen_permit is not None and not self._permit_is_signed(chosen_permit):
            return Resolution(
                entry=entry,
                status="rejected_unpermitted_move",
                adopted=False,
                reason="movement permit %s is present but not signed"
                % chosen_permit.permit_id,
                current=candidate,
                candidates=candidates,
                original=origin,
                detail="an unsigned permit cannot retarget a published coordinate",
            )

        if not identity_at and chosen_permit is None:
            return Resolution(
                entry=entry,
                status="rejected_unpermitted_move",
                adopted=False,
                reason=reason,
                current=candidate,
                candidates=candidates,
                original=origin,
                detail="only a signed movement permit can authorize %s -> %s"
                % (entry.cell, row.amount_cell),
            )

        prior = self._prior_approvals(entry, row)
        if prior:
            # An earlier approval has already consumed this side.  Do not
            # produce another posting for it; record the drift explicitly.
            drift = ""
            if any(a.amount is not None and a.amount != current_amount for a in prior):
                drift = "; current amount %s differs from earlier approval amount %s" % (
                    money_text(current_amount),
                    ", ".join(money_text(a.amount) for a in prior if a.amount is not None),
                )
            return Resolution(
                entry=entry,
                status="already_processed",
                adopted=False,
                reason="approval %s was already processed%s"
                % (entry.approval_id or prior[0].approval_id, drift),
                current=candidate,
                candidates=candidates,
                original=origin,
                prior_approvals=prior,
                detail="one acceptance is retained; no second posting is produced",
            )

        status = "adopted_in_place" if identity_at else "adopted_moved"
        if chosen_permit is not None:
            status = "adopted_moved"
        return Resolution(
            entry=entry,
            status=status,
            adopted=True,
            reason=reason,
            original=origin,
            current=candidate,
            candidates=candidates,
            detail=(
                "adopted coordinate %s on page %s"
                % (row.amount_cell, page.page_id)
            ),
        )

    def _origin_for(self, entry: ErrataEntry, row: Any) -> Optional[OriginRecord]:
        for origin in self.origins:
            same_page = (
                not origin.current_page_id
                or key_text(origin.current_page_id) == key_text(row.page_id)
            )
            if entry.document and key_text(origin.document) == key_text(entry.document):
                return self._retarget_origin(origin, row, same_identity=True)
            if entry.txn and key_text(origin.txn) == key_text(entry.txn) and same_page:
                return self._retarget_origin(origin, row)
            if entry.document and key_text(origin.document) == key_text(entry.document) and same_page:
                return self._retarget_origin(origin, row)
        return None

    @staticmethod
    def _retarget_origin(origin: OriginRecord, row: Any, same_identity: bool = True) -> OriginRecord:
        """Point the origin record at the row actually carrying the transaction."""
        return OriginRecord(
            page_id=origin.page_id,
            sheet=origin.sheet,
            original_cell=origin.original_cell,
            txn=row.txn or origin.txn,
            document=row.document or origin.document,
            original_amount=origin.original_amount,
            current_page_id=row.page_id,
            current_sheet=row.sheet,
            current_cell=row.amount_cell,
            current_amount=row.amount,
            status=(
                "unchanged"
                if normalize_cell(origin.original_cell) == normalize_cell(row.amount_cell)
                else "moved"
            ),
            detail=("same identity, current cell %s" % row.amount_cell)
            if same_identity
            else origin.detail,
        )

    def _prior_approvals(self, entry: ErrataEntry, row: Any) -> List[Approval]:
        found = []
        keys = {
            key_text(entry.approval_id),
            key_text(entry.pair_id),
            key_text(entry.ticket_id),
        }
        for approval in self.approvals:
            approval_keys = {
                key_text(approval.approval_id),
                key_text(approval.approval_key),
                key_text(approval.ticket_id),
                key_text(approval.pair_id),
            }
            if keys & approval_keys and approval.is_processed:
                if approval.side and entry.side and approval.side != entry.side:
                    continue
                found.append(approval)
        if self.journal is not None:
            for acceptance in self.journal.acceptances_for_entry(entry):
                found.append(acceptance)
        return found

    # ------------------------------------------------------------------
    # pair decision & postings
    # ------------------------------------------------------------------
    def _decide_pairs(self) -> None:
        groups = group_pairs(self.errata)
        for pair_id, entries in groups.items():
            resolutions = [self.resolutions[entry.errata_id] for entry in entries]
            sides = {r.entry.side for r in resolutions if r.entry.side}
            if len(entries) > 1 and len(sides) > 1 and sides != {"debit", "credit"}:
                decision = PairDecision(
                    pair_id=pair_id,
                    status="rejected_invalid_pair",
                    reason="paired ticket must contain one debit and one credit side; found %s"
                    % (", ".join(sorted(sides)) or "none"),
                    entries=[r.entry.errata_id for r in resolutions],
                    adopted=[],
                    already_processed=[],
                    rejected=[r.entry.errata_id for r in resolutions],
                    can_post=False,
                )
                for resolution in resolutions:
                    resolution.adopted = False
                    resolution.status = "rejected_invalid_pair"
                self.pair_decisions[pair_id] = decision
                continue

            fatal = [r for r in resolutions if r.status in FATAL_STATUSES]
            if fatal:
                decision = PairDecision(
                    pair_id=pair_id,
                    status="rejected",
                    reason="paired ticket rejected atomically: %s"
                    % "; ".join("%s (%s)" % (r.entry.errata_id, r.status) for r in fatal),
                    entries=[r.entry.errata_id for r in resolutions],
                    adopted=[r.entry.errata_id for r in resolutions if r.adopted],
                    already_processed=[r.entry.errata_id for r in resolutions if r.status == "already_processed"],
                    rejected=[r.entry.errata_id for r in resolutions],
                    can_post=False,
                )
                # No side of a rejected pair may be posted.
                for resolution in resolutions:
                    if resolution.adopted:
                        resolution.status = "rejected_pair_side"
                        resolution.reason = "paired ticket rejected: %s" % decision.reason
                    resolution.adopted = False
                self.pair_decisions[pair_id] = decision
                continue

            adopted = [r for r in resolutions if r.adopted]
            processed = [r for r in resolutions if r.status == "already_processed"]
            duplicates = [
                r for r in resolutions if r.status == "duplicate_same_approval"
            ]
            other = [
                r
                for r in resolutions
                if not r.adopted and r.status not in {"already_processed", "duplicate_same_approval"}
            ]
            if other:
                decision = PairDecision(
                    pair_id=pair_id,
                    status="rejected",
                    reason="paired ticket has unresolved entries: %s"
                    % ", ".join("%s (%s)" % (r.entry.errata_id, r.status) for r in other),
                    entries=[r.entry.errata_id for r in resolutions],
                    adopted=[r.entry.errata_id for r in adopted],
                    already_processed=[r.entry.errata_id for r in processed],
                    rejected=[r.entry.errata_id for r in resolutions],
                    can_post=False,
                )
                for resolution in resolutions:
                    resolution.adopted = False
                self.pair_decisions[pair_id] = decision
                continue

            if processed and adopted:
                status = "resumable_after_prior_side"
                reason = (
                    "one side was accepted by an earlier approval; only the remaining side is posted"
                )
            elif processed and not adopted:
                status = "already_processed"
                reason = "every side of the ticket was already accepted"
            elif duplicates and adopted:
                status = "ready"
                reason = "same approval re-sent; one acceptance is retained"
            elif duplicates and not adopted:
                status = "duplicate"
                reason = "same approval re-sent for an already-adopted cell"
            else:
                status = "ready"
                reason = "both sides pass coordinate and old-value checks"
            self.pair_decisions[pair_id] = PairDecision(
                pair_id=pair_id,
                status=status,
                reason=reason,
                entries=[r.entry.errata_id for r in resolutions],
                adopted=[r.entry.errata_id for r in adopted],
                already_processed=[r.entry.errata_id for r in processed],
                rejected=[],
                can_post=bool(adopted),
            )
            for duplicate in duplicates:
                duplicate.reason = "same cell already adopted under %s; no second posting" % (
                    ", ".join(r.entry.errata_id for r in adopted) or "the same approval"
                )

    def _build_postings(self) -> None:
        paired_entries = set()
        for pair_id, entries in group_pairs(self.errata).items():
            decision = self.pair_decisions.get(pair_id)
            paired_entries.update(entry.errata_id for entry in entries)
            if decision is None or not decision.can_post:
                continue
            adopted = [self.resolutions[entry.errata_id] for entry in entries]
            adopted = [r for r in adopted if r.adopted]
            processed = [self.resolutions[entry.errata_id] for entry in entries]
            processed = [r for r in processed if r.status == "already_processed"]
            if not adopted:
                continue
            approval_key = (
                adopted[0].entry.approval_id
                or adopted[0].entry.pair_id
                or adopted[0].entry.ticket_id
                or pair_id
            )
            self.postings.append(
                PostingPlan(
                    ticket_id=pair_id,
                    approval_key=approval_key,
                    entries=adopted + processed,
                    reason=decision.reason,
                )
            )

        for entry in self.errata:
            if entry.errata_id in paired_entries:
                continue
            resolution = self.resolutions[entry.errata_id]
            if not resolution.adopted:
                continue
            approval_key = (
                entry.approval_id or entry.ticket_id or entry.errata_id
            )
            self.postings.append(
                PostingPlan(
                    ticket_id=entry.ticket_id or entry.errata_id,
                    approval_key=approval_key,
                    entries=[resolution],
                    reason=resolution.reason,
                )
            )

    # ------------------------------------------------------------------
    # reporting
    # ------------------------------------------------------------------
    def report(self) -> Dict[str, Any]:
        return {
            "schema": "gsb.errata-reconciliation/1",
            "pages": [page.to_dict() for page in self.pages],
            "entries": [resolution.to_dict() for resolution in self.resolutions.values()],
            "pairs": [decision.to_dict() for decision in self.pair_decisions.values()],
            "postings": [posting.to_dict() for posting in self.postings],
            "origins": [origin.to_dict() for origin in self.origins],
        }

    def evidence_for_document(self, document: str) -> Dict[str, Any]:
        target = key_text(document)
        evidence: Dict[str, Any] = {
            "document": document,
            "rows": [],
            "resolutions": [],
            "origins": [],
            "permits": [],
        }
        for page in self.pages:
            for row in page.rows:
                if key_text(row.document) == target or key_text(row.txn) == target:
                    evidence["rows"].append(
                        {
                            "page_id": page.page_id,
                            "sheet": page.sheet,
                            "cell": row.amount_cell,
                            "txn": row.txn,
                            "document": row.document,
                            "amount": money_text(row.amount),
                        }
                    )
        for resolution in self.resolutions.values():
            entry = resolution.entry
            if key_text(entry.document) == target or key_text(entry.txn) == target:
                evidence["resolutions"].append(resolution.to_dict())
        for origin in self.origins:
            if key_text(origin.document) == target or key_text(origin.txn) == target:
                evidence["origins"].append(origin.to_dict())
        for permit in self.permits:
            if key_text(permit.document) == target or key_text(permit.txn) == target:
                if self._permit_is_signed(permit):
                    evidence["permits"].append(permit.to_dict())
        return evidence

    def evidence_for_amount(self, amount: Any) -> Dict[str, Any]:
        from .model import money

        target = money(amount)
        evidence: Dict[str, Any] = {
            "amount": money_text(target),
            "postings": [],
            "rows": [],
            "permits": [],
            "origins": [],
        }
        if self.journal is not None:
            evidence["postings"] = self.journal.evidence_for_amount(target)
        for page in self.pages:
            for row in page.rows:
                if row.amount == target:
                    evidence["rows"].append(
                        {
                            "page_id": page.page_id,
                            "sheet": page.sheet,
                            "cell": row.amount_cell,
                            "txn": row.txn,
                            "document": row.document,
                            "side": row.side,
                            "amount": money_text(row.amount),
                        }
                    )
        for permit in self.permits:
            if permit.amount == target and self._permit_is_signed(permit):
                evidence["permits"].append(permit.to_dict())
        for origin in self.origins:
            if origin.original_amount == target or origin.current_amount == target:
                evidence["origins"].append(origin.to_dict())
        return evidence
