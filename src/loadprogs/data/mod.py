from datetime import timedelta, timezone
from pathlib import Path
from typing import Tuple
import pandas as pd
import pytz
from joblib import Parallel, delayed
from pykdtree.kdtree import KDTree
from rpnpy.librmn.interp import EzscintError
from . import obs
from typing import List, Dict

from rpnpy.librmn import all as rmn
from rpnpy.rpndate import RPNDate

from .obs import Station
from .obs import read_station_metadata

from ..util import lat_lon, constants

rmn.fstopt(rmn.FSTOP_MSGLVL, rmn.FSTOPI_MSG_FATAL)

import logging
import numpy as np

import fstpy
import dask
from dask import array

from multiprocessing import log_to_stderr
import joblib
import xarray
import warnings

logging.basicConfig()
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


FILE_TYPE_FST = 1
FILE_TYPE_CDF = 2
FILE_TYPE_UNKNOWN = 0

__mod_input_file_type = None


def get_file_type(p: Path):
    """
    Determine the type of model data files, i.e. cdf or fst,
    assume that it does not change within an experiment (for performance)
    Args:
        p: path to the file to be tested

    Returns:

    """

    global __mod_input_file_type

    if __mod_input_file_type is not None:
        return __mod_input_file_type

    type_id = rmn.wkoffit(str(p))
    if "STANDARD" in rmn.WKOFFIT_TYPE_LIST_INV[type_id]:
        __mod_input_file_type = FILE_TYPE_FST
    else:
        __mod_input_file_type = FILE_TYPE_CDF

    return __mod_input_file_type


def get_member_id_from_file_path(fpath: Path):
    return fpath.name.split("_")[-1]


def get_mod_col_name(member_id=""):
    return f"mod_{member_id}"


def map_stations_to_grid_indices(stations: List[obs.Station], stations_info_file: Path, transpose_indices=False):
    """
    :param stations:
    :param stations_info_file: Path to the file that contains correspondence between station ids and the (I, J) coordinates
            of the corresponding grid cells, (I, J) indices are assumed to be 1-based as in Fortran or MATLAB.
    :return: dict relating station_id to the corresponding grid indices, 0-based as in Python and C in the returned dictionaries
    """

    df = read_station_metadata(stations_info_file)

    df = df.set_index("NO")

    obs_mod_map = {}
    for s in stations:
        i = df.loc[s.station_id, "DATA.I"] # type: ignore
        j = df.loc[s.station_id, "DATA.J"] # type: ignore

        obs_mod_map[s.station_id] = (i - 1, j - 1)
        if transpose_indices:
            obs_mod_map[s.station_id] = (j - 1, i - 1)

    return obs_mod_map


def get_analysis_period_b2b_mean(stations, mod_data_path: Path,
                                 station_id_to_grid_indices,
                                 mod_nomvar="ETAS",
                                 start_time=None, end_time=None,
                                 member_ids=("",), b2b_nhours=12):
    assert None not in [start_time, end_time], "You should specify the first and the last experiment dates"

    data_dict = {"station_id": [], "value": [], "time": [], "valid_hour": [], "member_id": []}

    dt_run_freq = timedelta(hours=b2b_nhours)
    n_exp = (end_time - start_time).total_seconds() // dt_run_freq.total_seconds() + 1
    n_exp = int(n_exp)

    logger.debug(f"n_exp={n_exp}; type(n_exp)={type(n_exp)}")

    exp_t_list = [start_time + i * dt_run_freq for i in range(n_exp)]

    for member_id in member_ids:
        for exp_t in exp_t_list:
            data_file = mod_data_path / f"{exp_t:%Y%m%d%H}_{member_id}"

            # get all data from a file in memory
            funit = rmn.fstopenall(str(data_file))

            keys = rmn.fstinl(funit, typvar="P@", nomvar=mod_nomvar)
            record_metas = [rmn.fstprm(k) for k in keys]
            vh_list = [int(rec["deet"] * rec["npas"] / 3600.) for rec in record_metas]

            # filter the keys by date first, if required
            keys = [k for k, vh in zip(keys, vh_list) if 0 < vh <= b2b_nhours]
            record_metas = [meta for meta, vh in zip(record_metas, vh_list) if vh <= b2b_nhours]

            dates = [RPNDate(meta["datev"]).toDateTime() for meta in record_metas]

            records = [rmn.fstluk(k) for k in keys]

            for s in stations:
                i, j = station_id_to_grid_indices[s.station_id]
                data_dict["value"].extend([rec["d"][i, j] for rec in records])
                data_dict["station_id"].extend([s.station_id] * len(records))

                data_dict["time"].extend(dates)
                data_dict["valid_hour"].extend([int(rec["deet"] * rec["npas"] / 3600.0) for rec in records])
                data_dict["member_id"].extend([member_id] * len(dates))

            rmn.fstcloseall(funit)

    for i, d in enumerate(data_dict["time"]):
        assert d != 0, f"time[{i}]={d}"

    # logger.debug(list(data_dict.keys()))

    # check that the lists have the same length
    data_leng = {cn: len(cd) for cn, cd in data_dict.items()}
    logger.debug(f"data_leng: {data_leng}")

    df = pd.DataFrame.from_dict(data_dict)

    df_list = []
    for member_id, group in df.groupby("member_id"):
        group = group.set_index(["time", "valid_hour", "station_id"])

        group.rename({"value": f"mod_{member_id}"}, axis=1, inplace=True)
        group.drop("member_id", axis=1, inplace=True)

        logger.debug(len(group))

        df_list.append(group)

    df = pd.concat(df_list, axis=1).reindex(df_list[0].index)

    logger.debug(df.head())
    logger.debug("column names")

    df.reset_index(inplace=True)

    for c in df:
        logger.debug(c)

    # sorting, useful for debugging
    df.sort_values(["time", "valid_hour"], inplace=True)
    df.set_index("time", inplace=True)

    df = df.mean(axis=0)
    logger.debug("model points (analysis period mean)")
    logger.debug(df)

    return df


