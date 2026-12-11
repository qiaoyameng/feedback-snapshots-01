"""Device-library source migration saga.

Old schema records a device model's source as a single free-text note
(``Device.source_note``) plus persisted receipt slips (``Receipt.slip_no``).
The new schema registers supplier signatures (``Supplier``) and explicit
source records (``SourceRecord``).  Two suppliers share the name 「东站」
with supplier numbers 12 and 37, so an unsigned note must stay unassigned
instead of being guessed into either one.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from tests.utils.purge import purge_app_modules
from tortoise.context import TortoiseContext
from tortoise.migrations.executor import MigrationExecutor, MigrationTarget
from tortoise.migrations.graph import MigrationKey

APP_LABEL = "devices"
SUPPLIER_NAME = "东站"
SUPPLIER_NO_LATE = 12
SUPPLIER_NO_SIGNED = 37

MIGRATION_0001 = """
from tortoise import fields
from tortoise import migrations
from tortoise.migrations import operations as ops


class Migration(migrations.Migration):
    dependencies = []

    operations = [
        ops.CreateModel(
            name="Device",
            fields=[
                ("id", fields.IntField(pk=True)),
                ("model", fields.CharField(max_length=100)),
                ("source_note", fields.CharField(max_length=200, null=True)),
            ],
        ),
        ops.CreateModel(
            name="Receipt",
            fields=[
                ("id", fields.IntField(pk=True)),
                (
                    "device",
                    fields.ForeignKeyField(
                        "devices.Device",
                        related_name="receipts",
                        on_delete=fields.OnDelete.CASCADE,
                    ),
                ),
                ("slip_no", fields.IntField()),
            ],
        ),
    ]
"""

MIGRATION_0002 = """
from tortoise import fields
from tortoise import migrations
from tortoise.migrations import operations as ops

SHOULD_FAIL = True
ATTEMPTS = []


async def register_sources(apps, schema_editor):
    ATTEMPTS.append("forward")
    Device = apps.get_model("devices.Device")
    Receipt = apps.get_model("devices.Receipt")
    Supplier = apps.get_model("devices.Supplier")
    SourceRecord = apps.get_model("devices.SourceRecord")

    suppliers = {}
    for supplier_no in (12, 37):
        supplier, _ = await Supplier.get_or_create(
            supplier_no=supplier_no,
            defaults={"name": "东站", "signature": "signed-%d" % supplier_no},
        )
        suppliers[supplier_no] = supplier

    devices = {device.id: device async for device in Device.all()}
    async for receipt in Receipt.all():
        device = devices[receipt.device_id]
        supplier = suppliers.get(receipt.slip_no)
        await SourceRecord.get_or_create(
            device_id=device.id,
            supplier_id=supplier.id if supplier is not None else None,
            defaults={"note": device.source_note, "needs_review": supplier is None},
        )

    async for device in Device.all():
        if not device.source_note:
            continue
        if await SourceRecord.filter(device_id=device.id).exists():
            continue
        # Same-name note without a signature: keep it pending, never guess
        # which of the two 「东站」 suppliers it belongs to.
        await SourceRecord.create(
            device_id=device.id,
            supplier_id=None,
            note=device.source_note,
            needs_review=True,
        )

    global SHOULD_FAIL
    if SHOULD_FAIL:
        SHOULD_FAIL = False
        raise RuntimeError("simulated publish failure")


async def unregister_sources(apps, schema_editor):
    ATTEMPTS.append("reverse")
    SourceRecord = apps.get_model("devices.SourceRecord")
    Supplier = apps.get_model("devices.Supplier")
    await SourceRecord.all().delete()
    await Supplier.all().delete()


class Migration(migrations.Migration):
    dependencies = [("devices", "0001_initial")]

    operations = [
        ops.CreateModel(
            name="Supplier",
            fields=[
                ("id", fields.IntField(pk=True)),
                ("name", fields.CharField(max_length=100)),
                ("supplier_no", fields.IntField(unique=True)),
                ("signature", fields.CharField(max_length=100, null=True)),
            ],
        ),
        ops.CreateModel(
            name="SourceRecord",
            fields=[
                ("id", fields.IntField(pk=True)),
                (
                    "device",
                    fields.ForeignKeyField(
                        "devices.Device",
                        related_name="source_records",
                        on_delete=fields.OnDelete.CASCADE,
                    ),
                ),
                (
                    "supplier",
                    fields.ForeignKeyField(
                        "devices.Supplier",
                        related_name="source_records",
                        null=True,
                        on_delete=fields.OnDelete.SET_NULL,
                    ),
                ),
                ("note", fields.CharField(max_length=200, null=True)),
                ("needs_review", fields.BooleanField(default=False)),
            ],
        ),
        ops.RunPython(code=register_sources, reverse_code=unregister_sources),
    ]
