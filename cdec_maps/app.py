"""CDEC Map Explorer: the app itself (shared catalog, manager, app factory).

Used by two launchers:

* ``cdecui.py`` -- the standalone server (own cookie and session directory).
* ``cdec_maps.portal`` -- the app as a plugin of ``dms_datastore_portal``, which
  passes an app context (``ctx``) naming the shared cookie and a state directory.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

STANDALONE_COOKIE = "cdec_user_id"

# ---------------------------------------------------------------------------
# Manager factory — called once per unique user session
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _shared_station_catalog():
    """Read the immutable saved station catalog once per server process."""
    from cdec_maps import cdec

    reader = cdec.Reader()
    stations, sensor_list, stations_meta_info = reader.read_saved_stations_info()
    return (
        stations.copy(deep=True),
        sensor_list.copy(deep=True),
        stations_meta_info.copy(deep=True),
    )


def _prepare_station_frame(stations, sensor_list, stations_meta_info):
    """Build the immutable station frame used for all user catalogs."""
    import geopandas as gpd
    import pandas as pd

    stations_meta_info = stations_meta_info[
        (stations_meta_info["Latitude"] >= 30)
        & (stations_meta_info["Latitude"] <= 45)
        & (stations_meta_info["Longitude"] >= -125)
        & (stations_meta_info["Longitude"] <= -110)
    ].copy()
    stations_meta_info = stations_meta_info[
        stations_meta_info["Sensor"].isin(sensor_list["Sensor"].unique())
    ].copy()
    stations_meta_info[["Start Date", "End Date"]] = stations_meta_info[
        "Data Available"
    ].str.split(" to ", expand=True)
    stations_meta_info["End Date"] = stations_meta_info["End Date"].replace(
        "present", pd.to_datetime("today").strftime("%m/%d/%Y")
    )
    stations_meta_info["Start Date"] = pd.to_datetime(
        stations_meta_info["Start Date"], errors="coerce"
    )
    stations_meta_info["End Date"] = pd.to_datetime(
        stations_meta_info["End Date"], errors="coerce"
    )
    stations_meta_info["Source"] = "CDEC"
    stations_meta_info["Sensor Number"] = stations_meta_info[
        "Sensor Number"
    ].astype(str)
    if all(col in stations.columns for col in ["Latitude", "Longitude"]):
        return gpd.GeoDataFrame(
            stations_meta_info,
            geometry=gpd.points_from_xy(
                stations_meta_info["Longitude"],
                stations_meta_info["Latitude"],
                crs="EPSG:4326",
            ),
        )
    return stations_meta_info


@lru_cache(maxsize=1)
def _shared_ui_catalog():
    """Prebuild references once and reuse their immutable data across sessions."""
    from cdec_maps import cdec
    from cdec_maps.cdecuimgr import CDECDataReferenceReader, CDECDataUIManager

    stations, sensor_list, stations_meta_info = _shared_station_catalog()
    geodf = _prepare_station_frame(
        stations, sensor_list, stations_meta_info.copy(deep=True)
    )
    reader = cdec.Reader()
    template = CDECDataUIManager.__new__(CDECDataUIManager)
    template.dfcat = geodf
    template._dvue_reader = CDECDataReferenceReader(reader)
    crs = str(geodf.crs) if hasattr(geodf, "crs") else None
    catalog = template._build_dvue_catalog(crs)
    return geodf, reader, catalog


# ``lru_cache`` is not single-flight: a visitor arriving while the start-up warm-up
# is still building would otherwise build the same catalog a second time.
_CATALOG_LOCK = threading.Lock()


def shared_ui_catalog():
    """The process-wide prebuilt catalog; concurrent first callers share one build."""
    with _CATALOG_LOCK:
        return _shared_ui_catalog()


def build_cdec_manager():
    """Build and return a fresh :class:`~cdec_maps.cdecuimgr.CDECDataUIManager`.

    All heavy I/O (reading station metadata) happens here.  It runs once per
    browser session, in a worker thread (see :mod:`dvue.deferred`), and creates
    no Panel/Bokeh models.
    """
    from cdec_maps.cdecuimgr import CDECDataUIManager

    t0 = time.perf_counter()
    logger.info("build_cdec_manager: cloning shared station catalog …")
    geodf, reader, shared_catalog = shared_ui_catalog()
    logger.info(
        "build_cdec_manager: constructing CDECDataUIManager with %d rows …",
        len(geodf),
    )
    mgr = CDECDataUIManager(
        geodf.copy(deep=True),
        reader,
        shared_catalog=shared_catalog,
    )
    logger.info(
        "build_cdec_manager: done — catalog has %d refs  (total %.1fs)",
        len(mgr._dvue_catalog._references), time.perf_counter() - t0,
    )
    return mgr


@lru_cache(maxsize=None)
def session_manager(cache_dir, cookie_name=STANDALONE_COOKIE):
    """The per-process store of each browser's saved UI state.

    One per (directory, cookie): the standalone server uses its own cookie, the
    portal passes its shared cookie and a per-app directory.
    """
    from dvue.session_persistence import SessionManager

    return SessionManager(cookie_name=cookie_name, cache_dir=Path(cache_dir), persist=True)


def make_cdec_app(ctx=None, session=None):
    """App factory: serve a loading shell now, build the explorer after connect.

    Nothing is stored per request, and the manager's data work runs in a worker
    thread (see :mod:`dvue.deferred`).  There is no in-memory session registry:
    reusing a page built for another Document is unsafe under Panel 1.11, and an
    entry per cookie-less Azure ping would leak a whole dashboard each.

    Hosted by the portal, *ctx* supplies the cookie and a private state directory;
    standalone, the caller passes its own *session*.
    """
    import cartopy.crs as ccrs
    from dvue.dataui import DataUI
    from dvue.deferred import serve_shell_first

    if session is None and ctx is not None:
        session = session_manager(str(ctx.state_dir / "session"), ctx.cookie_name)

    def build_ui(manager):
        return DataUI(
            manager,
            crs=ccrs.PlateCarree(),
            station_id_column="ID",
            initial_map_extent=(-122.65, 37.55, -121.15, 38.75),
        )

    serve_shell_first(
        "CDEC Map Explorer",
        build_cdec_manager,
        build_ui,
        prepare_message="Loading saved CDEC station and sensor metadata...",
        build_message="Building the station table, map, and plot controls...",
        session=session,
    )


# ---------------------------------------------------------------------------
# Portal hooks
# ---------------------------------------------------------------------------

_WARM = {"done": False, "error": None}


def preload(ctx=None):
    """Import the heavy UI modules before the server starts.

    ``cdecuimgr`` calls ``hv.extension`` at import; doing that inside a live
    Bokeh session would orphan models.  Hosted by the portal, the YAML setting
    ``dbase_dir`` says where the saved CDEC data is (default: ``cdec_db`` in the
    working directory, as when running from the repository).
    """
    dbase_dir = (ctx.config.get("dbase_dir") if ctx is not None else None)
    if dbase_dir:
        from cdec_maps import cdec

        os.environ[cdec.DBASE_DIR_ENV] = str(Path(dbase_dir).resolve())
    import dvue.dataui  # noqa: F401
    from cdec_maps import cdecuimgr  # noqa: F401


def warm_up(ctx=None):
    """Prebuild the shared station catalog (runs in the background at start-up)."""
    try:
        logger.info("Prebuilding shared CDEC station catalog …")
        shared_ui_catalog()
    except Exception as exc:
        # Never let a failed warm-up keep /ready at 503 forever (that would become
        # a restart loop); sessions will retry the build and report the error.
        logger.exception("CDEC warm-up failed")
        _WARM["error"] = str(exc) or type(exc).__name__
    finally:
        _WARM["done"] = True


def is_ready(ctx=None):
    if not _WARM["done"]:
        return False, "building the CDEC station catalog"
    if _WARM["error"]:
        return True, f"CDEC warm-up failed ({_WARM['error']}); will retry per session"
    return True, "ready"
