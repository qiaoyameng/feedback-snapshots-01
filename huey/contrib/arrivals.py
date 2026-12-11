"""Business-hours arrival recovery on top of Huey.

The module models the small set of facts needed to recover from a consumer
outage without inventing work:

* a versioned weekly business-hours calendar per warehouse,
* receipts and arrival confirmations recorded against hourly slots,
* formal gaps for open slots that have no receipt or confirmation,
* gap assignments that enqueue exactly one Huey task per real gap.

Everything is keyed by ``(warehouse, slot)`` in Huey's key/value store, so the
hourly job and an outage recovery that happen to examine the same slot can only
create one assignment between them.  Recovery never writes receipts -- a slot
is only marked received when the actual work task runs -- so re-running a
recovery cannot add fake receipts to history.

Slots are naive ``datetime`` values at the top of an hour, interpreted in the
same local time as the ``Huey`` instance (``utc=False``).
"""
import datetime
import json
import re

from huey import crontab


_WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')

# Slot states, exposed in reports.
CLOSED = 'closed'
COVERED = 'covered'
GAP = 'gap'
ASSIGNED = 'assigned'
RESOLVED = 'resolved'


def _coerce_date(value):
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        return datetime.date.fromisoformat(value)
    raise TypeError('Expected a date, got %r' % (value,))


def _coerce_slot(value):
    if isinstance(value, str):
        value = datetime.datetime.fromisoformat(value)
    if not isinstance(value, datetime.datetime):
        raise TypeError('Expected a datetime, got %r' % (value,))
    return value.replace(minute=0, second=0, microsecond=0)


def _coerce_datetime(value):
    if isinstance(value, str):
        return datetime.datetime.fromisoformat(value)
    if not isinstance(value, datetime.datetime):
        raise TypeError('Expected a datetime, got %r' % (value,))
    return value


def _weekday(value):
    if isinstance(value, bool):
        raise ValueError('Invalid weekday: %r' % (value,))
    if isinstance(value, int):
        if 0 <= value <= 6:
            return value
        raise ValueError('Weekday must be in 0..6, got %r' % (value,))
    if isinstance(value, str):
        key = value.strip().lower()[:3]
        if key in _WEEKDAYS:
            return _WEEKDAYS.index(key)
    raise ValueError('Invalid weekday: %r' % (value,))


def _normalize_hours(hours):
    """Return ``{weekday: ((start_hour, end_hour), ...)}``.

    ``hours`` maps weekdays (0=Monday .. 6=Sunday, or names such as ``'wed'``)
    to one or more ``(start_hour, end_hour)`` windows.  A missing weekday is
    closed all day.  ``end_hour`` is exclusive and may be 24.
    """
    normalized = {}
    for day, windows in (hours or {}).items():
        weekday = _weekday(day)
        if windows is None:
            continue
        if (isinstance(windows, (tuple, list)) and len(windows) == 2 and
                all(isinstance(part, int) for part in windows)):
            windows = [windows]
        accum = []
        for window in windows:
            try:
                start, end = window
            except (TypeError, ValueError):
                raise ValueError('Invalid hours window: %r' % (window,))
            if not (isinstance(start, int) and isinstance(end, int)):
                raise ValueError('Hours must be integers: %r' % (window,))
            if not (0 <= start < end <= 24):
                raise ValueError('Expected 0 <= start < end <= 24: %r' %
                                 (window,))
            accum.append((start, end))
        if accum:
            normalized[weekday] = tuple(sorted(accum))
    return normalized


class CalendarVersion(object):
    """A weekly business-hours schedule effective from a given date.

    :param effective: first date on which this version applies.
    :param hours: mapping of weekday to ``(start_hour, end_hour)`` windows.
    :param label: optional auditable label, defaults to the effective date.
    """

    def __init__(self, effective, hours, label=None):
        self.effective = _coerce_date(effective)
        self.hours = _normalize_hours(hours)
        self.label = label or self.effective.isoformat()

    def windows(self, day):
        if isinstance(day, datetime.date):
            day = day.weekday()
        return self.hours.get(_weekday(day), ())

    def is_open(self, slot):
        slot = _coerce_slot(slot)
        return any(start <= slot.hour < end
                   for start, end in self.windows(slot.date()))

    def is_closed_all_day(self, day):
        return not self.windows(_coerce_date(day))

    def __repr__(self):
        return '<CalendarVersion %s effective=%s>' % (
            self.label, self.effective)


