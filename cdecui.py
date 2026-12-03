"""CDEC Map Explorer — pn.serve entry-point with session persistence.

Launch with:
    python cdecui.py [--port 80] [--no-show]
"""
from __future__ import annotations

import argparse
import logging
import time
from functools import lru_cache

logger = logging.getLogger(__name__)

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


def build_cdec_manager():
    """Build and return a fresh :class:`~cdec_maps.cdecuimgr.CDECDataUIManager`.

    All heavy I/O (reading station metadata) happens here.  It runs once per
    browser session, in a worker thread (see :mod:`dvue.deferred`), and creates
    no Panel/Bokeh models.
    """
    from cdec_maps.cdecuimgr import CDECDataUIManager

    t0 = time.perf_counter()
    logger.info("build_cdec_manager: cloning shared station catalog …")
    geodf, reader, shared_catalog = _shared_ui_catalog()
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


_SESSION_MANAGER = None


def _session_manager():
    """The per-process store of each browser's saved UI state (cookie `cdec_user_id`)."""
    global _SESSION_MANAGER
    if _SESSION_MANAGER is None:
        from pathlib import Path
        from dvue.session_persistence import SessionManager

        _SESSION_MANAGER = SessionManager(
            cookie_name="cdec_user_id",
            cache_dir=Path(__file__).parent / ".session_cache",
            persist=True,
        )
    return _SESSION_MANAGER

def make_cdec_app():
    """App factory: serve a loading shell now, build the explorer after connect.

    Nothing is stored per request, and the manager's data work runs in a worker
    thread (see :mod:`dvue.deferred`).  There is no in-memory session registry:
    reusing a page built for another Document is unsafe under Panel 1.11, and an
    entry per cookie-less Azure ping would leak a whole dashboard each.
    """
    import cartopy.crs as ccrs
    from dvue.dataui import DataUI
    from dvue.deferred import serve_shell_first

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
        session=_session_manager(),
    )


# ---------------------------------------------------------------------------
# CLI entry-point
# ---------------------------------------------------------------------------

def main():
    import panel as pn
    from dvue.session_persistence import health_patterns, install_session_handler

    parser = argparse.ArgumentParser(
        description="CDEC Map Explorer — Panel server",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--port", type=int, default=80,
        help="TCP port to serve on",
    )
    parser.add_argument(
        "--address", default="0.0.0.0",
        help="Network address to bind to (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--no-show", action="store_true",
        help="Do not open a browser window automatically",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)-30s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )
    logger.info("Starting CDEC Map Explorer on %s:%s", args.address, args.port)

    pn.extension(
        "gridstack", "tabulator", "codeeditor",
        notifications=True, design="material",
    )

    # Pre-import heavy UI modules before pn.serve() so their module-level
    # hv/pn extension() calls happen outside any live Bokeh session.
    from cdec_maps.cdecuimgr import CDECDataUIManager  # noqa: F401

    logger.info("Prebuilding shared CDEC station catalog …")
    _shared_ui_catalog()

    install_session_handler(cookie_name="cdec_user_id")

    pn.serve(
        {"cdec-map-explorer": make_cdec_app},
        # /health is a plain Tornado route (no session); point the Azure health
        # check path at it so pings never build the app.
        extra_patterns=health_patterns("/health"),
        port=args.port,
        address=args.address,
        allow_websocket_origin=["*"],
        show=not args.no_show,
        keep_alive=30000,
        # Bounded (not Bokeh's 15s default, but not unbounded either): every
        # cookie-less GET / that gets past the platform-ping short-circuit
        # creates a (cheap) shell session that never reconnects. A huge value
        # here let orphaned sessions accumulate forever, leaking memory until
        # the container was OOM-restarted -- killing every real user's
        # connection at once.
        unused_session_lifetime_milliseconds=1_800_000,
        # Bokeh's default (300s) expires the reconnect token after a few
        # minutes idle; the browser's automatic reconnect then fails
        # permanently with "Token is expired" until the page is reloaded.
        session_token_expiration=2_592_000,
    )


if __name__ == "__main__":
    main()
