import importlib
from pathlib import Path

import pandas as pd


def test_daily_max_prepares_ihcantabria(tmp_path, monkeypatch):
    tools_dir = Path(__file__).resolve().parents[1] / "tools"
    monkeypatch.syspath_prepend(str(tools_dir))
    daily_max = importlib.import_module("surgemip_prep_daily_max_mod_obs_matches")
    monkeypatch.chdir(tmp_path)

    def compute(inputs, outputs):
        source = inputs["IHCantabria_ERA5"]
        output = outputs["IHCantabria_ERA5"]
        assert source.name == output.name == "merged_IHCantabria_ERA5_2013-2018.dat"
        assert source.parent.name == "SURGEMIP_SURGE"
        assert output.parent.name == "SURGEMIP_SURGE_DAILYMAX"

        hourly = tmp_path / "hourly.dat"
        hourly.write_text(
            "0,station,1,2,201601010000,0.1,0.3\n"
            "0,station,1,2,201601010100,0.4,0.2\n"
            "0,station,1,2,201601020000,0.2,0.5\n"
        )
        daily_max.compute_daily_max_impl(hourly, output)
        return {"ECCC_GDSPS": pd.DataFrame()}

    monkeypatch.setattr(daily_max, "compute_daily_max", compute)
    monkeypatch.setattr(daily_max, "add_obs_to_mod_data", lambda *args, **kwargs: pd.DataFrame())
    daily_max.main()

    output = tmp_path / "data/loadprogs/SURGEMIP_SURGE_DAILYMAX/merged_IHCantabria_ERA5_2013-2018.dat"
    result = pd.read_csv(output, header=None, dtype={4: str})
    assert result[4].tolist() == ["201601010000", "201601020000"]
    assert result[5].tolist() == [0.4, 0.2]
    assert result[6].tolist() == [0.3, 0.5]