"""


def _write_project(tmp_path: Path) -> str:
    purge_app_modules(APP_LABEL)
    package_dir = tmp_path / APP_LABEL
    migrations_dir = package_dir / "migrations"
    migrations_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (migrations_dir / "__init__.py").write_text("", encoding="utf-8")
    (migrations_dir / "0001_initial.py").write_text(MIGRATION_0001, encoding="utf-8")
    (migrations_dir / "0002_source_records.py").write_text(MIGRATION_0002, encoding="utf-8")
    return f"{APP_LABEL}.migrations"


def _db_config(tmp_path: Path) -> dict:
    return {
        "default": {
            "engine": "tortoise.backends.sqlite",
            "credentials": {"file_path": str(tmp_path / "devices.sqlite3")},
        }
    }


def _make_executor(ctx: TortoiseContext, module_path: str) -> MigrationExecutor:
    connection = ctx.connections.get("default")
    apps_config = {
        APP_LABEL: {
            "models": [],
            "default_connection": "default",
            "migrations": module_path,
        }
    }
    return MigrationExecutor(connection, apps_config)


async def _projected_apps(executor: MigrationExecutor, *migration_names: str):
    await executor.loader.build_graph()
    keys = {MigrationKey(APP_LABEL, name) for name in migration_names}
    state = await executor._project_state(keys)
    return state.apps


async def _table_names(connection) -> set[str]:
    rows = await connection.execute_query_dict(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    return {row["name"] for row in rows}


def _import_data_migration():
    return importlib.import_module(f"{APP_LABEL}.migrations.0002_source_records")


@pytest.mark.asyncio
async def test_failed_attempt_rolls_back_and_retry_captures_late_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_project(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    async with TortoiseContext() as ctx:
        ctx.connections._init_config(_db_config(tmp_path))
        executor = _make_executor(ctx, module_path)
        connection = ctx.connections.get("default")

        # 旧版上线：设备主体加一格来源备注，签收单持久保存编号。
        await executor.migrate([MigrationTarget(APP_LABEL, "0001_initial")])
        old_apps = await _projected_apps(executor, "0001_initial")
        Device = old_apps.get_model("devices.Device")
        Receipt = old_apps.get_model("devices.Receipt")

        device_pending = await Device.create(model="PUMP-A", source_note=SUPPLIER_NAME)
        device_signed = await Device.create(model="PUMP-B", source_note=SUPPLIER_NAME)
        await Receipt.create(device=device_signed, slip_no=SUPPLIER_NO_SIGNED)

        # 第一次发布失败：新关联尚未发布即回退。
        with pytest.raises(RuntimeError, match="simulated publish failure"):
            await executor.migrate()

        # 不能发布只有设备主体、缺来源关联的中间状态：
        # 新表不存在、迁移未登记、旧写入端照常工作。
        assert await _table_names(connection) == {
            "device",
            "receipt",
            "tortoise_migrations",
        }
        applied = await executor.recorder.applied_migrations()
        assert applied == [MigrationKey(APP_LABEL, "0001_initial")]
        await Receipt.create(device=device_signed, slip_no=SUPPLIER_NO_LATE)

        # 下一次成功接续。
        await executor.migrate()
        applied = await executor.recorder.applied_migrations()
        assert set(applied) == {
            MigrationKey(APP_LABEL, "0001_initial"),
            MigrationKey(APP_LABEL, "0002_source_records"),
        }
        assert _import_data_migration().ATTEMPTS == ["forward", "forward"]

        new_apps = await _projected_apps(executor, "0001_initial", "0002_source_records")
        Supplier = new_apps.get_model("devices.Supplier")
        SourceRecord = new_apps.get_model("devices.SourceRecord")

        # 两家厂同名「东站」，供方编号 12 和 37，各自带签名。
        suppliers = {s.supplier_no: s async for s in Supplier.all()}
        assert set(suppliers) == {SUPPLIER_NO_LATE, SUPPLIER_NO_SIGNED}
        assert suppliers[SUPPLIER_NO_LATE].name == SUPPLIER_NAME
        assert suppliers[SUPPLIER_NO_SIGNED].name == SUPPLIER_NAME
        assert suppliers[SUPPLIER_NO_LATE].signature == "signed-12"
        assert suppliers[SUPPLIER_NO_SIGNED].signature == "signed-37"

        # 两份有效来源都要保住：编号 12 和 37 各一份。
        records = await SourceRecord.all().order_by("id")
        by_device: dict[int, list] = {}
        for record in records:
            by_device.setdefault(record.device_id, []).append(record)
        signed_records = by_device[device_signed.id]
        assert {r.supplier_id for r in signed_records} == {
            suppliers[SUPPLIER_NO_LATE].id,
            suppliers[SUPPLIER_NO_SIGNED].id,
        }
        assert all(not r.needs_review for r in signed_records)
        assert all(r.note == SUPPLIER_NAME for r in signed_records)

        # 未签名的同名项依旧待核，不能猜归一家。
        (pending_record,) = by_device[device_pending.id]
        assert pending_record.supplier_id is None
        assert pending_record.needs_review
        assert pending_record.note == SUPPLIER_NAME

        # 旧报表仍按当时的备注读：旧列原样保留，签收单完整。
        old_devices = {d.id: d async for d in Device.all()}
        assert old_devices[device_pending.id].source_note == SUPPLIER_NAME
        assert old_devices[device_signed.id].source_note == SUPPLIER_NAME
        slips = {r.slip_no async for r in Receipt.filter(device_id=device_signed.id)}
        assert slips == {SUPPLIER_NO_LATE, SUPPLIER_NO_SIGNED}

    # 两个读取格式都需要有可重开的成品：重开数据库后新旧两种读法都在。
    async with TortoiseContext() as ctx2:
        ctx2.connections._init_config(_db_config(tmp_path))
        connection2 = ctx2.connections.get("default")

        old_rows = await connection2.execute_query_dict(
            'SELECT "model", "source_note" FROM "device" ORDER BY "id"'
        )
        assert [row["source_note"] for row in old_rows] == [SUPPLIER_NAME, SUPPLIER_NAME]
        receipt_rows = await connection2.execute_query_dict(
            'SELECT "slip_no" FROM "receipt" ORDER BY "slip_no"'
        )
        assert [row["slip_no"] for row in receipt_rows] == [
            SUPPLIER_NO_LATE,
            SUPPLIER_NO_SIGNED,
        ]

        supplier_rows = await connection2.execute_query_dict(
            'SELECT "supplier_no", "name", "signature" FROM "supplier" ORDER BY "supplier_no"'
        )
        assert [row["supplier_no"] for row in supplier_rows] == [
            SUPPLIER_NO_LATE,
            SUPPLIER_NO_SIGNED,
        ]
        assert all(row["name"] == SUPPLIER_NAME for row in supplier_rows)
        record_rows = await connection2.execute_query_dict(
            'SELECT "supplier_id", "note", "needs_review" FROM "sourcerecord" ORDER BY "id"'
        )
        assert len(record_rows) == 3
        pending_rows = [row for row in record_rows if row["supplier_id"] is None]
        assert len(pending_rows) == 1
        assert pending_rows[0]["needs_review"] == 1
        assert pending_rows[0]["note"] == SUPPLIER_NAME


@pytest.mark.asyncio
async def test_unapply_restores_old_format_and_reapply_stays_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_project(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    async with TortoiseContext() as ctx:
        ctx.connections._init_config(_db_config(tmp_path))
        executor = _make_executor(ctx, module_path)
        connection = ctx.connections.get("default")

        await executor.migrate([MigrationTarget(APP_LABEL, "0001_initial")])
        data_migration = _import_data_migration()
        data_migration.SHOULD_FAIL = False

        old_apps = await _projected_apps(executor, "0001_initial")
        Device = old_apps.get_model("devices.Device")
        Receipt = old_apps.get_model("devices.Receipt")
        device_pending = await Device.create(model="PUMP-A", source_note=SUPPLIER_NAME)
        device_signed = await Device.create(model="PUMP-B", source_note=SUPPLIER_NAME)
        await Receipt.create(device=device_signed, slip_no=SUPPLIER_NO_SIGNED)

        # 新版发布成功。
        await executor.migrate()
        assert await _table_names(connection) == {
            "device",
            "receipt",
            "supplier",
            "sourcerecord",
            "tortoise_migrations",
        }

        # 回退到旧版：新关联撤下，旧写入端照常工作。
        await executor.migrate([MigrationTarget(APP_LABEL, "0001_initial")])
        assert await _table_names(connection) == {
            "device",
            "receipt",
            "tortoise_migrations",
        }
        applied = await executor.recorder.applied_migrations()
        assert applied == [MigrationKey(APP_LABEL, "0001_initial")]
        assert data_migration.ATTEMPTS == ["forward", "reverse"]

        old_apps = await _projected_apps(executor, "0001_initial")
        OldDevice = old_apps.get_model("devices.Device")
        OldReceipt = old_apps.get_model("devices.Receipt")
        assert (await OldDevice.get(id=device_pending.id)).source_note == SUPPLIER_NAME
        await OldReceipt.create(device_id=device_signed.id, slip_no=SUPPLIER_NO_LATE)

        # 重新接续：完整的 12、37 两份都出现，同名未签名项依旧待核。
        await executor.migrate()
        assert data_migration.ATTEMPTS == ["forward", "reverse", "forward"]

        new_apps = await _projected_apps(executor, "0001_initial", "0002_source_records")
        Supplier = new_apps.get_model("devices.Supplier")
        SourceRecord = new_apps.get_model("devices.SourceRecord")

        suppliers = {s.supplier_no: s async for s in Supplier.all()}
        assert set(suppliers) == {SUPPLIER_NO_LATE, SUPPLIER_NO_SIGNED}

        records = await SourceRecord.all()
        assert len(records) == 3
        signed_records = [r for r in records if r.device_id == device_signed.id]
        assert {r.supplier_id for r in signed_records} == {
            suppliers[SUPPLIER_NO_LATE].id,
            suppliers[SUPPLIER_NO_SIGNED].id,
        }
        (pending_record,) = [r for r in records if r.device_id == device_pending.id]
        assert pending_record.supplier_id is None
        assert pending_record.needs_review
        assert pending_record.note == SUPPLIER_NAME
