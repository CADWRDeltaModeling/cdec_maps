import param
import os
import pandas as pd
from dask import dataframe as dd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import functools  # Add import for lru_cache
import time
from io import StringIO  # Import StringIO at the module level
import csv

from cdec_maps import build_job

DURATION_MAP = {"(event)": "E", "(daily)": "D", "(monthly)": "M", "(hourly)": "H"}
DURATION_MAP_INVERTED = {DURATION_MAP[k]: k for k in DURATION_MAP.keys()}

# Where saved CDEC data lives.  Relative to the working directory by default, which
# suits running from the repository; a host that starts elsewhere (e.g. the portal)
# sets this variable to an absolute path.
DBASE_DIR_ENV = "CDEC_MAPS_DBASE_DIR"


def default_dbase_dir():
    return os.environ.get(DBASE_DIR_ENV) or "cdec_db"

import logging

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

CDEC_REQUEST_TIMEOUT = (10, 30)
CDEC_STALE_LOOKBACK_YEARS = 10

# CDEC pads every response with empty rows through the end of the requested
# range (and the day), so the *last index* of a cached series says nothing about
# how far real observations go.  The cache end is the last non-null VALUE; a
# series is stale when that lags the requested end (or now) by more than this.
TAIL_STALE_AFTER = {
    "E": pd.Timedelta(hours=2),
    "H": pd.Timedelta(hours=3),
    "D": pd.Timedelta(days=2),
    "M": pd.Timedelta(days=40),
}
# After a tail request, do not ask CDEC again for the same series for this long
# (a station that stopped reporting would otherwise be re-requested on every plot).
TAIL_RETRY_SECONDS = 300
_tail_attempts = {}


def _now():
    return pd.Timestamp.now()


def trim_trailing_empty(df):
    """Drop the empty padding rows after the last real observation.

    A frame with no real value at all is returned unchanged.
    """
    if df is None or df.empty or "VALUE" not in df.columns:
        return df
    last = df["VALUE"].last_valid_index()
    return df if last is None else df.loc[:last]

CDEC_CSV_COLUMNS = [
    "STATION_ID",
    "DURATION",
    "SENSOR_NUMBER",
    "SENSOR_TYPE",
    "DATE TIME",
    "OBS DATE",
    "VALUE",
    "DATA_FLAG",
    "UNITS",
]


def read_cdec_csv(content):
    """Parse CDEC CSV data, repairing extra empty fields in response rows.

    CDEC occasionally emits a blank field between ``DATE TIME`` and ``OBS
    DATE``.  The extra field makes pandas reject the complete response.  Keep
    the fixed station/time prefix and measurement suffix, which are the parts
    of CDEC's schema that remain unambiguous.
    """
    rows = csv.reader(StringIO(content))
    try:
        header = next(rows)
    except StopIteration:
        return pd.DataFrame(columns=CDEC_CSV_COLUMNS)
    if header != CDEC_CSV_COLUMNS:
        raise ValueError(f"Unexpected CDEC CSV columns: {header}")

    normalized = []
    for line_number, row in enumerate(rows, start=2):
        if not row or not any(field.strip() for field in row):
            continue
        if len(row) > len(header):
            extra = row[len(header) - 4 : -4]
            if extra and all(not field.strip() for field in extra):
                row = row[:5] + row[-4:]
                logger.warning("Repaired malformed CDEC CSV row %d", line_number)
            else:
                logger.warning("Skipped malformed CDEC CSV row %d", line_number)
                continue
        elif len(row) < len(header):
            logger.warning("Skipped malformed CDEC CSV row %d", line_number)
            continue
        normalized.append(row)

    df = pd.DataFrame(normalized, columns=header)
    categorical_columns = [
        "STATION_ID",
        "DURATION",
        "SENSOR_NUMBER",
        "SENSOR_TYPE",
        "DATA_FLAG",
        "UNITS",
    ]
    for column in categorical_columns:
        df[column] = df[column].astype("category")
    df["VALUE"] = pd.to_numeric(
        df["VALUE"].replace(["---", "ART", "BRT"], pd.NA), errors="coerce"
    )
    return df


def ensure_dir_exists(dir):
    import os

    if not os.path.exists(dir):
        os.makedirs(dir)


def get_duration_code(duration):
    return DURATION_MAP[duration]


