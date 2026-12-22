from __future__ import annotations

from pathlib import Path

import pytest

from tilearc.config import ParkRepository, DirConfigSource

FIXTURES = Path(__file__).parent / "fixtures" / "parks"


@pytest.fixture(scope="session")
def repo() -> ParkRepository:
    return ParkRepository(DirConfigSource(FIXTURES))


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture(autouse=True)
def work_folder(tmp_path_factory, monkeypatch) -> Path:
    """Never the real one: that is where a person's unsaved downloads are."""
    folder = tmp_path_factory.mktemp("work")
    monkeypatch.setenv("TILEARC_WORK_FOLDER", str(folder))
    return folder
