"""The tests stay away from the home and the keys of whoever runs them. The guide asks for them beside a running home."""

import os
import re
from pathlib import Path

import pytest

from anima import config
from anima.channels import telegram

KEYS = re.compile(r"_(API_KEY|TOKEN|PASSWORD|URL)(_\d)?$")


@pytest.fixture(autouse=True)
def nobody_at_home(monkeypatch, tmp_path_factory):
    for name in filter(KEYS.search, list(os.environ)):
        monkeypatch.delenv(name)
    monkeypatch.setenv("ANIMA_HOME", str(tmp_path_factory.getbasetemp() / "nobodys-home"))
    monkeypatch.setattr(telegram, "REST_WITHIN", 0.0)  # nobody sends an album, except where it is tested
    read, theirs = config._read_dotenv, Path(config.__file__).resolve().parent.parent / ".env"
    monkeypatch.setattr(config, "_read_dotenv", lambda path: {} if path == theirs else read(path))
