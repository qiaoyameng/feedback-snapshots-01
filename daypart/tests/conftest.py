import pytest

from daypart import Pipeline, Publisher, RowStore


@pytest.fixture
def env(tmp_path):
    samples = RowStore(str(tmp_path / "samples.mp"))
    anchors = RowStore(str(tmp_path / "anchors.mp"))
    publisher = Publisher(str(tmp_path / "out"), signing_key=b"test-key")
    pipe = Pipeline(samples, anchors, publisher, tick_ms=1000)
    return pipe, samples, anchors, publisher


def rows_of(publisher, day):
    return publisher.read_day(day)["rows"]