def prepare_mod_sql_data(mod_data, mod_members, stn):
    df = mod_data.copy()
    df = df.assign(lat=stn.latitude, lon=stn.longitude)
    df = df.rename(columns={f"{stn.station_id}_obs": "obs"}) \
        .reindex(columns=["valid_hour", "station_id", "lat", "lon", "time", "obs", *mod_members]) \
        .sort_values(by="time")

    return df


def get_mod_timeseries_cfg(cfg, station_id_to_grid_indices, allow_missing=False,
                           member_ids=("",)):
    """
    wrapper for get_mod_timeseries, easier to call
    Args:
        allow_missing:
        member_ids:
        cfg:
        station_id_to_grid_indices:

    Returns:

    """

    logger.info(f"{cfg.mod_datatype = }")

    if cfg.mod_datatype == "point_txt":
        # point data in a single text file
        return get_mod_timeseries_point_txt(cfg, member_ids=member_ids)
    elif cfg.mod_datatype == "point_cdf":
        # point data in a single cdf file
        return get_mod_timeseries_point_cdf(cfg, member_ids=member_ids)
    

    # fields from netcdf and standard files
    return get_mod_timeseries_field(
        cfg.mod_dir, station_id_to_grid_indices=station_id_to_grid_indices,
        allow_missing=allow_missing,
        member_ids=member_ids,
        mod_nomvar=cfg.mod_nomvar,
        mod_typvar=cfg.mod_typvar,
        mod_ip1=cfg.mod_ip1,
        start_time=cfg.beg_time_mod,
        end_time=cfg.end_time_mod,
        run_freq_hours=cfg.run_freq_hours,
        dt_texp_from_tbeg=cfg.dt_texp_from_tbeg, debug=cfg.debug,
        nprocs=cfg.mod_read_nprocs,
        cache_dir=cfg.mod_cache_dir
    )



def get_mod_timeseries_point_cdf(cfg, member_ids=("",)) -> pd.DataFrame:
    """
    reading model data from a single netcdf file containing data at tide gauge points
    
    returns pandas dataframe with the following columns
    station_id, time, value, member_id, valid_hour
    """

    if len(member_ids) > 1:
        raise NotImplementedError("Multiple member_ids are not supported for point_cdf data.")

    logger.info("mod_datatype=point_cdf detected, expecting a single netcdf file with data at tide gauges")


    nc_time_dim_name = "time"

    def select_variables(dataset):
        names = [cfg.mod_nomvar]
        names.extend(name for name in (constants.COLNAME_STID, "valid_hour")
                     if name in dataset.variables and name not in names)
        selected = dataset[names]
        extra_coords = [name for name in selected.coords
                        if name not in selected.dims and name not in names]
        return selected.drop_vars(extra_coords)

    inp_files = list(cfg.mod_dir.glob("*.nc"))
    with xarray.open_mfdataset(inp_files, concat_dim=nc_time_dim_name,
                               combine="nested", data_vars="minimal",
                               preprocess=select_variables) as dataset:
        df = dataset.sortby(nc_time_dim_name).to_dataframe().reset_index()

    df[nc_time_dim_name] = pd.to_datetime(df[nc_time_dim_name], utc=True)
    beg_time = pd.to_datetime(cfg.beg_time_mod, utc=True)
    end_time = pd.to_datetime(cfg.end_time_mod, utc=True)

    df = df.loc[df[nc_time_dim_name] >= beg_time, :]
    df = df.loc[df[nc_time_dim_name] < end_time, :]

    df = df.rename(columns={cfg.mod_nomvar: f"mod_{member_ids[0]}"})

    df["member_id"] = member_ids[0]

    if "valid_hour" not in df.columns:
        df["valid_hour"] = 0

    
    if constants.COLNAME_STID not in df.columns:
        df[constants.COLNAME_STID] = [str(i) for i in range(len(df))]

    df[constants.COLNAME_TORIGIN] = df[constants.COLNAME_TIME] - pd.to_timedelta(df["valid_hour"], unit="hours")

    return df