def to_date_format(str):
    try:
        return pd.to_datetime(str).strftime("%Y-%m-%d")
    except:
        return ""


def to_datetime(dstr):
    if dstr == "":
        return pd.Timestamp.now()
    else:
        return pd.to_datetime(dstr)


def to_year(dstr):
    return to_datetime(dstr).year


def sort_times(start, end):
    stime = to_datetime(start)
    etime = to_datetime(end)
    if stime < etime:
        return to_date_format(stime), to_date_format(etime)
    else:
        return to_date_format(etime), to_date_format(stime)


class Reader(param.Parameterized):
    cdec_base_url = param.String(
        default="https://cdec.water.ca.gov", allow_None=False, regex="https://.*"
    )
    dbase_dir = param.String(default="cdec_db", allow_None=False)

    def __init__(self, cdec_base_url="https://cdec.water.ca.gov", dbase_dir=None):
        self.cdec_base_url = cdec_base_url
        self.dbase_dir = dbase_dir if dbase_dir is not None else default_dbase_dir()
        ensure_dir_exists(self.dbase_dir)

        # Initialize a session with connection pooling
        self.session = requests.Session()

        # Configure retry strategy
        retry_strategy = Retry(
            total=2,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            backoff_factor=1,
        )

        # Configure connection pooling
        adapter = HTTPAdapter(
            max_retries=retry_strategy,
            pool_connections=10,  # Number of connection pools
            pool_maxsize=20,  # Connections per pool
        )

        # Mount the adapter to both http and https
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def __del__(self):
        """Clean up session when object is destroyed"""
        if hasattr(self, "session"):
            self.session.close()

    @functools.lru_cache(maxsize=128)
    def _read_single_table(self, url, table_id=0):
        """Use session for HTTP requests instead of direct calls

        Parameters:
        -----------
        url : str
            The URL to fetch the HTML table from
        table_id : int or str, default=0
            If int: the index of the table to return from the list of tables
            If str: the id or partial text to match in table attributes

        Returns:
        --------
        pandas.DataFrame
            The parsed HTML table
        """
        response = self.session.get(url)
        response.raise_for_status()
        dfs = pd.read_html(StringIO(response.text))

        # If table_id is an integer, use it as an index
        if isinstance(table_id, int):
            if 0 <= table_id < len(dfs):
                return dfs[table_id]
            else:
                logger.warning(
                    f"Table index {table_id} out of range (0-{len(dfs)-1}) in {url}, returning first table"
                )
                return dfs[0]

        # If table_id is a string, try to find a matching table
        elif isinstance(table_id, str) and table_id:
            # First try exact match on table id attribute if available
            # This would require parsing the raw HTML with BeautifulSoup or similar
            # As a simpler approach, we'll look for the table_id text in the table content
            for i, df in enumerate(dfs):
                # Convert to string and check if table_id is in the string representation
                if table_id in str(df):
                    return df

            # If no match found, return the first table with a warning
            logger.warning(
                f"No table matching '{table_id}' found in {url}, returning first table"
            )
            return dfs[0]

        # Default behavior - return the first table
        return dfs[0]

    @functools.lru_cache(maxsize=128)
    def read_daily_stations(self):
        return self._read_single_table(self.cdec_base_url + "/misc/dailyStations.html")

    @functools.lru_cache(maxsize=128)
    def read_realtime_stations(self):
        return self._read_single_table(self.cdec_base_url + "/misc/realStations.html")

    @functools.lru_cache(maxsize=128)
    def read_sensor_list(self):
        return self._read_single_table(self.cdec_base_url + "/misc/senslist.html")

    @functools.lru_cache(maxsize=128)
    def read_all_stations(self):
        df = self._read_single_table(
            self.cdec_base_url
            + "/dynamicapp/staSearch?sta_chk=on&sta=&sensor=211&collect=NONE+SPECIFIED&dur=&active=&lon1=120&lon2=121&lat1=37&lat2=39&elev1=-5&elev2=99000&nearby=&basin=NONE+SPECIFIED&hydro=NONE+SPECIFIED&county=NONE+SPECIFIED&agency_num=0&display=sta",
            table_id="station_table",
        )
        return df.rename(columns={"Station Name": "Station"}).drop(
            columns=["Map"]
        )  # make it compatible to older way of merging

    def read_all_stations_meta_info(self):
        all_stations = self.read_all_stations()
        sensor_list = self.read_sensor_list()
        meta_info_list = [
            self.read_station_meta_info(station_id)[1].assign(ID=station_id)
            for station_id in tqdm.tqdm(all_stations.ID)
        ]
        station_meta_infos = pd.concat(meta_info_list).astype(
            dtype={"Sensor Number": "int"}
        )
        station_meta_infos = station_meta_infos.merge(
            sensor_list, left_on="Sensor Number", right_on="Sensor No"
        )
        station_meta_infos = station_meta_infos.merge(all_stations, on="ID")
        return station_meta_infos

    @functools.lru_cache(maxsize=1024)
    def read_station_meta_info(self, station_id):
        try:
            url = self.cdec_base_url + "/dynamicapp/staMeta?station_id=%s" % station_id
            # Update to use the session
            response = self.session.get(url)
            response.raise_for_status()
            # Use StringIO to wrap response text to fix FutureWarning
            tables = pd.read_html(
                StringIO(response.text), match="Sensor Description|Station "
            )
        except Exception as e:
            logger.error(f"Failed to read station meta info for {station_id}: {e}")
            return [
                pd.DataFrame(),
                pd.DataFrame(),
            ]
        # table[0] should be station meta info
        logger.debug(f"Read {len(tables)} tables")
        try:

            def _pair_table_columns(df, column_index):
                return (
                    df.iloc[:, column_index]
                    .set_index(column_index[0])
                    .set_axis(["Value"], axis=1)
                )

            station_info_table = pd.concat(
                [
                    _pair_table_columns(tables[0], [0, 1]),
                    _pair_table_columns(tables[0], [2, 3]),
                ]
            )
        except Exception as e:
            logger.error(f"Failed to read station meta info for {station_id}: {e}")
            return [
                pd.DataFrame(),
                pd.DataFrame(),
            ]
        try:
            sensor_table = pd.DataFrame(
                [],
                [
                    "Sensor Description",
                    "Sensor Number",
                    "Duration",
                    "Plot",
                    "Data Collection",
                    "Data Available",
                ],
            )
            sensor_table = tables[1]
            sensor_table = sensor_table.set_axis(
                [
                    "Sensor Description",
                    "Sensor Number",
                    "Duration",
                    "Plot",
                    "Data Collection",
                    "Data Available",
                ],
                axis=1,
            )
        except Exception as e:
            logger.error(f"Failed to read sensor meta info for {station_id}: {e}")
            sensor_table = pd.DataFrame()

        return [
            station_info_table,
            sensor_table,
        ]

    def read_station_data_using_dask(
        self,
        station_id,
        sensor_number,
        duration_code,
        start,
        end,
        expand_to_years=True,
    ):
        """
        Fetch CDEC data using dask with the connection pool.

        ``expand_to_years`` is used for uncached/history downloads, where
        annual requests avoid one oversized CDEC response. Cached-data gap
        fills disable it so a request for a few recent hours does not
        redownload the entire current year.
        """
        # make sure start and end are in the right order, start < order
        start, end = sort_times(start, end)
        start_year = to_year(start)
        end_year = to_year(end) + 1
        url_template = (
            self.cdec_base_url
            + "/dynamicapp/req/CSVDataServletPST?Stations={station_id}"
            + "&SensorNums={sensor_number}&dur_code={duration_code}"
            + "&Start={start}&End={end}+23:59"
        )

        if duration_code == "M" or not expand_to_years:
            date_ranges = [
                (
                    pd.Timestamp(start).strftime("%m-%d-%Y"),
                    pd.Timestamp(end).strftime("%m-%d-%Y"),
                )
            ]
        else:
            date_ranges = [
                (f"01-01-{year}", f"12-31-{year}")
                for year in range(start_year, end_year)
            ]

        list_urls = [
            url_template.format(
                station_id=station_id,
                sensor_number=sensor_number,
                duration_code=duration_code,
                start=range_start,
                end=range_end,
            )
            for range_start, range_end in date_ranges
        ]

        import dask

        # Define a function to fetch a single URL
        def fetch_url(url):
            try:
                response = self.session.get(url, timeout=CDEC_REQUEST_TIMEOUT)
                response.raise_for_status()
                content = response.text
                return read_cdec_csv(content)
            except Exception as e:
                logger.warning(f"Error fetching {url}: {e}")
                return pd.DataFrame()

        # Create delayed tasks
        delayed_tasks = [dask.delayed(fetch_url)(url) for url in list_urls]

        # Compute all tasks
        try:
            results = dask.compute(*delayed_tasks)
            # Filter out empty dataframes
            results = [df for df in results if not df.empty]

            if not results:
                raise ValueError(
                    f"Failed to retrieve any data for {station_id} {sensor_number} {duration_code}"
                )

            df = pd.concat(results, ignore_index=True)

        except Exception as e:
            logger.error(
                f"Failed to read data for {station_id} {sensor_number} {duration_code}: {e}"
            )
            raise e

        # drop duplicate date times, keeping last
        df = df.drop_duplicates(subset="DATE TIME", keep="last")
        df.index = pd.to_datetime(df["DATE TIME"])
        df["OBS DATE"] = pd.to_datetime(df["OBS DATE"])
        df = df.drop(columns=["DATE TIME"])
        return df, (start_year, end_year)

    def build_db_path(self, station_id, sensor_number, duration_code):
        return f"{self.dbase_dir}/{station_id}__{sensor_number}__{duration_code}.prq"

    def remove_from_db(self, station_id, sensor_number, duration_code):
        import os

        try:
            os.remove(self.build_db_path(station_id, sensor_number, duration_code))
        except:
            pass

    def load_from_db(self, station_id, sensor_number, duration_code):
        return pd.read_parquet(
            self.build_db_path(station_id, sensor_number, duration_code)
        )

    def get_db_bounds(self, station_id, sensor_number, duration_code):
        """Read cached DatetimeIndex bounds from Parquet metadata."""
        import pyarrow.parquet as pq

        path = self.build_db_path(station_id, sensor_number, duration_code)
        parquet = pq.ParquetFile(path)
        index_name = parquet.schema_arrow.names[-1]
        index_position = parquet.schema_arrow.names.index(index_name)
        minima = []
        maxima = []
        for group_index in range(parquet.num_row_groups):
            stats = parquet.metadata.row_group(group_index).column(
                index_position
            ).statistics
            if stats is not None and stats.has_min_max:
                minima.append(stats.min)
                maxima.append(stats.max)
        if not minima:
            raise ValueError(f"No index statistics found in {path}")
        return pd.Timestamp(min(minima)), pd.Timestamp(max(maxima))

    def load_from_db_window(
        self, station_id, sensor_number, duration_code, start, end
    ):
        """Load only a timestamp window from a cached Parquet file."""
        return pd.read_parquet(
            self.build_db_path(station_id, sensor_number, duration_code),
            filters=[
                ("DATE TIME", ">=", pd.Timestamp(start)),
                ("DATE TIME", "<=", pd.Timestamp(end)),
            ],
        )

    def save_to_db(self, df, station_id, sensor_number, duration_code):
        # Atomic: the web app may be reading this file while a build job rewrites it.
        build_job.atomic_to_parquet(
            df, self.build_db_path(station_id, sensor_number, duration_code)
        )

    def _should_refresh_tail(self, key, duration_code, last_valid, etime):
        """True when real observations lag the requested end (or now) too much.

        ``last_valid`` is the timestamp of the last non-null cached VALUE (or
        ``None``).  A request for the future only needs data up to now.
        """
        tolerance = TAIL_STALE_AFTER.get(duration_code, pd.Timedelta(days=1))
        target = min(pd.Timestamp(etime), _now())
        if last_valid is not None and last_valid >= target - tolerance:
            return False
        attempted = _tail_attempts.get(key)
        return attempted is None or time.monotonic() - attempted > TAIL_RETRY_SECONDS

    def read_station_data(self, station_id, sensor_number, duration_code, start, end):
        """Cached data for a window; recent data missing from the cache is requested from CDEC.

        The cache is served as far as it has real observations and only the
        missing head/tail is fetched (and merged back into the cache).
        """
        start, end = sort_times(start, end)
        stime = pd.to_datetime(start)
        etime = pd.to_datetime(end)
        key = (self.dbase_dir, station_id, sensor_number, duration_code)
        try:
            cache_start, cache_end = self.get_db_bounds(
                station_id, sensor_number, duration_code
            )
            if stime >= cache_start:
                try:
                    # Predicate pushdown: only the requested window is read.
                    window = self.load_from_db_window(
                        station_id, sensor_number, duration_code,
                        stime, min(etime, cache_end),
                    )
                    last_valid = (
                        window["VALUE"].last_valid_index() if "VALUE" in window else None
                    )
                except Exception:
                    window = None  # fall back to loading the whole cached file
                if window is not None and not self._should_refresh_tail(
                    key, duration_code, last_valid, etime
                ):
                    return window
            df = self.load_from_db(station_id, sensor_number, duration_code)
        except Exception as e:
            df = None
        if df is not None:
            # Padding rows saved by earlier versions would hide missing data.
            df = trim_trailing_empty(df)
            # get the date range from stime to begining of df and from end of df to etime
            # if there is a gap then read from CDEC
            _needs_saving = False
            if stime < df.index.min():
                try:
                    df1, _ = self.read_station_data_using_dask(
                        station_id,
                        sensor_number,
                        duration_code,
                        start,
                        df.index.min(),
                        expand_to_years=False,
                    )
                except Exception as exc:
                    logger.warning(
                        "Head refresh failed for %s/%s/%s; using cached data: %s",
                        station_id,
                        sensor_number,
                        duration_code,
                        exc,
                    )
                else:
                    df = df1.combine_first(df)
                    _needs_saving = True
            last_valid = df["VALUE"].last_valid_index() if "VALUE" in df else None
            if etime > df.index.max() and self._should_refresh_tail(
                key, duration_code, last_valid, etime
            ):
                _tail_attempts[key] = time.monotonic()
                now = _now()
                try:
                    df2, _ = self.read_station_data_using_dask(
                        station_id,
                        sensor_number,
                        duration_code,
                        df.index.max(),
                        end if etime <= now else now,
                        expand_to_years=False,
                    )
                except Exception as exc:
                    logger.warning(
                        "Tail refresh failed for %s/%s/%s; using cached data: %s",
                        station_id,
                        sensor_number,
                        duration_code,
                        exc,
                    )
                else:
                    df = df2.combine_first(df)
                    _needs_saving = True
            if _needs_saving:
                self.save_to_db(
                    trim_trailing_empty(df), station_id, sensor_number, duration_code
                )
        else:
            df, _ = self.read_station_data_using_dask(
                station_id, sensor_number, duration_code, start, end
            )
            self.save_to_db(
                trim_trailing_empty(df), station_id, sensor_number, duration_code
            )
        # trim the data down to start to end
        return df.loc[stime:etime]  # doesn't work for non-unique index
        # return df[(df.index >= stime) & (df.index <= etime)]
    def read_latest_valid_station_data(
        self,
        station_id,
        sensor_number,
        duration_code,
        before,
        window=None,
        max_years=CDEC_STALE_LOOKBACK_YEARS,
    ):
        """Find the latest valid annual block before a requested date.

        CDEC station metadata can say ``to present`` after transmission has
        stopped.  Return a short slice ending at the latest observation so
        the UI can explain the available data rather than rendering an
        all-missing series.
        """
        end_year = pd.Timestamp(before).year - 1
        try:
            cached = self.load_from_db(
                station_id, sensor_number, duration_code
            )
            valid_index = cached.index[
                (cached.index < pd.Timestamp(before))
                & cached["VALUE"].notna()
            ]
            if not valid_index.empty:
                latest = valid_index.max()
                earliest = latest - (window or pd.Timedelta(days=30))
                return cached.loc[earliest:latest]
        except Exception:
            pass

        for year in range(end_year, end_year - max_years, -1):
            try:
                df, _ = self.read_station_data_using_dask(
                    station_id,
                    sensor_number,
                    duration_code,
                    f"{year}-01-01",
                    f"{year}-12-31",
                )
            except Exception as exc:
                logger.warning(
                    "Latest-data lookup failed for %s/%s/%s in %s: %s",
                    station_id,
                    sensor_number,
                    duration_code,
                    year,
                    exc,
                )
                continue
            valid_index = df.index[df["VALUE"].notna()]
            if valid_index.empty:
                continue
            latest = valid_index.max()
            earliest = latest - (window or pd.Timedelta(days=30))
            return df.loc[earliest:latest]
        return pd.DataFrame()

    #
    def read_entire_station_data_for(self, station_id, sensor_number, duration_code):
        dflist = self.read_station_meta_info(station_id)
        df_sensors = dflist[1]
        sensor_row = df_sensors[
            (df_sensors["Sensor Number"] == int(sensor_number))
            & (df_sensors["Duration"] == DURATION_MAP_INVERTED[duration_code])
        ].iloc[0]
        sdate, edate = tuple(
            [s.strip() for s in sensor_row["Data Available"].split("to")]
        )
        df = self._undecorated_read_station_data(
            station_id,
            sensor_number,
            duration_code,
            to_date_format(sdate),
            to_date_format(edate),
        )
        return df

    def save_all_stations_info(self):
        """Get all the stations and their metadata and save to a csv files locally"""
        daily_stations = self.read_daily_stations()
        build_job.atomic_to_csv(daily_stations, f"{self.dbase_dir}/cdec_daily_stations.csv")
        realtime_stations = self.read_realtime_stations()
        build_job.atomic_to_csv(realtime_stations, f"{self.dbase_dir}/cdec_realtime_stations.csv")
        stations = self.read_all_stations()
        build_job.atomic_to_csv(stations, f"{self.dbase_dir}/cdec_all_stations.csv")
        sensor_list = self.read_sensor_list()
        build_job.atomic_to_csv(sensor_list, f"{self.dbase_dir}/cdec_sensor_list.csv")
        stations_meta_info = self.read_all_stations_meta_info()
        build_job.atomic_to_csv(stations_meta_info, f"{self.dbase_dir}/cdec_stations_meta_info.csv")
        return stations, sensor_list, stations_meta_info

    @functools.lru_cache(maxsize=8)
    def read_saved_stations_info(self):
        """Read all the stations and their metadata from local csv files"""
        daily_stations = pd.read_csv(f"{self.dbase_dir}/cdec_daily_stations.csv")
        realtime_stations = pd.read_csv(f"{self.dbase_dir}/cdec_realtime_stations.csv")
        stations = pd.read_csv(f"{self.dbase_dir}/cdec_all_stations.csv")
        sensor_list = pd.read_csv(f"{self.dbase_dir}/cdec_sensor_list.csv")
        stations_meta_info = pd.read_csv(
            f"{self.dbase_dir}/cdec_stations_meta_info.csv"
        )
        return stations, sensor_list, stations_meta_info


