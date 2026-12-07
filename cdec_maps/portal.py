"""CDEC Map Explorer as a plugin of ``dms_datastore_portal``.

Installing cdec-maps next to the portal is enough for the app to appear on the
landing page; ``pyproject.toml`` points the entry point group
``dms_datastore_portal.apps`` at ``CDEC_APP``.  This module is imported only by
the portal, so cdec-maps does not depend on it.
"""
from dms_datastore_portal import AppSpec

CDEC_APP = AppSpec(
    title="CDEC Map Explorer",
    description=(
        "Browse California Data Exchange Center stations on a map, filter by "
        "sensor, and plot or tabulate their time series."
    ),
    path="cdec-map-explorer",  # same path the standalone site uses
    tags=["maps", "cdec"],
    icon="map",
    order=50,
    extensions=("gridstack", "tabulator", "codeeditor"),
    factory="cdec_maps.app:make_cdec_app",
    preload="cdec_maps.app:preload",
    on_startup="cdec_maps.app:warm_up",
    ready="cdec_maps.app:is_ready",
)