def get_mod_timeseries_point_txt(cfg, member_ids=("",)) -> pd.DataFrame:
    """
    reading model data from a single text file containing data at tide gauge points
    skip the first row and discard header names, assuming that the first column in the file is the 
    station id and the second is time.
    returns pandas dataframe with the following columns
    station_id, time, value, member_id, valid_hour
    """

    STID_COL = 0
    TIME_COL = 1
    value_col = int(cfg.mod_nomvar)

    TIME_COL_FMT = r"%Y%m%d%H"

    col_names = {
        STID_COL: "station_id", 
        TIME_COL: "time",
    }

    logger.info("mod_datatype=point_txt detected, expecting a single text file with data at tide gauges")

    t_beg_s = f"{cfg.beg_time_mod:{TIME_COL_FMT}}"
    t_end_s = f"{cfg.end_time_mod:{TIME_COL_FMT}}"


    df_list = []
    for member_id in memder_ids:
        suffix = ""
        if member_id != "":
            suffix = f"_{member_id}"
        
        inp_file = cfg.mod_dir.parent / (cfg.mod_dir.name + suffix)
            
        col_names[value_col] = f"mod_{member_id}"
        df = None
        # try out different separators
        for sep in [",", r"\s+"]:
            try:
                df = pd.read_csv(inp_file, skiprows=1, 
                                 usecols=(STID_COL, TIME_COL, value_col),
                                 sep=sep, header=None, converters={TIME_COL: str})
                
                crit = (df[TIME_COL] >= t_beg_s) & (df[TIME_COL] <= t_end_s)
                df = df.loc[crit, :]
                
                df[TIME_COL] = pd.to_datetime(df[TIME_COL], format=TIME_COL_FMT, utc=True)
                                            
                df = df.rename(columns=col_names)

            except (pd.errors.ParserError, ValueError):
                logger.info("Failed to parse %s with sep=%s", inp_file, sep)

        if df is None:
            raise IOError("Unknown error occurred when reading timeseries data from txt file(s). "
                          "Maybe unknown field sep...")        

        df["member_id"] = member_id
        df["valid_hour"] = 0
        df[constants.COLNAME_TORIGIN] = df[constants.COLNAME_TIME] - pd.to_timedelta(df["valid_hour"], unit="hours")
        df_list.append(df)

    return pd.concat(df_list, axis="index")

def get_mod_timeseries_field(mod_data_path: Path,
                       station_id_to_grid_indices,
                       mod_nomvar="ETAS", mod_typvar="P@", mod_ip1=-1,
                       start_time: pd.Timestamp | None = None, 
                       end_time: pd.Timestamp | None = None,
                       member_ids=("",), run_freq_hours=12,
                       dt_texp_from_tbeg=timedelta(hours=0),
                       allow_missing=False, debug=False, nprocs=1,
                       cache_dir: Path | None = None
                       ) -> pd.DataFrame:
    """
    For standard or netCDF files 
    Read all the files in mod_data_path and store data in a pd.DataFrame
    remove the time mean

    member id is derived from the last part (after the last underscore) of the output file name

    Args:
        nprocs: number of processes to use for reading model data (can be a bottleneck)
        allow_missing:
        run_freq_hours: Frequency of the experiment, if t ie a new experiment is started each t hours
        member_ids:
        end_time:
        start_time:
        mod_nomvar:
        stations:
        mod_data_path: (folder with simulation files)
        cache_dir (Path): folder containing cached model data

    Returns:
        data frame with model data

    """

    assert None not in [start_time, end_time], "You should specify the first and the last experiment dates"

    start_time = pd.Timestamp(start_time) # type: ignore
    end_time = pd.Timestamp(end_time) # type: ignore

    # data_dict = {"station_id": [], "value": [], "time": [], "valid_hour": [], "member_id": []}

    dt_run_freq = pd.Timedelta(hours=run_freq_hours)
    n_exp = (end_time - start_time).total_seconds() // dt_run_freq.total_seconds() + 1
    n_exp = int(n_exp)

    logger.setLevel(logging.DEBUG)
    logger.debug(f"n_exp={n_exp};")

    exp_t_list = [start_time + i * dt_run_freq for i in range(n_exp)]
    # logger.debug(exp_t_list)

    logger.debug(f"mod_data_path={mod_data_path}")

    station_id_to_grid_indices = pd.DataFrame.from_dict(station_id_to_grid_indices, orient="index")

    input_list = []
    # construct list of inputs for reading data
    for member_id in member_ids:
        for exp_t in exp_t_list:
            # logger.info(f"treating experiment: {exp_t}")
            if member_id == "":
                fname_pattern = f"*{exp_t:%Y%m%d%H}*{member_id}"
            else:
                fname_pattern = f"*{exp_t:%Y%m%d%H}*_{member_id}"


            data_files = list(mod_data_path.glob(fname_pattern))

            if len(data_files) == 0:
                msg = f"Could not find any file for the experiment on {exp_t} in {mod_data_path}"
                if allow_missing:
                    msg = f"{msg}, but you allow missing model data, so we skip this run."
                    logger.info(msg)
                    continue
                else:
                    raise IOError(msg)

            t_origin = exp_t - dt_texp_from_tbeg

            kwargs = dict(
                path_list=data_files, 
                station_id_to_grid_indices=station_id_to_grid_indices,
                t_origin=t_origin,
                member_id=member_id
            )
            input_list.append(kwargs)

    if debug:
        logger.debug("Debug mode -> using a single proc for reading.")
        nprocs = 1

    # create the cache dir if requested
    if cache_dir is not None:
        cache_dir.mkdir(exist_ok=True, parents=True)

    memory = joblib.Memory(cache_dir, verbose=0) # cache_dir = None, disables caching
    
    read_data_files_cached = memory.cache(read_data_files)

    # read actual data in parallel
    read_results: list[pd.DataFrame]
    if not debug:
        with Parallel(n_jobs=nprocs, verbose=10) as parallel:
            delayed_gen = (delayed(read_data_files_cached)(mod_nomvar=mod_nomvar,
                                                           mod_typvar=mod_typvar,
                                                           mod_ip1=mod_ip1, **inp) for inp in input_list)
            read_results = list(parallel(delayed_gen))
    else:
        read_results = [read_data_files(mod_nomvar=mod_nomvar,
                                        mod_typvar=mod_typvar,
                                        mod_ip1=mod_ip1, **inp) for inp in input_list]

    # combine the model data for all experiments and members into a single dataframe
    if not read_results:
        return pd.DataFrame(columns=[constants.COLNAME_TIME, "valid_hour", "station_id",
                                     *[f"mod_{member_id}" for member_id in member_ids],
                                     constants.COLNAME_TORIGIN])

    df: pd.DataFrame = pd.concat(read_results, axis=0)
    logger.info("\n Mod dataframe: \n %s", df.head())

    member_frames: list[pd.DataFrame] = []
    for member_id, group in df.groupby("member_id"):
        group = group.set_index(["time", "valid_hour", "station_id"])
        group.rename({"value": f"mod_{member_id}"}, axis=1, inplace=True)
        group.drop("member_id", axis=1, inplace=True)

        logger.debug(len(group))
        member_frames.append(group)

    df = pd.concat(member_frames, axis=1)

    logger.debug("\n %s \n", df.head())
    logger.debug("column names")

    df.reset_index(inplace=True)

    for c in df:
        logger.debug(c)

    # sorting, useful for debugging
    if debug:
        df.sort_values([constants.COLNAME_TIME, "valid_hour"], inplace=True)

    df[constants.COLNAME_TORIGIN] = df[constants.COLNAME_TIME] - pd.TimedeltaIndex(data=df["valid_hour"], unit="hour")

    logger.debug("model points")
    logger.debug("\n %s \n", df)

    return df


