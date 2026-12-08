#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from collections.abc import Iterator
from pathlib import Path

import pytest

from cloudevents.settlement.engine import SettlementEngine
from cloudevents.settlement.inbox import EventInbox

SECRET = b"unit-test-secret"


@pytest.fixture()
def paths(tmp_path: Path) -> dict[str, Path]:
    return {
        "db": tmp_path / "inbox.db",
        "archive": tmp_path / "archive",
    }


@pytest.fixture()
def inbox(paths: dict[str, Path]) -> Iterator[EventInbox]:
    with EventInbox(paths["db"]) as store:
        yield store


@pytest.fixture()
def engine(inbox: EventInbox, paths: dict[str, Path]) -> SettlementEngine:
    return SettlementEngine(inbox, paths["archive"], SECRET)
