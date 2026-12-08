from pathlib import Path
from ..data import obs

import matplotlib.pyplot as plt
import pandas as pd
import pytest

from loadprogs.util.configs import parse_config_settings


@pytest.mark.parametrize(
    "option, expected, pool_name",
    [("", None, "ThreadPoolExecutor"),
     ("read_n_processes=2\n", 2, "ProcessPoolExecutor")],
)
def test_txt_obs_reader_config_and_loader(tmp_path, monkeypatch, option, expected, pool_name):
    config_file = tmp_path / "loadprogs.cfg"
    config_file.write_text(
        f"""[mod]
datestart_mod=2016010100
dateend_mod=2016010200
mod_dir={tmp_path}
b2b_max_lead_hour=1
run_freq_hours=1
[obs]
datestart_obs=2016010100
dateend_obs=2016010200
station_info={tmp_path / 'stations.obs'}
obs_dir={tmp_path}
{option}
[misc]
"""
    )
    (tmp_path / "Xstation.dat").write_text("2016 1 1 0 0 1.5\n2016 1 3 0 0 2.5\n")
    (tmp_path / "Xother.dat").write_text("2016 1 2 0 0 3.5\n")
    config = parse_config_settings(config_file)
    assert config.obs_read_n_processes == expected

    workers = []
    executor = getattr(obs, pool_name)

    def capture_executor(*args, **kwargs):
        workers.append(kwargs.get("max_workers"))
        return executor(*args, **kwargs)

    monkeypatch.setattr(obs, pool_name, capture_executor)
    data = obs.load_station_data_from_txt_dir({"station": {}, "other": {}}, config)
    assert workers == [expected]
    assert data["station"]["twl"].tolist() == [1.5]
    assert data["other"]["twl"].tolist() == [3.5]
    if pool_name == "ProcessPoolExecutor":
        config.beg_time_obs = None
        with pytest.raises(TypeError):
            obs.load_station_data_from_txt_dir({"station": {}}, config)


@pytest.mark.parametrize("option", ["read_n_processes=0", "read_n_processes=-1",
                                   "read_n_processes=abc"])
def test_txt_obs_reader_rejects_invalid_options(tmp_path, option):
    config_file = tmp_path / "loadprogs.cfg"
    config_file.write_text(
        f"""[mod]
datestart_mod=2016010100
dateend_mod=2016010200
mod_dir={tmp_path}
b2b_max_lead_hour=1
run_freq_hours=1
[obs]
{option}
[misc]
"""
    )
    with pytest.raises(ValueError):
        parse_config_settings(config_file)


def test_get_tides_and_filter_hourly(test_do_filtering):

    st_id = "8410140"
    data_dir = "/home/olh001/data/eccc-ppp3/sse_obs/merged/2019_on_20200106"

    data_file = Path(data_dir) / f"X{st_id}.dat"

    s = obs.Station(data_file=data_file, station_info={"name": "Eastport ME", "id": st_id, "lat": 44.763676, "lon": 292.961487},
                    do_filtering=test_do_filtering)

    print(s.data)

    s.get_detided_series(do_filtering=test_do_filtering)

    df = pd.DataFrame.from_dict({"time": s.data.index, "twl": s.data["twl"].values})

    print(df.head())

    tides, to_filter, _ = obs.get_tides_and_filter_hourly(df)
    other = s.data["twl-mean"] - tides - to_filter

    desc = (s.data["detided"] - other).describe()
    print(desc)

    s.data["detided"].plot(color="r")
    # other.plot(color="b")

    plt.show()


if __name__ == '__main__':
    test_get_tides_and_filter_hourly(False)