def read_data_files_fst(path_list,
                        station_id_to_grid_indices: dict,
                        mod_nomvar="ETAS", mod_typvar="P@") -> pd.DataFrame:
    """
    Read model data at points for given indices into a dataframe
    Args:
        path_list:
        station_id_to_grid_indices:
        mod_nomvar:

    Returns:

    """
    data_dict = {"time": [], "value": [], "station_id": []}
    # sort by name
    data_files = [p for p in sorted(path_list, key=lambda ip: ip.name)]

    # get all data from a file in memory
    funit = rmn.fstopenall([str(data_file) for data_file in data_files])

    keys = rmn.fstinl(funit, typvar=mod_typvar, nomvar=mod_nomvar)

    assert len(keys) > 0, f"mod_typvar={mod_typvar}; mod_nomvar={mod_nomvar}; path_list={path_list}"

    # filter the keys by date first, if required
    dates = [RPNDate(rmn.fstprm(k)["datev"]).toDateTime() for k in keys]

    records = [rmn.fstluk(k) for k in keys]

    # take into account 1d fields, needed for M-grid
    for r in records:
        if len(r["d"].shape) == 1:
            r["d"].shape += (1, )

    for station_id, (i, j) in station_id_to_grid_indices.items():

        data_dict["value"].extend([rec["d"][i, j] for rec in records])
        data_dict["station_id"].extend([station_id] * len(records))
        data_dict["time"].extend(dates)

    rmn.fstcloseall(funit)

    return pd.DataFrame.from_dict(data_dict)


def read_data_files_fst_fstd2nc(path_list,
                              station_id_to_grid_indices: pd.DataFrame,
                              mod_nomvar="ETAS", mod_typvar="P@", mod_ip1=-1) -> pd.DataFrame:
    """
    Read model data at points for given indices into a dataframe
    Args:
        path_list:
        station_id_to_grid_indices (pd.DataFrame): with str station ids as labels 
                    and corresponding i, j  values in columns [0, 1]
        mod_nomvar:

    Returns:
    """
    import fstd2nc
    
    query = f"(typvar == '{mod_typvar}')"

    if mod_ip1 != -1:
        query = f"{query} & (ip1 == {mod_ip1})"
        
    try:
        logger.debug(f"querying mod file {query =}")
        ds = fstd2nc.Buffer(path_list, vars=mod_nomvar, filter=query).to_xarray()
    except Exception as e:
        warnings.warn(f"Failed to read {path_list} with fstd2nc and {mod_nomvar}.\n")
        warnings.warn(f"error: \n {e = } \n")
        warnings.warn(f"Trying querying by typvar={mod_typvar} only, instead.\n")
        ds = fstd2nc.Buffer(path_list, filter=query).to_xarray()
        for nv, v in ds.variables.items():
            if v.squeeze().ndim == 3:
                mod_nomvar = nv
                break

    std_dims = {"lon": "i", "lat": "j"}
    ds = ds.rename(std_dims)

    v = ds[mod_nomvar].squeeze()
    
    t_values = v.coords["time"].values
    i_inds = xarray.DataArray(station_id_to_grid_indices.iloc[:, 0].values, dims="station_id")
    j_inds = xarray.DataArray(station_id_to_grid_indices.iloc[:, 1].values, dims="station_id")
    ts_points = v.isel(i=i_inds, j=j_inds).compute().transpose("station_id", "time")

    df_list = []
    for station_id, timeseries in zip(station_id_to_grid_indices.index, ts_points):
        df_point = pd.DataFrame({"time": t_values, "value": timeseries.values})
        df_point["station_id"] = station_id
        df_list.append(df_point)
    df_result = pd.concat(df_list)
    df_result["time"] = pd.to_datetime(df_result["time"], utc=True)
    return df_result


