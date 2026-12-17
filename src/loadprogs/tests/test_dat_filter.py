import importlib
from pathlib import Path
import sys

import pytest


@pytest.mark.parametrize("exclude, expected", [
    ([], ["merged_CFSv2.dat", "merged_ECCC.dat", "merged_IHCantabria.dat"]),
    (["--exclude", "*CFSv2*", "--exclude", "*IHCantabria*"], ["merged_ECCC.dat"]),
])
def test_filter_input_selection(tmp_path, monkeypatch, exclude, expected):
    tools_dir = Path(__file__).resolve().parents[1] / "tools"
    monkeypatch.syspath_prepend(str(tools_dir))
    dat_filter = importlib.import_module("dat_filter")
    source = tmp_path / "source"
    source.mkdir()
    for name in ["merged_CFSv2.dat", "merged_ECCC.dat", "merged_IHCantabria.dat"]:
        (source / name).touch()
    output = tmp_path / "output"
    processed = []
    monkeypatch.setattr(dat_filter, "btw_filter", lambda inp, out: processed.append(inp.name))
    monkeypatch.setattr(sys, "argv", ["dat_filter.py", str(source), str(output), *exclude])

    dat_filter.main()

    assert sorted(processed) == expected