class BusinessCalendar(object):
    """A set of :class:`CalendarVersion` records, newest applicable wins.

    Versions are selected by the **date of the slot being examined**, not by
    "now".  A correction that is effective this week therefore cannot rewrite
    or backfill a previous week that was already published.
    """

    def __init__(self, versions=None):
        self._versions = []
        for version in versions or ():
            self.add_version(version.effective, version.hours,
                             label=version.label)

    def add_version(self, effective, hours, label=None):
        version = CalendarVersion(effective, hours, label=label)
        self._versions = [v for v in self._versions
                          if v.effective != version.effective]
        self._versions.append(version)
        self._versions.sort(key=lambda v: v.effective)
        return version

    @property
    def versions(self):
        return tuple(self._versions)

    def version_on(self, day):
        day = _coerce_date(day)
        applicable = [v for v in self._versions if v.effective <= day]
        return applicable[-1] if applicable else None

    def is_open(self, slot):
        slot = _coerce_slot(slot)
        version = self.version_on(slot.date())
        return version is not None and version.is_open(slot)

    def slots(self, start, end):
        """Yield open hourly slots in the half-open range ``[start, end)``."""
        return _open_slots(self, _coerce_datetime(start),
                           _coerce_datetime(end))


def _open_slots(calendar, start, end):
    if end <= start:
        return
    day = start.date()
    last = (end - datetime.timedelta(microseconds=1)).date()
    while day <= last:
        version = calendar.version_on(day)
        if version is not None:
            for start_hour, end_hour in version.windows(day):
                for hour in range(start_hour, end_hour):
                    slot = datetime.datetime.combine(
                        day, datetime.time(hour))
                    if start <= slot < end:
                        yield slot
        day += datetime.timedelta(days=1)


