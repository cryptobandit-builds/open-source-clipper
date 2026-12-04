import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper import config, pipeline  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path):
    original = config.settings
    pipeline.configure(config.Settings(output_dir=str(tmp_path / "clips"), work_dir=str(tmp_path / "work")))
    yield config.settings
    config.settings = original


def pytest_addoption(parser):
    parser.addoption("--run-whisper", action="store_true", default=False,
                     help="run the opt-in faster-whisper smoke test (downloads the tiny model)")
