from datetime import time
from pathlib import Path

import pytest

from steward.config import PROJECT_DIR
from steward.profile import ProfileError, load_profile

EXAMPLE = PROJECT_DIR / "profile.example.toml"
MINIMAL = '[owner]\nname = "Ann Example"\nshort_name = "Ann"\naddress = "ann@example.com"\n'
MORNING = '[[pim.morning]]\ngroup = "grp-x-pim"\ntenant = "t"\nhours = 1\nreason = "Daily work"\n'


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "profile.toml"
    path.write_text(text)
    return path


def test_profile_validation_and_leak_words(tmp_path: Path):
    example = load_profile(EXAMPLE)
    assert example.owner.short_name == "Ann" and example.mailbox is not None
    assert {"ann example", "ann.example@example.com", "c:aaaaaaa"} <= example.leak_words()
    assert "github.com" not in example.leak_words()

    minimal = load_profile(write(tmp_path, MINIMAL))
    assert minimal.mailbox is None and minimal.hours.start == time(8, 0)

    for bad in (
        "[owner\n",
        "unknown = 1\n" + MINIMAL,
        MINIMAL + 'time_zone = "Mars/Base"\n',
        MINIMAL + MORNING,
    ):
        with pytest.raises(ProfileError):
            load_profile(write(tmp_path, bad))

    with pytest.raises(ProfileError, match=r"copy profile\.example\.toml"):
        load_profile(tmp_path / "none.toml")
