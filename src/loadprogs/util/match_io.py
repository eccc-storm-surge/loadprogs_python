"""
Function for reading files containing matched
mod-obs files
"""
from datetime import datetime
from pathlib import Path
import pandas as pd
import pytz
from functools import wraps

from .constants import COLNAME_STID, COLNAME_TIME, COLNAME_VALID_HOUR

col_index_to_name_map = {
    0: COLNAME_VALID_HOUR,
    1: COLNAME_STID,
    2: "latitude",
    3: "longitude",
    4: COLNAME_TIME
}


def read_dat_augment(f):

    date_formats = [
        r"%Y%m%d%H",
        r"%Y%m%d%H%M",
        r"%Y%m%d%H%M%S"
    ]

    def wrapper(*args, **kwargs):
        for fmt in date_formats:
            try:
                kwargs.update(dict(
                    date_format=fmt
                ))
                return f(*args, **kwargs)
            except ValueError:
                print(f"{fmt=} did not work, trying another from the list")
    
    return wrapper

@read_dat_augment
def read_dat(fp: Path, date_format=r"%Y%m%d%H", tz=pytz.utc) -> pd.DataFrame:
    """

    Args:
        tz: time zone for the parsed dates
        fp: Path to the text file produced by loadprogs


    Notes:

    $ head surge_rdsps_pseudo-analysis_experimental.dat
      1   8443970 42.3600009 71.0500009 201612232200 -0.0857397 -0.1144047
      2   8443970 42.3600009 71.0500009 201612232300 -0.0982237 -0.1194047
      3   8443970 42.3600009 71.0500009 201612240000 -0.1089077 -0.1364047
      4   8443970 42.3600009 71.0500009 201612240100 -0.1184387 -0.1434047
      5   8443970 42.3600009 71.0500009 201612240200 -0.1278157 -0.1354047
      6   8443970 42.3600009 71.0500009 201612240300 -0.1375877 -0.1424047
      1   8418150 43.6600009 70.2500009 201612232200 -0.0437227 -0.1044837
      2   8418150 43.6600009 70.2500009 201612232300 -0.0562497 -0.1124837
      3   8418150 43.6600009 70.2500009 201612240000 -0.0686327 -0.1164837
      4   8418150 43.6600009 70.2500009 201612240100 -0.0808897 -0.1194837

    Explanation:
    col 0: validity hour since the start of the simulation
    col 1: station id
    col 2: latitude
    col 3: longitude
    col 4: date of validity of the record
    col 5: observed value
    col 6: modelled value
    [col 7: modelled value]
    [...]
    """

    converters = {
        4: lambda field: datetime.strptime(field, date_format).replace(tzinfo=tz),
        1: str
    }

    sep_list = [r"\s+", ","]
    # try using different separators
    ve_save = None
    for sep in sep_list:
        try:
            df = pd.read_csv(fp, 
                             sep=sep, 
                             header=None, 
                             converters=converters)
            
            if len(df.columns) == 1:
                raise ValueError("Should be more than 1 columns, try a different separator")
            
            ve_save = None
            break
        except ValueError as ve:
            ve_save = ve

    if ve_save is not None:
        raise ve_save
    
    
    return df.rename(col_index_to_name_map, axis=1, copy=False)
