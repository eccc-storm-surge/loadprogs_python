"""
filter .dat save it to .dat2 
    *.dat? are the files output from loadprogs
"""

from pathlib import Path
import argparse
import csv
from fnmatch import fnmatch
import pandas as pd
import numpy as np


from scipy.signal import butter, filtfilt

from loadprogs.util.match_io import (
    read_dat, 
    col_index_to_name_map, 
    COLNAME_STID,
    COLNAME_TIME,
    COLNAME_VALID_HOUR
    )

from loadprogs.util import constants
from typing import cast


def btw_filter(p1: Path, p_res: Path, data_freq=pd.Timedelta(hours=1)):
    idx_cols = [col_index_to_name_map[i] for i in range(5)]

    df1 = read_dat(p1).set_index(idx_cols)
    data_cols = list(df1.columns)
    
    data_freq = pd.tseries.frequencies.to_offset(data_freq)

    filtered: list[pd.DataFrame] = []

    for key, group in df1.groupby(level=COLNAME_STID, sort=False):
        rows = group.reset_index().sort_values(COLNAME_TIME)
        station_id = cast(str, key)

        if rows[COLNAME_TIME].duplicated().any():
            raise ValueError(f"Duplicate timestamps for station {station_id}")

        hourly = rows.set_index(COLNAME_TIME)[data_cols].asfreq(freq=data_freq)

        for col in data_cols:
            values = hourly[col].to_numpy(dtype=float, copy=True)
            missing = np.isnan(values)

            if missing.all():
                raise ValueError(f"{col} has no values for station {station_id}")

            values[missing] = np.nanmean(values)
            
            fcoefs = butter(3, 2.0 / (24 * 15), btype='high')
            assert fcoefs is not None, "Butterworth filter coefficients are None"
            assert len(fcoefs) == 2, "Butterworth filter coefficients should be a tuple of (b, a)"

            bh, ah = fcoefs
            hourly[col] = filtfilt(bh, ah, values)

            
        result: pd.DataFrame = hourly.rename_axis(COLNAME_TIME).reset_index()
        result[COLNAME_STID] = station_id
        result["latitude"] = rows["latitude"].iloc[0]
        result["longitude"] = rows["longitude"].iloc[0]

        # Rebuild valid_hour for the inserted hourly rows. (assuming valid hour is constant for the station, 0 for hindcast)
        result[COLNAME_VALID_HOUR] = rows[COLNAME_VALID_HOUR].iloc[0]
        filtered.append(result.set_index(idx_cols)[data_cols])

    if len(filtered) == 0:
        raise ValueError("No data was processed. Check input file and filtering conditions.")
    
    df_res = pd.concat(filtered, axis=0).reset_index()

    df_res.to_csv(p_res,
            mode="w", 
            float_format="%.7f",
            date_format=constants.OUT_TIME_FORMAT,
            na_rep=str(np.nan),
            index=False, header=False, 
            quoting=csv.QUOTE_NONE)


def main(search_pattern="merged*.dat"):
    """
    btw_filter(dir1) -> dir3

    cmd dir1 dir2
    """
    parser = argparse.ArgumentParser(description="Filter merged loadprogs files.")
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help="Skip input filenames matching this pattern; may be repeated.")
    args = parser.parse_args()

    out_dir = args.output_dir
    out_dir.mkdir(exist_ok=True, parents=True)

    inp_dir = args.input_dir
    for inp in inp_dir.glob(search_pattern):
        if any(fnmatch(inp.name, pattern) for pattern in args.exclude):
            continue
        out = out_dir / inp.name

        if out.exists():
            print(f"{out} already exists, skipping ... ")
            continue
        
        btw_filter(
            inp, out
        )
        

if __name__ == "__main__":
    main()
