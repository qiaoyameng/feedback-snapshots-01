"""Shift-based business-day ingestion and aggregation.

Two kinds of time evidence share one Peewee schema:

* A legacy CSV row supplies a *business date* directly.  It is a day-precision
  fact and the source business date is authoritative.
* A site entry supplies a local wall clock, optionally with a UTC offset.  The
  wall clock is resolved to an actual UTC instant and placed in the shift whose
  opening boundary contains that instant.

A shift rule is a wall-clock boundary plus the timezone in which that boundary
is interpreted.  Rules are versioned and take effect from a business date, so a
late correction can be applied retroactively without touching facts whose
business date came directly from the source.

Every fact records ``business_date_basis``:

``csv_business_date``
    The legacy CSV supplied the business date.

``confirmed_business_date``
    A reviewer supplied the business date for a previously unresolved entry.

``rule_boundary``
    The business date was derived from an actual UTC instant and the shift rule
    in effect for that business date.

Only ``rule_boundary`` facts are candidates for rule-driven recomputation.
Facts with a CSV or reviewed business date are never recalculated.
"""

import csv
import datetime
import io
import json
import os
import re

from peewee import *
from peewee import DatabaseProxy

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9 without the backport.
    ZoneInfo = None


__all__ = [
    'AuditEvent',
    'BASIS_CONFIRMED_BUSINESS_DATE',
    'BASIS_CSV_BUSINESS_DATE',
    'BASIS_RULE_BOUNDARY',
    'FactResolution',
    'LedgerAudit',
    'PENDING_AMBIGUOUS_WALL_CLOCK',
    'PENDING_NONEXISTENT_WALL_CLOCK',
    'PENDING_NO_SHIFT_RULE',
    'SOURCE_CSV',
    'SOURCE_SITE',
    'STATUS_ACTIVE',
    'STATUS_PENDING',
    'ShiftRuleVersion',
    'Site',
    'TimeFact',
    'actual_rows',
    'audit_events',
    'basis_evidence',
    'confirm_fact',
    'database',
    'ensure_site',
    'ingest_csv',
    'ingest_csv_rows',
    'ingest_site_entry',
    'init',
    'legacy_report',
    'pending_items',
    'recompute_rule_driven',
    'resolve_instant',
    'revise_shift_rule',
    'shift_window',
    'summary',
]


SOURCE_CSV = 'csv'
SOURCE_SITE = 'site_entry'

STATUS_ACTIVE = 'active'
STATUS_PENDING = 'pending'

BASIS_CSV_BUSINESS_DATE = 'csv_business_date'
BASIS_CONFIRMED_BUSINESS_DATE = 'confirmed_business_date'
BASIS_RULE_BOUNDARY = 'rule_boundary'

PENDING_AMBIGUOUS_WALL_CLOCK = 'ambiguous_wall_clock'
PENDING_NONEXISTENT_WALL_CLOCK = 'nonexistent_wall_clock'
PENDING_NO_SHIFT_RULE = 'no_shift_rule'

PRECISION_DAY = 'day'
PRECISION_MINUTE = 'minute'
PRECISION_SECOND = 'second'
PRECISION_MICROSECOND = 'microsecond'

UTC = datetime.timezone.utc


database = DatabaseProxy()


def _utcnow():
    return datetime.datetime.now(UTC)


class BaseModel(Model):
    class Meta:
        database = database


class Site(BaseModel):
    code = CharField(max_length=64, unique=True)
    name = CharField(max_length=255, null=True)
    tz_name = CharField(max_length=64)

    class Meta:
        table_name = 'shift_site'


class ShiftRuleVersion(BaseModel):
    site = ForeignKeyField(Site, backref='shift_rules')
    version = IntegerField()
    effective_from = DateField(index=True)
    boundary_local = TimeField()
    tz_name = CharField(max_length=64)
    note = TextField(null=True)
    created_at = DateTimeField(default=_utcnow)

    class Meta:
        table_name = 'shift_rule_version'
        indexes = (
            (('site', 'version'), True),
        )


class TimeFact(BaseModel):
    # The two input shapes.
    source_kind = CharField(max_length=16)
    source_ref = CharField(max_length=255, null=True)

    site = ForeignKeyField(Site, null=True, backref='time_facts')
    quantity = IntegerField(default=1)

    # Raw local evidence.  ``raw_local`` preserves the submitted text.
    raw_local = CharField(null=True)
    local_date = DateField(null=True)
    local_time = TimeField(null=True)
    local_wall = DateTimeField(null=True)
    source_precision = CharField(max_length=16)
    actual_precision = CharField(max_length=16, null=True)

    utc_offset_minutes = IntegerField(null=True)
    offset_origin = CharField(max_length=16, null=True)
    actual_utc = DateTimeField(null=True, index=True)

    business_date = DateField(null=True, index=True)
    business_date_basis = CharField(max_length=32, null=True, index=True)

    shift_rule = ForeignKeyField(ShiftRuleVersion, null=True,
                                 backref='time_facts')
    shift_open_utc = DateTimeField(null=True)
    shift_close_utc = DateTimeField(null=True)
    shift_close_rule = ForeignKeyField(ShiftRuleVersion, null=True,
                                       backref='closing_facts')

    status = CharField(max_length=16, default=STATUS_ACTIVE, index=True)
    pending_reason = CharField(max_length=32, null=True)
    candidate_instants = TextField(null=True)
    review_flags = TextField(null=True)

    note = TextField(null=True)
    raw_payload = TextField(null=True)
    created_at = DateTimeField(default=_utcnow)
    updated_at = DateTimeField(default=_utcnow)

    class Meta:
        table_name = 'shift_time_fact'
        indexes = (
            (('site', 'business_date'), False),
            (('status', 'business_date_basis'), False),
        )