class ArrivalOperations(object):
    """Record receipts and recover gaps for one warehouse on a Huey queue.

    :param huey: the :class:`~huey.api.Huey` instance.
    :param str warehouse: warehouse identifier (used in keys and reports).
    :param BusinessCalendar calendar: the warehouse business-hours calendar.
    """

    def __init__(self, huey, warehouse, calendar, now=None):
        self.huey = huey
        self.warehouse = warehouse
        self.calendar = calendar
        self.now = now or datetime.datetime.now
        self._token = re.sub(r'[^A-Za-z0-9_]', '_', warehouse)

        @huey.task(name='fill_arrival_gap_%s' % self._token)
        def fill_arrival_gap(slot, gap_id):
            return self.complete_gap(slot, gap_id)

        self.fill_arrival_gap = fill_arrival_gap

    # -- Keys ------------------------------------------------------------

    def _base(self):
        return '%s.arrivals.%s' % (self.huey.name, self.warehouse)

    @staticmethod
    def _stamp(slot):
        return slot.strftime('%Y%m%d%H')

    def _record_key(self, kind, slot):
        return '%s.record.%s.%s' % (self._base(), kind, self._stamp(slot))

    def _gap_key(self, slot):
        return '%s.gap.%s' % (self._base(), self._stamp(slot))

    # -- Records ---------------------------------------------------------

    def _load(self, key):
        value = self.huey.get(key, peek=True)
        if isinstance(value, str):
            try:
                return json.loads(value)
            except ValueError:
                return None
        return value

    def _store_once(self, key, record):
        payload = json.dumps(record, sort_keys=True, default=str)
        if self.huey.put_if_empty(key, payload):
            return record, True
        return self._load(key), False

    def _existing(self, kind, slot):
        return self._load(self._record_key(kind, slot))

    def record_confirmation(self, slot, ref=None):
        """Record an arrival confirmation ("来件确认") for ``slot``."""
        slot = _coerce_slot(slot)
        record = {
            'warehouse': self.warehouse, 'slot': slot.isoformat(),
            'kind': 'confirmation', 'ref': ref,
            'recorded_at': self.now().isoformat()}
        return self._store_once(self._record_key('confirmation', slot),
                                record)

    def record_receipt(self, slot, ref=None):
        """Record a receipt ("回执") for ``slot``.  First receipt wins."""
        slot = _coerce_slot(slot)
        record = {
            'warehouse': self.warehouse, 'slot': slot.isoformat(),
            'kind': 'receipt', 'ref': ref,
            'recorded_at': self.now().isoformat()}
        return self._store_once(self._record_key('receipt', slot), record)

    def coverage(self, slot):
        """Return the confirmation or receipt covering ``slot``, if any."""
        slot = _coerce_slot(slot)
        for kind in ('confirmation', 'receipt'):
            record = self._existing(kind, slot)
            if record is not None:
                return record
        return None

    # -- Gap assignment --------------------------------------------------

    def assign_gap(self, slot, reason='missing-receipt', now=None):
        """Assign a gap to a fill task, at most once per slot.

        :returns: ``(gap_record, created)``.  When ``created`` is true a single
            Huey task has been enqueued for the gap.
        """
        slot = _coerce_slot(slot)
        key = self._gap_key(slot)

        existing = self._load(key)
        if existing is not None:
            return existing, False

        gap_id = '%s:%s' % (self.warehouse, self._stamp(slot))
        gap = {
            'gap_id': gap_id, 'warehouse': self.warehouse,
            'slot': slot.isoformat(), 'reason': reason,
            'status': 'assigned',
            'detected_at': (now or self.now()).isoformat()}

        stored, created = self._store_once(key, gap)
        if not created:
            return stored, False

        task = self.fill_arrival_gap.s(slot.isoformat(), gap_id)
        try:
            self.huey.enqueue(task)
        except Exception:
            # Do not leave a permanently "assigned" gap with no task behind.
            # Recovery or the next hourly check may retry the assignment.
            self.huey.delete(key)
            raise
        gap['task_id'] = task.id
        gap['status'] = 'enqueued'
        self.huey.put(key, json.dumps(gap, sort_keys=True, default=str))
        return gap, True

    def complete_gap(self, slot, gap_id):
        """Run the actual fill work for a gap and record its receipt.

        Called by the enqueued fill task, never by recovery -- that separation
        is what keeps repeated recoveries from manufacturing receipts.
        """
        slot = _coerce_slot(slot)
        gap_key = self._gap_key(slot)
        gap = self._load(gap_key)
        if gap is not None and gap.get('gap_id') != gap_id:
            raise ValueError('Gap %s does not match slot %s' % (gap_id, slot))

        receipt, created = self.record_receipt(
            slot, ref='fill:%s' % gap_id)
        if gap is not None:
            gap['status'] = 'resolved'
            gap['resolved_at'] = self.now().isoformat()
            gap['receipt_ref'] = receipt.get('ref')
            self.huey.put(gap_key,
                          json.dumps(gap, sort_keys=True, default=str))
        return {'warehouse': self.warehouse, 'slot': slot.isoformat(),
                'gap_id': gap_id, 'receipt': receipt,
                'receipt_created': created}

    # -- Reports ---------------------------------------------------------

    def _slot_entry(self, slot, version):
        receipt = self.coverage(slot)
        gap = self._load(self._gap_key(slot))
        if receipt is not None and gap is not None:
            # A resolved gap means the fill work supplied the receipt.  A
            # receipt arriving while the gap is still assigned covers the slot
            # but leaves the formal gap visible in the work log.
            state = (RESOLVED if gap.get('status') == 'resolved'
                     else COVERED)
        elif receipt is not None:
            state = COVERED
        elif gap is not None:
            state = ASSIGNED
        else:
            state = GAP
        return {
            'warehouse': self.warehouse, 'slot': slot, 'state': state,
            'receipt': receipt, 'gap': gap,
            'calendar_version': version.label,
            'calendar_effective': version.effective}

    def handover(self, start, end):
        """Audit a window without changing anything.

        Returns a dict with ``entries`` (one per open slot), ``gaps`` (slots
        still lacking coverage), ``receipts`` (confirmation/receipt records),
        ``formal_gaps`` (persisted gap assignments) and ``closures`` (days the
        calendar documents as closed, with the applicable version).
        """
        start = _coerce_datetime(start)
        end = _coerce_datetime(end)
        entries, gaps, receipts, formal_gaps, closures = [], [], [], [], []

        for slot in _open_slots(self.calendar, start, end):
            version = self.calendar.version_on(slot.date())
            entry = self._slot_entry(slot, version)
            entries.append(entry)
            if entry['receipt'] is not None:
                receipts.append(entry['receipt'])
            if entry['gap'] is not None:
                formal_gaps.append(entry['gap'])
            if entry['state'] in (GAP, ASSIGNED):
                gaps.append(entry)

        # Document closed days in the window.  Only days that fall entirely
        # outside the business calendar are closures; partial days simply have
        # no slot outside their windows.  A day whose applicable version has
        # not been published yet is reported as a closure with no version.
        if end > start:
            day = start.date()
            last = (end - datetime.timedelta(microseconds=1)).date()
            while day <= last:
                version = self.calendar.version_on(day)
                if version is None or version.is_closed_all_day(day):
                    closures.append({
                        'warehouse': self.warehouse, 'date': day,
                        'reason': 'closed' if version else 'no-calendar',
                        'calendar_version': (version.label
                                             if version else None),
                        'calendar_effective': (version.effective
                                               if version else None)})
                day += datetime.timedelta(days=1)

        return {'warehouse': self.warehouse, 'start': start, 'end': end,
                'entries': entries, 'gaps': gaps, 'receipts': receipts,
                'formal_gaps': formal_gaps, 'closures': closures}

    def work_log(self, start, end):
        """Return the per-slot work record used by handover reports."""
        return self.handover(start, end)['entries']

    # -- Recovery and hourly checks --------------------------------------

    def recover(self, start, end, now=None):
        """Formalize every uncovered open slot in ``[start, end)``.

        Each genuine gap is assigned at most one Huey fill task.  Existing
        receipts and confirmations are left untouched, and closed days are
        reported as documented closures rather than gaps.
        """
        report = self.handover(start, end)
        assigned = []
        for entry in report['gaps']:
            slot = entry['slot']
            if self.coverage(slot) is not None:
                entry['state'] = COVERED
                continue
            gap, created = self.assign_gap(
                slot, reason='missing-receipt', now=now)
            entry['gap'] = gap
            entry['state'] = ASSIGNED if gap else GAP
            if created:
                assigned.append(gap)
        report['assignments'] = assigned
        report['formal_gaps'] = [entry['gap'] for entry in report['entries']
                                 if entry['gap'] is not None]
        return report

    def hourly(self, slot=None):
        """The hourly arrival check for a single slot.

        With no ``slot``, the current hour from this object's clock is used.
        This is safe to run alongside :meth:`recover`: both paths share the
        per-slot assignment key, so the next hourly trigger cannot enqueue a
        second task for a gap recovery already assigned.
        """
        slot = _coerce_slot(slot or self.now())
        version = self.calendar.version_on(slot.date())

        if version is None or not version.is_open(slot):
            return {'warehouse': self.warehouse, 'slot': slot,
                    'state': CLOSED,
                    'calendar_version': (version.label
                                         if version else None),
                    'calendar_effective': (version.effective
                                           if version else None)}

        receipt = self.coverage(slot)
        if receipt is not None:
            return {'warehouse': self.warehouse, 'slot': slot,
                    'state': COVERED, 'receipt': receipt,
                    'calendar_version': version.label}

        gap, created = self.assign_gap(slot)
        return {'warehouse': self.warehouse, 'slot': slot,
                'state': ASSIGNED, 'gap': gap, 'assigned': created,
                'calendar_version': version.label}

    def hourly_task(self, name=None):
        """Register a Huey periodic task that runs :meth:`hourly` each hour.

        The task is registered against this object's ``Huey`` instance, so the
        consumer must import the module where ``ArrivalOperations`` is created.
        """
        name = name or 'arrival_check_%s' % self._token

        def check():
            return self.hourly()

        return self.huey.periodic_task(
            crontab(minute='0'), name=name)(check)