def read_data_files_fst_fstpy(path_list,
                              station_id_to_grid_indices: pd.DataFrame,
                              mod_nomvar="ETAS", mod_typvar="P@") -> pd.DataFrame:
    """
    Read model data at points for given indices into a dataframe
    Args:
        path_list:
        station_id_to_grid_indices (pd.DataFrame): with str station ids as labels 
                    and corresponding i, j  values in columns [0, 1]
        mod_nomvar:

    Returns:
    """
    my_logger = log_to_stderr()
    my_logger.setLevel(logging.INFO)

    df = fstpy.StandardFileReader(path_list, decode_metadata=True).to_pandas()

    sel = (df.nomvar == mod_nomvar) & (df.typvar == mod_typvar)
    df = df.loc[sel, :]
    
    df_list = []

    stid_a = station_id_to_grid_indices.index
    i_a, j_a = [station_id_to_grid_indices.iloc[:, i].values for i in range(2)]
    
    d_a = array.stack(field for field in df["d"]) # time, i, j
    # d_a = d_a.vindex[:, i_a, j_a].T.compute() # time, station

    values = [d_a.vindex[:, i, j] for i, j in zip(i_a, j_a)]
    values = dask.compute(*values)
    my_logger.debug(f"{len(values) = }, {len(stid_a) = }, {path_list[0] = }, {min(values[0]) = }, {max(values[0]) = }")

    for station_id, timeseries in zip(stid_a, values): 
        df_point = df.loc[:, "date_of_validity"].to_frame().copy()
        df_point["d"] = timeseries
        df_point["station_id"] = station_id
        df_list.append(df_point)

    assert len(df_list) > 0, "No data for " \
                             f"mod_typvar={mod_typvar}; " \
                             f"mod_nomvar={mod_nomvar}; " \
                             f"path_list={path_list}"

    df_result = pd.concat(df_list)

    sel_columns = ["station_id", "time", "value"]
    df_result = df_result.rename(
        {"date_of_validity": "time", "d": "value"}, axis="columns")[sel_columns]
    df_result["time"] = df_result["time"].dt.tz_localize(pytz.UTC)
    return df_result



def read_data_files_cdf(path_list,
                        station_id_to_grid_indices: pd.DataFrame,
                        mod_nomvar="ETAS") -> pd.DataFrame:
    """
    Read model data at points for given indices into a dataframe
    Args:
        path_list:
        station_id_to_grid_indices:
        mod_nomvar:

    Returns:

    """
    import xarray
    data_dict = {"time": [], "value": [], "station_id": []}
    from time import perf_counter
    t0 = perf_counter()

    with xarray.open_mfdataset(path_list, combine="by_coords") as ds:
        time_nomvar = "time_counter"
        if time_nomvar not in ds:
            for nv in ds:
                nv = str(nv)

                # skip time bounds
                if "bounds" in nv:
                    continue

                if nv.startswith("time"):
                    time_nomvar = nv

        logger.debug(ds[time_nomvar])

        t_data = pd.to_datetime(ds[time_nomvar].values, utc=True)

        # stid_indices_triples = [(station_id, i, j) for station_id, (i, j) in station_id_to_grid_indices.items()]

        stid_list = station_id_to_grid_indices.index
        i_list = station_id_to_grid_indices.iloc[:, 0].values
        j_list = station_id_to_grid_indices.iloc[:, 1].values

        data_array = ds[mod_nomvar].values
        for station_id, i1, i2 in zip(stid_list, i_list, j_list):
            # the order of the indices should be the same as
            # in the .obs, .dat file (i.e. either hor, vert or vert, hor)
            ts = data_array[:, i1, i2]

            data_dict["value"].extend(ts)
            data_dict["station_id"].extend([station_id] * len(ts))
            data_dict["time"].extend(t_data)

    logger.debug(f"Data fetch from nc took: {perf_counter() - t0} seconds")
    return pd.DataFrame.from_dict(data_dict)




def read_data_files(path_list,
                    station_id_to_grid_indices: pd.DataFrame,
                    t_origin: pd.Timestamp,
                    mod_nomvar="ETAS", mod_typvar="P@", mod_ip1=-1,
                    member_id="") -> pd.DataFrame:
    """
    General interface for accessing fst or cdf files
    Args:
        path_list:
        station_id_to_grid_indices: DataFrame with index=station_id and columns with indices
        mod_nomvar:
        mod_typvar: str
    """

        
    logger.debug("Start reading member_id=%s; t_origin=%s", member_id, t_origin)
    ftype = get_file_type(path_list[0])
    args = (path_list, station_id_to_grid_indices, mod_nomvar)
    
    assert len(station_id_to_grid_indices), "Station id to grid indices mapping is empty"

    if ftype == FILE_TYPE_FST:
        df = read_data_files_fst_fstd2nc(*args, mod_typvar=mod_typvar, mod_ip1=mod_ip1)
    elif ftype == FILE_TYPE_CDF:
        df = read_data_files_cdf(*args)
    else:
        raise IOError(f"Unknown format of model files: {ftype}")

    # logger.debug("TZ1=%s, TZ2=%s\n", type(t_origin.tzinfo), type(df["time"].iloc[0].tz))

    df["valid_hour"] = (pd.TimedeltaIndex(df["time"] - t_origin).total_seconds()) / 3600.
    df["member_id"] = member_id

    
    return df