################# MODULE LEVEL methods ###################################

import tqdm


@functools.lru_cache(maxsize=128)
def read_station_meta_info(stations):
    r = Reader()
    for sid in tqdm.tqdm(stations.ID):
        try:
            r.read_station_meta_info(sid)
        except:
            print(sid)


@functools.lru_cache(maxsize=1024)
def merge_sensors_with_id(stations, sid):
    r = Reader()
    try:
        _, sensors = r.read_station_meta_info(sid)
        sensors["ID"] = sid
        return sensors.merge(stations, on="ID")
    except:
        return pd.DataFrame()


@functools.lru_cache(maxsize=8)
def read_stations_with_meta():
    r = Reader()
    stations = r.read_all_stations()
    stations_with_meta = pd.concat(
        [merge_sensors_with_id(stations, sid) for sid in tqdm.tqdm(stations.ID)], axis=0
    )
    stations_with_meta = stations_with_meta.reset_index()
    stations_with_meta = stations_with_meta.astype({"Sensor Number": int})
    stations_with_meta = stations_with_meta.merge(
        r.read_sensor_list(), left_on="Sensor Number", right_on="Sensor No"
    )
    stations_with_meta = stations_with_meta.drop(columns=["Sensor No"])
    return stations_with_meta


def clear():
    """Clear all LRU caches to free memory"""
    # Clear class method caches
    Reader._read_single_table.cache_clear()
    Reader.read_daily_stations.cache_clear()
    Reader.read_realtime_stations.cache_clear()
    Reader.read_sensor_list.cache_clear()
    Reader.read_all_stations.cache_clear()
    Reader.read_station_meta_info.cache_clear()
    Reader.read_saved_stations_info.cache_clear()

    # Clear module level function caches
    read_station_meta_info.cache_clear()
    merge_sensors_with_id.cache_clear()
    read_stations_with_meta.cache_clear()

    logging.info("All LRU caches cleared")