class FactResolution(BaseModel):
    fact = ForeignKeyField(TimeFact, backref='resolutions')
    kind = CharField(max_length=32)
    business_date = DateField(null=True)
    utc_offset_minutes = IntegerField(null=True)
    note = TextField(null=True)
    created_at = DateTimeField(default=_utcnow)

    class Meta:
        table_name = 'shift_fact_resolution'


class LedgerAudit(BaseModel):
    event = CharField(max_length=32)
    site = ForeignKeyField(Site, null=True, backref='audit_events')
    fact = ForeignKeyField(TimeFact, null=True, backref='audit_events')
    rule = ForeignKeyField(ShiftRuleVersion, null=True)
    detail = TextField(null=True)
    created_at = DateTimeField(default=_utcnow)

    class Meta:
        table_name = 'shift_ledger_audit'


AuditEvent = LedgerAudit


def init(db):
    """Bind the ledger models to ``db`` and create the tables."""
    database.initialize(db)
    db.create_tables([Site, ShiftRuleVersion, TimeFact, FactResolution,
                      LedgerAudit], safe=True)
    return db


def _zone(tz_name):
    if ZoneInfo is None:
        raise ImproperlyConfigured(
            'zoneinfo is required to interpret site wall clocks.')
    try:
        return ZoneInfo(tz_name)
    except Exception as exc:
        raise ValueError('Unknown timezone: %r' % (tz_name,)) from exc


def _offset_matches(candidates, offset_minutes):
    return any(candidate['offset_minutes'] == offset_minutes
               for candidate in candidates)


def _json_default(value):
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    raise TypeError('Object of type %s is not JSON serializable.' %
                    type(value).__name__)


def _json_dumps(value):
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, default=_json_default,
                      ensure_ascii=False)


def _json_loads(value):
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return value


def _audit(event, site=None, fact=None, rule=None, detail=None):
    return LedgerAudit.create(
        event=event,
        site=site,
        fact=fact,
        rule=rule,
        detail=_json_dumps(detail))


def _as_date(value):
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        value = value.strip()
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            for fmt in ('%Y/%m/%d', '%m/%d/%Y', '%d/%m/%Y'):
                try:
                    return datetime.datetime.strptime(value, fmt).date()
                except ValueError:
                    pass
    raise ValueError('Expected a business date, got %r.' % (value,))


def _as_time(value):
    if isinstance(value, datetime.datetime):
        value = value.timetz()
    if isinstance(value, datetime.time):
        if value.tzinfo is not None:
            raise ValueError('Shift boundaries must be local wall-clock '
                             'times, without a UTC offset.')
        return value
    if isinstance(value, str):
        value = value.strip()
        try:
            parsed = datetime.time.fromisoformat(value)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is not None:
                raise ValueError('Shift boundaries must be local wall-clock '
                                 'times, without a UTC offset.')
            return parsed
        for fmt in ('%H:%M', '%H%M', '%I:%M %p'):
            try:
                return datetime.datetime.strptime(value, fmt).time()
            except ValueError:
                pass
    raise ValueError('Expected a local shift boundary time, got %r.' %
                     (value,))


_OFFSET_RE = re.compile(r'^([+-])(\d{1,2})(?::?(\d{2}))?$')