def get_list_of_origin_dates(mod_data, run_freq_dt: timedelta):
    """
    
    Args:
        mod_data:
        run_freq_dt:
    Returns:
        list of origin dates spaced by run_freq_dt
    """

    do = mod_data.loc[:, constants.COLNAME_TORIGIN]

    t0 = do.min()
    t1 = do.max()
    logger.debug(f"t0={t0}; t1={t1}; run_freq_dt={run_freq_dt}")
    logger.debug(mod_data.head())
    logger.debug("do: \n %s \n", do)
    logger.debug("mod_data (descr): \n %s \n", mod_data.describe())

    return pd.date_range(t0, t1, freq=run_freq_dt)


def get_mod_twl_for_b2b(mod_data, config, mod_member_keys=("mod_",)):
    df = mod_data.copy()
    logger.info("Detiding model outputs.")
    assert not any(df[constants.COLNAME_TIME].isna())

    # for b2b operations
    select_crit = df[constants.COLNAME_VALID_HOUR] < config.b2b_max_lead_hours + config.b2b_blend_hours
    select_crit = select_crit & (df[constants.COLNAME_VALID_HOUR] >= config.b2b_min_lead_hour)  # remove t=0 if requested
    mod_data_twl = df.loc[select_crit, :]


    # blending aggregation
    if config.b2b_blend_hours > 0:
        logger.debug(f"Performing blending over {config.b2b_blend_hours} hours at stitches")

        # blending
        def __blend(gdf):
            rel_vh = gdf[constants.COLNAME_VALID_HOUR] - config.b2b_min_lead_hour
            min_vh = rel_vh.min()
            res =  gdf[rel_vh == min_vh]
            if min_vh > config.b2b_blend_hours or len(gdf) == 1:
                return res
            else:
                for c in mod_member_keys:
                    cur = gdf[rel_vh == min_vh][c].iloc[0]
                    pre = gdf[rel_vh > min_vh][c].iloc[0]

                    wcur = min_vh / config.b2b_blend_hours
                    wpre = 1. - wcur
                    logger.debug("\n cur=%s; pre=%s; ===blend===> %s, %s, %s", cur, pre, cur * wcur + pre * wpre, wcur, wpre)

                    res[c] = cur * wcur + pre * wpre

            return res

        
        mod_data_twl = mod_data_twl.reset_index(drop=True).groupby(constants.COLNAME_TIME, as_index=False).apply(__blend)

        logger.debug("\n mod_data_twl: \n %s", mod_data_twl.head())
        logger.debug("\n mod_data_twl.time: \n %s", mod_data_twl[constants.COLNAME_TIME].head())
        # raise Exception

    logger.debug(mod_data_twl.head())

    mod_data_twl.set_index(constants.COLNAME_TIME, inplace=True)

    return mod_data_twl.sort_index()


def remove_analysis_period_mean(mod_data, station, mod_member_keys, config):
    """
    removes analysis period mean from the model and observations
    :param mod_data:
    :param station:
    :param mod_member_keys:
    :param config:
    :return:
    """
    df = mod_data.copy()

    crit = (df["valid_hour"] < config.b2b_max_lead_hours) & (df["valid_hour"] >= config.b2b_min_lead_hour)
    tmean = df.loc[crit, f"{station.station_id}_obs"].mean()
    df.loc[:, f"{station.station_id}_obs"] -= tmean

    logger.debug(f"observed tmean({station.station_id})={tmean}")

    # remove long time mean for all members
    for cn in mod_member_keys:
        tmean = df.loc[crit, cn].mean()
    
        logger.debug("Mod analysis period mean, removed: %.4f, member id = %s", tmean, cn)
        df.loc[:, cn] -= tmean
    return df


