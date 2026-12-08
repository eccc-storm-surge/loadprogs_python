from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from loadprogs.data.mod import get_mod_timeseries_point_cdf


@pytest.mark.parametrize("station_as_coordinate", [False, True])
def test_point_cdf_selects_model_variable_and_station_metadata(tmp_path, station_as_coordinate):
    times = pd.date_range("2018-01-01", periods=3, freq="h")
    ds = xr.Dataset(
        {
            "waterlevel": (("time", "node"), [[1.0], [2.0], [3.0]]),
            "tide": (("time", "node"), np.full((3, 1), np.nan)),
            "station_id": ("node", ["station-a"]),
            "valid_hour": ("time", [0, 1, 2]),
            "unrelated": ("other", [1, 2]),
        },
        coords={"time": times, "node_lat": ("node", [np.nan])},
    )
    if station_as_coordinate:
        ds = ds.set_coords("station_id")
    ds.to_netcdf(tmp_path / "input.nc")
    cfg = SimpleNamespace(mod_dir=tmp_path, mod_nomvar="waterlevel",
                          beg_time_mod=times[0], end_time_mod=times[-1])

    df = get_mod_timeseries_point_cdf(cfg)

    assert len(df) == 2
    assert df["station_id"].tolist() == ["station-a", "station-a"]
    assert df["mod_"].tolist() == [1.0, 2.0]
    assert df["valid_hour"].tolist() == [0, 1]
    assert not {"tide", "unrelated", "other", "node_lat"} & set(df.columns)
    assert len(df.dropna()) == 2
