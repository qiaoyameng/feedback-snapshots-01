from collections.abc import Iterator
from pathlib import Path

import pytest

from cloudevents.migration.gateway import MigrationGateway
from cloudevents.migration.legacy import LegacyEntryLedger
from cloudevents.migration.signing import IssuerKey, IssuerRegistry


@pytest.fixture
def issuer_key() -> IssuerKey:
    return IssuerKey.from_secret_text("test-authority", "key-1", "unit-test-secret")


@pytest.fixture
def registry(issuer_key: IssuerKey) -> IssuerRegistry:
    return IssuerRegistry([issuer_key])


@pytest.fixture
def gateway(tmp_path: Path, registry: IssuerRegistry) -> Iterator[MigrationGateway]:
    gateway = MigrationGateway(
        str(tmp_path / "gateway.sqlite3"),
        legacy=LegacyEntryLedger(str(tmp_path / "legacy.sqlite3")),
        registry=registry,
    )
    yield gateway
    gateway.close()