def get_mod_indices_closest_to(stations: List[Station],
                               mod_bathy_file: Path,
                               mod_lon_vname="nav_lon",
                               mod_lat_vname="nav_lat",
                               mod_bathy_vname="Bathymetry",
                               bathy_limit_min=None,
                               bathy_limit_max=None,
                               dist_upper_bound=None, 
                               min_lake_size_grdpts=0) -> Tuple[dict, np.ndarray, np.ndarray]:
    """
    get closest indices to the stations based on the bathymetry file

    Args:
        dist_upper_bound:
        mod_bathy_vname:
        stations:
        mod_bathy_file:
        mod_lon_vname:
        mod_lat_vname:
        bathy_limit_max: all values of the bathymetry greater than bathy_limit_max will be masked.
                         Do nothing if None [default]
        bathy_limit_min: all values of the bathymetry lower than bathy_limit_min will be masked.
                         do nothing if None [default]
        min_lake_size_grdpts: minimum size of isolated lakes to consider
                              diagonal connections are ignored.

    Returns:
        dict: station id to corresponding grid indices (0-based)
    """
    read_status_ok = False

    if bathy_limit_min is None:
        bathy_limit_min = -np.Inf
    else:
        logger.info(f"Bathymetry lower limit of {bathy_limit_min} will be applied to adjust the mask")

    if bathy_limit_max is None:
        bathy_limit_max = np.Inf
    else:
        logger.info(f"Bathymetry lower limit of {bathy_limit_max} will be applied to adjust the mask")
    
    fin = None
    try:
        bathy = None
        mask = None
        lons = None
        lats = None

        fin = rmn.fstopenall(str(mod_bathy_file))

        keys = rmn.fstinl(fin, nomvar=mod_bathy_vname)

        meta_field = {}
        
        # read field data
        for key in keys:
            meta = rmn.fstprm(key)
            if meta["typvar"] != "@@":
                bathy = rmn.fstluk(key)["d"]
                meta_field = meta
                break
        
        
        mask_meta = {
            k: meta_field[k] for k in ["ip1", "ip2", "ip3", "etiket", "nomvar"]
        }
        # read mask
        mask_keys = rmn.fstinl(fin, typvar="@@", **mask_meta)
        for key in mask_keys:
            mask = rmn.fstluk(key)["d"] > 0.5
            break

        if mask is None:
            logger.info("Mask was not found in the model files, assuming not masked field")
            mask = np.ones((meta["ni"], meta["nj"]), dtype=bool)

            logger.info("Model field meta: ")
            logger.info(mask.shape)
            logger.info(meta)
            
        
        grtyp = meta_field["grtyp"]

        # read coordinates
        if grtyp in ["X", "O", "M"]:
            coord_keys = rmn.fstinl(fin, ip1=meta_field["ig1"], ip2=meta_field["ig2"], ip3=meta_field["ig3"])
            coords = [rmn.fstluk(ck, dtype=np.float32) for ck in coord_keys]
            for c in coords:
                nv = c["nomvar"].strip()
                if nv == ">>":
                    lons = c["d"]
                elif nv == "^^":
                    lats = c["d"]
                    
            if grtyp in ["M", ]: # transpose longitudes for the M-grids
                lons = lons.T
                lats.shape = lons.shape
                                      
        else:
            gd = rmn.readGrid(fin, meta_field)
            gd_latlon = rmn.gdll(gd)
            lats, lons = [gd_latlon[k] for k in ["lat", "lon"]]
            

        if any([None is obj for obj in [lons, lats, mask, bathy]]):
            raise IOError(f"Not all required info was retrieved from the standard file: {mod_bathy_file}")

        read_status_ok = True
        logger.info("Successfully retrieved info with fst reader")
    except rmn.FSTDError:
        logger.info(f"failed to read as fst: \n {mod_bathy_file}")
    finally:
        if fin is not None:
            rmn.fstcloseall(fin)
        

    # Try to read with netcdf reader
    if not read_status_ok:
        logger.info("Trying to use netcdf interface")
        import xarray
        with xarray.open_dataset(mod_bathy_file) as ds:
            lons = ds[mod_lon_vname].values
            lats = ds[mod_lat_vname].values
            bathy = ds[mod_bathy_vname].values
            if np.ma.is_masked(bathy):
                mask = ~bathy.mask
            else:
                mask = np.ones(bathy.shape, dtype=bool) 
           
            
    # mask adjustment
    mask[(bathy < bathy_limit_min) | (bathy > bathy_limit_max)] = False
    assert mask.any(), (f"All grid cells are masked with the --bathy-min-m, --bathy-max-m: {bathy_limit_min, bathy_limit_max}, "
                    f"bathymetry range in the file {bathy.min()}..{bathy.max()}")


    if min_lake_size_grdpts > 0:
        from skimage.measure import label
        labels = label(mask, connectivity=1)
        max_label = labels.max()

        for i in range(max_label + 1):
            sel = labels == i
            if sel.sum() < min_lake_size_grdpts:
                mask[sel] = False

    
    # Search for representative gridcells
    station_id_to_indices = {}
    xs, ys, zs = lat_lon.lon_lat_to_cartesian(lons[mask], lats[mask])
    ktree = KDTree(np.array(list(zip(xs, ys, zs))))

    i_mat, j_mat = np.indices(lons.shape)

    for s in stations:
        xt, yt, zt = lat_lon.lon_lat_to_cartesian(s.longitude, s.latitude)
        dists, inds = ktree.query(np.array([(xt, yt, zt), ], dtype=np.float32), k=1)

        if dist_upper_bound is not None:
            inds = inds[dists <= dist_upper_bound]

        if len(inds) == 0:
            continue

        station_id_to_indices[s.station_id] = [
            (i_mat[mask][i], j_mat[mask][i]) for i in inds
        ]

    logger.debug("\n station_id_to_indices: \n %s \n", station_id_to_indices)

    return station_id_to_indices, lons, lats


