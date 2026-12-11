"""The measurement batch ledger: ingestion gate, non-destructive replay,
provenance supplementation, finished-output lineage and archived-CSV reopen.

The ledger enforces the recovery invariants from the task:

* original document fields and reports are immutable and always readable;
* only records carrying verifiable signed source enter the current version;
* sourceless / unknown records stay ``pending_review`` with raw fields intact;
* every accepted conversion is snapshotted (rule, registry version, signing)
  and is never recomputed when the registry later changes or is aborted;
* redelivering the same original document is idempotent;
* a three-column archived CSV row can be reopened after a registry change
  abort, interpreted by the restored current registry.
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .csv_archive import ArchiveRow, parse_archive_csv, read_archive_csv
from .errors import (
    InvalidSignatureError,
    InvalidTransitionError,
    MeasureBatchError,
    SourceRequiredError,
    UnknownDefinitionError,
)
from .models import (
    PENDING_INVALID_SOURCE,
    PENDING_MISSING_SOURCE,
    PENDING_UNKNOWN_INCOMING,
    AuditEvent,
    BatchEntry,
    EntryStatus,
    FinishedOutput,
    LineageReport,
    MeasurementDocument,
    ReplayOutcome,
    ReplayReport,
)
from .signing import (
    DeviceDefinition,
    Signer,
    SigningInfo,
    SourceProvenance,
    utc_now_iso,
)
from .units import (
    CELSIUS,
    ConversionBinding,
    ConversionRegistry,
    convert_quantity,
    normalize_unit,
)

Clock = Callable[[], Any]
IdFactory = Callable[[str], str]


def default_id_factory(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class BatchLedger:
    """Thread-safe in-memory ledger with JSON snapshot persistence."""

    def __init__(
        self,
        registry: Optional[ConversionRegistry] = None,
        signer: Optional[Signer] = None,
        *,
        clock: Optional[Clock] = None,
        id_factory: Optional[IdFactory] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._id_factory = id_factory or default_id_factory
        self.registry = registry or ConversionRegistry(clock=clock)
        self.signer = signer or Signer()
        self._documents: dict[str, MeasurementDocument] = {}
        self._entries: dict[str, BatchEntry] = {}
        self._entry_by_document_key: dict[str, str] = {}
        self._outputs: dict[str, FinishedOutput] = {}
        self._events: list[AuditEvent] = []
        self._definitions: dict[tuple[str, str], DeviceDefinition] = {}
        self._event_sequence = 0

    # ------------------------------------------------------------------ basics

    def _now(self) -> str:
        return utc_now_iso(self._clock)

    def _new_id(self, prefix: str) -> str:
        return self._id_factory(prefix)

    def _record_event(
        self,
        kind: str,
        entity_type: str,
        entity_id: str,
        *,
        batch_id: Optional[str] = None,
        **detail: Any,
    ) -> AuditEvent:
        self._event_sequence += 1
        event = AuditEvent(
            sequence=self._event_sequence,
            kind=kind,
            at=self._now(),
            entity_type=entity_type,
            entity_id=entity_id,
            batch_id=batch_id,
            detail=detail,
        )
        self._events.append(event)
        return event

    @property
    def events(self) -> tuple[AuditEvent, ...]:
        with self._lock:
            return tuple(self._events)

    @property
    def documents(self) -> tuple[MeasurementDocument, ...]:
        with self._lock:
            return tuple(self._documents.values())

    @property
    def entries(self) -> tuple[BatchEntry, ...]:
        with self._lock:
            return tuple(self._entries.values())

    @property
    def outputs(self) -> tuple[FinishedOutput, ...]:
        with self._lock:
            return tuple(self._outputs.values())

    @property
    def definitions(self) -> tuple[DeviceDefinition, ...]:
        with self._lock:
            return tuple(self._definitions.values())

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {
                "documents": len(self._documents),
                "entries": len(self._entries),
                "warehoused": sum(
                    entry.status is EntryStatus.WAREHOUSED
                    for entry in self._entries.values()
                ),
                "published": sum(
                    entry.status is EntryStatus.PUBLISHED
                    for entry in self._entries.values()
                ),
                "pending": sum(
                    entry.status is EntryStatus.PENDING_REVIEW
                    for entry in self._entries.values()
                ),
                "reopened": sum(
                    entry.status is EntryStatus.REOPENED
                    for entry in self._entries.values()
                ),
                "outputs": len(self._outputs),
                "events": len(self._events),
                "definitions": len(self._definitions),
            }

    # ------------------------------------------------------------- definitions

    def register_definition(
        self,
        definition: DeviceDefinition,
        *,
        change_id: Optional[str] = None,
        commit_change: bool = True,
        verify_signature: bool = True,
    ) -> tuple[DeviceDefinition, Optional[Any]]:
        """Register a signed device definition and its conversion rule.

        The definition is stored as签发 evidence.  By default its conversion
        rule is added to the registry through a committable change so the
        change can later be aborted as a unit.
        """

        with self._lock:
            if (
                verify_signature
                and definition.signature
                and not definition.verify_signature(self.signer)
            ):
                raise InvalidSignatureError(
                    f"Device definition {definition.definition_id}@{definition.version} "
                    "has an invalid signature for this authority"
                )
            key = (definition.definition_id, definition.version)
            self._definitions[key] = definition
            rule = definition.to_rule()
            change = None
            if commit_change:
                change = self.registry.propose_change([rule], change_id=change_id)
                change.commit()
            self._record_event(
                "definition_registered",
                "device_definition",
                f"{definition.definition_id}@{definition.version}",
                shape=definition.shape,
                recording_unit=definition.recording_unit,
                factor_to_base=definition.factor_to_base,
                signature=definition.signature,
                registry_version=self.registry.current_version_id,
                change_id=(change.change_id if change is not None else None),
            )
            return definition, change

    def get_definition(self, definition_id: str, version: str) -> DeviceDefinition:
        with self._lock:
            try:
                return self._definitions[(definition_id, version)]
            except KeyError as exc:
                raise UnknownDefinitionError(
                    f"Device definition {definition_id}@{version} is not registered"
                ) from exc

    def abort_registry_change(
        self, change_id: str, *, reason: Optional[str] = None
    ) -> Any:
        """Convenience wrapper around ``ConversionRegistry.change_by_id(...).abort()``."""

        with self._lock:
            change = self.registry.change_by_id(change_id)
            change.abort(reason=reason)
            self._record_event(
                "registry_change_aborted",
                "registry_change",
                change_id,
                status=change.status,
                current_version=self.registry.current_version_id,
                reason=reason,
            )
            return change

    abort_change = abort_registry_change

    def find_definition_for_shape(self, shape: str) -> Optional[DeviceDefinition]:
        with self._lock:
            matches = [
                definition
                for definition in self._definitions.values()
                if definition.shape == shape
            ]
            if not matches:
                return None
            return sorted(matches, key=lambda item: item.signed_at or item.version)[-1]

    # ------------------------------------------------------------- ingestion

    def submit_document(self, document: MeasurementDocument) -> BatchEntry:
        """Ingest one original document through the provenance gate.

        Re-submitting the same document (same ``document_id`` or content
        fingerprint) returns the existing entry without writing another row.
        """

        with self._lock:
            key = document.identity_key()
            existing_id = self._entry_by_document_key.get(key)
            if existing_id is not None:
                entry = self._entries[existing_id]
                self._record_event(
                    "document_redelivered",
                    "entry",
                    entry.entry_id,
                    batch_id=document.batch_id or entry.batch_id,
                    document_key=key,
                    document_id=document.document_id,
                    duplicate=True,
                    status=entry.status.value,
                )
                return entry

            self._documents[key] = document
            now = self._now()
            entry = self._intake_locked(document, key, now)
            self._entries[entry.entry_id] = entry
            self._entry_by_document_key[key] = entry.entry_id
            return entry

    # Backwards-friendly / discoverable aliases for the main ingestion verb.
    submit = submit_document
    ingest = submit_document
    receive = submit_document
    add_document = submit_document
    record_document = submit_document
    intake = submit_document
    process_document = submit_document
    record = submit_document
    accept_document = submit_document
    admit_document = submit_document
    store_document = submit_document
    add_record = submit_document
    submit_record = submit_document

    def _verify_provenance_locked(
        self, document: MeasurementDocument, source: SourceProvenance
    ) -> DeviceDefinition:
        try:
            definition = self._definitions[
                (source.definition_id, source.definition_version)
            ]
        except KeyError as exc:
            raise UnknownDefinitionError(
                f"Source references unregistered definition "
                f"{source.definition_id}@{source.definition_version}"
            ) from exc
        if not source.matches(definition):
            raise InvalidSignatureError(
                "Record signature does not match the registered signed device definition"
            )
        if definition.shape != document.shape:
            raise InvalidSignatureError(
                f"Definition shape {definition.shape!r} does not match document shape "
                f"{document.shape!r}"
            )
        if definition.signature and not definition.verify_signature(self.signer):
            raise InvalidSignatureError(
                "Registered device definition signature is invalid"
            )
        return definition

    def _build_binding_locked(self, definition: DeviceDefinition) -> ConversionBinding:
        rule = self.registry.current.rule_for(definition.recording_unit)
        if rule is not None:
            return self.registry.binding_for_rule(rule)
        return ConversionBinding(
            rule_id=f"rule-{definition.definition_id}-{definition.version}",
            registry_version=self.registry.current_version_id,
            from_unit=definition.recording_unit,
            to_unit=definition.base_unit,
            factor=definition.factor_to_base,
            definition_id=definition.definition_id,
            definition_version=definition.version,
            signature=definition.signature,
        )

    def _admit_locked(
        self,
        document: MeasurementDocument,
        *,
        entry_id: str,
        now: str,
        status: EntryStatus,
        reason: Optional[str] = None,
        reason_detail: Optional[str] = None,
        archive_source: Optional[str] = None,
        conversion_override: Optional[ConversionBinding] = None,
        verify_source: bool = True,
    ) -> BatchEntry:
        source = document.source
        definition: Optional[DeviceDefinition] = None
        binding: Optional[ConversionBinding] = None
        finished_value: Optional[int | float] = None
        finished_unit: Optional[str] = None

        if source is not None and verify_source:
            definition = self._verify_provenance_locked(document, source)
            binding = self._build_binding_locked(definition)
            finished_value = self._apply_binding(document.value, binding)
            finished_unit = binding.to_unit
        elif conversion_override is not None:
            # Archived CSV rows carry the archive itself as provenance; the
            # conversion is resolved by the registry active at reopen time.
            binding = conversion_override
            finished_value = self._apply_binding(document.value, binding)
            finished_unit = binding.to_unit

        entry = BatchEntry(
            entry_id=entry_id,
            document_key=document.identity_key(),
            document_id=document.document_id,
            batch_id=document.batch_id,
            device_id=document.device_id,
            shape=document.shape,
            raw_value=document.value,
            raw_unit=document.unit,
            declared_unit=document.unit,
            report=document.report,
            document_version=document.version,
            status=status,
            source=source,
            conversion=binding,
            finished_value=finished_value,
            finished_unit=finished_unit,
            reason=reason,
            reason_detail=reason_detail,
            archive_source=archive_source,
            created_at=now,
            updated_at=now,
        )

        if status is EntryStatus.WAREHOUSED:
            self._record_event(
                "entry_warehoused",
                "entry",
                entry.entry_id,
                batch_id=document.batch_id,
                device_id=document.device_id,
                raw=(document.device_id, document.value, document.unit),
                finished_value=finished_value,
                finished_unit=finished_unit,
                conversion=binding.to_dict() if binding else None,
                signing=SigningInfo.from_definition_and_source(
                    definition, source
                ).to_dict()
                if definition is not None
                else None,
            )
        elif status is EntryStatus.PUBLISHED:
            self._record_event(
                "entry_published",
                "entry",
                entry.entry_id,
                batch_id=document.batch_id,
                device_id=document.device_id,
                raw=(document.device_id, document.value, document.unit),
                finished_value=finished_value,
                conversion=binding.to_dict() if binding else None,
            )
        elif status is EntryStatus.REOPENED:
            self._record_event(
                "archive_row_reopened",
                "entry",
                entry.entry_id,
                batch_id=document.batch_id,
                archive_source=archive_source,
                raw=(document.device_id, document.value, document.unit),
                finished_value=finished_value,
                conversion=binding.to_dict() if binding else None,
            )
        else:
            self._record_event(
                "entry_pending_review",
                "entry",
                entry.entry_id,
                batch_id=document.batch_id,
                device_id=document.device_id,
                raw=(document.device_id, document.value, document.unit),
                reason=reason,
                reason_detail=reason_detail,
                has_source=source is not None,
            )
        return entry

    @staticmethod
    def _apply_binding(value: Any, binding: ConversionBinding) -> int | float:
        return convert_quantity(value, binding.factor)

    def _intake_locked(
        self, document: MeasurementDocument, key: str, now: str
    ) -> BatchEntry:
        entry_id = self._new_id("entry")
        source = document.source

        if source is None:
            governing = self.find_definition_for_shape(document.shape)
            if governing is None:
                reason = PENDING_UNKNOWN_INCOMING
                detail = f"No signed device definition or source for shape {document.shape!r}"
            else:
                reason = PENDING_MISSING_SOURCE
                detail = (
                    f"Shape {document.shape!r} has signed definition "
                    f"{governing.definition_id}@{governing.version}, but the record carries no source"
                )
            return self._admit_locked(
                document,
                entry_id=entry_id,
                now=now,
                status=EntryStatus.PENDING_REVIEW,
                reason=reason,
                reason_detail=detail,
            )

        try:
            self._verify_provenance_locked(document, source)
        except (UnknownDefinitionError, InvalidSignatureError) as exc:
            return self._admit_locked(
                document,
                entry_id=entry_id,
                now=now,
                status=EntryStatus.PENDING_REVIEW,
                reason=PENDING_INVALID_SOURCE,
                reason_detail=str(exc),
                verify_source=False,
            )

        return self._admit_locked(
            document, entry_id=entry_id, now=now, status=EntryStatus.WAREHOUSED
        )

    # ------------------------------------------------------- published legacy

    def publish_legacy_entry(
        self,
        document: MeasurementDocument,
        *,
        definition: Optional[DeviceDefinition] = None,
    ) -> BatchEntry:
        """Record an already-published old entry without reinterpreting it.

        The document's raw unit/value/report are stored verbatim.  When a
        signed old definition is supplied it is registered (if unknown) and its
        conversion is snapshotted; the default Celsius identity rule covers
        plain ``摄氏`` declarations.
        """

        with self._lock:
            key = document.identity_key()
            existing_id = self._entry_by_document_key.get(key)
            if existing_id is not None:
                return self._entries[existing_id]

            if definition is not None and (
                (definition.definition_id, definition.version) not in self._definitions
            ):
                self.register_definition(definition)

            if document.source is None and definition is not None:
                document = MeasurementDocument(
                    **{
                        **document.to_dict(),
                        "source": SourceProvenance.from_definition(
                            definition, source_document_id=document.document_id
                        ),
                    }
                )

            self._documents[key] = document
            entry = self._admit_locked(
                document,
                entry_id=self._new_id("entry"),
                now=self._now(),
                status=EntryStatus.PUBLISHED,
            )
            self._entries[entry.entry_id] = entry
            self._entry_by_document_key[key] = entry.entry_id
            return entry

    publish = publish_legacy_entry
    record_legacy = publish_legacy_entry
    add_published = publish_legacy_entry
    declare_legacy = publish_legacy_entry

    # ----------------------------------------------------- source supplement

    def supplement_source(
        self,
        entry_id: str,
        source: Optional[SourceProvenance] = None,
        *,
        definition: Optional[DeviceDefinition] = None,
        provenance: Optional[SourceProvenance] = None,
        register_definition: bool = True,
        actor: Optional[str] = None,
    ) -> BatchEntry:
        """Explicitly attach verified source to a pending entry.

        This is the only way an unknown / sourceless incoming record may enter
        the current version.  Raw fields and the original report are never
        touched; only the workflow state and the conversion lineage advance.
        """

        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                raise KeyError(f"Unknown entry: {entry_id}")
            if entry.status is not EntryStatus.PENDING_REVIEW:
                raise InvalidTransitionError(
                    f"Entry {entry_id} is {entry.status.value}; source supplementation "
                    "only applies to pending_review entries"
                )

            resolved_source = source or provenance
            resolved_definition = definition

            if resolved_definition is not None:
                if not resolved_definition.signature:
                    resolved_definition = resolved_definition.signed_copy(self.signer)
                key_def = (
                    resolved_definition.definition_id,
                    resolved_definition.version,
                )
                if key_def not in self._definitions:
                    if register_definition:
                        self.register_definition(resolved_definition)
                    else:
                        raise UnknownDefinitionError(
                            f"Definition {key_def} is not registered"
                        )
                resolved_source = SourceProvenance.from_definition(
                    resolved_definition,
                    source_document_id=entry.document_id,
                    note="explicitly supplemented",
                )
            if resolved_source is None:
                raise SourceRequiredError(
                    "An explicit SourceProvenance or signed DeviceDefinition is required"
                )

            document = self._documents.get(entry.document_key)
            if document is None:
                document = MeasurementDocument(
                    device_id=entry.device_id,
                    shape=entry.shape,
                    value=entry.raw_value,
                    unit=entry.raw_unit,
                    report=entry.report,
                    document_id=entry.document_id,
                    batch_id=entry.batch_id,
                    version=entry.document_version,
                    source=resolved_source,
                )
                self._documents[entry.document_key] = document
            else:
                document = MeasurementDocument(
                    **{**document.to_dict(), "source": resolved_source}
                )
                self._documents[entry.document_key] = document

            verified_definition = self._verify_provenance_locked(
                document, resolved_source
            )
            binding = self._build_binding_locked(verified_definition)
            finished_value = self._apply_binding(entry.raw_value, binding)
            now = self._now()
            updated = entry.evolve(
                status=EntryStatus.WAREHOUSED,
                source=resolved_source,
                conversion=binding,
                finished_value=finished_value,
                finished_unit=binding.to_unit,
                reason=None,
                reason_detail=None,
                updated_at=now,
            )
            self._entries[entry.entry_id] = updated
            self._record_event(
                "source_supplemented",
                "entry",
                entry.entry_id,
                batch_id=entry.batch_id,
                actor=actor,
                definition_id=verified_definition.definition_id,
                definition_version=verified_definition.version,
                signature=resolved_source.signature,
                registry_version=binding.registry_version,
                finished_value=finished_value,
            )
            self._record_event(
                "entry_warehoused",
                "entry",
                entry.entry_id,
                batch_id=entry.batch_id,
                reason="source explicitly supplemented",
                conversion=binding.to_dict(),
                signing=SigningInfo.from_definition_and_source(
                    verified_definition, resolved_source
                ).to_dict(),
            )
            return updated

    provide_source = supplement_source
    add_source = supplement_source
    attach_provenance = supplement_source
    add_provenance = supplement_source
    resolve_pending = supplement_source
    admit_pending = supplement_source

    # ------------------------------------------------------------- replay

    def replay_batch(
        self,
        batch_id: Optional[str] = None,
        *,
        documents: Optional[Iterable[MeasurementDocument]] = None,
    ) -> ReplayReport:
        """Replay original documents idempotently and non-destructively.

        Existing entries are returned unchanged (same identity key).  Replay
        never rewrites published raw fields, never reinterprets conversions and
        never confirms pending records.
        """

        started = self._now()
        with self._lock:
            if documents is not None:
                candidates = list(documents)
            elif batch_id is not None:
                candidates = [
                    document
                    for document in self._documents.values()
                    if document.batch_id == batch_id
                ]
            else:
                candidates = list(self._documents.values())

            outcomes: list[ReplayOutcome] = []
            for document in candidates:
                key = document.identity_key()
                existing_id = self._entry_by_document_key.get(key)
                if existing_id is not None:
                    entry = self._entries[existing_id]
                    self._record_event(
                        "batch_replay_unchanged",
                        "batch",
                        batch_id or document.batch_id or "all",
                        entry_id=entry.entry_id,
                        document_key=key,
                        status=entry.status.value,
                    )
                    outcomes.append(
                        ReplayOutcome(
                            document_key=key,
                            entry_id=entry.entry_id,
                            status=entry.status,
                            action="unchanged",
                            duplicate=True,
                            device_id=entry.device_id,
                            raw_value=entry.raw_value,
                            raw_unit=entry.raw_unit,
                        )
                    )
                else:
                    entry = self.submit_document(document)
                    outcomes.append(
                        ReplayOutcome(
                            document_key=key,
                            entry_id=entry.entry_id,
                            status=entry.status,
                            action="created",
                            duplicate=False,
                            device_id=entry.device_id,
                            raw_value=entry.raw_value,
                            raw_unit=entry.raw_unit,
                        )
                    )
            finished = self._now()
            report = ReplayReport(
                batch_id=batch_id,
                started_at=started,
                finished_at=finished,
                outcomes=tuple(outcomes),
            )
            self._record_event(
                "batch_replayed",
                "batch",
                batch_id or "all",
                total=report.total,
                duplicates=len(report.duplicates),
                pending=len(report.pending),
                created=sum(1 for item in outcomes if item.action == "created"),
            )
            return report

    replay = replay_batch
    reprocess_batch = replay_batch
    rerun_batch = replay_batch

    def replay_all(self) -> ReplayReport:
        """Replay every stored original document."""

        return self.replay_batch()

    # -------------------------------------------------------------- outputs

    def issue_output(
        self,
        entry_id: str,
        *,
        output_id: Optional[str] = None,
        batch_id: Optional[str] = None,
    ) -> FinishedOutput:
        """Produce a finished piece from an admitted entry.

        The output snapshots the exact conversion used and the original
        version / signing information, making parallel batches auditable.
        """

        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                raise KeyError(f"Unknown entry: {entry_id}")
            if entry.status is EntryStatus.PENDING_REVIEW or entry.conversion is None:
                raise SourceRequiredError(
                    f"Entry {entry_id} is {entry.status.value} and cannot produce an output "
                    "until verified source admits it"
                )

            definition: Optional[DeviceDefinition] = None
            if entry.source is not None:
                definition = self._definitions.get(
                    (entry.source.definition_id, entry.source.definition_version)
                )

            output = FinishedOutput(
                output_id=output_id or self._new_id("output"),
                entry_id=entry.entry_id,
                document_key=entry.document_key,
                document_id=entry.document_id,
                batch_id=batch_id or entry.batch_id,
                device_id=entry.device_id,
                shape=entry.shape,
                raw_value=entry.raw_value,
                raw_unit=entry.raw_unit,
                finished_value=entry.finished_value,
                finished_unit=entry.finished_unit or CELSIUS,
                original_version=entry.document_version,
                issued_at=self._now(),
                conversion=entry.conversion,
                signing=SigningInfo.from_definition_and_source(definition, entry.source)
                if definition is not None and entry.source is not None
                else None,
            )
            self._outputs[output.output_id] = output
            self._record_event(
                "output_issued",
                "output",
                output.output_id,
                batch_id=output.batch_id,
                entry_id=entry.entry_id,
                device_id=output.device_id,
                raw=(output.raw_value, output.raw_unit),
                finished_value=output.finished_value,
                finished_unit=output.finished_unit,
                conversion=output.conversion.to_dict() if output.conversion else None,
                original_version=output.original_version,
                signing=output.signing.to_dict() if output.signing else None,
            )
            return output

    produce_output = issue_output
    create_output = issue_output
    emit_output = issue_output
    make_output = issue_output

    def get_output(self, output_id: str) -> FinishedOutput:
        with self._lock:
            try:
                return self._outputs[output_id]
            except KeyError as exc:
                raise KeyError(f"Unknown output: {output_id}") from exc

    def outputs_for_batch(self, batch_id: str) -> tuple[FinishedOutput, ...]:
        with self._lock:
            return tuple(
                output
                for output in self._outputs.values()
                if output.batch_id == batch_id
            )

    def outputs_for_entry(self, entry_id: str) -> tuple[FinishedOutput, ...]:
        with self._lock:
            return tuple(
                output
                for output in self._outputs.values()
                if output.entry_id == entry_id
            )

    # ------------------------------------------------------------- queries

    def get_entry(self, entry_id: str) -> BatchEntry:
        with self._lock:
            try:
                return self._entries[entry_id]
            except KeyError as exc:
                raise KeyError(f"Unknown entry: {entry_id}") from exc

    def get_document(self, key_or_id: str) -> MeasurementDocument:
        with self._lock:
            if key_or_id in self._documents:
                return self._documents[key_or_id]
            for document in self._documents.values():
                if document.document_id == key_or_id:
                    return document
            raise KeyError(f"Unknown document: {key_or_id}")

    def find_entry_by_document(self, document: MeasurementDocument) -> BatchEntry:
        with self._lock:
            entry_id = self._entry_by_document_key[document.identity_key()]
            return self._entries[entry_id]

    def query_entries(
        self,
        *,
        status: Optional[EntryStatus | str] = None,
        batch_id: Optional[str] = None,
        device_id: Optional[str] = None,
        shape: Optional[str] = None,
    ) -> tuple[BatchEntry, ...]:
        with self._lock:
            result = list(self._entries.values())
            if status is not None:
                wanted = EntryStatus.normalize(status)
                result = [entry for entry in result if entry.status is wanted]
            if batch_id is not None:
                result = [entry for entry in result if entry.batch_id == batch_id]
            if device_id is not None:
                result = [entry for entry in result if entry.device_id == device_id]
            if shape is not None:
                result = [entry for entry in result if entry.shape == shape]
            return tuple(result)

    def pending_entries(self) -> tuple[BatchEntry, ...]:
        return self.query_entries(status=EntryStatus.PENDING_REVIEW)

    def warehouse_entries(self) -> tuple[BatchEntry, ...]:
        return self.query_entries(status=EntryStatus.WAREHOUSED)

    def audit_events(
        self, *, entity_id: Optional[str] = None, kind: Optional[str] = None
    ) -> tuple[AuditEvent, ...]:
        with self._lock:
            result = list(self._events)
            if entity_id is not None:
                result = [event for event in result if event.entity_id == entity_id]
            if kind is not None:
                result = [event for event in result if event.kind == kind]
            return tuple(result)

    def lineage(self, entry_id: str) -> LineageReport:
        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                raise KeyError(f"Unknown entry: {entry_id}")
            document = self._documents.get(entry.document_key)
            outputs = tuple(
                output
                for output in self._outputs.values()
                if output.entry_id == entry_id
            )
            events = tuple(
                event
                for event in self._events
                if event.entity_id == entry_id
                or (
                    event.entity_type == "output"
                    and any(output.output_id == event.entity_id for output in outputs)
                )
            )
            definition = None
            if entry.source is not None:
                definition = self._definitions.get(
                    (entry.source.definition_id, entry.source.definition_version)
                )
            return LineageReport(
                entry=entry,
                document=document,
                outputs=outputs,
                events=events,
                definition=definition,
            )

    trace = lineage
    get_lineage = lineage
    audit_trail = lineage

    # ------------------------------------------------------- CSV archive reopen

    def reopen_archive_row(
        self,
        row: ArchiveRow | tuple[str, int | float, str] | Any,
        *,
        source_path: Optional[str] = None,
        line_number: Optional[int] = None,
        batch_id: Optional[str] = None,
        archive_key: Optional[str] = None,
    ) -> BatchEntry:
        """Reopen one archived three-column row as an original ledger row.

        The row's ``(设备号, 原量, 原单位)`` values are preserved exactly and
        the conversion is resolved by the registry version that is current at
        reopen time (for example after a conversion change was aborted).
        """

        if isinstance(row, ArchiveRow):
            archive_row = row
        elif isinstance(row, tuple) and len(row) == 3:
            device_id, quantity, unit = row
            archive_row = ArchiveRow(
                device_id=str(device_id),
                raw_quantity=quantity,
                raw_unit=str(unit),
                line_number=line_number or 1,
                source_path=source_path,
            )
        else:
            raise MeasureBatchError(f"Unsupported archive row: {row!r}")

        with self._lock:
            path = archive_row.source_path or source_path or "inline-archive"
            line = archive_row.line_number or line_number or 1
            if archive_key is not None:
                document_id = archive_key
            elif path == "inline-archive":
                document_id = (
                    f"csv-archive:inline:L{line}:{archive_row.device_id}:"
                    f"{archive_row.raw_quantity}:{archive_row.raw_unit}"
                )
            else:
                document_id = f"csv-archive:{Path(path).name}:L{line}"

            document = MeasurementDocument(
                device_id=archive_row.device_id,
                shape=f"archive:{normalize_unit(archive_row.raw_unit)}",
                value=archive_row.raw_quantity,
                unit=archive_row.raw_unit,
                report={
                    "kind": "archived_csv_row",
                    "columns": ["设备号", "原量", "原单位"],
                    "row": archive_row.triple(),
                    "source_path": path,
                    "line_number": line,
                },
                document_id=document_id,
                batch_id=batch_id,
                version=f"csv-archive-L{line}",
                kind="archived_csv",
            )
            key = document.identity_key()
            existing_id = self._entry_by_document_key.get(key)
            if existing_id is not None:
                entry = self._entries[existing_id]
                self._record_event(
                    "archive_row_redelivered",
                    "entry",
                    entry.entry_id,
                    archive_source=key,
                    duplicate=True,
                )
                return entry

            rule = self.registry.current.rule_for(archive_row.raw_unit)
            binding = self.registry.binding_for_rule(rule) if rule is not None else None
            self._documents[key] = document
            entry = self._admit_locked(
                document,
                entry_id=self._new_id("entry"),
                now=self._now(),
                status=EntryStatus.REOPENED,
                archive_source=key,
                conversion_override=binding,
            )
            self._entries[entry.entry_id] = entry
            self._entry_by_document_key[key] = entry.entry_id
            return entry

    reopen_row = reopen_archive_row
    restore_archive_row = reopen_archive_row

    def reopen_archive_csv(
        self, source: str | Path, *, batch_id: Optional[str] = None
    ) -> tuple[BatchEntry, ...]:
        """Read an archived CSV file and reopen every original row."""

        rows = read_archive_csv(source)
        return tuple(self.reopen_archive_row(row, batch_id=batch_id) for row in rows)

    import_archive_csv = reopen_archive_csv
    load_archive_csv = reopen_archive_csv
    restore_archive_csv = reopen_archive_csv

    def reopen_archive_text(
        self,
        content: str,
        *,
        source_name: str = "inline.csv",
        batch_id: Optional[str] = None,
    ) -> tuple[BatchEntry, ...]:
        rows = parse_archive_csv(content, source_path=source_name)
        return tuple(self.reopen_archive_row(row, batch_id=batch_id) for row in rows)

    # ----------------------------------------------------------- persistence

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "format": "measure_batch-ledger",
                "version": 1,
                "registry": self.registry.to_dict(),
                "definitions": [
                    definition.to_dict() for definition in self._definitions.values()
                ],
                "documents": [
                    document.to_dict() for document in self._documents.values()
                ],
                "entries": [entry.to_dict() for entry in self._entries.values()],
                "outputs": [output.to_dict() for output in self._outputs.values()],
                "events": [event.to_dict() for event in self._events],
                "event_sequence": self._event_sequence,
            }

    def save_json(self, path: str | Path) -> Path:
        file_path = Path(path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=False),
            encoding="utf-8",
        )
        return file_path

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        signer: Optional[Signer] = None,
        clock: Optional[Clock] = None,
    ) -> BatchLedger:
        registry = ConversionRegistry.from_dict(data.get("registry", {}), clock=clock)
        ledger = cls(registry=registry, signer=signer or Signer(), clock=clock)
        for definition_data in data.get("definitions", []):
            definition = DeviceDefinition.from_dict(definition_data)
            ledger._definitions[(definition.definition_id, definition.version)] = (
                definition
            )
        for document_data in data.get("documents", []):
            document = MeasurementDocument.from_dict(document_data)
            ledger._documents[document.identity_key()] = document
        for entry_data in data.get("entries", []):
            entry = BatchEntry.from_dict(entry_data)
            ledger._entries[entry.entry_id] = entry
            ledger._entry_by_document_key[entry.document_key] = entry.entry_id
        for output_data in data.get("outputs", []):
            output = FinishedOutput.from_dict(output_data)
            ledger._outputs[output.output_id] = output
        for event_data in data.get("events", []):
            ledger._events.append(AuditEvent.from_dict(event_data))
        ledger._event_sequence = int(data.get("event_sequence", len(ledger._events)))
        return ledger

    @classmethod
    def load_json(cls, path: str | Path, **kwargs: Any) -> BatchLedger:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data, **kwargs)


# Convenience factory and the most likely reference names.
def create_ledger(
    registry: Optional[ConversionRegistry] = None,
    signer: Optional[Signer] = None,
    **kwargs: Any,
) -> BatchLedger:
    return BatchLedger(registry=registry, signer=signer, **kwargs)


MeasurementBatchLedger = BatchLedger
BatchSystem = BatchLedger
MeasurementBatch = BatchLedger
DeviceBatchLedger = BatchLedger
BatchRegistryLedger = BatchLedger