def _parse_utc_offset(value):
    if value is None:
        return None
    if isinstance(value, datetime.timedelta):
        value = int(value.total_seconds() // 60)
    if isinstance(value, bool):
        raise ValueError('Invalid UTC offset: %r.' % (value,))
    if isinstance(value, int):
        minutes = value
    elif isinstance(value, str):
        text = value.strip()
        if text.upper() in ('Z', 'UTC', 'GMT'):
            minutes = 0
        else:
            match = _OFFSET_RE.match(text)
            if match is None:
                raise ValueError('Invalid UTC offset: %r.' % (value,))
            sign, hours, minute_part = match.groups()
            minutes = int(hours) * 60 + int(minute_part or 0)
            if sign == '-':
                minutes = -minutes
    else:
        raise ValueError('Invalid UTC offset: %r.' % (value,))
    if abs(minutes) > 14 * 60:
        raise ValueError('UTC offset out of range: %r.' % (value,))
    return minutes


def _offset_text(minutes):
    if minutes is None:
        return None
    sign = '+' if minutes >= 0 else '-'
    minutes = abs(minutes)
    return '%s%02d:%02d' % (sign, minutes // 60, minutes % 60)


def _precision_for(value, raw=None, textual=False):
    text = raw or ''
    if textual:
        if '.' in text:
            return PRECISION_MICROSECOND
        if re.search(r':\d{2}:\d{2}', text):
            return PRECISION_SECOND
        return PRECISION_MINUTE
    if isinstance(value, (datetime.datetime, datetime.time)):
        if value.microsecond:
            return PRECISION_MICROSECOND
        return PRECISION_SECOND if value.second else PRECISION_MINUTE
    return PRECISION_MINUTE


def _local_evidence(local, wall_date=None, utc_offset=None):
    """Return (naive wall clock, offset minutes, raw text, precision)."""
    embedded_offset = None
    raw = None
    textual = False

    if isinstance(local, datetime.datetime):
        raw = local.isoformat(sep=' ')
        if local.tzinfo is not None:
            embedded_offset = int(local.utcoffset().total_seconds() // 60)
            naive = local.replace(tzinfo=None)
        else:
            naive = local
    elif isinstance(local, datetime.time):
        if local.tzinfo is not None:
            raise ValueError('A local wall clock cannot carry a UTC offset '
                             'inside the time value.')
        if wall_date is None:
            raise ValueError('A local date is required when supplying only a '
                             'wall-clock time.')
        naive = datetime.datetime.combine(_as_date(wall_date), local)
        raw = local.isoformat()
    elif isinstance(local, str):
        textual = True
        raw = local.strip()
        text = raw
        if text.endswith(('Z', 'z')):
            text = text[:-1] + '+00:00'
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is not None:
                embedded_offset = int(parsed.utcoffset().total_seconds() // 60)
                naive = parsed.replace(tzinfo=None)
            else:
                naive = parsed
        else:
            try:
                parsed_time = datetime.time.fromisoformat(text)
            except ValueError:
                raise ValueError('Invalid local wall clock: %r.' % (local,))
            if parsed_time.tzinfo is not None:
                raise ValueError('A local wall clock cannot carry a UTC '
                                 'offset inside the time value: %r.' %
                                 (local,))
            if wall_date is None:
                raise ValueError('A local date is required when supplying '
                                 'only a wall-clock time.')
            naive = datetime.datetime.combine(_as_date(wall_date), parsed_time)
            raw = parsed_time.isoformat()
    else:
        raise ValueError('Invalid local wall clock: %r.' % (local,))

    explicit_offset = _parse_utc_offset(utc_offset)
    if embedded_offset is not None and explicit_offset is not None and \
            embedded_offset != explicit_offset:
        raise ValueError('The wall clock and the UTC offset disagree.')
    offset = embedded_offset if explicit_offset is None else explicit_offset

    precision = _precision_for(naive, raw, textual)
    return naive, offset, raw, precision


def _wall_candidates(naive, tz):
    candidates = []
    for fold in (0, 1):
        aware = naive.replace(tzinfo=tz, fold=fold)
        actual = aware.astimezone(UTC)
        round_trip = actual.astimezone(tz).replace(tzinfo=None)
        if round_trip == naive:
            candidates.append({
                'offset_minutes': int(aware.utcoffset().total_seconds() // 60),
                'offset': _offset_text(
                    int(aware.utcoffset().total_seconds() // 60)),
                'actual': actual,
                'fold': fold,
            })

    unique = []
    seen = set()
    for candidate in candidates:
        if candidate['actual'] not in seen:
            seen.add(candidate['actual'])
            unique.append(candidate)
    return unique


def classify_wall_clock(naive, tz_name):
    """Classify a naive wall clock as unique, ambiguous, or nonexistent."""
    tz = _zone(tz_name)
    candidates = _wall_candidates(naive, tz)
    offsets = set(c['offset_minutes'] for c in candidates)
    if len(candidates) == 2 and len(offsets) == 2:
        return 'ambiguous', candidates
    if len(candidates) == 1:
        return 'unique', candidates
    if len(candidates) == 2:
        return 'unique', [candidates[0]]
    return 'nonexistent', []


def _boundary_instant(tz, business_date, boundary_local):
    naive = datetime.datetime.combine(business_date, boundary_local)
    kind, candidates = classify_wall_clock(naive, tz.key)
    if kind == 'unique':
        return candidates[0]['actual']
    if kind == 'ambiguous':
        # The opening boundary is the first actual occurrence of the wall
        # clock.  On a fall-back day this places the 01:45 boundary at the
        # earlier 05:45 UTC instant.
        return min(candidate['actual'] for candidate in candidates)

    # A spring-forward boundary does not exist.  The shift opens at the first
    # valid wall-clock minute after the gap.
    probe = naive
    for _ in range(24 * 60 + 1):
        probe += datetime.timedelta(minutes=1)
        probe_kind, probe_candidates = classify_wall_clock(probe, tz.key)
        if probe_kind == 'unique':
            return probe_candidates[0]['actual']
        if probe_kind == 'ambiguous':
            return min(candidate['actual'] for candidate in probe_candidates)
    raise ValueError('Unable to resolve shift boundary: %r.' % (naive,))


def _site_obj(site):
    if isinstance(site, Site):
        return site
    if isinstance(site, str):
        try:
            return Site.get(Site.code == site)
        except Site.DoesNotExist:
            raise Site.DoesNotExist(
                'Unknown site code: %r.' % (site,)) from None
    raise TypeError('Expected a Site instance or site code, got %r.' %
                    (site,))


def ensure_site(code, tz_name='America/New_York', name=None):
    """Create or return the site, verifying its timezone."""
    _zone(tz_name)
    site, created = Site.get_or_create(
        code=code,
        defaults={'name': name, 'tz_name': tz_name})
    if not created and site.tz_name != tz_name:
        raise ValueError('Site %r already uses timezone %r.' %
                         (code, site.tz_name))
    if name is not None and site.name != name:
        site.name = name
        site.save(only=[Site.name])
    return site


def _applicable_rule(site, business_date):
    return (ShiftRuleVersion
            .select()
            .where((ShiftRuleVersion.site == site) &
                   (ShiftRuleVersion.effective_from <= business_date))
            .order_by(ShiftRuleVersion.effective_from.desc(),
                      ShiftRuleVersion.version.desc())
            .first())


def shift_window(site, business_date):
    """Return (rule, open_utc, close_utc, close_rule) for a business date.

    A shift starts at the opening boundary for its business date and closes at
    the actual opening boundary of the next business date.  This chains rule
    revisions together without gaps or overlaps: a revision that moves the
    boundary also moves the close of the preceding shift.
    """
    site_obj = _site_obj(site)
    business_date = _as_date(business_date)
    rule = _applicable_rule(site_obj, business_date)
    if rule is None:
        return None
    rule_tz = _zone(rule.tz_name)
    open_utc = _boundary_instant(rule_tz, business_date, rule.boundary_local)

    next_date = business_date + datetime.timedelta(days=1)
    next_rule = _applicable_rule(site_obj, next_date)
    if next_rule is None:
        next_rule = rule
    next_tz = _zone(next_rule.tz_name)
    close_utc = _boundary_instant(next_tz, next_date, next_rule.boundary_local)
    return rule, open_utc, close_utc, next_rule


def resolve_instant(site, actual_utc):
    """Resolve an actual instant to (date, rule, open, close, close_rule)."""
    site_obj = _site_obj(site)
    if actual_utc is None:
        return None
    if actual_utc.tzinfo is None:
        raise ValueError('Actual instants must carry a timezone.')
    actual_utc = actual_utc.astimezone(UTC)
    site_tz = _zone(site_obj.tz_name)
    local_date = actual_utc.astimezone(site_tz).date()

    for delta in (-2, -1, 0, 1, 2):
        business_date = local_date + datetime.timedelta(days=delta)
        window = shift_window(site_obj, business_date)
        if window is None:
            continue
        rule, open_utc, close_utc, close_rule = window
        if open_utc <= actual_utc < close_utc:
            return business_date, rule, open_utc, close_utc, close_rule
    return None


def _set_rule_resolution(fact, site_obj, actual_utc):
    resolved = resolve_instant(site_obj, actual_utc)
    if resolved is None:
        fact.business_date = None
        fact.business_date_basis = None
        fact.shift_rule = None
        fact.shift_open_utc = None
        fact.shift_close_utc = None
        fact.shift_close_rule = None
        fact.status = STATUS_PENDING
        fact.pending_reason = PENDING_NO_SHIFT_RULE
        return fact

    business_date, rule, open_utc, close_utc, close_rule = resolved
    fact.business_date = business_date
    fact.business_date_basis = BASIS_RULE_BOUNDARY
    fact.shift_rule = rule
    fact.shift_open_utc = open_utc
    fact.shift_close_utc = close_utc
    fact.shift_close_rule = close_rule
    fact.status = STATUS_ACTIVE
    fact.pending_reason = None
    return fact


def _candidate_evidence(candidates):
    if not candidates:
        return None
    return [{
        'offset': candidate['offset'],
        'offset_minutes': candidate['offset_minutes'],
        'actual': candidate['actual'].isoformat(),
        'fold': candidate['fold'],
    } for candidate in candidates]


def ingest_site_entry(site, local, utc_offset=None,
                      confirmed_business_date=None, wall_date=None,
                      source_ref=None, quantity=1, note=None,
                      raw_payload=None):
    """Ingest one local-wall-clock entry.

    ``local`` may be a naive/aware datetime, a time plus ``wall_date``, or an
    ISO string.  An explicit ``utc_offset`` (or an offset embedded in the
    string) is the only way to place an ambiguous fall-back wall clock into the
    active summary.  Alternatively, ``confirmed_business_date`` may be supplied
    by a reviewer; the fact then carries ``confirmed_business_date`` as its
    basis and is excluded from later rule-driven recalculation.
    """
    site_obj = _site_obj(site)
    naive, offset_minutes, raw, precision = _local_evidence(
        local, wall_date, utc_offset)

    actual_utc = None
    offset_origin = None

    kind, candidates = classify_wall_clock(naive, site_obj.tz_name)
    if offset_minutes is not None:
        if kind == 'nonexistent':
            raise ValueError('The wall clock %r does not exist in %s.' %
                             (naive, site_obj.tz_name))
        if not _offset_matches(candidates, offset_minutes):
            raise ValueError(
                'UTC offset %s does not describe the wall clock %r in %s.' %
                (_offset_text(offset_minutes), naive, site_obj.tz_name))
        offset_tz = datetime.timezone(
            datetime.timedelta(minutes=offset_minutes))
        actual_utc = naive.replace(tzinfo=offset_tz).astimezone(UTC)
        offset_origin = 'source'
    elif kind == 'unique':
        actual_utc = candidates[0]['actual']

    fact = TimeFact(
        source_kind=SOURCE_SITE,
        source_ref=source_ref,
        site=site_obj,
        quantity=int(quantity or 1),
        raw_local=raw,
        local_date=naive.date(),
        local_time=naive.time(),
        local_wall=naive,
        source_precision=precision,
        actual_precision=precision if actual_utc is not None else None,
        utc_offset_minutes=offset_minutes,
        offset_origin=offset_origin,
        actual_utc=actual_utc,
        candidate_instants=_json_dumps(_candidate_evidence(candidates)),
        note=note,
        raw_payload=_json_dumps(raw_payload))

    if confirmed_business_date is not None:
        fact.business_date = _as_date(confirmed_business_date)
        fact.business_date_basis = BASIS_CONFIRMED_BUSINESS_DATE
        fact.status = STATUS_ACTIVE
        fact.pending_reason = None
        if actual_utc is None:
            fact.review_flags = PENDING_AMBIGUOUS_WALL_CLOCK
    elif actual_utc is not None:
        _set_rule_resolution(fact, site_obj, actual_utc)
    elif kind == 'ambiguous':
        fact.status = STATUS_PENDING
        fact.pending_reason = PENDING_AMBIGUOUS_WALL_CLOCK
        fact.review_flags = PENDING_AMBIGUOUS_WALL_CLOCK
    elif kind == 'nonexistent':
        fact.status = STATUS_PENDING
        fact.pending_reason = PENDING_NONEXISTENT_WALL_CLOCK
        fact.review_flags = PENDING_NONEXISTENT_WALL_CLOCK
    else:
        fact.status = STATUS_PENDING
        fact.pending_reason = PENDING_NO_SHIFT_RULE
        fact.review_flags = PENDING_NO_SHIFT_RULE

    with database.atomic():
        fact.save(force_insert=True)
        _audit('ingest_site_entry', site=site_obj, fact=fact, detail={
            'source_ref': source_ref,
            'raw_local': raw,
            'offset': _offset_text(offset_minutes),
            'wall_class': kind,
            'business_date': fact.business_date,
            'basis': fact.business_date_basis,
            'status': fact.status,
        })
    return fact


def add_shift_rule(site, effective_from, boundary, note=None, tz_name=None,
                   version=None):
    """Append a versioned shift rule without recalculating existing facts."""
    site_obj = _site_obj(site)
    effective_from = _as_date(effective_from)
    boundary = _as_time(boundary)
    tz_name = tz_name or site_obj.tz_name
    _zone(tz_name)
    if tz_name != site_obj.tz_name:
        raise ValueError('A shift rule must use the site timezone %r.' %
                         site_obj.tz_name)

    with database.atomic():
        if version is None:
            latest = (ShiftRuleVersion
                      .select()
                      .where(ShiftRuleVersion.site == site_obj)
                      .order_by(ShiftRuleVersion.version.desc())
                      .first())
            version = 1 if latest is None else latest.version + 1
        rule = ShiftRuleVersion.create(
            site=site_obj,
            version=version,
            effective_from=effective_from,
            boundary_local=boundary,
            tz_name=tz_name,
            note=note)
        _audit('add_shift_rule', site=site_obj, rule=rule, detail={
            'version': version,
            'effective_from': effective_from,
            'boundary_local': boundary,
            'tz_name': tz_name,
        })
    return rule


def revise_shift_rule(site, effective_from, boundary, note=None,
                      recompute=True, tz_name=None):
    """Apply a retrospective rule revision and recompute affected facts.

    A revision may change the opening boundary but not the site timezone.  The
    timezone of the latest rule is carried forward; passing a different one is
    rejected.
    """
    site_obj = _site_obj(site)
    latest = (ShiftRuleVersion
              .select()
              .where(ShiftRuleVersion.site == site_obj)
              .order_by(ShiftRuleVersion.effective_from.desc(),
                        ShiftRuleVersion.version.desc())
              .first())
    if latest is None:
        raise ValueError('Add an initial shift rule before revising it.')
    if tz_name is not None and tz_name != latest.tz_name:
        raise ValueError('A boundary revision cannot change the timezone.')

    rule = add_shift_rule(site_obj, effective_from, boundary, note=note,
                          tz_name=latest.tz_name)
    changes = []
    if recompute:
        changes = recompute_rule_driven(site_obj, revision=rule)
    _audit('rule_revision', site=site_obj, rule=rule, detail={
        'effective_from': _as_date(effective_from),
        'boundary_local': _as_time(boundary),
        'tz_name': latest.tz_name,
        'changes': changes,
    })
    return rule, changes


def ingest_csv_rows(rows):
    """Ingest business-date rows from a list of dictionaries."""
    if not isinstance(rows, list):
        rows = list(rows)
    facts = []
    with database.atomic():
        for row in rows:
            normalized = dict((str(key).strip().lower(), value)
                              for key, value in row.items())

            raw_date = _pick(normalized, 'business_date', 'business_day',
                             'date')
            if raw_date is None:
                raise ValueError('CSV row is missing a business date: %r.' %
                                 (row,))
            business_date = _as_date(raw_date)
            site_code = _pick(normalized, 'site_code', 'site')
            site_obj = _site_obj(site_code) if site_code else None
            quantity = _pick(normalized, 'quantity', 'units', 'count')
            source_ref = _pick(normalized, 'source_ref', 'external_id', 'id',
                               'reference')
            note = _pick(normalized, 'note', 'memo', 'comment')

            fact = TimeFact(
                source_kind=SOURCE_CSV,
                source_ref=str(source_ref) if source_ref is not None else None,
                site=site_obj,
                quantity=int(quantity) if quantity not in (None, '') else 1,
                raw_local=str(raw_date),
                source_precision=PRECISION_DAY,
                business_date=business_date,
                business_date_basis=BASIS_CSV_BUSINESS_DATE,
                status=STATUS_ACTIVE,
                note=note,
                raw_payload=_json_dumps(normalized))
            fact.save(force_insert=True)
            _audit('ingest_csv', site=site_obj, fact=fact, detail={
                'business_date': business_date,
                'basis': BASIS_CSV_BUSINESS_DATE,
                'source_ref': fact.source_ref,
            })
            facts.append(fact)
    return facts


def ingest_csv(source, encoding='utf8'):
    """Ingest a legacy CSV from a path, file object, or CSV text."""
    close = False
    if hasattr(source, 'read'):
        file_obj = source
    elif isinstance(source, (str, os.PathLike)):
        text = os.fspath(source)
        if os.path.exists(text):
            file_obj = open(text, 'r', encoding=encoding, newline='')
            close = True
        else:
            file_obj = io.StringIO(text)
    else:
        raise TypeError('Expected a CSV path, file object, or CSV text.')

    try:
        reader = csv.DictReader(file_obj)
        if not reader.fieldnames:
            return []
        return ingest_csv_rows([row for row in reader if row])
    finally:
        if close:
            file_obj.close()


def confirm_fact(fact, business_date=None, utc_offset=None, note=None,
                 quantity=None):
    """Resolve a pending entry with a reviewed business date or UTC offset."""
    if business_date is None and utc_offset is None:
        raise ValueError('A confirmation must supply a business date or a UTC '
                         'offset.')
    if isinstance(fact, int):
        fact = TimeFact.get_by_id(fact)
    elif not isinstance(fact, TimeFact):
        raise TypeError('Expected a TimeFact or fact id.')

    old_basis = fact.business_date_basis
    old_date = fact.business_date
    old_rule_id = fact.shift_rule_id
    old_actual = fact.actual_utc
    old_offset = fact.utc_offset_minutes

    with database.atomic():
        if business_date is not None:
            fact.business_date = _as_date(business_date)
            fact.business_date_basis = BASIS_CONFIRMED_BUSINESS_DATE
            fact.status = STATUS_ACTIVE
            fact.pending_reason = None
            if fact.actual_utc is None:
                fact.review_flags = PENDING_AMBIGUOUS_WALL_CLOCK
            fact.shift_rule = None
            fact.shift_open_utc = None
            fact.shift_close_utc = None
            fact.shift_close_rule = None
            FactResolution.create(
                fact=fact, kind='business_date',
                business_date=fact.business_date, note=note)

        if utc_offset is not None:
            if fact.local_wall is None:
                raise ValueError('The fact has no local wall clock to which a '
                                 'UTC offset can be applied.')
            offset_minutes = _parse_utc_offset(utc_offset)
            site_obj = _site_obj(fact.site)
            kind, candidates = classify_wall_clock(
                fact.local_wall, site_obj.tz_name)
            if kind == 'nonexistent':
                raise ValueError('The wall clock %r does not exist in %s.' %
                                 (fact.local_wall, site_obj.tz_name))
            if not _offset_matches(candidates, offset_minutes):
                raise ValueError(
                    'UTC offset %s does not describe the wall clock %r.' %
                    (_offset_text(offset_minutes), fact.local_wall))
            offset_tz = datetime.timezone(
                datetime.timedelta(minutes=offset_minutes))
            actual_utc = fact.local_wall.replace(
                tzinfo=offset_tz).astimezone(UTC)
            fact.utc_offset_minutes = offset_minutes
            fact.offset_origin = 'confirmed'
            fact.actual_utc = actual_utc
            fact.actual_precision = fact.source_precision
            if business_date is None:
                _set_rule_resolution(fact, site_obj, actual_utc)
            FactResolution.create(
                fact=fact, kind='utc_offset',
                utc_offset_minutes=offset_minutes, note=note)

        if quantity is not None:
            fact.quantity = int(quantity)
        fact.updated_at = _utcnow()
        fact.save()
        FactResolution.create(
            fact=fact, kind='reviewed',
            business_date=fact.business_date,
            utc_offset_minutes=fact.utc_offset_minutes, note=note)
        _audit('confirm_fact', site=fact.site, fact=fact, detail={
            'old_basis': old_basis,
            'old_business_date': old_date,
            'old_rule_id': old_rule_id,
            'old_actual_utc': old_actual,
            'old_utc_offset_minutes': old_offset,
            'new_basis': fact.business_date_basis,
            'new_business_date': fact.business_date,
            'new_actual_utc': fact.actual_utc,
            'new_utc_offset_minutes': fact.utc_offset_minutes,
        })
    return fact


def recompute_rule_driven(site=None, revision=None):
    """Recalculate only affected, complete, rule-derived facts.

    Facts whose basis is ``csv_business_date`` or
    ``confirmed_business_date`` are excluded.  Pending facts have no actual
    instant and are also excluded.  When ``revision`` is supplied, only the
    revision's site is scanned; a fact is changed only when its window,
    business date, or governing rule actually differs.
    """
    if revision is not None:
        site_obj = revision.site
    elif site is not None:
        site_obj = _site_obj(site)
    else:
        site_obj = None

    query = (TimeFact
             .select()
             .where((TimeFact.status == STATUS_ACTIVE) &
                    (TimeFact.business_date_basis == BASIS_RULE_BOUNDARY) &
                    (TimeFact.actual_utc.is_null(False)))
             .order_by(TimeFact.id))
    if site_obj is not None:
        query = query.where(TimeFact.site == site_obj)
    if revision is not None:
        # A revision opens its own business day, closes the preceding one, and
        # remains in force until a later revision supersedes it.  Restrict the
        # scan to instants from the preceding boundary onward; the per-fact
        # window comparison still decides what actually changed.
        tz = _zone(revision.tz_name)
        boundary = _boundary_instant(tz, revision.effective_from,
                                     revision.boundary_local)
        query = query.where(
            TimeFact.actual_utc >= boundary - datetime.timedelta(days=1))

    changes = []
    with database.atomic():
        for fact in query:
            resolved = resolve_instant(fact.site, fact.actual_utc)
            if resolved is None:
                continue
            new_date, new_rule, new_open, new_close, new_close_rule = resolved
            if (new_date == fact.business_date and
                    new_rule.id == fact.shift_rule_id and
                    new_close_rule.id == fact.shift_close_rule_id and
                    new_open == fact.shift_open_utc and
                    new_close == fact.shift_close_utc):
                continue

            changes.append({
                'fact_id': fact.id,
                'source_ref': fact.source_ref,
                'old_business_date': fact.business_date,
                'new_business_date': new_date,
                'old_rule_id': fact.shift_rule_id,
                'new_rule_id': new_rule.id,
                'old_close_rule_id': fact.shift_close_rule_id,
                'new_close_rule_id': new_close_rule.id,
                'old_shift_close_utc': fact.shift_close_utc,
                'new_shift_close_utc': new_close,
                'actual_utc': fact.actual_utc,
            })
            fact.business_date = new_date
            fact.shift_rule = new_rule
            fact.shift_open_utc = new_open
            fact.shift_close_utc = new_close
            fact.shift_close_rule = new_close_rule
            fact.actual_precision = fact.source_precision
            fact.updated_at = _utcnow()
            fact.save(only=[
                TimeFact.business_date, TimeFact.shift_rule,
                TimeFact.shift_open_utc, TimeFact.shift_close_utc,
                TimeFact.shift_close_rule, TimeFact.actual_precision,
                TimeFact.updated_at])
            _audit('recompute', site=fact.site, fact=fact, rule=new_rule,
                   detail=changes[-1])
    return changes


def _site_clause(site):
    if site is None:
        return None
    return TimeFact.site == _site_obj(site)


def _pick(row, *names):
    for name in names:
        if name in row and row[name] not in (None, ''):
            return row[name]
    return None


def actual_rows(site=None, business_date=None):
    """Return active facts that have an actual UTC instant."""
    clauses = [TimeFact.status == STATUS_ACTIVE,
               TimeFact.actual_utc.is_null(False)]
    site_clause = _site_clause(site)
    if site_clause is not None:
        clauses.append(site_clause)
    if business_date is not None:
        clauses.append(TimeFact.business_date == _as_date(business_date))
    return list(TimeFact
                .select()
                .where(*clauses)
                .order_by(TimeFact.actual_utc, TimeFact.id))


def summary(site=None, business_date=None):
    """Aggregate active facts by business date and basis."""
    clauses = [TimeFact.status == STATUS_ACTIVE,
               TimeFact.business_date.is_null(False)]
    site_clause = _site_clause(site)
    if site_clause is not None:
        clauses.append(site_clause)
    if business_date is not None:
        clauses.append(TimeFact.business_date == _as_date(business_date))

    query = (TimeFact
             .select(TimeFact.business_date,
                     TimeFact.business_date_basis,
                     fn.COUNT(TimeFact.id).alias('fact_count'),
                     fn.SUM(TimeFact.quantity).alias('quantity'))
             .where(*clauses)
             .group_by(TimeFact.business_date,
                       TimeFact.business_date_basis)
             .order_by(TimeFact.business_date,
                       TimeFact.business_date_basis))
    return list(query.dicts())


def legacy_report(site=None, business_date=None):
    """The day-precision report made from CSV-supplied business dates.

    When a site is supplied, CSV rows assigned to that site and rows with no
    site (the legacy CSV) are both included; the legacy file predates site
    attribution and must not disappear from its own report.
    """
    clauses = [TimeFact.source_kind == SOURCE_CSV,
               TimeFact.status == STATUS_ACTIVE,
               TimeFact.business_date.is_null(False),
               TimeFact.business_date_basis == BASIS_CSV_BUSINESS_DATE]
    if site is not None:
        site_obj = _site_obj(site)
        clauses.append((TimeFact.site == site_obj) |
                       TimeFact.site.is_null())
    if business_date is not None:
        clauses.append(TimeFact.business_date == _as_date(business_date))

    query = (TimeFact
             .select(TimeFact.business_date,
                     fn.COUNT(TimeFact.id).alias('fact_count'),
                     fn.SUM(TimeFact.quantity).alias('quantity'))
             .where(*clauses)
             .group_by(TimeFact.business_date)
             .order_by(TimeFact.business_date))
    return list(query.dicts())


def pending_items(site=None):
    clauses = [TimeFact.status == STATUS_PENDING]
    site_clause = _site_clause(site)
    if site_clause is not None:
        clauses.append(site_clause)
    return list(TimeFact.select().where(*clauses).order_by(TimeFact.id))


def _rule_evidence(rule):
    if rule is None:
        return None
    return {
        'id': rule.id,
        'version': rule.version,
        'effective_from': rule.effective_from,
        'boundary_local': rule.boundary_local,
        'tz_name': rule.tz_name,
        'note': rule.note,
    }


def basis_evidence(fact):
    """Return the preserved input, actual precision, and rule evidence."""
    if isinstance(fact, int):
        fact = TimeFact.get_by_id(fact)
    elif not isinstance(fact, TimeFact):
        raise TypeError('Expected a TimeFact or fact id.')

    resolutions = [{
        'kind': resolution.kind,
        'business_date': resolution.business_date,
        'utc_offset_minutes': resolution.utc_offset_minutes,
        'note': resolution.note,
        'created_at': resolution.created_at,
    } for resolution in (FactResolution
                         .select()
                         .where(FactResolution.fact == fact)
                         .order_by(FactResolution.id))]
    return {
        'fact_id': fact.id,
        'source_kind': fact.source_kind,
        'source_ref': fact.source_ref,
        'site': fact.site.code if fact.site else None,
        'quantity': fact.quantity,
        'raw_local': fact.raw_local,
        'local_date': fact.local_date,
        'local_time': fact.local_time,
        'local_wall': fact.local_wall,
        'source_precision': fact.source_precision,
        'actual_precision': fact.actual_precision,
        'utc_offset_minutes': fact.utc_offset_minutes,
        'utc_offset': _offset_text(fact.utc_offset_minutes),
        'offset_origin': fact.offset_origin,
        'actual_utc': fact.actual_utc,
        'business_date': fact.business_date,
        'business_date_basis': fact.business_date_basis,
        'rule': _rule_evidence(fact.shift_rule),
        'shift_open_utc': fact.shift_open_utc,
        'shift_close_utc': fact.shift_close_utc,
        'shift_close_rule': _rule_evidence(fact.shift_close_rule),
        'status': fact.status,
        'pending_reason': fact.pending_reason,
        'review_flags': fact.review_flags,
        'candidate_instants': _json_loads(fact.candidate_instants),
        'resolutions': resolutions,
        'created_at': fact.created_at,
        'updated_at': fact.updated_at,
    }


def audit_events(site=None):
    query = LedgerAudit.select().order_by(LedgerAudit.id)
    if site is not None:
        query = query.where(LedgerAudit.site == _site_obj(site))
    return list(query)