def get_mod_timeseries_closest_to(stations: List[Station], data_files: list,
                                  nnearest=9,
                                  nomvar="ETAS", typvar="P@",
                                  dist_upper_bound=None):
    """
    get timeseries for nnearest grid points to each station in the list of stations
    :param dist_upper_bound:
    :param typvar:
    :param nomvar:
    :param stations:
    :param data_files:
    :param nnearest:
    :returns a pandas dataframe with rows as time and columns as multiindex (stationid, (0, ..., nnearest))

    """

    station_id_to_indices = {}

    # get spatial indices corresponding to each station
    fu = rmn.fstopenall(str(data_files[0]))

    key = rmn.fstinf(fu, nomvar=nomvar, typvar=typvar)
    meta = rmn.fstprm(key)

    key_mask = rmn.fstinf(fu, nomvar=nomvar, typvar="@@")
    mask = rmn.fstluk(key_mask)["d"]

    try:
        grid = rmn.readGrid(fu, meta)["subgrid"][0]
        gd_lat_lon = rmn.gdll(grid)
        gd_lons, gd_lats = gd_lat_lon["lon"], gd_lat_lon["lat"]
    except EzscintError:
        # for unsupported grids
        gd_lons = rmn.fstlir(fu, nomvar="LON", dtype=np.float32)
        gd_lats = rmn.fstlir(fu, nomvar="LAT", dtype=np.float32)

        # try ^^, >>
        if gd_lons is None:
            gd_lons = rmn.fstlir(fu, nomvar=">>", dtype=np.float32)
            gd_lats = rmn.fstlir(fu, nomvar="^^", dtype=np.float32)

        gd_lons = gd_lons["d"]
        gd_lats = gd_lats["d"]

    rmn.fstcloseall(fu)

    xs, ys, zs = lat_lon.lon_lat_to_cartesian(gd_lons[mask > 0.5], gd_lats[mask > 0.5])
    ktree = KDTree(np.array(list(zip(xs, ys, zs))))

    i_mat, j_mat = np.indices(gd_lons.shape)

    for s in stations:

        xt, yt, zt = lat_lon.lon_lat_to_cartesian(s.longitude, s.latitude)
        dists, inds = ktree.query(np.array([(xt, yt, zt), ], dtype=np.float32), k=nnearest)

        if dist_upper_bound is not None:
            inds = inds[dists <= dist_upper_bound]

        if len(inds) == 0:
            continue

        station_id_to_indices[s.station_id] = [
            (i_mat[mask > 0.5][i], j_mat[mask > 0.5][i]) for i in inds.squeeze()
        ]

    # station_id, gd_point_ind
    column_idx = pd.MultiIndex.from_tuples([
        (i, j) for i in station_id_to_indices for j in station_id_to_indices[i]],
        names=["station_id", "gd_indices"]
    )

    df_list = [pd.DataFrame(), ] * len(data_files)
    for ifile, fpath in enumerate(data_files):
        logger.info(f"mod: reading {fpath}")
        fu = rmn.fstopenall(str(fpath))
        keys = rmn.fstinl(fu, nomvar=nomvar, typvar=typvar)
        dates = [None] * len(keys)

        data = {}
        for idx in column_idx:
            data[idx] = [None] * len(dates)

        for ikey, key in enumerate(keys):
            rec = rmn.fstluk(key)

            dates[ikey] = RPNDate(rec["datev"]).toDateTime()
            for idx in column_idx:
                data[idx][ikey] = rec["d"][idx[1]]
                # print(idx[1], rec["d"][idx[1]])

        df = pd.DataFrame.from_dict(data=data)
        df.index = dates
        df.columns = column_idx

        df_list[ifile] = df

        rmn.fstcloseall(fu)

    # merge all data into a single dataframe
    df = pd.concat(df_list, axis=0)
    df.sort_index(axis=0, inplace=True)
    return df


def debias(mod_data: pd.DataFrame, debias_data: pd.DataFrame,
           avg_period: timedelta, mod_member_keys,
           min_datalen_fraction=0.25):
    """
    debias model columns in mod_data with debias series
    Args:
        min_datalen_fraction: minimum non Nan data in a window for rolling mean calculation
        avg_period: averaging period
        mod_member_keys: column names for model data
        mod_data:
        debias_data:
    """

    deb_data = debias_data.drop_duplicates(subset=(constants.COLNAME_TIME,))
    deb_data.set_index(constants.COLNAME_TIME, inplace=True)

    # obs column is one before the last (-2) and the mod is the last (-1)
    # TODO: maybe consider ensembles, if necessary
    deb_data["bias"] = deb_data.iloc[:, -1] - deb_data.iloc[:, -2]

    rolling = deb_data["bias"].rolling(window=avg_period).count()
    min_periods = int(rolling.max() * min_datalen_fraction)

    logger.info(f"using min_periods={min_periods}, for averaging biases used to de-bias")
    deb_data = deb_data["bias"].rolling(window=avg_period, min_periods=min_periods).mean()

    # make sure all the dates of origin are in the deb_data index for removing the bias
    t_origin = mod_data[constants.COLNAME_TORIGIN].drop_duplicates()
    t_origin = deb_data.index.union(t_origin)
    deb_data = deb_data.reindex(t_origin)

    logger.debug("Debiasing with: \n %s \n", deb_data.head(n=50))
    logger.debug("Debiasing with (descr): \n %s \n", deb_data.describe())

    for c in mod_member_keys:
        logger.debug("mod_data : \n %s \n", mod_data.head(n=50))
        mod_data.loc[:, c] -= deb_data[mod_data[constants.COLNAME_TORIGIN]].values



def get_ref_shift(pth: Path, 
                  table_name: str = "stations",
                  field_name_mapping: Dict[str, str] = None) -> Dict[str, float]:
    """
    Args:
        pth: path to the sqlite file
        table_name: name of the table in pth to query for the ref shift data
        field_name_mapping: dict with the name of the column for the key and value of
                    the returned dict., i.e. {"key": "StnId", "value": "MWL2CD"} [default]
    Returns:
        dict station id to float level reference to be subtracted
    """
    import sqlite3

    if field_name_mapping is None:
        field_name_mapping = {"key": "StnId", "value": "MWL2CD"}

    with sqlite3.connect(pth) as con:
        df = pd.read_sql_query(f"SELECT * FROM {table_name}", con)
        return dict(zip(
            df[field_name_mapping["key"]].str.lstrip("0"), df[field_name_mapping["value"]]
        )) 


def main():
    pass


if __name__ == '__main__':
    main()
