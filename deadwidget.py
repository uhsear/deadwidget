#!/usr/bin/env python
"""Find the Experience Builder widgets bound to a layer that no longer exists,
or to a layer id that now names another layer, and the Dashboards widgets
bound to data they cannot read.

An Experience Builder widget names its layer by a data source id such as
dataSource_1-18f2a3b4c5d-layer-7-3: the app's web map data source, the web map
layer id, and the sublayer id. A web map edit or a service republish that
removes that sublayer id leaves the id in the widget config. The builder shows
no error, the app loads, and the widget does nothing when a user clicks it in
production. A renumber that gives the old id to another layer still resolves,
so an id that exists is compared with a name recorded for it, when one is.

This tool reads the app configuration, collects the value of every key that
holds a data source id, and checks each one against the data sources the app
declares, the layers the web map holds, and the layers the map and feature
services actually publish. It also audits and compares the two copies of
the app configuration: the item /data, which is the published copy that users
get, and the config/config.json resource, which is the builder's draft and
becomes the item /data the next time an author clicks Publish.

    python deadwidget.py --self-test
    python deadwidget.py app.json --webmap webmap.json --service URL=service.json
    python deadwidget.py app.json --resource config.json --webmap ITEMID=webmap.json
    python deadwidget.py --portal https://org.maps.arcgis.com --item APPITEMID
    python deadwidget.py app.json --webmap webmap.json --out report.json --apply
    python deadwidget.py app.json --webmap webmap.json --service URL=after.json
        --before URL=before.json
    python deadwidget.py dash.json --dashboard --dash-layer ITEMID/0=layer.json
    python deadwidget.py --dashboard --portal https://org.maps.arcgis.com
        --item DASHBOARDITEMID
    python deadwidget.py --portal https://org.maps.arcgis.com --item APPITEMID
        --fields
    python deadwidget.py --buckets buckets.json

A recorded name shows a renumber: the web map's name for a sublayer, or the
service description saved before a republish (--before). A binding whose
name moved to another id is RENUMBERED and fails the run. A name that moved
nowhere is DRIFTED: a rename and a renumber look the same, so the run cannot
call it clean and exits 2. With no recorded name, a layer id is checked by
id only, and the report says so. A web map that hides a sublayer
(visibleLayers) or omits it from a layers array it does not otherwise use
is a WARN: advisory, exit 0.

A message action, or a widget that names its map widget, can point at a widget
that was deleted. That is DANGLING too. --fields also reads each bound layer
and checks the field names a widget asks for.

With --buckets the input is a list of filters that should share out the rows
of one layer, such as the categories of a chart. It counts the rows no filter
keeps and the rows two filters keep.

With --dashboard the input is an ArcGIS Dashboards item's /data. Fourteen
rules check each dataset against the fields its layer publishes, each chart
and table against what its query returns, and each filter action against
its target. BROKEN fails the run, WARN does not.

Read-only. Nothing is written without --apply, and --apply writes only the
report file.

Exit codes: 0 every reference resolves in every copy audited, 1 a dangling
or renumbered reference in either copy, or a BROKEN dashboard finding, 2 an
input could not be read, a reference could not be judged, is DRIFTED, or is
of a kind this tool does not audit, a --before url no reference needed, an
app or dashboard with nothing to check, or the tool could not complete, so
the run proves nothing, 64 usage error. A divergence between the two copies
is reported but does not change the exit code.
"""

from __future__ import print_function

import argparse
import atexit
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# =============================================================================
# CONFIGURATION. Deliberately not flags. Change here, not at the call site.
# =============================================================================

# The environment variable a portal token is read from when --token is absent.
# A token typed on the command line is visible to every process on the
# machine, so the variable is the better habit.
TOKEN_ENV = "DEADWIDGET_TOKEN"

# Seconds to wait for one REST call.
HTTP_TIMEOUT = 60

# Largest body read from one REST call. An app configuration or a web map is
# a small fraction of this, so a larger body is a mistake or an attack.
MAX_BODY_BYTES = 32 * 1024 * 1024

# How many paths are printed under one finding, and how many divergence lines.
SAMPLE = 5

# =============================================================================
# End of CONFIGURATION.
# =============================================================================

# Keys whose string value is a data source id. Measured on real app configs:
# useDataSources entries carry the first three, bookmarks carry
# mapDataSourceId, and the map widget carries initialMapDataSourceID.
ID_KEYS = ("dataSourceId", "mainDataSourceId", "rootDataSourceId",
           "mapDataSourceId", "initialMapDataSourceID")

# Keys whose list holds jimu layer view ids, <map widget id>-<data source id>
# (Esri's JimuLayerView). The Swipe widget stores the first two, the Map
# Layers widget the last two. The keys of the two objects in VIEW_MAPS are
# jimu map view ids of the same shape.
VIEW_KEYS = ("leadingLayersId", "trailingLayersId", "showJimuLayerViewIds",
             "hiddenJimuLayerViewIds")
VIEW_MAPS = ("swipeMapViewList", "customizeLayerOptions")

# Why an entry is INERT: a reference no widget reads, which fails nothing.
MAP_TABLE = ("The table is in MAP mode, so this entry makes no tab. If the "
             "layer was renumbered, its new tab lost the settings in this "
             "entry")
STALE_VIEW = ("No map widget in this app shows this map view, so the widget "
              "never reads the settings kept under it. The builder leaves "
              "them behind when a map widget changes its data source")

# The shape Experience Builder gives the data source ids it generates. A
# configInfo key is read as a data source id only when it has this shape or is
# a declared data source, because other widgets key configInfo by other things.
WIDGET_ID = re.compile(r"^widget_\d+$")

DS_ID_SHAPE = re.compile(r"^(dataSource_\d+|widget_\d+_output)")

# Web map layer types whose sublayers become data sources of their own.
MAPSVC_TYPES = ("ArcGISMapServiceLayer", "ArcGISTiledMapServiceLayer")

# Web map layer types that have child data sources this tool does not model
# (Esri's DataSourceTypes lists SUBTYPE_SUBLAYER and KNOWLEDGE_GRAPH_SUBLAYER).
# A layer with a featureCollection is the third such kind. A child of one is
# NOT AUDITED, never DANGLING: nothing here knows what ids it has.
OPAQUE_TYPES = {"SubtypeGroupLayer": "subtype group layer",
                "KnowledgeGraphLayer": "knowledge graph layer"}

# Data source types that hold layers and have no data views, so
# <main id>-<suffix> under one of them is always a layer reference.
CONTAINER_TYPES = ("WEB_MAP", "WEB_SCENE", "MAP_SERVICE", "FEATURE_SERVICE")

# C0 control characters and DEL. Printed raw, a label could move the cursor,
# clear the screen, or forge a report line such as a clean VERDICT.
CONTROL = re.compile(r"[\x00-\x1f\x7f]")

# A service url, and the layer index when the url names one layer.
SERVICE_URL = re.compile(r"^(.*/(?:FeatureServer|MapServer))(?:/(\d+))?$",
                         re.IGNORECASE)

# The scheme and the user:password@ of a url. The authority ends at the first
# slash, so an @ in a path or query is not userinfo.
USERINFO = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/]*@")

ITEM_ID = re.compile(r"^[0-9a-fA-F]{32}$")

OK = "OK"
DANGLING = "DANGLING"
UNJUDGED = "UNJUDGED"
INERT = "INERT"
NOT_AUDITED = "NOT AUDITED"
# The id exists, but a recorded name shows that it now names another layer.
RENUMBERED = "RENUMBERED"
# The id exists, and its name changed. Nothing shows where the old name went.
DRIFTED = "DRIFTED"
# The id exists, but the web map hides or omits the sublayer, so a widget that
# queries only visible sublayers sends no request for it. Advisory.
WARN = "WARN"
# The id exists, and a filter is bound to it, but the layer's scale range
# hides it at the scale the app opens at. The filter changes nothing a user
# can see. Advisory.
HIDDEN = "OUT OF SCALE"

# The reason of an OK verdict reached by id alone, with no name to compare.
ID_ONLY = "id only"

# Print order, worst first.
RANK = {DANGLING: 0, RENUMBERED: 1, UNJUDGED: 2, NOT_AUDITED: 3, DRIFTED: 4,
        WARN: 5, HIDDEN: 6, INERT: 7, OK: 8}

# Where a Filter widget keeps the data source of one filter. Esri documents
# no saved key names for the widget, so this is a convention to check against
# your own app (README, Limits).
FILTER_REF = re.compile(r"\.filterItems\[\d+\]\.dataSource\.dataSourceId$")

# The only url schemes fetched. urllib also opens file: and ftp: urls, and a
# file: url with a host is an SMB connection on Windows. Service urls come
# from web map data that another organization can own.
WEB_SCHEMES = ("http", "https")

# The item /data is what users get. config/config.json is the builder's draft:
# the builder writes it on Save and copies it to /data on Publish (Esri
# solution.js issue 660).
DATA = "published copy"
RESOURCE = "builder draft"


class Unread(Exception):
    """An input that could not be read. Never mistaken for an empty one."""


class Ref(object):
    """One data source id found in an app configuration."""

    def __init__(self, dsid, path, owner, inert=""):
        self.dsid = dsid
        self.path = path
        self.owner = owner
        # Why no widget reads this entry, or "". A DANGLING verdict on an
        # inert reference is reported as INERT with this reason.
        self.inert = inert
        # True for the data source of a Filter widget's filter.
        self.filtered = bool(FILTER_REF.search(path))


class Verdict(object):
    """What one data source id resolves to. need is a service still to read."""

    def __init__(self, status, reason="", need=None):
        self.status = status
        self.reason = reason
        self.need = need


class Published(frozenset):
    """The layer ids a service publishes. names maps a layer's own id to its
    name. before is the same map from the service as it was before a
    republish (--before), or None."""

    names = {}
    before = None
    # ranges maps a layer id to the (minScale, maxScale) the service publishes
    # for it, left out when it sets none. parent maps a layer id to its group
    # sublayer's id.
    ranges = {}
    parent = {}


# ---------------------------------------------------------- decision core

class WebMapIndex(tuple):
    """index_webmap's (entries, mapsvc). scale is the scale of the web map's
    initial viewpoint, or 0 when it records none."""

    scale = 0


def payload_error(doc):
    """The message of an ArcGIS error body, or None.

    A portal answers a missing item or an expired token with HTTP 200 and an
    error object. Read as data, that object has no layers and no widgets, and
    every reference would resolve against nothing.
    """
    if isinstance(doc, dict) and isinstance(doc.get("error"), dict):
        err = doc["error"]
        return "error %s: %s" % (err.get("code"), err.get("message") or "")
    return None


def check_app(doc):
    """Raise Unread unless doc is an Experience Builder app configuration."""
    problem = payload_error(doc)
    if problem:
        raise Unread(problem)
    if (not isinstance(doc, dict) or not isinstance(doc.get("widgets"), dict)
            or not isinstance(doc.get("dataSources"), dict)):
        # A file with no widgets would audit zero references and pass. That
        # is the vacuous pass, so a document of the wrong kind is unread.
        raise Unread("not an Experience Builder app configuration: it has no "
                     "widgets and dataSources objects")
    return doc


def service_root(url):
    """(service url, layer index or None) for a service url, else (None, None).

    The query string is dropped: a secured layer url can carry a token in it,
    and the same service must match however the url was written.
    """
    if not isinstance(url, str):
        return None, None
    bare = strip_userinfo(url).split("?", 1)[0].split("#", 1)[0].rstrip("/")
    match = SERVICE_URL.match(bare)
    if not match:
        return None, None
    return match.group(1), match.group(2)


def hide_userinfo(text, url):
    """text with the user:password of url, wherever it is quoted, as ***."""
    match = USERINFO.match(url)
    if match:
        userinfo = match.group(0)[len(match.group(1)):-1]
        text = text.replace(userinfo, "***")
        # urllib quotes the password alone in "nonnumeric port: 'PW@host'".
        password = userinfo.partition(":")[2]
        if password:
            text = text.replace(password, "***")
    return text


def strip_userinfo(url):
    """url without a user:password@ in front of its host. Nothing prints or
    reports a url with one, and urllib does not send it."""
    return USERINFO.sub(r"\1", url)


def service_ids(doc):
    """The layer and table ids a service description publishes, as strings.

    A nested sublayer is there twice: as its own id, 4, and as the chain
    of ids from its top-level group down, 3-4. Experience Builder names a
    nested sublayer both ways: one saved configuration used the first form,
    and another used the second.
    """
    problem = payload_error(doc)
    if problem:
        raise Unread(problem)
    if not isinstance(doc, dict) or not any(
            isinstance(doc.get(key), list) for key in ("layers", "tables")):
        raise Unread("not a map or feature service description")
    ids = set()
    parent = {}
    names = {}
    ranges = {}
    for key in ("layers", "tables"):
        entries = doc.get(key)
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("id") is not None:
                ids.add("%s" % (entry["id"],))
                limits = ScaleRange((scale_value(entry.get("minScale")),
                                     scale_value(entry.get("maxScale"))))
                if any(limits):
                    ranges["%s" % (entry["id"],)] = limits
                if isinstance(entry.get("name"), str):
                    names["%s" % (entry["id"],)] = entry["name"]
                if entry.get("parentLayerId") is not None:
                    parent["%s" % (entry["id"],)] = "%s" % (
                        entry["parentLayerId"],)
    for lid in list(ids):
        chain = [lid]
        up = parent.get(lid)
        # A parent that is not published, such as -1, ends the chain, and
        # so does a loop in a malformed description.
        while up in ids and up not in chain:
            chain.insert(0, up)
            up = parent.get(up)
        ids.add("-".join(chain))
    if not ids:
        # A secured service answers an anonymous read with an empty layer
        # list. Read as "publishes nothing", every sublayer bound to it would
        # be reported dangling when the truth is that nobody could look.
        raise Unread("the service lists no layers and no tables, which is "
                     "what a secured service returns to an anonymous read")
    out = Published(ids)
    out.names = names
    out.ranges = ranges
    out.parent = parent
    return out


def overhaul(doc):
    """The sublayer ids a layers array decides, or None when it decides none.

    doc is a web map layer or a Map Image Layer item's /data. The ArcGIS JS
    API builds the sublayers from such an array alone only when an entry
    carries a minScale (isSublayerOverhaul in @arcgis/core sublayerUtils.js).
    Without one, as Map Viewer Classic writes it, the array only overrides
    the service's sublayers by id, so the service decides. The web map is
    tried after the item, and the last array that decides wins
    (createSublayersForOrigin in @arcgis/core SublayersOwner.js).
    """
    subs = doc.get("layers") if isinstance(doc, dict) else None
    subs = [s for s in subs if isinstance(s, dict)] \
        if isinstance(subs, list) else []
    if any(s.get("minScale") is not None or (
            isinstance(s.get("layerDefinition"), dict) and
            s["layerDefinition"].get("minScale") is not None)
            for s in subs):
        return frozenset("%s" % (s.get("id"),) for s in subs)
    return None


def _id_list(value):
    """The ids in a list as strings, or None when value is no list."""
    if not isinstance(value, list):
        return None
    return frozenset("%s" % (v,) for v in value)


def sublayer_names(layer):
    """{sublayer id: (name, drawn id)} from a map service layer's layers array.

    The web map specification gives each entry a name ("The name of the
    layer"), apart from its title, and a layerDefinition.source of type
    mapLayer whose mapLayerId is "the current map layer's id". So name is the
    service layer the author added, and mapLayerId the one the entry draws.
    Either can be absent; drawn is then the entry's own id.
    """
    out = {}
    subs = layer.get("layers")
    for sub in subs if isinstance(subs, list) else []:
        if not isinstance(sub, dict) or sub.get("id") is None:
            continue
        sid = "%s" % (sub["id"],)
        ldef = sub.get("layerDefinition")
        source = ldef.get("source") if isinstance(ldef, dict) else None
        drawn = sid
        if isinstance(source, dict) and source.get("type") == "mapLayer" \
                and source.get("mapLayerId") is not None:
            drawn = "%s" % (source["mapLayerId"],)
        name = sub.get("name")
        out[sid] = (name if isinstance(name, str) and name.strip() else None,
                    drawn)
    return out


def scale_value(value):
    """value as a scale denominator, or 0 when it is none: a web map writes
    0 for no limit, and anything that is not a positive number is no limit."""
    return value if isinstance(value, (int, float)) and not isinstance(
        value, bool) and 0 < value < float("inf") else 0


class ScaleRange(tuple):
    """(minScale, maxScale), 0 for none. explicit says, for each end, that the
    web map wrote a number there, a 0 included: a written 0 may be an
    override of the range the service publishes."""

    explicit = (False, False)


NO_RANGE = ScaleRange((0, 0))


def scale_written(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and 0 <= value < float("inf")


def scale_range(layer):
    """The ScaleRange of a web map layer or sublayer entry.
    The value on the entry wins over the one in its layerDefinition."""
    ldef = layer.get("layerDefinition")
    ldef = ldef if isinstance(ldef, dict) else {}
    keys = ("minScale", "maxScale")
    out = ScaleRange(scale_value(layer.get(key)) or scale_value(ldef.get(key))
                     for key in keys)
    out.explicit = tuple(scale_written(layer.get(key)) or
                         scale_written(ldef.get(key)) for key in keys)
    return out


def sublayer_ranges(layer):
    """{sublayer id: (minScale, maxScale)} from a layers array."""
    out = {}
    subs = layer.get("layers")
    for sub in subs if isinstance(subs, list) else []:
        if isinstance(sub, dict) and sub.get("id") is not None:
            out["%s" % (sub["id"],)] = scale_range(sub)
    return out


def same_name(a, b):
    return a.strip().lower() == b.strip().lower()


def renumbered(got, sid, what, hint=None):
    """OK, RENUMBERED or DRIFTED for a layer id the service publishes.

    The id alone cannot show a renumber: after a republish that inserts a
    layer, the old id can still exist and name another layer. A recorded
    name can. It comes from the web map's sublayer entry (hint) or from the
    service before the republish (Published.before). A name that is now
    published under another id is a renumber. A name that is nowhere is
    drift: a rename or a renumber, and nothing here tells which.
    """
    leaf = sid.split("-")[-1]
    expected, drawn = hint if hint else (None, leaf)
    source = "the web map"
    if drawn != leaf:
        # The entry draws another service layer, so the widget reads that.
        if drawn not in got:
            return Verdict(DANGLING, "%s: its web map entry draws service "
                           "layer %s (layerDefinition.source.mapLayerId), "
                           "which the service no longer publishes"
                           % (what, drawn))
        if expected and leaf in got.names and \
                same_name(expected, got.names[leaf]) and \
                drawn in got.names and \
                not same_name(expected, got.names[drawn]):
            return Verdict(RENUMBERED, "%s: its web map entry carries the name "
                           "'%s' of service layer %s but draws layer %s, "
                           "'%s' (layerDefinition.source.mapLayerId), so the "
                           "widget reads the wrong layer"
                           % (what, expected, leaf, drawn, got.names[drawn]))
    if expected is None and got.before is not None:
        expected = got.before.get(leaf)
        source = "the service before the republish (--before)"
    actual = got.names.get(drawn)
    if expected is None or actual is None:
        # Existence only: no recorded name was there to compare.
        return Verdict(OK, ID_ONLY)
    if same_name(expected, actual):
        return Verdict(OK)
    moved = sorted((lid for lid in got.names if lid != drawn and
                    same_name(got.names[lid], expected)), key=_id_order)
    if moved:
        return Verdict(RENUMBERED, "%s: %s calls it '%s', and the service now "
                       "publishes '%s' as layer %s. Layer %s is now '%s', so "
                       "the widget reads the wrong layer"
                       % (what, source, expected, expected,
                          " and ".join(moved), drawn, actual))
    return Verdict(DRIFTED, "%s: %s calls it '%s' and the service calls it "
                   "'%s'. A rename or a renumber: no layer the service "
                   "publishes carries the old name" % (what, source, expected,
                                                       actual))


def _id_order(lid):
    return (len(lid), lid)


def item_data(doc):
    """The sublayer ids a Map Image Layer item's /data decides, or an empty
    set when it decides none. An item with no data answers with an empty
    body, which http_json and read_json_file return as None."""
    problem = payload_error(doc)
    if problem:
        raise Unread(problem)
    return overhaul(doc) or frozenset()


def index_webmap(doc):
    """Every child data source id suffix a web map can produce.

    Returns (entries, mapsvc). entries maps a suffix to its layer, with the
    (service, index) pair to confirm against when the layer url names one
    layer. mapsvc maps a map service layer's suffix to its sublayer rules.

    A child data source id is the parent's id, a dash, and the child's own id
    (Esri's DataSourceConstructorOptions.jimuChildId). So a group layer's child
    is <group>-<child>. A nested map service sublayer was measured in two
    forms, <layer>-<sublayer> and <layer>-<group sublayer>-<sublayer>, and
    service_ids publishes both.

    A map service layer added from a Map Image Layer item gets its sublayers
    from that item's /data when the web map's own array does not decide them,
    so mapsvc names the item to read.
    """
    problem = payload_error(doc)
    if problem:
        raise Unread(problem)
    if not isinstance(doc, dict) or not isinstance(
            doc.get("operationalLayers"), list):
        raise Unread("not a web map: it has no operationalLayers array")
    entries = {}
    mapsvc = {}

    def add(layer, prefix, kind, groups=()):
        if not isinstance(layer, dict) or not layer.get("id"):
            return
        suffix = "%s%s" % (prefix, layer["id"])
        title = layer.get("title") or layer.get("name") or suffix
        ltype = layer.get("layerType") or ""
        root, index = service_root(layer.get("url"))
        opaque = OPAQUE_TYPES.get(ltype)
        if isinstance(layer.get("featureCollection"), dict):
            opaque = "feature collection"
        entries[suffix] = {"kind": kind, "title": title, "check": None,
                           "opaque": opaque, "range": scale_range(layer),
                           "groups": groups}
        if ltype == "GroupLayer":
            children = layer.get("layers")
            inside = groups + (("group layer '%s'" % title,
                                entries[suffix]["range"]),)
            for child in children if isinstance(children, list) else []:
                add(child, suffix + "-", "layer", inside)
        elif ltype in MAPSVC_TYPES:
            listed = overhaul(layer)
            item = layer.get("itemId")
            item = item if listed is None and isinstance(item, str) \
                and ITEM_ID.match(item) else None
            mapsvc[suffix] = {"title": title, "url": root, "listed": listed,
                              "item": item, "named": sublayer_names(layer),
                              "shown": _id_list(layer.get("visibleLayers")),
                              "range": scale_range(layer),
                              "ranges": sublayer_ranges(layer),
                              "groups": groups}
        elif index is not None:
            entries[suffix]["check"] = (root, index)

    for layer in doc["operationalLayers"]:
        add(layer, "", "layer")
    tables = doc.get("tables")
    for table in tables if isinstance(tables, list) else []:
        add(table, "", "table")
    out = WebMapIndex((entries, mapsvc))
    state = doc.get("initialState")
    view = state.get("viewpoint") if isinstance(state, dict) else None
    if isinstance(view, dict):
        out.scale = scale_value(view.get("scale"))
    return out


def member(url, sid, services, what, hint=None):
    """Is layer sid published by the service at url, and is it still the
    layer it was? hint is (name, drawn id) from the web map, or None."""
    got = services.get(url)
    if got is None:
        return Verdict(UNJUDGED, "service %s has not been read" % url, url)
    if isinstance(got, str):
        return Verdict(UNJUDGED, "service %s could not be read: %s"
                       % (url, got))
    if not isinstance(got, Published):
        got = Published(got)
    if sid in got or (hint and hint[1] != sid.split("-")[-1]):
        return renumbered(got, sid, what, hint)
    return Verdict(DANGLING, "%s: the service %s no longer publishes layer %s"
                   % (what, url, sid))


def map_service_of(child, mapsvc):
    """The suffix of the map service layer that owns child, else None. The
    longest wins, and the dash is part of the match."""
    best = None
    for lid in mapsvc:
        if child.startswith(lid + "-") and (best is None
                                            or len(lid) > len(best)):
            best = lid
    return best


def judge_child(child, index, services):
    """Resolve the part of an id after the web map data source id."""
    entries, mapsvc = index
    entry = entries.get(child)
    if entry is not None:
        if entry["check"]:
            return member(entry["check"][0], entry["check"][1], services,
                          "%s '%s'" % (entry["kind"], entry["title"]))
        return Verdict(OK)
    # Whole ids at dash boundaries only. A substring test finds layer-25-1
    # inside layer-25-15 and reports a reference that exists as dangling.
    best = map_service_of(child, mapsvc)
    if best is None:
        for lid in sorted(entries):
            entry = entries[lid]
            if entry["opaque"] and child.startswith(lid + "-"):
                return Verdict(NOT_AUDITED, "children of the %s '%s' are not "
                               "audited" % (entry["opaque"], entry["title"]))
        return Verdict(DANGLING, "the web map has no layer or table with id "
                       "%s" % child)
    sid = child[len(best) + 1:]
    layer = mapsvc[best]
    what = "sublayer %s of '%s'" % (sid, layer["title"])
    chain = sid.split("-")
    if not all(part.isdigit() for part in chain):
        return Verdict(DANGLING, "%s: a sublayer id is a number, or a chain "
                       "of numbers from a top-level group sublayer down"
                       % what)
    listed = layer["listed"]
    source = "the web map's layers array for this service"
    if layer["item"]:
        key = ("item", layer["item"])
        got = services.get(key)
        if got is None:
            return Verdict(UNJUDGED, "layer item %s has not been read"
                           % layer["item"], key)
        if isinstance(got, str):
            return Verdict(UNJUDGED, "%s: its layer item %s could not be "
                           "read: %s" % (what, layer["item"], got))
        if got:
            listed = got
            source = "the layers array of its layer item %s" % layer["item"]
    if listed is not None and not listed.issuperset(chain):
        return Verdict(DANGLING, "%s: %s sets scale ranges and omits it, so it "
                       "never exists in the browser" % (what, source))
    if not layer["url"]:
        return Verdict(UNJUDGED, "%s: the web map layer has no service url to "
                       "confirm it against" % what)
    got = member(layer["url"], sid, services, what,
                 layer["named"].get(chain[-1]))
    if got.status != OK or len(chain) > 1:
        return got
    return hidden(layer, chain[0], what, got)


def hidden(layer, leaf, what, ok):
    """WARN when the web map hides or omits a top-level sublayer that exists.

    Both are advisory. A present visibleLayers array lists the sublayers
    shown when the map loads (an absent one leaves it to the service), and
    a widget that queries only visible sublayers, such as Near Me, sends no
    request for a hidden one. A layers array that omits the sublayer and
    sets no scale range is not trusted by the JS API (see overhaul), but
    one observation of a running app found the sublayer missing. A nested
    sublayer is not judged.
    """
    shown = layer["shown"]
    if shown is not None and leaf not in shown:
        return Verdict(WARN, "%s: the web map's visibleLayers for this "
                       "service omits it, so it is hidden when the map "
                       "loads, and a widget that queries only visible "
                       "sublayers sends no request for it" % what)
    if layer["named"] and leaf not in layer["named"]:
        return Verdict(WARN, "%s: the web map's layers array for this "
                       "service omits it. The service decides, because no "
                       "entry sets a scale range, but a running app was "
                       "seen to drop such a sublayer" % what)
    return ok


def layer_ranges(child, index):
    """[(what, minScale, maxScale)] for each scale range that can hide a web
    map layer or sublayer, from the layer and from its own layers entry. A
    range that sets no limit is left out. child resolved, so one of the two
    owns it."""
    entries, mapsvc = index
    entry = entries.get(child)
    if entry is not None:
        found = [("layer '%s'" % entry["title"], entry["range"])]
    else:
        best = map_service_of(child, mapsvc)
        layer = mapsvc[best]
        sid = child[len(best) + 1:].split("-")[-1]
        found = [("layer '%s'" % layer["title"], layer["range"]),
                 ("sublayer %s of '%s'" % (sid, layer["title"]),
                  layer["ranges"].get(sid, NO_RANGE))]
    return [(what, lo, hi) for what, (lo, hi) in found if lo or hi]


def service_ranges(url, lid, written, services):
    """([(what, lo, hi)], [(what, lo, hi, why)]) for the range the service
    publishes for layer lid at url, and for the group sublayers above it.

    The first list is firm: the web map writes no number for that end, so
    the layer takes the service's range. The second is doubtful. It holds an
    end where the web map writes 0, which may override the service, and a
    group sublayer's range, which may or may not reach its children. Neither
    is checked against the SDK (README, Limits). written is the web map's
    ScaleRange for the layer.
    """
    got = services.get(url)
    if not isinstance(got, Published):
        return [], []
    firm, doubt = [], []
    mine = got.ranges.get(lid)
    if mine:
        sure = [0, 0]
        unsure = [0, 0]
        for end in (0, 1):
            if mine[end] and not written[end]:
                (unsure if written.explicit[end] else sure)[end] = mine[end]
        what = "layer %s of the service at %s" % (lid, url)
        if any(sure):
            firm.append((what, sure[0], sure[1]))
        if any(unsure):
            doubt.append((what, unsure[0], unsure[1], "The web map writes 0 "
                          "for that end, and whether 0 overrides the "
                          "service's range is not checked"))
    seen = [lid]
    up = got.parent.get(lid)
    while up in got and up not in seen:
        seen.append(up)
        if got.ranges.get(up):
            doubt.append(("group sublayer %s of the service at %s" % (up, url),
                          got.ranges[up][0], got.ranges[up][1],
                          "Whether a group sublayer's range reaches its "
                          "children is not checked"))
        up = got.parent.get(up)
    return firm, doubt


def inherited_ranges(child, index, services):
    """(firm, doubtful) ranges that can hide a web map layer or sublayer and
    are not written on it: the ones its service publishes, and the ones on the
    group layers and group sublayers above it. See service_ranges."""
    entries, mapsvc = index
    entry = entries.get(child)
    if entry is not None:
        firm, doubt = [], []
        if entry["check"]:
            firm, doubt = service_ranges(entry["check"][0], entry["check"][1],
                                         entry["range"], services)
        groups = entry["groups"]
    else:
        best = map_service_of(child, mapsvc)
        layer = mapsvc[best]
        sid = child[len(best) + 1:].split("-")[-1]
        firm, doubt = service_ranges(layer["url"], sid,
                                     layer["ranges"].get(sid, NO_RANGE),
                                     services)
        groups = layer["groups"]
    for what, (lo, hi) in groups:
        if lo or hi:
            doubt.append((what, lo, hi, "Whether a group layer's range "
                          "reaches its children is not checked"))
    return firm, doubt


def custom_view(app):
    """True when a widget keeps a custom initial map view of its own, which
    replaces the web map's. Esri documents the option in the builder, not the
    keys it saves, so these are the names the builder's source uses."""
    for widget in app["widgets"].values():
        config = widget.get("config") if isinstance(widget, dict) else None
        if isinstance(config, dict) and (config.get("isUseCustomMapState")
                                         or config.get("initialMapState")):
            return True
    return False


def app_scale(app, index, override):
    """(scale, where it came from) for the app's first view; 0 when unknown.
    --app-scale wins. A web map viewpoint that records only an extent gives
    no scale: the scale then depends on the size of the window."""
    if override:
        return override, "--app-scale"
    if custom_view(app):
        return 0, ("a map widget sets its own initial view, which is not "
                   "read")
    if index.scale:
        return index.scale, "the web map's initial viewpoint"
    return 0, ("the web map's initial viewpoint records an extent or "
               "nothing, and an extent gives a scale only for a known window "
               "size")


def scale_check(dsid, app, webmaps, override, services=None):
    """For a filter's data source that resolved: HIDDEN when a scale range
    hides the layer at the app's scale, UNJUDGED when a range is set and the
    scale is not known, or when only a range that may not apply hides it,
    else None. The range comes from the web map, from the service it draws
    (services, when that was read), and from the groups above the layer."""
    datasources = app["dataSources"]
    root, child = split_root(dsid, datasources)
    if child is None or datasources[root].get("type") != "WEB_MAP":
        return None
    index = webmaps[datasources[root]["itemId"]]
    firm, doubt = inherited_ranges(child, index, services or {})
    ranges = layer_ranges(child, index) + firm
    if not (ranges or doubt):
        return None
    scale, source = app_scale(app, index, override)
    if not scale:
        return Verdict(UNJUDGED, "%s sets a scale range, and the scale the "
                       "app opens at is not known: %s. Give --app-scale"
                       % ((ranges or doubt)[0][0], source))
    for what, lo, hi in ranges:
        if lo and scale > lo:
            return Verdict(HIDDEN, "%s is not drawn at 1:%.0f (%s), because "
                           "its minimum scale is 1:%.0f. A filter on it "
                           "changes nothing a user can see until they zoom "
                           "in" % (what, scale, source, lo))
        if hi and scale < hi:
            return Verdict(HIDDEN, "%s is not drawn at 1:%.0f (%s), because "
                           "its maximum scale is 1:%.0f. A filter on it "
                           "changes nothing a user can see until they zoom "
                           "out" % (what, scale, source, hi))
    for what, lo, hi, why in doubt:
        if (lo and scale > lo) or (hi and scale < hi):
            limits = " and ".join(
                text % value for text, value in (
                    ("a minimum scale of 1:%.0f", lo),
                    ("a maximum scale of 1:%.0f", hi)) if value)
            return Verdict(UNJUDGED, "%s has %s, which would hide the layer "
                           "at 1:%.0f (%s). %s. Look at the app at that "
                           "scale" % (what, limits, scale, source, why))
    return None


def split_root(dsid, datasources):
    """(declared data source, child suffix or None), or (None, None)."""
    if dsid in datasources:
        return dsid, None
    best = None
    for key in datasources:
        # The dash is part of the test: dataSource_10-x is not a child of
        # dataSource_1.
        if dsid.startswith(key + "-") and (best is None
                                           or len(key) > len(best)):
            best = key
    if best is None:
        return None, None
    return best, dsid[len(best) + 1:]


def judge(dsid, datasources, webmaps, services):
    """Resolve one data source id against the app, its web maps and services.

    webmaps maps a web map item id to index_webmap's result, or to the reason
    it could not be read. services maps a service url to the set of ids it
    publishes, or to the reason it could not be read.
    """
    root, child = split_root(dsid, datasources)
    if root is None:
        return Verdict(DANGLING, "not a data source this app declares")
    ds = datasources[root] if isinstance(datasources[root], dict) else {}
    dtype = ds.get("type") or ""
    if child is None:
        # Whatever its type, a data source whose url names one layer of a
        # map or feature service is gone when the service drops that layer.
        url, index = service_root(ds.get("url"))
        if not ds.get("isOutputFromWidget") and index is not None:
            return member(url, index, services, "data source %s" % root)
        return Verdict(OK)
    if dtype == "WEB_MAP":
        item = ds.get("itemId")
        if not isinstance(item, str) or not item:
            return Verdict(UNJUDGED, "data source %s names no web map item id"
                           % root)
        got = webmaps.get(item)
        if isinstance(got, tuple):
            return judge_child(child, got, services)
        return Verdict(UNJUDGED, "web map %s could not be read: %s"
                       % (item, got or "it was never fetched"))
    if dtype in ("FEATURE_SERVICE", "MAP_SERVICE"):
        url = service_root(ds.get("url"))[0]
        if not url:
            return Verdict(UNJUDGED, "data source %s has no service url" % root)
        return member(url, child, services, "data source %s" % root)
    return Verdict(NOT_AUDITED, "children of a %s data source are not audited"
                   % (dtype or "untyped"))


def _owner(key, value):
    if isinstance(value, dict) and isinstance(value.get("label"), str) \
            and value["label"]:
        return "%s (%s)" % (key, value["label"])
    return key


def collect_refs(app):
    """Every data source id in an app configuration, with where it sits.

    The value of an id key is a reference and so is a configInfo key, and a
    layer or map view id with its widget id stripped. Nothing else is: a
    table's layersConfig id is a data source id with a suffix glued on, and
    matching text inside it is how a check invents defects.
    """
    datasources = app.get("dataSources") or {}
    found = []
    # The map views that exist: <map widget id>-<data source id> for each
    # data source a widget uses. A Swipe or Map Layers block keyed by any
    # other map view is left over, and the widget reads only the block of a
    # map view that exists (Esri's JimuLayerView).
    views = set()
    widgets = app.get("widgets")
    for wid in widgets if isinstance(widgets, dict) else {}:
        widget = widgets[wid] if isinstance(widgets[wid], dict) else {}
        uses = widget.get("useDataSources")
        for use in uses if isinstance(uses, list) else []:
            if isinstance(use, dict) and isinstance(use.get("dataSourceId"),
                                                    str):
                views.add("%s-%s" % (wid, use["dataSourceId"]))

    def container(dsid):
        ds = datasources.get(dsid)
        return isinstance(ds, dict) and ds.get("type") in CONTAINER_TYPES

    def walk(node, path, owner, inert):
        if isinstance(node, dict):
            main = node.get("mainDataSourceId")
            view_id = node.get("dataViewId")
            table_map = node.get("tableMode") == "MAP"
            for key in node:
                value = node[key]
                sub = "%s.%s" % (path, key)
                if key in ID_KEYS and isinstance(value, str) and value:
                    # <main>-<view> is a data view of main, and main is
                    # judged on its own key (Esri's UseDataSource). A view
                    # id is one word such as "selection", never a number:
                    # <main>-99 under a map service main is sublayer 99.
                    # A web map or a service has no data views: the suffix
                    # under one of them is a layer, and it is judged.
                    rest = None
                    if (key == "dataSourceId" and isinstance(main, str)
                            and main and value.startswith(main + "-")
                            and not container(main)):
                        rest = value[len(main) + 1:]
                    if isinstance(view_id, str) and view_id:
                        view = rest == view_id
                    else:
                        view = (rest is not None and "-" not in rest
                                and not rest.isdigit())
                    if not view:
                        found.append(Ref(value, sub, owner, inert))
                if key == "configInfo" and isinstance(value, dict):
                    for ckey in value:
                        if ckey in datasources or DS_ID_SHAPE.match(ckey):
                            found.append(Ref(ckey, "%s{%s}" % (sub, ckey),
                                             owner, inert))
                # A view id is the map widget id, a dash, and the data source
                # id. Widget ids hold no dash, so the rest is judged.
                if key in VIEW_KEYS and isinstance(value, list):
                    for pos, vid in enumerate(value):
                        if isinstance(vid, str) and vid:
                            found.append(Ref(vid.split("-", 1)[-1], "%s[%d]"
                                             % (sub, pos), owner, inert))
                if key in VIEW_MAPS and isinstance(value, dict):
                    # A stale block is one INERT note at most. What is
                    # inside it is never read, so it is not collected.
                    for vkey in value:
                        stale = "" if vkey in views else STALE_VIEW
                        found.append(Ref(vkey.split("-", 1)[-1], "%s{%s}"
                                         % (sub, vkey), owner,
                                         inert or stale))
                        if not stale:
                            walk(value[vkey], "%s.%s" % (sub, vkey), owner,
                                 inert)
                    continue
                # A table in MAP mode makes one tab per map layer and uses a
                # layersConfig entry only for the layer whose id it names
                # (read from the Table widget's code). A stale entry makes no
                # tab, so it does not fail the run.
                walk(value, sub, owner, inert or (
                    MAP_TABLE if table_map and key == "layersConfig" else ""))
        elif isinstance(node, list):
            for pos, value in enumerate(node):
                walk(value, "%s[%d]" % (path, pos), owner, inert)

    for key in app:
        value = app[key]
        if isinstance(value, dict):
            for sub in value:
                walk(value[sub], "%s.%s" % (key, sub),
                     _owner(sub, value[sub]), "")
        else:
            walk(value, key, key, "")
    return found


def objects(app):
    """(path, owner, object) for every object in an app configuration."""
    def walk(node, path, owner):
        if isinstance(node, dict):
            yield path, owner, node
            for key in node:
                for found in walk(node[key], "%s.%s" % (path, key), owner):
                    yield found
        elif isinstance(node, list):
            for pos, value in enumerate(node):
                for found in walk(value, "%s[%d]" % (path, pos), owner):
                    yield found

    for key in app:
        for sub in app[key] if isinstance(app[key], dict) else {}:
            value = app[key][sub]
            for found in walk(value, "%s.%s" % (key, sub), _owner(sub, value)):
                yield found


def lost_widgets(app):
    """[(Ref, Verdict)] for every id that names a widget the app lacks.

    A message action keeps the widget it listens to and the widget it acts on.
    A widget such as a table keeps the map widgets it works with. A layout
    keeps the widget of each cell, and an empty cell fails nothing.
    """
    out = []
    for path, owner, node in objects(app):
        maps = node.get("useMapWidgetIds")
        named = [(key, node.get(key)) for key in ("widgetId",
                                                  "messageWidgetId")]
        named += [("useMapWidgetIds[%d]" % pos, value) for pos, value
                  in enumerate(maps if isinstance(maps, list) else [])]
        for key, wid in named:
            if not isinstance(wid, str) or not WIDGET_ID.match(wid) \
                    or wid in app["widgets"]:
                continue
            verdict = Verdict(DANGLING, "this app has no widget with that id")
            if path.startswith("layouts."):
                verdict = Verdict(INERT, "this app has no widget with that "
                                         "id, so the layout cell is empty")
            out.append((Ref(wid, "%s.%s" % (path, key), owner), verdict))
    return out


def field_uses(app):
    """[(data source id, field names, path, owner)] of the fields each widget
    asks for. A data view's fields are those of the data source it is a view
    of, so the main id is used when there is one."""
    out = []
    for path, owner, node in objects(app):
        dsid = node.get("mainDataSourceId") or node.get("dataSourceId")
        names = _names(node.get("fields"))
        if isinstance(dsid, str) and names:
            out.append((dsid, names, path + ".fields", owner))
    return out


def layer_url(dsid, datasources, webmaps):
    """The url of the layer a data source id names, or None when no layer
    description says what fields it has, as for a widget's output."""
    root, child = split_root(dsid, datasources)
    ds = datasources.get(root)
    ds = ds if isinstance(ds, dict) else {}
    url, index = service_root(ds.get("url"))
    if child is None:
        found = (url, index) if not ds.get("isOutputFromWidget") else None
    elif ds.get("type") == "WEB_MAP":
        got = webmaps.get(ds.get("itemId"))
        if not isinstance(got, tuple):
            return None
        entries, mapsvc = got
        found = entries[child]["check"] if child in entries else None
        best = None if found else map_service_of(child, mapsvc)
        if best:
            found = (mapsvc[best]["url"], child.rsplit("-", 1)[-1])
    else:
        found = (url, child.rsplit("-", 1)[-1])
    return "%s/%s" % found if found and found[0] and found[1] else None


def webmap_items(app):
    """The web map item ids an app's WEB_MAP data sources name."""
    out = set()
    for ds in (app.get("dataSources") or {}).values():
        if isinstance(ds, dict) and ds.get("type") == "WEB_MAP" \
                and isinstance(ds.get("itemId"), str) and ds["itemId"]:
            out.add(ds["itemId"])
    return out


def signature(app):
    """The references and data source bindings of one configuration copy.

    The two copies are legitimately not byte-identical: the portal rewrites
    rich text when it writes the resource. Only what binds a widget to data
    is compared.
    """
    sig = set("%s = %s" % (ref.path, ref.dsid) for ref in collect_refs(app))
    for key, ds in (app.get("dataSources") or {}).items():
        ds = ds if isinstance(ds, dict) else {}
        url = ds.get("url")
        # The query string is dropped: a stored layer url can carry a token,
        # which must not be printed, and a rotated token is not a change.
        url = strip_userinfo(url).split("?", 1)[0]             if isinstance(url, str) else ""
        sig.add("dataSources.%s = %s %s %s" % (
            key, ds.get("type") or "", ds.get("itemId") or "", url))
    return sig


class Report(object):
    """The outcome of one audit."""

    def __init__(self):
        self.surfaces = []     # (name, widgets, references)
        self.unread = []       # (what, reason)
        self.findings = []     # (surface, Ref, Verdict)
        self.only_data = []
        self.only_resource = []
        self.webmaps_read = 0
        self.webmaps_total = 0
        self.services_read = 0
        self.services_total = 0
        self.items_read = 0
        self.items_total = 0
        self.unused_before = []   # --before urls no reference needed
        self.fields_asked = False   # --fields
        self.fields_checked = 0
        self.fields_skipped = 0

    def count(self, status):
        return sum(1 for f in self.findings if f[2].status == status)

    @property
    def diverged(self):
        return bool(self.only_data or self.only_resource)


def check_fields(report, apps, webmaps, resolved, field_get):
    """Add a finding for each field a widget asks for and its layer lacks.

    resolved holds the data source ids that resolve. A field of one that does
    not is not looked up: the binding itself is already reported.
    """
    layers = {}
    for name, app in apps:
        for dsid, names, path, owner in field_uses(app):
            url = layer_url(dsid, app["dataSources"], webmaps)
            if dsid not in resolved or not url:
                report.fields_skipped += len(names)
                continue
            if url not in layers:
                try:
                    layers[url] = layer_fields(field_get(url))
                except Unread as exc:
                    layers[url] = None
                    report.unread.append(("layer %s" % url, "%s" % exc))
            if layers[url] is None:
                continue
            report.fields_checked += len(names)
            for field in names:
                if field.lower() not in layers[url]:
                    report.findings.append((name, Ref(dsid, path, owner),
                                            Verdict(DANGLING, "it asks for "
                                                    "field '%s', which layer "
                                                    "%s does not have"
                                                    % (field, url))))


def audit(surfaces, webmap_get, service_get, item_get, before=None,
          scale=0, field_get=None):
    """Audit one app. surfaces is [(name, loader)]; loaders raise Unread.
    item_get reads a Map Image Layer item's /data. before maps a service url
    to a loader of that service's description from before a republish.

    Services are read only when a reference needs one, so a secured service
    nothing is bound to cannot fail the run.
    """
    before = before or {}
    report = Report()
    apps = []
    for name, loader in surfaces:
        try:
            apps.append((name, check_app(loader())))
        except Unread as exc:
            report.unread.append((name, "%s" % exc))
    webmaps = {}
    for _, app in apps:
        for item in sorted(webmap_items(app)):
            if item in webmaps:
                continue
            try:
                webmaps[item] = index_webmap(webmap_get(item))
                report.webmaps_read += 1
            except Unread as exc:
                webmaps[item] = "%s" % exc
                report.unread.append(("web map %s" % item, "%s" % exc))
    report.webmaps_total = len(webmaps)
    services = {}
    refs = [(name, app, collect_refs(app)) for name, app in apps]
    while True:
        verdicts = []
        need = set()
        for name, app, found in refs:
            for ref in found:
                verdict = judge(ref.dsid, app["dataSources"], webmaps,
                                services)
                verdicts.append((name, ref, verdict))
                if verdict.need:
                    need.add(verdict.need)
        if not need:
            break
        # A need is a service url, or ("item", id) for a layer item.
        for url in sorted(need, key=str):
            item = url[1] if isinstance(url, tuple) else None
            try:
                if item:
                    services[url] = item_data(item_get(item))
                    report.items_read += 1
                else:
                    services[url] = service_ids(service_get(url))
                    report.services_read += 1
            except Unread as exc:
                services[url] = "%s" % exc
                report.unread.append(("layer item %s" % item if item else
                                      "service %s" % url, "%s" % exc))
                continue
            if url in before:
                try:
                    services[url].before = service_ids(before[url]()).names
                except Unread as exc:
                    report.unread.append(("--before for service %s" % url,
                                          "%s" % exc))
    report.unused_before = sorted(set(before) - set(services))
    report.items_total = len([u for u in services if isinstance(u, tuple)])
    report.services_total = len(services) - report.items_total
    by_name = dict(apps)
    for name, ref, verdict in verdicts:
        if ref.filtered and verdict.status == OK:
            verdict = scale_check(ref.dsid, by_name[name], webmaps,
                                  scale, services) or verdict
        if verdict.status == DANGLING and ref.inert:
            verdict = Verdict(INERT, "%s. %s" % (verdict.reason, ref.inert))
        elif verdict.status == WARN and ref.inert:
            # No widget reads it, so hiding the sublayer harms nothing.
            verdict = Verdict(OK)
        report.findings.append((name, ref, verdict))
    for name, app in apps:
        report.findings.extend((name, ref, verdict) for ref, verdict
                               in lost_widgets(app))
    if field_get:
        check_fields(report, apps, webmaps, set(
            ref.dsid for _, ref, verdict in verdicts
            if verdict.status not in (DANGLING, UNJUDGED, NOT_AUDITED)),
            field_get)
        report.fields_asked = True
    for name, app, found in refs:
        report.surfaces.append((name, len(app["widgets"]), len(found)))
        if not app["widgets"] and not found:
            # Nothing audited is not a clean audit.
            report.unread.append((name, "it holds no widget and no data "
                                  "source reference, so nothing was checked"))
    if len(apps) == 2:
        first, second = signature(apps[0][1]), signature(apps[1][1])
        report.only_data = sorted(first - second)
        report.only_resource = sorted(second - first)
    return report


def exit_code(report):
    """2 beats 1: a reference nobody could check is not a clean reference.

    NOT AUDITED is such a reference too. A widget bound to a web scene layer
    that was deleted is exactly the silent failure this tool exists for.
    So is DRIFTED: the id now names a layer with another name, and nothing
    shows whether that is a rename or a renumber. A --before url that no
    reference needed is a comparison that never ran.
    """
    if (report.unread or report.count(UNJUDGED) or report.count(NOT_AUDITED)
            or report.count(DRIFTED) or report.unused_before):
        return 2
    if report.count(DANGLING) or report.count(RENUMBERED):
        return 1
    return 0


def grouped(report):
    """Non-OK findings grouped by status, id, owner and reason, worst first."""
    groups = {}
    for surface, ref, verdict in report.findings:
        if verdict.status == OK:
            continue
        key = (RANK[verdict.status], ref.dsid, ref.owner, verdict.status,
               verdict.reason)
        entry = groups.setdefault(key, {"surfaces": [], "paths": []})
        if surface not in entry["surfaces"]:
            entry["surfaces"].append(surface)
        if ref.path not in entry["paths"]:
            entry["paths"].append(ref.path)
    return [(key, groups[key]) for key in sorted(groups)]


def describe(report):
    """The lines the command line prints."""
    out = []
    for name, widgets, count in report.surfaces:
        out.append("deadwidget: %s, %d widget(s), %d data source reference(s)"
                   % (name, widgets, count))
    out.append("web maps read: %d of %d, services read: %d of %d"
               % (report.webmaps_read, report.webmaps_total,
                  report.services_read, report.services_total))
    if report.items_total:
        out[-1] += (", layer items read: %d of %d"
                    % (report.items_read, report.items_total))
    for key, entry in grouped(report):
        _, dsid, owner, status, reason = key
        out.append("")
        out.append("%-12s %s" % (status, dsid))
        out.append("             %s, in the %s" % (owner,
                                                    " and the ".join(
                                                        entry["surfaces"])))
        out.append("             %s" % reason)
        paths = entry["paths"]
        more = ""
        if len(paths) > 1:
            more = " (and %d more path(s))" % (len(paths) - 1)
        out.append("             at %s%s" % (paths[0], more))
    if report.diverged:
        out.append("")
        out.append("DIVERGED     the %s and the %s bind widgets differently. "
                   "Either the draft holds edits not yet published, or a REST "
                   "edit reached only the published copy and the next Publish "
                   "from the builder will overwrite it. This alone does not "
                   "fail the run." % (RESOURCE, DATA))
        for label, lines in (("only in the " + DATA, report.only_data),
                             ("only in the " + RESOURCE,
                              report.only_resource)):
            for line in lines[:SAMPLE]:
                out.append("             %s: %s" % (label, line))
            if len(lines) > SAMPLE:
                out.append("             %s: ... and %d more"
                           % (label, len(lines) - SAMPLE))
    if report.unread:
        out.append("")
        out.append("%d input(s) COULD NOT BE READ, so they are not clean, they "
                   "are unknown:" % len(report.unread))
        for what, reason in report.unread:
            out.append("  %s: %s" % (what, reason))
    for url in report.unused_before:
        out.append("")
        out.append("NOTE         --before %s was not compared: no reference "
                   "needs that service, so check the url" % url)
    id_only = len([f for f in report.findings
                   if f[2].status == OK and f[2].reason == ID_ONLY])
    if id_only:
        out.append("")
        out.append("NOTE         %d reference(s) to a service layer were "
                   "checked by id only: no recorded name was there to "
                   "compare, so a renumber would read ok. Give --before, or "
                   "a web map that records sublayer names." % id_only)
    if report.fields_asked:
        out.append("")
        out.append("NOTE         field names: %d checked, %d not checked "
                   "because their data source is a widget's output or does "
                   "not resolve" % (report.fields_checked,
                                    report.fields_skipped))
    out.append("")
    out.append("references: %d found, %d ok, %d dangling, %d unjudged, "
               "%d inert, %d not audited"
               % (len(report.findings), report.count(OK),
                  report.count(DANGLING), report.count(UNJUDGED),
                  report.count(INERT), report.count(NOT_AUDITED)))
    if report.count(RENUMBERED) or report.count(DRIFTED):
        out[-1] += (", %d renumbered, %d drifted"
                    % (report.count(RENUMBERED), report.count(DRIFTED)))
    if report.count(WARN):
        out[-1] += ", %d warn" % report.count(WARN)
    if report.count(HIDDEN):
        out[-1] += ", %d out of scale" % report.count(HIDDEN)
    code = exit_code(report)
    if code == 2 and (report.unread or report.count(UNJUDGED)):
        verdict = ("INCOMPLETE. Something could not be read, so this run "
                   "proves nothing about it.")
    elif code == 2 and report.count(NOT_AUDITED):
        verdict = ("INCOMPLETE. %d reference(s) are of a kind this tool does "
                   "not audit, so this run proves nothing about them."
                   % report.count(NOT_AUDITED))
    elif code == 2 and report.count(DRIFTED):
        verdict = ("INCOMPLETE. %d reference(s) resolve to a layer whose name "
                   "changed, and nothing shows whether that is a rename or a "
                   "renumber: see DRIFTED." % report.count(DRIFTED))
    elif code == 2:
        verdict = ("INCOMPLETE. A --before url was not compared, so the "
                   "renumber check you asked for never ran: see NOTE.")
    elif code == 1:
        # Counted as bindings, one id in one widget, not as id occurrences: a
        # useDataSources entry carries the same id under two keys.
        bound = len([key for key, _ in grouped(report)
                     if key[3] == DANGLING])
        lost = any(v.status == DANGLING and (
            WIDGET_ID.match(ref.dsid) or ref.path.endswith(".fields"))
            for _, ref, v in report.findings)
        moved = len([key for key, _ in grouped(report)
                     if key[3] == RENUMBERED])
        verdict = " ".join(text for text in (
            bound and "%d widget binding(s) point at a layer%s that does not "
            "exist." % (bound, ", a field or a widget"
                        if lost else ""),
            moved and "%d widget binding(s) point at a layer id that now "
            "names another layer: see RENUMBERED." % moved) if text)
    elif report.count(INERT):
        verdict = ("every widget binding resolves, but %d reference(s) that "
                   "no widget reads do not: see INERT."
                   % report.count(INERT))
    else:
        verdict = "every data source reference resolves."
    if code == 0 and report.count(WARN):
        verdict += (" %d widget binding(s) read a sublayer that the web map "
                    "hides or omits: see WARN."
                    % len([k for k, _ in grouped(report) if k[3] == WARN]))
    if code == 0 and report.count(HIDDEN):
        verdict += (" %d filter binding(s) act on a layer that its scale "
                    "range hides when the app opens: see OUT OF SCALE."
                    % len([k for k, _ in grouped(report) if k[3] == HIDDEN]))
    if report.diverged:
        verdict += (" The builder draft and the published copy bind widgets "
                    "differently: see DIVERGED.")
    out.append("VERDICT: " + verdict)
    return out


def document(report, source):
    """The report file. No credential ever enters it."""
    findings = []
    for key, entry in grouped(report):
        _, dsid, owner, status, reason = key
        findings.append({"status": status, "dataSourceId": dsid,
                         "owner": owner, "reason": reason,
                         "surfaces": entry["surfaces"],
                         "paths": entry["paths"]})
    return {"deadwidget": 1, "source": source, "exit": exit_code(report),
            "surfaces": [{"name": n, "widgets": w, "references": c}
                         for n, w, c in report.surfaces],
            "unread": [{"input": w, "reason": r} for w, r in report.unread],
            "findings": findings,
            "divergence": {"onlyInItemData": report.only_data,
                           "onlyInResource": report.only_resource},
            "counts": {"found": len(report.findings),
                       "ok": report.count(OK),
                       "dangling": report.count(DANGLING),
                       "unjudged": report.count(UNJUDGED),
                       "inert": report.count(INERT),
                       "notAudited": report.count(NOT_AUDITED),
                       "warn": report.count(WARN),
                       "outOfScale": report.count(HIDDEN)},
            "drift": {"renumbered": report.count(RENUMBERED),
                      "drifted": report.count(DRIFTED),
                      "unusedBefore": report.unused_before}}


# ------------------------------------------------- dashboards (dashlint)
#
# An ArcGIS Dashboards item has one configuration surface, its /data. Each
# widget reads datasets, and each dataset names a layer by item id and layer
# id. Esri publishes no schema for this JSON. The keys read here were
# measured on exports and match the shapes the author's own dashboards use:
# datasets[].dataSource {type, itemId, layerId}, groupByFields,
# orderByFields, statisticDefinitions, outFields, filter rules, a serial
# chart's category, splitBy and graphs, a table's dataSettings.valueFields,
# and events[].actions[].targets[].

BROKEN = "BROKEN"
DASH_RANK = {BROKEN: 0, UNJUDGED: 1, NOT_AUDITED: 2, WARN: 3}

# Dashboards names the object id field ESRI_OID in a count statistic, on
# layers whose own object id field has another name. It is not a layer field.
VIRTUAL_FIELDS = ("esri_oid",)

# Filter rule types Dashboards writes, by the layer field type they match.
# A field of any other type is not judged.
FILTER_TYPES = {"esriFieldTypeString": "string",
                "esriFieldTypeInteger": "integer",
                "esriFieldTypeSmallInteger": "integer",
                "esriFieldTypeDouble": "double",
                "esriFieldTypeSingle": "double",
                "esriFieldTypeDate": "date"}


# Statistics that need numbers, and the field types that hold text.
MATH_STATS = ("sum", "avg", "stddev", "var")
TEXT_TYPES = ("esriFieldTypeString", "esriFieldTypeGUID",
              "esriFieldTypeGlobalID")


class Removed(Exception):
    """A layer that its item or web map no longer publishes."""


class Unmodelled(Exception):
    """A layer of a kind this tool does not audit."""


class Layer(object):
    """A layer's fields, by lower-case name, and its url when known."""

    def __init__(self, fields, ident=None):
        self.fields = fields
        self.ident = ident


def check_dashboard(doc):
    """Raise Unread unless doc is an ArcGIS Dashboards item's /data."""
    problem = payload_error(doc)
    if problem:
        raise Unread(problem)
    if not isinstance(doc, dict) or not (
            isinstance(doc.get("desktopView"), dict)
            or isinstance(doc.get("widgets"), list)):
        raise Unread("not an ArcGIS Dashboards item's data: it has no "
                     "desktopView object and no widgets array")
    return doc


def layer_fields(doc):
    """{lower-case name: (name, type)} from a layer description, or Unread."""
    problem = payload_error(doc)
    if problem:
        raise Unread(problem)
    fields = doc.get("fields") if isinstance(doc, dict) else None
    out = {}
    for field in fields if isinstance(fields, list) else []:
        if isinstance(field, dict) and isinstance(field.get("name"), str):
            out[field["name"].lower()] = (field["name"], field.get("type"))
    if not out:
        raise Unread("not a layer description: it lists no fields")
    return out


def dash_widgets(doc):
    """[(view, path, widget)] for every widget in a dashboard.

    A widget is an object with a string id and a type that ends in Widget.
    The mobile view holds its own copies of the widgets, with their own ids,
    so a target is looked up only in the view of its source.
    """
    found = []

    def walk(node, path, view):
        if isinstance(node, dict):
            if isinstance(node.get("id"), str) and \
                    isinstance(node.get("type"), str) and \
                    node["type"].endswith("Widget"):
                found.append((view, path, node))
                return
            for key in node:
                walk(node[key], "%s.%s" % (path, key), view)
        elif isinstance(node, list):
            for pos, value in enumerate(node):
                walk(value, "%s[%d]" % (path, pos), view)

    for key in doc:
        walk(doc[key], key, "mobile" if key == "mobileView" else "desktop")
    return found


def arcade_ids(doc):
    """The ids of the Arcade data sources a dashboard defines. Newer
    dashboards keep them in arcadeDataSourceItems, older in dataExpressions."""
    out = set()
    for key in ("arcadeDataSourceItems", "dataExpressions"):
        items = doc.get(key)
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                out.add(item.get("itemId") or item.get("id"))
    return out


def _bare(name):
    """An orderByFields entry without its ASC or DESC."""
    parts = name.split()
    if len(parts) > 1 and parts[-1].upper() in ("ASC", "DESC"):
        parts = parts[:-1]
    return " ".join(parts)


def _rules(group):
    """Every filterRule in a filterGroup, however deeply nested."""
    rules = group.get("rules") if isinstance(group, dict) else None
    for rule in rules if isinstance(rules, list) else []:
        if isinstance(rule, dict) and rule.get("type") == "filterGroup":
            for inner in _rules(rule):
                yield inner
        elif isinstance(rule, dict):
            yield rule


def _names(value):
    """The strings in a list, or none."""
    return [v for v in value if isinstance(v, str)] \
        if isinstance(value, list) else []


def query_returns(ds, layer, flag):
    """Check one dataset's query against its layer. Returns (grouped, the
    lower-case names its query returns). flag(rule, status, reason) records
    a finding.

    A query with statistics returns only its group-by fields and its
    statistics' output names. That is how the REST query operation answers
    outStatistics with groupByFieldsForStatistics.
    """
    fields = layer.fields

    def known(name):
        return name.lower() in fields or name.lower() in VIRTUAL_FIELDS

    stats = [s for s in ds.get("statisticDefinitions") or []
             if isinstance(s, dict)]
    group = _names(ds.get("groupByFields"))
    aliases = set(s["outStatisticFieldName"].lower() for s in stats
                  if isinstance(s.get("outStatisticFieldName"), str))
    for name in group:
        if not known(name):
            flag("field-gone", BROKEN, "it groups by '%s', which the layer "
                 "does not have" % name)
    for stat in stats:
        name = stat.get("onStatisticField")
        if isinstance(name, str) and not known(name):
            flag("field-gone", BROKEN, "a statistic reads '%s', which the "
                 "layer does not have" % name)
        elif isinstance(name, str) and name.lower() in fields and \
                ("%s" % stat.get("statisticType")).lower() in MATH_STATS and \
                fields[name.lower()][1] in TEXT_TYPES:
            flag("stat-type", BROKEN, "it takes the %s of '%s', which holds "
                 "text" % (stat["statisticType"], name))
    for name in _names(ds.get("outFields")):
        if name != "*" and not known(name):
            flag("field-gone", BROKEN, "it asks for field '%s', which the "
                 "layer does not have" % name)
    for name in _names(ds.get("orderByFields")):
        bare = _bare(name)
        if not known(bare) and bare.lower() not in aliases:
            flag("field-gone", BROKEN, "it sorts by '%s', which is neither a "
                 "field of the layer nor a statistic" % bare)
    for rule in _rules(ds.get("filter")):
        field = rule.get("field") if isinstance(rule.get("field"), dict) \
            else {}
        name = field.get("name")
        if not isinstance(name, str):
            continue
        if not known(name):
            flag("field-gone", BROKEN, "it filters on '%s', which the layer "
                 "does not have" % name)
            continue
        limit = rule.get("constraint")
        if isinstance(limit, dict) and limit.get("type") == "relativeDate" \
                and not ("%s" % rule.get("operator")).endswith("within_last"):
            flag("relative-date", BROKEN, "it filters '%s' by a relative date "
                 "with the operator %s. The author's dashboards showed Cannot "
                 "access data for every operator but is_within_last"
                 % (name, rule.get("operator")))
        want = FILTER_TYPES.get(fields[name.lower()][1]) \
            if name.lower() in fields else None
        if want and isinstance(field.get("type"), str) and \
                field["type"] != want:
            flag("filter-type", BROKEN, "it filters '%s' as %s, and the layer "
                 "field is %s" % (name, field["type"], want))
    grouped = bool(group or stats)
    if grouped:
        return True, set(n.lower() for n in group) | aliases
    listed = _names(ds.get("outFields"))
    if listed and "*" not in listed:
        return False, set(n.lower() for n in listed)
    return False, set(fields)


def chart_rules(widget, grouped, returns, flag):
    """series-unbound: a serial chart bound to a field its query does not
    return. A groupByValues chart reads its category and split from the
    group-by fields and its values from statistics. A features chart reads
    raw rows, so its query must not group."""
    ctype = widget.get("categoryType")
    category = widget.get("category")
    split = widget.get("splitBy")
    graphs = widget.get("graphs")
    names = []
    for part in (category, split):
        if isinstance(part, dict) and isinstance(part.get("fieldName"), str):
            names.append(("category or split", part["fieldName"]))
    for graph in graphs if isinstance(graphs, list) else []:
        if isinstance(graph, dict) and isinstance(graph.get("valueField"), str):
            names.append(("value", graph["valueField"]))
    if ctype == "features" and grouped:
        flag("series-unbound", BROKEN, "a features chart plots rows, but its "
             "query groups them, so no row field comes back")
        return
    if ctype not in ("groupByValues", "features"):
        return
    if any(part and not isinstance(part, dict) for part in (category, split)):
        # Esri publishes no schema, so a bare string is not read as a field.
        flag("", NOT_AUDITED, "its category or split is not an object with "
             "a fieldName, so the field is not checked")
    for role, name in names:
        if name.lower() not in returns:
            flag("series-unbound", BROKEN, "its %s field '%s' is not "
                 "returned by its query" % (role, name))


def table_rules(widget, grouped, returns, flag):
    """column-unreturned and stat-unshown for a table."""
    settings = widget.get("dataSettings")
    shown = _names(settings.get("valueFields")) \
        if isinstance(settings, dict) else []
    for name in shown:
        if name.lower() not in returns:
            flag("column-unreturned", BROKEN, "it shows column '%s', which "
                 "its %s query does not return" % (
                     name, "grouped" if grouped else "row"))
    if grouped and shown:
        missing = sorted(returns - set(n.lower() for n in shown))
        if missing:
            flag("stat-unshown", WARN, "its query returns %s, which no column "
                 "shows" % ", ".join(missing))


def lint_dashboard(doc, lookup):
    """Every finding in one dashboard. lookup(dataSource) returns its Layer,
    or raises Removed, Unread or Unmodelled. Returns (findings, counts); a
    finding is (status, rule, view, path, label, reason)."""
    findings = []
    arcade = arcade_ids(doc)
    widgets = dash_widgets(doc)
    # Per view, per widget id: (widget, label, {dataset name: info}).
    # info is (source key, Layer or None, grouped, returned names or None).
    views = {}
    counts = {"widgets": len(widgets), "datasets": 0, "targets": 0}
    for view, path, widget in widgets:
        label = "'%s' (%s), %s view" % (widget.get("name") or widget["id"],
                                        widget["type"], view)
        info = {}
        views.setdefault(view, {})[widget["id"]] = (widget, label, info,
                                                    path)
        datasets = widget.get("datasets")
        for pos, ds in enumerate(datasets if isinstance(datasets, list)
                                 else []):
            if not isinstance(ds, dict):
                continue
            counts["datasets"] += 1
            where = "%s.datasets[%d]" % (path, pos)

            def flag(rule, status, reason, where=where):
                findings.append((status, rule, view, where, label, reason))
            src = ds.get("dataSource") if isinstance(ds.get("dataSource"),
                                                     dict) else {}
            key = (src.get("type"), src.get("itemId"),
                   "%s" % (src.get("layerId"),))
            if src.get("type") == "arcadeDataSource":
                if src.get("itemId") not in arcade:
                    flag("arcade-gone", BROKEN, "it reads Arcade data source "
                         "%s, which this dashboard does not define"
                         % src.get("itemId"))
                info[ds.get("name")] = (key, None, False, None)
                continue
            if src.get("type") != "layerDataSource":
                flag("", NOT_AUDITED, "a %s data source is not audited"
                     % (src.get("type") or "untyped"))
                continue
            try:
                layer = lookup(src)
            except Removed as exc:
                flag("layer-gone", BROKEN, "%s" % exc)
                continue
            except Unread as exc:
                flag("", UNJUDGED, "its layer could not be read: %s" % exc)
                continue
            except Unmodelled as exc:
                flag("", NOT_AUDITED, "%s" % exc)
                continue
            grouped, returns = query_returns(ds, layer, flag)
            info[ds.get("name")] = (key, layer, grouped, returns)
            if pos == 0 and widget["type"] == "serialChartWidget":
                chart_rules(widget, grouped, returns, flag)
            if pos == 0 and widget["type"] == "tableWidget":
                table_rules(widget, grouped, returns, flag)
    for view in sorted(views):
        required = {}
        for wid in views[view]:
            widget, label, info, path = views[view][wid]
            source = (widget.get("datasets") or [None])[0]
            source = info.get(source.get("name")) \
                if isinstance(source, dict) else None
            for e, a, t, target in _targets(widget):
                counts["targets"] += 1
                where = "%s.events[%d].actions[%d].targets[%d]" % (
                    path, e, a, t)

                def flag(rule, status, reason, where=where):
                    findings.append((status, rule, view, where, label,
                                     reason))
                dest = _target_info(target, views[view], lookup, flag)
                if dest is None:
                    continue
                if target.get("requiresSelection") is True:
                    required.setdefault(dest[0], []).append(widget)
                _field_map(target, source, dest[1], flag)
        for wid in sorted(required):
            sources = required[wid]
            if len(sources) > 1 and any(s["type"] != "categorySelectorWidget"
                                        for s in sources):
                _, label, _, path = views[view][wid]
                findings.append((WARN, "selection-and", view, path, label,
                                 "it renders only when every source that it "
                                 "requires a selection from has one, and %d "
                                 "sources require it, not all of them "
                                 "selectors" % len(sources)))
    findings.sort(key=lambda f: (DASH_RANK[f[0]], f[3], f[1], f[5]))
    return findings, counts


def _targets(widget):
    """(event, action, target positions, target) for every action target."""
    events = widget.get("events")
    for e, event in enumerate(events if isinstance(events, list) else []):
        actions = event.get("actions") if isinstance(event, dict) else None
        for a, action in enumerate(actions if isinstance(actions, list)
                                   else []):
            targets = action.get("targets") if isinstance(action, dict) \
                else None
            for t, target in enumerate(targets if isinstance(targets, list)
                                       else []):
                if isinstance(target, dict):
                    yield e, a, t, target


def _target_info(target, view, lookup, flag):
    """(target widget id, dataset info or None) for one action target, or
    None when the target does not resolve.

    A target id is <widget id>#<dataset name>. A map widget has no datasets:
    after the # it names a layer of its web map.
    """
    tid = target.get("targetId")
    wid, _, name = tid.partition("#") if isinstance(tid, str) else ("", "",
                                                                    "")
    if wid not in view:
        flag("target-gone", BROKEN, "it filters widget %s, which this view "
             "does not have, so the action reaches nothing" % (wid or tid))
        return None
    widget, label, info, _ = view[wid]
    if widget["type"] == "mapWidget":
        try:
            layer = lookup({"itemId": widget.get("itemId"), "layerId": name})
        except Removed as exc:
            flag("target-gone", BROKEN, "it filters layer %s of map %s: %s"
                 % (name, label, exc))
            return None
        except (Unread, Unmodelled) as exc:
            flag("", UNJUDGED, "its target layer %s of map %s could not be "
                 "judged: %s" % (name, label, exc))
            return None
        return wid, (("layerDataSource", widget.get("itemId"), name), layer,
                     False, set(layer.fields))
    if name not in info:
        if name not in [d.get("name") for d in widget.get("datasets") or []
                        if isinstance(d, dict)]:
            flag("target-dataset-gone", BROKEN, "it filters dataset '%s' of %s,"
                 " which has no dataset of that name" % (name, label))
            return None
        # The dataset is there, but its layer was not judged; that finding
        # is already reported on the target.
        return wid, None
    return wid, info[name]


def _field_map(target, source, dest, flag):
    """cross-no-fieldmap, fieldmap-many and field-gone for one target."""
    if target.get("by") != "whereClause" or source is None or dest is None:
        return
    pairs = target.get("fieldMap")
    pairs = [p for p in pairs if isinstance(p, dict)] \
        if isinstance(pairs, list) else []
    same = source[0] == dest[0] or (
        source[1] is not None and dest[1] is not None and
        source[1].ident is not None and source[1].ident == dest[1].ident)
    if not pairs and not same:
        flag("cross-no-fieldmap", BROKEN, "it filters a widget that reads "
             "another data source and maps no fields, so the filter matches "
             "nothing. Esri: the relationship between the sources must be "
             "established")
    if len(pairs) > 1:
        flag("fieldmap-many", WARN, "it maps %d fields, and the author's "
             "dashboards applied only the first" % len(pairs))
    for pair in pairs:
        for side, info, verb in (("sourceName", source, "emits"),
                                 ("targetName", dest, "filters")):
            name = pair.get(side)
            if not isinstance(name, str) or info[3] is None:
                continue
            fields = info[3] if side == "sourceName" else (
                set(info[1].fields) if info[1] else info[3])
            if name.lower() not in fields:
                flag("field-gone", BROKEN, "its field map %s '%s', which that "
                     "side's query does not return" % (verb, name))


def dash_exit(findings, unread):
    """2 when something could not be judged, 1 when a binding is broken."""
    statuses = set(f[0] for f in findings)
    if unread or UNJUDGED in statuses or NOT_AUDITED in statuses:
        return 2
    return 1 if BROKEN in statuses else 0


def dash_describe(findings, counts, unread, reads):
    """The lines the command line prints for a dashboard."""
    out = ["deadwidget: dashboard, %d widget(s), %d dataset(s), %d action "
           "target(s)" % (counts["widgets"], counts["datasets"],
                          counts["targets"]),
           "web maps read: %d of %d, layers read: %d of %d" % reads]
    for status, rule, view, where, label, reason in findings:
        out.append("")
        out.append("%-12s %s" % (status, rule or "-"))
        out.append("             %s" % label)
        out.append("             %s" % reason)
        out.append("             at %s" % where)
    if unread:
        out.append("")
        out.append("%d input(s) COULD NOT BE READ, so they are not clean, they "
                   "are unknown:" % len(unread))
        for what, reason in unread:
            out.append("  %s: %s" % (what, reason))
    tally = dict((s, len([f for f in findings if f[0] == s]))
                 for s in DASH_RANK)
    out.append("")
    out.append("findings: %d broken, %d unjudged, %d not audited, %d warn"
               % (tally[BROKEN], tally[UNJUDGED], tally[NOT_AUDITED],
                  tally[WARN]))
    code = dash_exit(findings, unread)
    if code == 2 and (unread or tally[UNJUDGED]):
        verdict = ("INCOMPLETE. Something could not be read, so this run "
                   "proves nothing about it.")
    elif code == 2:
        verdict = ("INCOMPLETE. %d dataset(s) are of a kind this tool does "
                   "not audit, so this run proves nothing about them."
                   % tally[NOT_AUDITED])
    elif code == 1:
        verdict = ("%d finding(s) bind a widget to data it cannot read."
                   % tally[BROKEN])
    else:
        verdict = "every widget reads data its layer returns."
        if tally[WARN]:
            verdict += " See the %d WARN finding(s)." % tally[WARN]
    out.append("VERDICT: " + verdict)
    return out


def dash_document(findings, counts, unread, source):
    """The report file for a dashboard."""
    return {"deadwidget": 1, "mode": "dashboard", "source": source,
            "exit": dash_exit(findings, unread),
            "unread": [{"input": w, "reason": r} for w, r in unread],
            "findings": [{"status": s, "rule": r, "view": v, "path": p,
                          "widget": w, "reason": why}
                         for s, r, v, p, w, why in findings],
            "counts": dict(counts, **dict(
                (key, len([f for f in findings if f[0] == status]))
                for key, status in (("broken", BROKEN), ("unjudged", UNJUDGED),
                                    ("notAudited", NOT_AUDITED),
                                    ("warn", WARN))))}


def dash_webmaps(doc):
    """The web map item ids a dashboard reads layers from: a map widget's
    item, and the item of a dataset whose layer id is a web map layer id."""
    out = set()
    for _, _, widget in dash_widgets(doc):
        if widget["type"] == "mapWidget" and \
                isinstance(widget.get("itemId"), str):
            out.add(widget["itemId"])
        datasets = widget.get("datasets")
        for ds in datasets if isinstance(datasets, list) else []:
            src = ds.get("dataSource") if isinstance(ds, dict) else None
            if isinstance(src, dict) and isinstance(src.get("itemId"), str) \
                    and isinstance(src.get("layerId"), str) \
                    and not src["layerId"].isdigit():
                out.add(src["itemId"])
    return out


def dash_audit(load, webmap_get, layer_get):
    """Lint one dashboard. load() returns its /data. webmap_get(item) returns
    a web map's /data. layer_get(item, layer id, web map entry or None)
    returns a Layer, or raises Removed or Unread.

    A layer id that is a number names a layer of a layer item. Any other
    layer id names a web map layer, and the item is the web map.
    Returns (findings, counts, unread, reads).
    """
    unread = []
    try:
        doc = check_dashboard(load())
    except Unread as exc:
        return ([], {"widgets": 0, "datasets": 0, "targets": 0},
                [("dashboard", "%s" % exc)], (0, 0, 0, 0))
    webmaps = {}
    layers = {}

    def resolve(item, lid):
        entry = None
        if not lid.isdigit():
            if item not in webmaps:
                try:
                    webmaps[item] = index_webmap(webmap_get(item))
                except Unread as exc:
                    webmaps[item] = "%s" % exc
                    unread.append(("web map %s" % item, "%s" % exc))
            if isinstance(webmaps[item], str):
                raise Unread("web map %s could not be read" % item)
            entries, mapsvc = webmaps[item]
            # A layer in a group is <group>-<layer> in the index, and the
            # dashboard names it by its own id.
            hits = sorted(k for k in entries if k == lid or
                          k.endswith("-" + lid))
            if not hits:
                if [k for k in entries if lid.startswith(k + "-")]:
                    raise Unmodelled("layer %s is a sublayer of a layer in web "
                                     "map %s, which is not audited"
                                     % (lid, item))
                raise Removed("web map %s has no layer %s" % (item, lid))
            entry = entries[hits[0]]
            if entry["opaque"] or hits[0] in mapsvc:
                raise Unmodelled("layer %s of web map %s is a %s, which is "
                                 "not audited" % (lid, item, entry["opaque"]
                                                  or "map image layer"))
        return layer_get(item, lid, entry)

    def lookup(src):
        item, lid = src.get("itemId"), src.get("layerId")
        if not isinstance(item, str) or not item or lid is None:
            raise Unread("the data source names no item id or no layer id")
        key = (item, "%s" % (lid,))
        if key not in layers:
            try:
                layers[key] = resolve(*key)
            except (Removed, Unread, Unmodelled) as exc:
                layers[key] = exc
        if isinstance(layers[key], Exception):
            raise layers[key]
        return layers[key]

    findings, counts = lint_dashboard(doc, lookup)
    if not counts["widgets"]:
        # Nothing audited is not a clean audit.
        unread.append(("dashboard", "no widget was found (an object with a "
                       "string id and a type ending in Widget), so nothing "
                       "was checked"))
    reads = (len([w for w in webmaps.values() if not isinstance(w, str)]),
             len(webmaps),
             len([v for v in layers.values() if isinstance(v, Layer)]),
             len(layers))
    return findings, counts, unread, reads


# ------------------------------------------------------------------ inputs

# ---------------------------------------------------------------- buckets

def read_buckets(path):
    """The --buckets file: {"layer": url, "field": name, "buckets": {name:
    where clause}}. Raises ValueError for one that cannot be used."""
    try:
        doc = read_json_file(path)
    except Unread as exc:
        raise ValueError("--buckets %s" % exc)
    doc = doc if isinstance(doc, dict) else {}
    buckets = doc.get("buckets")
    if service_root(doc.get("layer"))[1] is None \
            or not isinstance(doc.get("field"), str) \
            or not isinstance(buckets, dict) or not buckets \
            or not all(isinstance(w, str) and w.strip()
                       for w in buckets.values()):
        raise ValueError("--buckets %s must hold a layer url, a field and "
                         "buckets, an object of name and where clause" % path)
    return doc


def count_by_value(get, url, oid, field, where):
    """{value: rows} of field for the rows that where keeps."""
    stat = {"statisticType": "count", "onStatisticField": oid,
            "outStatisticFieldName": "bucket_rows"}
    doc = get(url + "/query", params={
        "where": where, "groupByFieldsForStatistics": field,
        "outStatistics": json.dumps([stat])})
    problem = payload_error(doc)
    if problem:
        raise Unread("%s: %s" % (where, problem))
    rows = doc.get("features") if isinstance(doc, dict) else None
    if not isinstance(rows, list) or doc.get("exceededTransferLimit"):
        raise Unread("%s: the layer did not return a whole list of values"
                     % where)
    out = {}
    for row in rows:
        got = dict((k.lower(), v) for k, v in row["attributes"].items())
        out[got[field.lower()]] = got["bucket_rows"]
    return out


def check_buckets(doc, get):
    """(lines, report document, exit code) for one --buckets file.

    The rows no bucket keeps are counted as all rows less the rows that any
    bucket keeps. NOT (a OR b) would miss a null: it is neither true nor false.
    """
    url, field, buckets = doc["layer"].rstrip("/"), doc["field"], doc["buckets"]
    out = ["deadwidget: %d bucket(s) on %s of %s" % (len(buckets), field, url)]
    try:
        layer = get(url)
        if field.lower() not in layer_fields(layer):
            raise Unread("the layer has no field %s" % field)
        oid = layer.get("objectIdField") or [
            name for name, kind in layer_fields(layer).values()
            if kind == "esriFieldTypeOID"][0]

        def count(where):
            return count_by_value(get, url, oid, field, where)

        whole = count("1=1")
        kept = count(" OR ".join("(%s)" % w for w in buckets.values()))
        each = dict((name, count(where)) for name, where in buckets.items())
    except (Unread, LookupError, TypeError, AttributeError) as exc:
        out += ["  could not be read: %s" % exc, "VERDICT: INCOMPLETE. The "
                "rows could not be counted, so this run proves nothing."]
        return out, {"mode": "buckets", "exit": 2, "unread": "%s" % exc}, 2
    lost = dict((v, n - kept.get(v, 0)) for v, n in whole.items()
                if n != kept.get(v, 0))
    twice = dict((v, sum(b.get(v, 0) for b in each.values()) - n)
                 for v, n in kept.items())
    twice = dict((v, n) for v, n in twice.items() if n)
    for name in sorted(each):
        out.append("  %6d row(s) %s%s" % (
            sum(each[name].values()), name,
            "" if each[name] else "   EMPTY: no row has this value"))
    for word, rows in (("in no bucket", lost), ("counted twice", twice)):
        for value in sorted(rows, key=lambda v: (-rows[v], "%s" % (v,))):
            out.append("  %6d row(s) %s: %s = %s" % (
                rows[value], word, field, json.dumps(value)))
    code = 1 if lost or twice else 0
    out.append("%d row(s) in the layer, %d in no bucket, %d counted more than "
               "once" % (sum(whole.values()), sum(lost.values()),
                         sum(twice.values())))
    out.append("VERDICT: " + ("the buckets do not add up to the layer." if code
                              else "every row is in exactly one bucket."))
    return out, {"mode": "buckets", "exit": code, "layer": url, "field": field,
                 "buckets": dict((n, sum(b.values())) for n, b in each.items()),
                 "inNoBucket": [[v, n] for v, n in lost.items()],
                 "countedTwice": [[v, n] for v, n in twice.items()]}, code


def redact(text, secret):
    """text without secret, raw or in either form a url gives it.
    urlencode writes a space as +, quote writes it as %20."""
    if secret:
        for form in (secret, urllib.parse.quote(secret, safe=""),
                     urllib.parse.quote_plus(secret, safe="")):
            text = text.replace(form, "***")
    return text


def read_json_file(path):
    """A JSON file, or Unread. utf-8-sig, because Windows tools write a BOM.
    An empty file is None, as an empty response is: every reader but
    item_data refuses None."""
    try:
        with io.open(path, "r", encoding="utf-8-sig") as handle:
            text = handle.read()
        return json.loads(text) if text.strip() else None
    except (IOError, OSError, ValueError, RecursionError) as exc:
        raise Unread("%s: %s" % (path, exc))


def http_json(url, token=None, referer=None, bust=False,
              limit=MAX_BODY_BYTES, timeout=HTTP_TIMEOUT, redirect_ok=None,
              query=None):
    """GET url?f=json and parse it. Any failure is Unread, token redacted.

    A redirect is followed only to a url redirect_ok accepts, when given:
    the Location of a redirect usually keeps the query, token included, and
    a service must not send a run to a host it does not read.
    """
    params = dict(query or {}, f="json")
    # A message names the url without its user:password@.
    shown = strip_userinfo(url)
    if bust:
        # The draft resource is cached. A read without a junk parameter
        # can return the copy from before the last save.
        params["_ts"] = "%d" % (time.time() * 1000)
    if urllib.parse.urlsplit(url).scheme.lower() not in WEB_SCHEMES:
        raise Unread(redact("%s: only http and https urls are fetched" % shown,
                            token))
    try:
        # Built inside the try: urllib refuses some urls here, and its
        # message quotes the whole url, token included.
        request = urllib.request.Request(
            "%s?%s" % (shown, urllib.parse.urlencode(params)))
        if token:
            # A header, not ?token=: access logs record the request line.
            request.add_header("X-Esri-Authorization", "Bearer " + token)
        if referer:
            request.add_header("Referer", referer)
        if bust:
            request.add_header("Cache-Control", "no-cache")
        response = urllib.request.build_opener(WebOnlyRedirect(
            redirect_ok, "a host the token may not go to" if token
            else "a host this run does not read")).open(
                request, timeout=timeout)
        try:
            raw = response.read(limit + 1)
        finally:
            response.close()
    except Exception as exc:
        # Deliberately broad: a refused socket, a timeout, an HTTP 500 and a
        # TLS failure all mean the same thing here, this input is unread.
        raise Unread(redact(hide_userinfo("%s: %s" % (shown, exc), url),
                            token))
    if len(raw) > limit:
        raise Unread("%s: larger than %d bytes, not read" % (shown, limit))
    try:
        text = raw.decode("utf-8-sig")
        return json.loads(text) if text.strip() else None
    except (ValueError, RecursionError):
        raise Unread("%s: the response is not JSON" % shown)


class WebOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """urllib follows a redirect to ftp:. A service must not be able to send
    the tool anywhere that http_json would refuse to go directly, nor carry
    the token to a host that sends_token refuses."""

    def __init__(self, token_ok=None,
                 host_note="a host the token may not go to"):
        urllib.request.HTTPRedirectHandler.__init__(self)
        self.token_ok = token_ok
        self.host_note = host_note

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        refused = None
        if urllib.parse.urlsplit(newurl).scheme.lower() not in WEB_SCHEMES:
            refused = "a url that is not http or https"
        elif self.token_ok and not self.token_ok(newurl):
            refused = self.host_note
        if refused:
            # Closed here: urllib leaves the refused response open.
            fp.close()
            raise urllib.error.HTTPError(
                newurl, code, "a redirect to %s was refused" % refused,
                headers, None)
        return urllib.request.HTTPRedirectHandler.redirect_request(
            self, req, fp, code, msg, headers, newurl)


def is_loopback(host):
    return host in ("127.0.0.1", "localhost", "::1")


def reads_host(url, portal, trusted=()):
    """May online mode send any request to this url?

    Only to the portal's own host, a host named with --trust-host, or, for
    ArcGIS Online, another arcgis.com host, which is where an organization's
    hosted services live. Service urls come from web map data, which anybody
    can author. Fetched blindly, they would send this machine's requests to
    any address it can reach, and print what came back.
    """
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        # A url urllib cannot parse is not fetched, and gets no token.
        return False
    home = (urllib.parse.urlparse(portal).hostname or "").lower()
    if host == home or host in trusted:
        return True
    return host.endswith(".arcgis.com") and home.endswith(".arcgis.com")


def sends_token(url, portal, trusted=()):
    """May the portal token go to this url? Only to a host reads_host
    accepts, and only over https or to this machine."""
    if not reads_host(url, portal, trusted):
        return False
    target = urllib.parse.urlparse(url)
    return target.scheme == "https" or is_loopback(target.hostname)


def rest_root(portal):
    """https://org.example.com/portal -> .../portal/sharing/rest."""
    base = portal.rstrip("/")
    for tail in ("/sharing/rest", "/home"):
        if base.lower().endswith(tail):
            base = base[:-len(tail)]
    return base + "/sharing/rest"


def bind_webmaps(specs, items):
    """Map web map item ids to files from --webmap [ITEMID=]FILE specs.

    An unkeyed file is bound when the app names exactly one web map that no
    keyed file covers. Anything else is ambiguous and a usage error, because a
    web map read for the wrong item audits the wrong layers.
    """
    keyed = {}
    loose = []
    for spec in specs:
        match = re.match(r"^([0-9A-Za-z]+)=(.+)$", spec)
        if match:
            keyed[match.group(1)] = match.group(2)
        else:
            loose.append(spec)
    if loose:
        open_items = sorted(set(items) - set(keyed))
        if len(loose) != 1 or len(open_items) != 1:
            raise ValueError(
                "cannot tell which web map %s is. Name it: --webmap "
                "ITEMID=FILE. This app's web map item(s): %s"
                % (", ".join(loose), ", ".join(sorted(items)) or "none"))
        keyed[open_items[0]] = loose[0]
    return keyed


def parse_services(specs, flag="--service"):
    """--service URL=FILE pairs, keyed by the normalized service url."""
    out = {}
    for spec in specs:
        url, sep, path = spec.partition("=")
        if "?" in url or "#" in url:
            # Split at the first "=", a url typed with ?token=X reads as
            # url "...?token" and file "X". The spec is not echoed.
            raise ValueError("%s takes URL=FILE, and URL must carry no "
                             "query string or fragment. A token never "
                             "belongs here" % flag)
        root = service_root(url)[0]
        if not sep or not path or not root:
            raise ValueError("%s takes URL=FILE, where URL is a "
                             "MapServer or FeatureServer url: %s"
                             % (flag, spec))
        out[root] = path
    return out


def parse_layers(specs):
    """--layer URL=FILE pairs, keyed by service url and layer id."""
    out = {}
    for spec in specs:
        url, _, path = spec.partition("=")
        root, index = service_root(url)
        if not path or index is None:
            raise ValueError("--layer takes URL=FILE, where URL ends in "
                             "MapServer or FeatureServer and a layer id")
        out["%s/%s" % (root, index)] = path
    return out


def parse_keyed(specs, flag, layer):
    """--dash-service ITEMID=FILE or, with layer, --dash-layer
    ITEMID/LAYERID=FILE pairs, keyed by ITEMID or ITEMID/LAYERID."""
    out = {}
    for spec in specs:
        key, _, path = spec.partition("=")
        item, slash, lid = key.partition("/")
        if not path or not ITEM_ID.match(item) or bool(slash) != layer \
                or (layer and not lid):
            raise ValueError("%s takes %s=FILE, where ITEMID is 32 "
                             "hexadecimal characters: %s"
                             % (flag, "ITEMID/LAYERID" if layer else "ITEMID",
                                spec))
        out[key] = path
    return out


def mask_arg(arg):
    """An argument argparse did not recognise, without any value in it. A
    mistyped --token is exactly that: --tok SECRET or --tokens=SECRET."""
    if arg.startswith("--"):
        name, eq, _ = arg.partition("=")
        return name + (eq and "=***")
    if arg.startswith("-"):
        return arg[:2] + ("***" if len(arg) > 2 else "")
    return "***"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse exits 2 on a usage error, and 2 here means "an input could
        # not be read". A typo must not look like an unreachable portal.
        # say(), not argparse's own print, so a missing or dead stderr cannot
        # turn the 64 into a traceback's 1.
        head, sep, tail = message.partition("unrecognized arguments: ")
        if sep:
            message = head + sep + " ".join(mask_arg(a) for a in tail.split())
        # One line: say() would print the usage's line breaks as \x0a.
        say(" ".join(self.format_usage().split()), True)
        say("%s: error: %s" % (self.prog, redact(
            message, os.environ.get(TOKEN_ENV, "").strip() or None)), True)
        self.exit(64)


def scale_arg(text):
    """argparse type: a positive, finite scale denominator."""
    try:
        value = float(text)
    except ValueError:
        value = 0
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError(
            "%s is not a scale. Give the denominator, such as 24000 for "
            "1:24000" % text)
    return value


def _parse(argv):
    ap = _Parser(
        prog="deadwidget.py",
        description="Find the Experience Builder widgets bound to a layer "
                    "that no longer exists or was renumbered, and the "
                    "Dashboards widgets bound to data they cannot read.",
        epilog="Read-only. Nothing is written without --apply.",
        allow_abbrev=False)
    ap.add_argument("app", nargs="?", metavar="APP_JSON",
                    help="the app's item /data, the published copy, saved "
                         "as JSON (offline mode)")
    ap.add_argument("--resource", metavar="FILE",
                    help="the app's config/config.json resource, the "
                         "builder's draft, to audit and compare with APP_JSON")
    ap.add_argument("--webmap", action="append", default=[],
                    metavar="[ITEMID=]FILE",
                    help="a web map's /data saved as JSON. Repeatable.")
    ap.add_argument("--service", action="append", default=[],
                    metavar="URL=FILE",
                    help="a service's ?f=json description saved as JSON. "
                         "Repeatable.")
    ap.add_argument("--layer-item", dest="layer_item", action="append",
                    default=[], metavar="ITEMID=FILE",
                    help="a Map Image Layer item's /data saved as JSON, for a "
                         "web map layer added from that item. Repeatable.")
    ap.add_argument("--before", action="append", default=[],
                    metavar="URL=FILE",
                    help="a service's ?f=json description saved before a "
                         "republish. A layer whose name moved to another id "
                         "is RENUMBERED. Repeatable.")
    ap.add_argument("--app-scale", dest="app_scale", type=scale_arg,
                    default=0, metavar="DENOMINATOR",
                    help="the scale the app opens at, as the denominator "
                         "(24000 for 1:24000). A filter on a layer whose "
                         "scale range hides it there is OUT OF SCALE.")
    ap.add_argument("--fields", action="store_true",
                    help="also check the field names each widget asks for "
                         "against its layer. Offline this needs --layer.")
    ap.add_argument("--layer", action="append", default=[],
                    metavar="URL=FILE",
                    help="with --fields, offline: a layer's ?f=json "
                         "description, where URL ends in the layer id. "
                         "Repeatable.")
    ap.add_argument("--buckets", metavar="FILE",
                    help="count the rows of a layer that no filter in this "
                         "file keeps, and those that two keep")
    ap.add_argument("--dashboard", action="store_true",
                    help="the input is an ArcGIS Dashboards item's /data, not "
                         "an Experience Builder app")
    ap.add_argument("--dash-layer", dest="dash_layer", action="append",
                    default=[], metavar="ITEMID/LAYERID=FILE",
                    help="with --dashboard, offline: a layer's ?f=json "
                         "description, for the layer a dataset names. "
                         "Repeatable.")
    ap.add_argument("--dash-service", dest="dash_service", action="append",
                    default=[], metavar="ITEMID=FILE",
                    help="with --dashboard, offline: the ?f=json description "
                         "of a layer item's service, to tell a removed layer "
                         "from an unread one. Repeatable.")
    ap.add_argument("--portal", metavar="URL",
                    help="portal url (online mode), for example "
                         "https://org.maps.arcgis.com")
    ap.add_argument("--item", metavar="ITEMID",
                    help="the app's item id (online mode)")
    ap.add_argument("--token",
                    help="a portal token. Prefer the %s environment variable."
                         % TOKEN_ENV)
    ap.add_argument("--trust-host", dest="trust_host", action="append",
                    default=[], metavar="HOST",
                    help="another host to read services from and send the "
                         "token to, such as a federated server. Repeatable.")
    ap.add_argument("--out", metavar="FILE", help="path for a JSON report")
    ap.add_argument("--apply", action="store_true",
                    help="write --out. Without this nothing is written.")
    ap.add_argument("--self-test", dest="self_test", action="store_true",
                    help="run the offline assertions and exit")
    return ap.parse_args(argv)


def say(text, err=False):
    """Print one line of printable ASCII. A scheduled job on Windows redirects
    stdout as cp1252, and a widget label outside it would crash the report
    halfway. A control character comes out as \\xNN, so text from a config
    or a portal cannot move the cursor or start a line of its own.

    A stream is None under pythonw or with its fd closed, and then nothing is
    printed. A failed write to stdout raises, so the run reports it and exits
    2. A failed write to stderr is dropped: nothing is left to report it to.
    """
    text = CONTROL.sub(lambda m: "\\x%02x" % ord(m.group()), text)
    stream = sys.stderr if err else sys.stdout
    if stream is None:
        return
    try:
        print(text.encode("ascii", "backslashreplace").decode("ascii"),
              file=stream)
    except OSError:
        if not err:
            raise
        drop(stream)


def _usage(message):
    say("error: %s" % message, True)
    return 64


def _offline(args):
    """Loaders for saved JSON files. Returns (surfaces, webmap_get,
    service_get, item_get, source) or raises ValueError for a usage error."""
    services = parse_services(args.service)
    layer_items = {}
    for spec in args.layer_item:
        item, _, path = spec.partition("=")
        if not path or not ITEM_ID.match(item):
            raise ValueError("--layer-item takes ITEMID=FILE, where ITEMID is "
                             "32 hexadecimal characters: %s" % spec)
        layer_items[item] = path
    surfaces = [(DATA, lambda: read_json_file(args.app))]
    if args.resource:
        surfaces.append((RESOURCE, lambda: read_json_file(args.resource)))
    items = set()
    read = False
    for _, loader in surfaces:
        try:
            items |= webmap_items(check_app(loader()))
            read = True
        except Unread:
            pass        # audit() reports it; there is nothing to bind to
    # With no configuration read there is nothing to bind a web map to, and
    # the unread app, not a --webmap usage error, is what the run reports.
    files = bind_webmaps(args.webmap, items) if read else {}

    def webmap_get(item):
        if item not in files:
            raise Unread("no --webmap file was given for this item")
        return read_json_file(files[item])

    def service_get(url):
        if url not in services:
            raise Unread("no --service file was given for this url")
        return read_json_file(services[url])

    def item_get(item):
        if item not in layer_items:
            raise Unread("no --layer-item file was given for this item")
        return read_json_file(layer_items[item])

    return surfaces, webmap_get, service_get, item_get, args.app


def _fetcher(args, token):
    """get(url) for online mode: only accepted hosts, the token only where it
    may go. Returns (get, sharing/rest url, referer)."""
    rest = rest_root(args.portal)
    referer = strip_userinfo(args.portal).rstrip("/")
    trusted = set(host.lower() for host in args.trust_host)

    def token_ok(url):
        return sends_token(url, args.portal, trusted)

    def host_ok(url):
        return reads_host(url, args.portal, trusted)

    def get(url, bust=False, params=None):
        if not reads_host(url, args.portal, trusted):
            raise Unread("not on the portal's host or a host named with "
                         "--trust-host, so it was not fetched")
        secret = token if token and token_ok(url) else None
        return http_json(url, secret, referer, bust,
                         redirect_ok=token_ok if secret else host_ok,
                         query=params)
    return get, rest, referer


def _online(args, token):
    """Loaders that read the portal and the services over REST."""
    get, rest, referer = _fetcher(args, token)
    item_url = "%s/content/items/%s" % (rest, args.item)
    surfaces = [(DATA, lambda: get(item_url + "/data")),
                (RESOURCE, lambda: get(item_url +
                                       "/resources/config/config.json",
                                       bust=True))]

    def webmap_get(item):
        if not ITEM_ID.match(item):
            raise Unread("not an item id, so it was not fetched")
        return get("%s/content/items/%s/data" % (rest, item))

    # A layer item's /data is read like a web map's.
    return (surfaces, webmap_get, get, webmap_get,
            "%s item %s" % (referer, args.item))


def _online_dash(args, token):
    """Dashboard loaders over REST. A layer item's url comes from the item,
    a web map layer's from the web map. The service is read first, so a
    layer it no longer publishes is told apart from one that is unread."""
    get, rest, referer = _fetcher(args, token)
    roots = {}

    def webmap_get(item):
        if not ITEM_ID.match(item):
            raise Unread("not an item id, so it was not fetched")
        return get("%s/content/items/%s/data" % (rest, item))

    def layer_get(item, lid, entry):
        if entry is not None:
            if not entry["check"]:
                raise Unread("the web map layer names no feature layer url")
            root, index = entry["check"]
        else:
            if not ITEM_ID.match(item):
                raise Unread("not an item id, so it was not fetched")
            info = get("%s/content/items/%s" % (rest, item))
            problem = payload_error(info)
            if problem:
                raise Unread(problem)
            root = service_root(info.get("url") if isinstance(info, dict)
                                else None)[0]
            if not root:
                raise Unread("item %s names no map or feature service url"
                             % item)
            index = lid
        if root not in roots:
            try:
                roots[root] = service_ids(get(root))
            except Unread as exc:
                roots[root] = "%s" % exc
        if isinstance(roots[root], str):
            raise Unread("service %s could not be read: %s"
                         % (root, roots[root]))
        if index not in roots[root]:
            raise Removed("the service %s no longer publishes layer %s"
                       % (root, index))
        url = "%s/%s" % (root, index)
        return Layer(layer_fields(get(url)), url)

    return ((lambda: get("%s/content/items/%s/data" % (rest, args.item))),
            webmap_get, layer_get, "%s item %s" % (referer, args.item))


def _offline_dash(args):
    """Dashboard loaders for saved JSON files, or ValueError."""
    layers = parse_keyed(args.dash_layer, "--dash-layer", True)
    services = parse_keyed(args.dash_service, "--dash-service", False)
    try:
        items = dash_webmaps(check_dashboard(read_json_file(args.app)))
    except Unread:
        items = None        # dash_audit reports it
    files = bind_webmaps(args.webmap, items) if items is not None else {}

    def webmap_get(item):
        if item not in files:
            raise Unread("no --webmap file was given for this item")
        return read_json_file(files[item])

    def layer_get(item, lid, entry):
        if entry is None and item in services:
            if lid not in service_ids(read_json_file(services[item])):
                raise Removed("the --dash-service file for item %s does not "
                           "publish layer %s" % (item, lid))
        key = "%s/%s" % (item, lid)
        if key not in layers:
            raise Unread("no --dash-layer file was given for %s" % key)
        ident = "%s/%s" % entry["check"] if entry and entry["check"] else None
        return Layer(layer_fields(read_json_file(layers[key])), ident)

    return ((lambda: read_json_file(args.app)), webmap_get, layer_get,
            args.app)


def main(argv=None, environ=None):
    args = _parse(sys.argv[1:] if argv is None else argv)
    environ = os.environ if environ is None else environ
    if args.self_test:
        return self_test()
    if args.buckets:
        return _buckets(args, (args.token or environ.get(TOKEN_ENV)
                               or "").strip() or None)
    online = bool(args.portal or args.item)
    if online and args.app:
        return _usage("give APP_JSON or --portal and --item, not both")
    if not online and not args.app:
        return _usage("give APP_JSON, or --portal and --item. Use "
                      "--self-test to verify the tool without them.")
    if args.apply and not args.out:
        return _usage("--apply needs --out")
    if args.layer and not args.fields:
        return _usage("--layer needs --fields")
    if args.dashboard and args.fields:
        return _usage("--dashboard always checks fields, so --fields has no "
                      "meaning there")
    if args.dashboard and (args.resource or args.service or args.layer_item
                           or args.before or args.app_scale):
        return _usage("--resource, --service, --layer-item, --before and "
                      "--app-scale are Experience Builder inputs. A dashboard "
                      "takes --webmap, "
                      "--dash-layer and --dash-service")
    if not args.dashboard and (args.dash_layer or args.dash_service):
        return _usage("--dash-layer and --dash-service need --dashboard")
    if args.out and os.path.exists(args.out):
        # The saved app JSON is often the only copy from before an edit.
        # A spec such as ITEMID=FILE is tried whole and after its "=".
        for spec in ([args.app, args.resource] + args.webmap + args.service
                     + args.layer_item + args.layer + args.before + args.dash_layer
                     + args.dash_service):
            for path in [spec] + (spec or "").split("=", 1)[1:]:
                if (path and os.path.exists(path)
                        and os.path.samefile(path, args.out)):
                    return _usage("--out %s is one of the inputs, and the "
                                  "report would replace it" % args.out)
    # Stripped: `set DEADWIDGET_TOKEN=abc ` on Windows keeps the space.
    token = (args.token or environ.get(TOKEN_ENV) or "").strip() or None
    if online:
        if not args.portal or not args.item:
            return _usage("online mode needs both --portal and --item")
        if not re.match(r"^https?://", args.portal):
            return _usage("--portal must start with https:// or http://")
        if not ITEM_ID.match(args.item):
            return _usage("--item must be 32 hexadecimal characters")
        try:
            parts = urllib.parse.urlparse(args.portal)
            host = parts.hostname or ""
        except ValueError as exc:
            return _usage("--portal is not a valid url: %s" % exc)
        if parts.query or parts.fragment:
            # Refused, not stripped: the tool prints the portal url in
            # messages, and a token in its query is not the --token value,
            # so redact() cannot find it. The message does not quote it.
            return _usage("--portal must not carry a ? query or a # "
                          "fragment. Give the token through %s." % TOKEN_ENV)
        if token and args.portal.startswith("http://") \
                and not is_loopback(host):
            return _usage("refusing to send a token to a plain http portal")
    try:
        if args.dashboard:
            if online:
                loaders = _online_dash(args, token)
            else:
                try:
                    loaders = _offline_dash(args)
                except ValueError as exc:
                    return _usage(exc)
            return _dash_run(args, token, *loaders)
        try:
            before = dict((url, (lambda path=path: read_json_file(path)))
                          for url, path in parse_services(
                              args.before, "--before").items())
            loaders = _online(args, token) if online else _offline(args)
            layers = parse_layers(args.layer)
        except ValueError as exc:
            return _usage(exc)

        def field_get(url):
            """A layer's description: loaders[2] reads any url online."""
            if online:
                return loaders[2](url)
            if url not in layers:
                raise Unread("no --layer file was given for this url")
            return read_json_file(layers[url])

        return _run(args, token, *loaders, before=before,
                    scale=args.app_scale,
                    field_get=field_get if args.fields else None)
    except Exception as exc:
        # Deliberately broad. Exit 1 means "dangling references found", so a
        # crash on input nobody foresaw must never leave with it.
        say("error: deadwidget could not complete, so this run proves "
            "nothing: %s: %s" % (type(exc).__name__, redact("%s" % exc, token)),
            True)
        return 2


def drop(stream):
    """Point a dead stream's fd at devnull, or the flush at exit fails again
    and Python turns the exit code into 120."""
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, stream.fileno())
    os.close(null)


def flushed(code, stream):
    """code, or 2 when the reader of the output went away, as with | head.
    A stream that is None was never there, so it cannot have gone away."""
    if stream is None:
        return code
    try:
        stream.flush()
    except OSError:
        drop(stream)
        return 2
    return code


def _run(args, token, surfaces, webmap_get, service_get, item_get, source,
         before=None, scale=0, field_get=None):
    """Audit, print, and write the report file behind --apply."""
    report = audit(surfaces, webmap_get, service_get, item_get, before, scale,
                   field_get)
    return _emit(args, token, describe(report),
                 lambda: document(report, source), exit_code(report))


def _dash_run(args, token, load, webmap_get, layer_get, source):
    """Lint a dashboard, print, and write the report file behind --apply."""
    findings, counts, unread, reads = dash_audit(load, webmap_get, layer_get)
    return _emit(args, token, dash_describe(findings, counts, unread, reads),
                 lambda: dash_document(findings, counts, unread, source),
                 dash_exit(findings, unread))


def _buckets(args, token):
    """The --buckets mode. The layer url is the operator's own, so its host is
    read, and it gets the token, as the portal's host does."""
    if args.app or args.item or args.dashboard or args.fields:
        return _usage("--buckets is a mode of its own: give it the file, and "
                      "--out if you want a report")
    if args.apply and not args.out:
        return _usage("--apply needs --out")
    try:
        doc = read_buckets(args.buckets)
    except ValueError as exc:
        return _usage(exc)
    args.portal = args.portal or doc["layer"]
    lines, report, code = check_buckets(doc, _fetcher(args, token)[0])
    return _emit(args, token, lines, lambda: report, code)


def _emit(args, token, lines, report_doc, code):
    """Print the lines, and write report_doc() to --out only with --apply."""
    for line in lines:
        say(redact(line, token))
    if args.out:
        if not args.apply:
            say("")
            say("Check only. %s was not written. Re-run with --apply."
                % args.out)
            return code
        text = redact(json.dumps(report_doc(), indent=2, sort_keys=True),
                      token)
        try:
            with io.open(args.out, "w", encoding="ascii") as handle:
                handle.write(text + "\n")
        except (IOError, OSError) as exc:
            say("error: could not write %s: %s" % (args.out, exc), True)
            return 2
        say("")
        say("wrote %s" % args.out)
    return code


# --------------------------------------------------------------- self-test

def summary(passed, failed):
    """The footer. 0 only when nothing failed."""
    total = passed + len(failed)
    print("%d assertions, %d failed" % (total, len(failed)))
    for label in failed:
        print("  FAILED: %s" % label)
    return 1 if failed else 0


def self_test():
    """Assertions over the decision core, the files and one loopback portal."""
    passed = [0]
    failed = []

    def check(cond, label):
        if cond:
            passed[0] += 1
            print("PASS  %s" % label)
        else:
            failed.append(label)
            print("FAIL  %s" % label)

    def raises(fn, label, kind=ValueError):
        try:
            fn()
        except kind as exc:
            check(True, label)
            return exc
        except Exception as exc:
            check(False, "%s (wrong exception %r)" % (label, exc))
        else:
            check(False, "%s (no error raised)" % label)

    print("deadwidget self-test: synthetic configs, one loopback portal, no "
          "credentials")
    print("-" * 68)

    wm_id = "0123456789abcdef0123456789abcdef"
    app_id = "fedcba9876543210fedcba9876543210"

    def fixture(base, other=None):
        """A web map, its services, and an app bound to it."""
        other = other or base
        zoning = base + "/Planning/Zoning/MapServer"
        utilities = base + "/Utilities/Water/MapServer"
        hydrants = other + "/Hosted/Hydrants/FeatureServer"
        parks = base + "/Hosted/Parks/FeatureServer"
        roads = base + "/Transport/Roads/MapServer"
        lookup = base + "/Reference/Lookup/MapServer"
        webmap = {"operationalLayers": [
            {"id": "18f00000001-layer-25", "layerType":
             "ArcGISMapServiceLayer", "title": "Zoning", "url": zoning,
             "layers": [{"id": n, "minScale": 0} for n in range(16)]},
            {"id": "18f00000002-layer-3", "layerType":
             "ArcGISMapServiceLayer", "title": "Water", "url": utilities},
            {"id": "18f00000003-layer-4", "layerType": "ArcGISFeatureLayer",
             "title": "Hydrants", "url": hydrants + "/3?token=abc"},
            {"id": "Group_5", "layerType": "GroupLayer", "title": "Reference",
             "layers": [
                 {"id": "18f00000004-layer-6", "layerType":
                  "ArcGISFeatureLayer", "title": "Parks", "url": parks + "/0"},
                 {"id": "18f00000005-layer-7", "layerType":
                  "ArcGISMapServiceLayer", "title": "Roads", "url": roads,
                  "layers": [{"id": 0}, {"id": 1}]}]},
            {"id": "18f00000006-layer-8", "layerType": "VectorTileLayer",
             "title": "Basemap overlay"}],
            "tables": [{"id": "Lookup_0", "title": "Lookup",
                        "url": lookup + "/5"}]}
        services = {
            zoning: {"layers": [{"id": n} for n in range(16)]},
            utilities: {"layers": [{"id": 0}, {"id": 1, "subLayerIds": [2]},
                                   {"id": 2, "parentLayerId": 1}]},
            hydrants: {"layers": [{"id": n} for n in range(4)]},
            parks: {"layers": [{"id": 0}]},
            roads: {"layers": [{"id": 0}, {"id": 1}]},
            lookup: {"layers": [{"id": 0}], "tables": [{"id": 5}]},
        }

        def use(dsid, root="dataSource_1"):
            return {"dataSourceId": dsid, "mainDataSourceId": dsid,
                    "rootDataSourceId": root}

        root = "dataSource_1-"
        app = {
            "widgets": {
                "widget_1": {"uri": "widgets/arcgis/arcgis-map/",
                             "label": "Map",
                             "useDataSources": [use("dataSource_1")],
                             "config": {"initialMapDataSourceID":
                                        "dataSource_1"}},
                "widget_2": {"label": "Zoning search", "useDataSources": [
                    use(root + "18f00000001-layer-25-15"),
                    use(root + "18f00000001-layer-25-1")]},
                "widget_3": {"label": "Water near me", "config": {
                    "configInfo": {"dataSource_1": {"x": 1},
                                   "someOtherKey": {}}},
                    "useDataSources": [use(root + "18f00000002-layer-3-2")]},
                "widget_4": {"label": "Hydrant table", "useDataSources": [
                    use(root + "18f00000003-layer-4")],
                    "config": {"tableMode": "MAP", "layersConfig": [
                        {"id": root + "18f00000003-layer-4-77",
                         "useDataSource": use(root + "18f00000003-layer-4")}]}},
                "widget_5": {"label": "Parks list", "useDataSources": [
                    use(root + "Group_5-18f00000004-layer-6"),
                    use(root + "Group_5-18f00000005-layer-7-1"),
                    use(root + "Lookup_0")]},
                "widget_6": {"label": "Bookmarks", "config": {"bookmarks": [
                    {"mapDataSourceId": "dataSource_1"}]}},
            },
            "dataSources": {
                "dataSource_1": {"id": "dataSource_1", "type": "WEB_MAP",
                                 "itemId": wm_id},
                "widget_2_output_1": {"id": "widget_2_output_1",
                                      "type": "FEATURE_LAYER",
                                      "isOutputFromWidget": True,
                                      "originDataSources": [
                                          use(root + "18f00000001-layer-25-15")
                                      ]},
            },
            "messageConfigs": {},
            "exbVersion": "1.19.0",
        }
        return app, webmap, services

    base = "https://gis.example.com/server/rest/services"
    app, webmap, services = fixture(base)

    def run(app_doc, webmap_doc=None, service_docs=None, resource=None,
            items=None, before=None, scale=0):
        docs = services if service_docs is None else service_docs
        surfaces = [(DATA, lambda: app_doc)]
        if resource is not None:
            surfaces.append((RESOURCE, lambda: resource))

        def wm_get(item):
            if webmap_doc is None:
                raise Unread("no web map")
            return webmap_doc

        def svc_get(url):
            if url not in docs:
                raise Unread("no service")
            return docs[url]

        def item_get(item):
            if item not in (items or {}):
                raise Unread("no layer item")
            return items[item]
        return audit(surfaces, wm_get, svc_get, item_get, before, scale)

    def only_map_of(item):
        return {"widgets": {"widget_1": {"useDataSources": [
            {"dataSourceId": "dataSource_1"}]}},
            "dataSources": {"dataSource_1": {"type": "WEB_MAP",
                                             "itemId": item}}}

    def statuses(report):
        return dict((ref.dsid, verdict.status)
                    for _, ref, verdict in report.findings)

    def copy(doc):
        return json.loads(json.dumps(doc))

    # ---- the clean app
    report = run(app, webmap)
    check(exit_code(report) == 0 and report.count(DANGLING) == 0,
          "the clean fixture resolves every reference and exits 0")
    check(len(report.findings) == 33,
          "and it checked all 33 references, not zero")
    check(report.services_read == 6 and report.services_total == 6,
          "it read the six services a reference needed")
    check(report.webmaps_read == 1, "and the one web map the app names")
    shifted = copy(services)
    shifted[base + "/Planning/Zoning/MapServer"] = {"layers": [
        {"id": n, "name": "Parcels" if n == 15 else "Zoning %d" % n}
        for n in range(16)]}
    check(exit_code(run(app, webmap, shifted)) == 0,
          "with no name recorded anywhere, a republish that gives id 15 to "
          "another layer still reads ok: nothing says what it named (Limits)")

    # ---- trap (b): whole ids at dash boundaries, never substrings
    wm = copy(webmap)
    wm["operationalLayers"][0]["layers"] = [{"id": 15, "minScale": 0}]
    got = statuses(run(app, wm))
    check(got["dataSource_1-18f00000001-layer-25-15"] == OK,
          "sublayer 15 is published, so layer-25-15 resolves")
    check(got["dataSource_1-18f00000001-layer-25-1"] == DANGLING,
          "and layer-25-1 is DANGLING although it is a prefix of layer-25-15"
          "  <-- pinned defect")
    wm["operationalLayers"][0]["layers"] = [{"id": 1, "minScale": 0}]
    got = statuses(run(app, wm))
    check(got["dataSource_1-18f00000001-layer-25-1"] == OK and
          got["dataSource_1-18f00000001-layer-25-15"] == DANGLING,
          "and the reverse: layer-25-15 is not found inside a published "
          "layer-25-1  <-- pinned defect")
    index = index_webmap(webmap)
    svc_x = base + "/X/MapServer"
    svc_y = base + "/Y/MapServer"
    nest = index_webmap({"operationalLayers": [
        {"id": "X-layer-2", "layerType": "ArcGISMapServiceLayer",
         "url": svc_x},
        {"id": "A", "layerType": "ArcGISMapServiceLayer", "url": svc_x},
        {"id": "A-5", "layerType": "ArcGISMapServiceLayer", "url": svc_y},
        {"id": "B", "layerType": "ArcGISMapServiceLayer"}]})
    nest_svc = {svc_x: frozenset(["5"]), svc_y: frozenset(["3"])}
    check(judge_child("X-layer-215", nest, nest_svc).status == DANGLING,
          "a deleted layer X-layer-215 is not sublayer 5 of X-layer-2: the "
          "dash is part of the match  <-- pinned defect")
    got = judge("dataSource_10-18f00000001-layer-25-15", app["dataSources"],
                {wm_id: index}, {})
    check(got.status == DANGLING and
          "not a data source this app declares" in got.reason,
          "dataSource_10-... is not a child of dataSource_1  <-- pinned defect")
    check(judge_child("A-5-3", nest, nest_svc).status == OK,
          "when two map service ids both prefix a reference, the longer one "
          "owns it")
    check(judge_child("B-x", nest, nest_svc).status == DANGLING,
          "a sublayer id that is not a number is DANGLING even when the "
          "service could not be asked")
    both = {"dataSource_1": {"type": "WEB_MAP", "itemId": "x"},
            "dataSource_1-extra": {"type": "WEB_MAP", "itemId": wm_id}}
    check(split_root("dataSource_1-extra-18f00000006-layer-8", both)
          == ("dataSource_1-extra", "18f00000006-layer-8"),
          "when two declared ids both prefix a reference, the longer one "
          "owns it")
    check(judge_child("18f00000001-layer-25-abc", index, {}).status
          == DANGLING, "a sublayer id that is not a number is DANGLING")
    # Group sublayer 3 holds 4; 4 holds 5. A chain names a nested sublayer
    # from its top-level group down, as another saved config does.
    tree = service_ids({"layers": [
        {"id": 3, "parentLayerId": -1, "subLayerIds": [4]},
        {"id": 4, "parentLayerId": 3, "subLayerIds": [5]},
        {"id": 5, "parentLayerId": 4}, {"id": 0, "parentLayerId": -1}]})
    check(tree == frozenset(["0", "3", "4", "5", "3-4", "3-4-5"]),
          "a service publishes a nested sublayer by its own id and by the "
          "chain from its top-level group")
    chains = {svc_x: tree}
    check([judge_child("X-layer-2-" + sid, nest, chains).status
           for sid in ("3-4", "3-4-5", "4", "5")] == [OK] * 4,
          "a nested sublayer resolves as <layer>-<group>-<sublayer> and as "
          "<layer>-<sublayer>  <-- pinned defect")
    check([judge_child("X-layer-2-" + sid, nest, chains).status
           for sid in ("0-4", "4-5", "3-5", "3-4-9", "3-x")] == [DANGLING] * 5,
          "a chain whose ids are not parent and child from the top down is "
          "DANGLING")
    check(service_ids({"layers": [{"id": 1, "parentLayerId": 2},
                                  {"id": 2, "parentLayerId": 1}]})
          == frozenset(["1", "2", "2-1", "1-2"]),
          "a parent loop in a malformed service ends, and does not hang")
    nested_app = {"widgets": {"w": {"useDataSources": [
        {"dataSourceId": "dataSource_1-L-3-4",
         "mainDataSourceId": "dataSource_1-L-3-4",
         "rootDataSourceId": "dataSource_1"}]}},
        "dataSources": {"dataSource_1": {"type": "WEB_MAP", "itemId": wm_id}}}
    nested_wm = {"operationalLayers": [
        {"id": "L", "layerType": "ArcGISMapServiceLayer", "url": svc_x}]}
    tree_doc = {"layers": [{"id": 3, "parentLayerId": -1},
                           {"id": 4, "parentLayerId": 3}]}
    report = run(nested_app, nested_wm, {svc_x: tree_doc})
    check(exit_code(report) == 0 and report.services_read == 1,
          "an app bound to a nested sublayer by its chain exits 0 after "
          "reading the service, not 1 unread  <-- pinned defect")
    report = run(nested_app, nested_wm, {svc_x: {"layers": [
        {"id": 3, "parentLayerId": -1}, {"id": 4, "parentLayerId": -1}]}})
    check(exit_code(report) == 1,
          "and exits 1 once a republish moves sublayer 4 out of group 3")
    wm = copy(nested_wm)
    wm["operationalLayers"][0]["layers"] = [{"id": 4, "minScale": 0}]
    check(statuses(run(nested_app, wm, {svc_x: tree_doc}))[
        "dataSource_1-L-3-4"] == DANGLING,
          "a scale-range layers array that omits the group omits the chain")

    # ---- trap (a): a map service with no layers array publishes what the
    # service holds, so the service is read
    report = run(app, webmap)
    got = statuses(report)
    check(got["dataSource_1-18f00000002-layer-3-2"] == OK,
          "a map service layer with no layers array resolves sublayer 2 from "
          "the service  <-- pinned defect")
    check("dataSource_1-18f00000002-layer-3-2" not in
          [ref.dsid for _, ref, v in report.findings if v.status != OK],
          "and a nested service sublayer resolves by its own id, "
          "<layer>-<sublayer>")
    docs = dict(services)
    docs[base + "/Utilities/Water/MapServer"] = {"layers": [{"id": 0},
                                                            {"id": 1}]}
    got = statuses(run(app, webmap, docs))
    check(got["dataSource_1-18f00000002-layer-3-2"] == DANGLING,
          "and it is DANGLING once a republish drops sublayer 2 from the "
          "service")
    docs = dict(services)
    del docs[base + "/Utilities/Water/MapServer"]
    report = run(app, webmap, docs)
    check(statuses(report)["dataSource_1-18f00000002-layer-3-2"] == UNJUDGED,
          "a service that could not be read leaves its sublayers UNJUDGED, "
          "never ok  <-- pinned defect")
    check(exit_code(report) == 2,
          "and the run exits 2, because unread is not clean  <-- pinned defect")
    check(any("Water" in what for what, _ in report.unread),
          "and the unread service is named")

    # ---- a secured service answering anonymously
    docs = dict(services)
    docs[base + "/Utilities/Water/MapServer"] = {"layers": [], "tables": []}
    report = run(app, webmap, docs)
    check(statuses(report)["dataSource_1-18f00000002-layer-3-2"] == UNJUDGED,
          "an empty layer list is read as secured, not as a service that "
          "publishes nothing  <-- pinned defect")
    check(exit_code(report) == 2, "and exits 2 rather than 1")
    raises(lambda: service_ids({"error": {"code": 499,
                                          "message": "Token Required"}}),
           "a service error body is unread, not a service with no layers",
           Unread)
    exc = raises(lambda: service_ids({"error": {"code": 498, "message":
                                                "Invalid token."}}),
                 "a service answering 498 is unread", Unread)
    check("error 498: Invalid token." in "%s" % exc,
          "and the portal's message is kept, not 'not a service'  "
          "<-- pinned defect")
    raises(lambda: service_ids({"currentVersion": 11.1}),
           "a body with no layers or tables key is not a service description",
           Unread)
    raises(lambda: service_ids([1, 2]), "nor is a JSON array", Unread)
    check(service_ids({"layers": [{"id": 0}, "junk", {"name": "x"}],
                       "tables": [{"id": 4}]}) == frozenset(["0", "4"]),
          "layer and table ids are both published, and junk entries skipped")
    check(service_ids({"layers": 5, "tables": [{"id": 2}]})
          == frozenset(["2"]), "a layers key that is not a list is ignored")
    check(index_webmap({"operationalLayers": [
        {"id": "G", "layerType": "GroupLayer", "layers": 7}],
        "tables": 5})[0] == {"G": {"kind": "layer", "title": "G",
                                   "check": None, "opaque": None,
                                   "range": (0, 0), "groups": ()}},
          "a group's layers and a tables key that are not lists are ignored")

    # ---- a layers array with scale ranges is exclusive, one without is
    # only overrides, and the service still decides
    wm = copy(webmap)
    wm["operationalLayers"][0]["layers"] = [{"id": n, "minScale": 0}
                                            for n in range(16) if n != 1]
    reason = [v.reason for _, r, v in run(app, wm).findings
              if r.dsid.endswith("layer-25-1")][0]
    check("omits it, so it never exists in the browser" in reason,
          "a sublayer a layers array with a minScale omits is DANGLING "
          "without asking the service")
    wm["operationalLayers"][0]["layers"] = [{"id": 3, "popupInfo": {}}]
    report = run(app, wm)
    check(statuses(report)["dataSource_1-18f00000001-layer-25-1"] == WARN and
          report.count(DANGLING) == 0 and exit_code(report) == 0,
          "a Map Viewer Classic layers array, popups and no minScale, only "
          "overrides: a sublayer it omits still resolves from the service, "
          "and is a WARN, not DANGLING  <-- pinned defect")
    wm["operationalLayers"][0]["layers"] = [
        {"id": 3, "layerDefinition": {"minScale": 5000}}, "junk"]
    check(statuses(run(app, wm))["dataSource_1-18f00000001-layer-25-1"]
          == DANGLING and statuses(run(app, wm))[
              "dataSource_1-18f00000001-layer-25-15"] == DANGLING,
          "and a minScale inside layerDefinition makes the array exclusive")
    docs = dict(services)
    docs[base + "/Planning/Zoning/MapServer"] = {"layers": [
        {"id": n} for n in range(14)]}
    got = run(app, webmap, docs)
    reason = [v.reason for _, r, v in got.findings
              if r.dsid.endswith("layer-25-15")][0]
    check(statuses(got)["dataSource_1-18f00000001-layer-25-15"] == DANGLING
          and "no longer publishes layer 15" in reason,
          "a sublayer the web map lists but a republish renumbered away is "
          "DANGLING")
    check(exit_code(got) == 1, "and a dangling reference exits 1")
    wm = copy(webmap)
    wm["operationalLayers"][0]["layers"] = []
    check(index_webmap(wm)[1]["18f00000001-layer-25"]["listed"] is None,
          "an empty layers array is read as absent: the service decides")
    wm["operationalLayers"][0]["url"] = None
    report = run(app, wm)
    got = statuses(report)
    reason = [v.reason for _, r, v in report.findings
              if r.dsid.endswith("layer-25-15")][0]
    check(got["dataSource_1-18f00000001-layer-25-15"] == UNJUDGED and
          "the web map layer has no service url to confirm it" in reason,
          "a map service layer with no url cannot be confirmed, so UNJUDGED, "
          "and says why")
    check(report.unread == [] and exit_code(report) == 2,
          "and the run exits 2 although every input was read  "
          "<-- pinned defect")
    check(describe(report)[-1] == "VERDICT: INCOMPLETE. Something could not "
          "be read, so this run proves nothing about it.",
          "and its verdict is incomplete, with nothing unread and nothing inert"
          "  <-- pinned defect")

    # ---- a map service layer added from a Map Image Layer item. When the
    # web map's array does not decide the sublayers, the item's /data can
    layer_item = "abcdef0123456789abcdef0123456789"
    water_2 = "dataSource_1-18f00000002-layer-3-2"
    wm = copy(webmap)
    wm["operationalLayers"][1]["itemId"] = layer_item
    decides = {"layers": [{"id": 0, "minScale": 0},
                          {"id": 1, "layerDefinition": {"minScale": 0}}]}
    report = run(app, wm, items={layer_item: decides})
    reason = [v.reason for _, r, v in report.findings if r.dsid == water_2][0]
    check(statuses(report)[water_2] == DANGLING and exit_code(report) == 1 and
          "the layers array of its layer item %s sets scale ranges and omits "
          "it" % layer_item in reason,
          "a sublayer the layer item's scale-range array omits is DANGLING, "
          "although the web map has no layers array and the service "
          "publishes it  <-- pinned defect")
    check(report.items_read == 1 and describe(report)[1].endswith(
        ", layer items read: 1 of 1"),
          "and the run counts the layer item it read")
    check([exit_code(run(app, wm, items={layer_item: data})) for data in
           (None, {}, {"layers": [{"id": 0, "popupInfo": {}}]}, [1])]
          == [0] * 4,
          "a layer item with no data, or with no scale ranges, leaves the "
          "service to decide")
    report = run(app, wm)
    reason = [v.reason for _, r, v in report.findings if r.dsid == water_2][0]
    check(statuses(report)[water_2] == UNJUDGED and exit_code(report) == 2 and
          "its layer item %s could not be read" % layer_item in reason and
          ("layer item %s" % layer_item, "no layer item") in report.unread,
          "a layer item that cannot be read leaves the sublayer UNJUDGED and "
          "the run exits 2, never 0  <-- pinned defect")
    raises(lambda: item_data({"error": {"code": 403, "message": "denied"}}),
           "a layer item error body is unread", Unread)
    report = run(only_map_of(wm_id), wm)
    check(exit_code(report) == 0 and report.items_total == 0,
          "a layer item is read only when a reference needs it")
    wm["operationalLayers"][1]["layers"] = [{"id": 2, "minScale": 0}]
    report = run(app, wm)
    check(statuses(report)[water_2] == OK and report.items_total == 0,
          "the web map's own scale-range array wins, and the item is not read")
    wm["operationalLayers"][1]["layers"] = []
    wm["operationalLayers"][1]["itemId"] = "../x"
    check(index_webmap(wm)[1]["18f00000002-layer-3"]["item"] is None,
          "an itemId that is not an item id is never read")

    # ---- feature layers, tables, groups
    docs = dict(services)
    docs[base + "/Hosted/Hydrants/FeatureServer"] = {"layers": [
        {"id": 0}, {"id": 1}]}
    got = run(app, webmap, docs)
    check(got.count(DANGLING) == 2,
          "a feature layer whose service no longer has index 3 is DANGLING")
    reason = [v.reason for _, r, v in got.findings
              if r.dsid.endswith("layer-4") and v.status == DANGLING][0]
    check(base + "/Hosted/Hydrants/FeatureServer no longer" in reason and
          "token" not in reason,
          "and the url it was checked against drops the token query string")
    check(statuses(run(app, webmap))["dataSource_1-Lookup_0"] == OK,
          "a web map table resolves by its own id, with no sublayer index")
    check(judge_child("Lookup_0-0", index, {}).status == DANGLING,
          "and a table id with an index glued on is DANGLING")
    got = statuses(run(app, webmap))
    check(got["dataSource_1-Group_5-18f00000004-layer-6"] == OK,
          "a group layer's child is <group>-<child>")
    check(got["dataSource_1-Group_5-18f00000005-layer-7-1"] == OK,
          "and a map service inside a group is <group>-<layer>-<sublayer>")
    check(judge_child("18f00000004-layer-6", index, {}).status == DANGLING,
          "a group child addressed without its group is DANGLING")
    check(judge_child("18f00000006-layer-8", index, {}).status == OK,
          "a layer with no service url resolves on the web map alone")
    check(judge_child("Group_5", index, {}).status == OK,
          "and so does the group itself")
    check(judge_child("18f00000099-layer-1", index, {}).status == DANGLING,
          "a layer the web map no longer holds is DANGLING")
    wm = copy(webmap)
    wm["operationalLayers"].append({"title": "no id"})
    wm["operationalLayers"].append("junk")
    wm["tables"].append({"id": "Plain_9"})
    entries = index_webmap(wm)[0]
    check("Plain_9" in entries and len(entries) == 9,
          "layers with no id and non-objects are skipped when indexing")
    check(entries["18f00000003-layer-4"]["check"] ==
          (base + "/Hosted/Hydrants/FeatureServer", "3"),
          "a feature layer is confirmed against its service root and index")
    lower = base + "/Hosted/Hydrants/featureserver"
    tiles = base + "/Basemaps/Tiles/MapServer"
    odd = index_webmap({"operationalLayers": [
        {"id": "L", "layerType": "ArcGISFeatureLayer", "url": lower + "/3"},
        {"id": "T", "layerType": "ArcGISTiledMapServiceLayer", "url": tiles}]})
    got = judge_child("L", odd, {lower: frozenset(["0", "1"])})
    check(got.status == DANGLING,
          "a layer url written .../featureserver/3 is still checked against "
          "its service  <-- pinned defect")
    check(judge_child("T-2", odd, {tiles: frozenset(["2"])}).status == OK and
          judge_child("T-5", odd, {tiles: frozenset(["2"])}).status
          == DANGLING,
          "a tiled map service layer's sublayers are read from its service")
    gone = {"widgets": {"w": {"config": {"configInfo": {
        "widget_9_output_123": {}}}}}, "dataSources": {}}
    report = run(gone)
    check([r.dsid for _, r, _ in report.findings] == ["widget_9_output_123"]
          and exit_code(report) == 1,
          "a configInfo key naming a widget output the app no longer declares "
          "is DANGLING")

    # ---- children of layer kinds the tool does not model
    svc_v = base + "/Utility/Valves/FeatureServer"
    opaque = index_webmap({"operationalLayers": [
        {"id": "18f00000009-layer-2", "layerType": "SubtypeGroupLayer",
         "title": "Valves", "url": svc_v + "/0", "layers": [
             {"id": "18f0000000a-layer-3", "subtypeCode": 1}]},
        {"id": "Sketch_4412", "layerType": "ArcGISFeatureLayer",
         "title": "Sketch", "featureCollection": {"layers": []}},
        {"id": "kg1", "layerType": "KnowledgeGraphLayer", "title": "Graph"},
        {"id": "Plain_1", "layerType": "ArcGISFeatureLayer",
         "url": svc_v + "/0"}]})
    valves = {svc_v: frozenset(["0"])}
    for child, kind in (("18f00000009-layer-2-18f0000000a-layer-3",
                         "subtype group layer 'Valves'"),
                        ("Sketch_4412-0", "feature collection 'Sketch'"),
                        ("kg1-Person", "knowledge graph layer 'Graph'")):
        got = judge_child(child, opaque, valves)
        check(got.status == NOT_AUDITED and kind in got.reason,
              "a child of a %s is NOT AUDITED, not DANGLING  "
              "<-- pinned defect" % kind.split(" '")[0])
    check(judge_child("kg10", opaque, valves).status == DANGLING,
          "a deleted layer kg10 is not a child of the knowledge graph kg1: "
          "the dash is part of the match  <-- pinned defect")
    check(judge_child("18f00000009-layer-2", opaque, valves).status == OK,
          "and the subtype group layer itself is still checked")
    check(judge_child("Plain_1-0", opaque, valves).status == DANGLING,
          "a child of a plain feature layer, which has none, stays DANGLING")

    # ---- the data sources an app declares
    got = judge("dataSource_3-18f00000001-layer-25-0", app["dataSources"],
                {wm_id: index}, {})
    check(got.status == DANGLING and "not a data source" in got.reason,
          "a reference to a data source the app no longer declares is "
          "DANGLING")
    check(judge("widget_2_output_1", app["dataSources"], {}, {}).status == OK,
          "a declared widget output resolves")
    check(judge("widget_2_output_1-x", app["dataSources"], {}, {}).status
          == NOT_AUDITED, "a child of a widget output is NOT AUDITED")
    dsm = {"dataSource_7": {"type": "WEB_SCENE"}, "dataSource_8": "junk"}
    check(judge("dataSource_7-layer-1", dsm, {}, {}).status == NOT_AUDITED,
          "a web scene's children are NOT AUDITED, and say so")
    check("untyped" in judge("dataSource_8-x", dsm, {}, {}).reason,
          "a data source that is not an object is treated as untyped")
    svc_url = base + "/Hosted/Parks/FeatureServer"
    fs = {"dataSource_9": {"type": "FEATURE_SERVICE", "url": svc_url},
          "dataSource_11": {"type": "MAP_SERVICE"},
          "dataSource_12": {"type": "FEATURE_LAYER", "url": svc_url + "/4"},
          "dataSource_13": {"type": "FEATURE_LAYER", "url": svc_url + "/4",
                            "isOutputFromWidget": True},
          "dataSource_14": {"type": "FEATURE_LAYER", "url": svc_url},
          "dataSource_15": {"type": "SUBTYPE_GROUP_LAYER",
                            "url": svc_url + "/4"}}
    known = {svc_url: frozenset(["0"])}
    check(judge("dataSource_9-0", fs, {}, known).status == OK,
          "a feature service data source's child is its layer index")
    check(judge("dataSource_9-2", fs, {}, known).status == DANGLING,
          "and an index the service does not publish is DANGLING")
    check(judge("dataSource_9-0", fs, {}, {}).need == svc_url,
          "and the service is asked for only when a reference needs it")
    got = judge("dataSource_11-0", fs, {}, {})
    check(got.status == UNJUDGED and "has no service url" in got.reason,
          "a service data source with no url is UNJUDGED, and says why")
    check(judge("dataSource_12", fs, {}, known).status == DANGLING,
          "a standalone feature layer whose index was removed is DANGLING")
    check(judge("dataSource_13", fs, {}, {}).status == OK,
          "a widget output is never checked against a service")
    check(judge("dataSource_14", fs, {}, {}).status == OK,
          "a feature layer url with no index is not checked")
    check(judge("dataSource_15", fs, {}, known).status == DANGLING,
          "a data source of any type whose url names a removed layer is "
          "DANGLING")
    odd = {"dataSource_1": {"type": "WEB_MAP", "itemId": [wm_id]}}
    got = judge("dataSource_1-L-0", odd, {wm_id: index}, {})
    check(got.status == UNJUDGED and "names no web map item id" in got.reason,
          "a web map item id that is not a string is UNJUDGED, not a crash")
    odd["dataSource_2"] = {"type": "WEB_MAP", "itemId": 5}
    odd["dataSource_3"] = {"type": "WEB_MAP", "itemId": wm_id}
    check(webmap_items({"dataSources": odd}) == set([wm_id]),
          "and only string item ids are fetched  <-- pinned defect")
    odd["dataSource_4"] = {"type": "FEATURE_LAYER", "itemId": "f" * 32}
    check(webmap_items({"dataSources": odd}) == set([wm_id]),
          "and a hosted feature layer's item id is not taken for a web map")
    check(member(svc_url, "0", {svc_url: "boom"}, "x").status == UNJUDGED,
          "a service remembered as unreadable stays UNJUDGED")
    got = judge("dataSource_1-18f00000006-layer-8", app["dataSources"],
                {wm_id: "error 403: denied"}, {})
    check(got.status == UNJUDGED and "403" in got.reason,
          "a web map that could not be read leaves its children UNJUDGED")
    got = judge("dataSource_1-18f00000006-layer-8", app["dataSources"], {}, {})
    check(got.status == UNJUDGED and "never fetched" in got.reason,
          "and one that was never fetched says so")

    # ---- collecting references
    refs = collect_refs(app)
    paths = [r.path for r in refs]
    check("widgets.widget_2.useDataSources[1].dataSourceId" in paths,
          "a useDataSources dataSourceId is collected with its path")
    check("widgets.widget_3.config.configInfo{dataSource_1}" in paths,
          "a configInfo key that is a data source id is collected")
    check(not [p for p in paths if "someOtherKey" in p],
          "and a configInfo key of another shape is not")
    named = {"widgets": {"w": {"config": {"configInfo": {"parcels": {}}}}},
             "dataSources": {"parcels": {"type": "FEATURE_LAYER"}}}
    check([r.dsid for r in collect_refs(named)] == ["parcels"],
          "unless the app declares it as a data source id")
    gone = copy(app)
    gone["widgets"]["widget_3"]["config"]["configInfo"] = {"dataSource_3": {}}
    got = statuses(run(gone, webmap))
    check(got.get("dataSource_3") == DANGLING,
          "a configInfo key naming a data source the app no longer declares "
          "is collected and DANGLING  <-- pinned defect")
    check(not [p for p in paths if p.endswith("layersConfig[0].id")],
          "a table's layersConfig id, which only embeds an id, is not "
          "collected  <-- pinned defect")
    check([r.owner for r in refs if r.path.startswith("widgets.widget_2")][0]
          == "widget_2 (Zoning search)", "the owner is the widget and its "
          "label")
    check([r.owner for r in refs if r.path.startswith("dataSources")][0]
          == "widget_2_output_1",
          "an output's origin reference is owned by the output data source")
    check(len([p for p in paths if "mapDataSourceId" in p or
               "initialMapDataSourceID" in p]) == 2,
          "bookmarks and the map widget's initial map are collected")
    view = {"widgets": {"w": {"useDataSources": [
        {"dataSourceId": "dataSource_1-L-2-selection",
         "mainDataSourceId": "dataSource_1-L-2"}]}}, "dataSources": {},
        "top": ["x", {"dataSourceId": "dataSource_1"}]}
    ids = [r.dsid for r in collect_refs(view)]
    check(ids == ["dataSource_1-L-2", "dataSource_1"],
          "a data view id is judged through its main data source, and a "
          "reference in a top-level array is still collected")
    check([r.owner for r in collect_refs(view)][1] == "top",
          "and owned by its top-level key")

    def view_ids(use_ds):
        return [r.dsid for r in collect_refs(
            {"widgets": {"w": {"useDataSources": [use_ds]}}})]
    check(view_ids({"dataSourceId": "dataSource_1-L-99",
                    "mainDataSourceId": "dataSource_1-L"})
          == ["dataSource_1-L-99", "dataSource_1-L"],
          "a numeric suffix after the main id is a sublayer, not a data view, "
          "so it is judged  <-- pinned defect")
    check(len(view_ids({"dataSourceId": "dataSource_1-L-2-x",
                        "mainDataSourceId": "dataSource_1"})) == 2,
          "and so is a suffix with a dash in it")
    check(view_ids({"dataSourceId": "dataSource_1-L-view_7",
                    "mainDataSourceId": "dataSource_1-L",
                    "dataViewId": "view_7"}) == ["dataSource_1-L"],
          "a data view named by dataViewId is judged through its main")
    check(len(view_ids({"dataSourceId": "dataSource_1-L-other",
                        "mainDataSourceId": "dataSource_1-L",
                        "dataViewId": "view_7"})) == 2,
          "and a suffix that is not that dataViewId is judged")
    # Listed here, not read from CONTAINER_TYPES: a type deleted from the
    # constant must fail its own assertion.
    for dtype in ("WEB_MAP", "WEB_SCENE", "MAP_SERVICE", "FEATURE_SERVICE"):
        got = collect_refs({"widgets": {"w": {"useDataSources": [
            {"dataSourceId": "dataSource_1-Parcels_4077",
             "mainDataSourceId": "dataSource_1",
             "rootDataSourceId": "dataSource_1"}]}},
            "dataSources": {"dataSource_1": {"type": dtype}}})
        check([r.dsid for r in got][0] == "dataSource_1-Parcels_4077",
              "a one-word suffix under a %s main is a layer, not a data "
              "view, so it is judged  <-- pinned defect" % dtype)
    report = run({"widgets": {"w": {"useDataSources": [
        {"dataSourceId": "dataSource_1-Parcels_4077",
         "mainDataSourceId": "dataSource_1",
         "rootDataSourceId": "dataSource_1"}]}},
        "dataSources": {"dataSource_1": app["dataSources"]["dataSource_1"]}},
        {"operationalLayers": []})
    check(exit_code(report) == 1 and report.count(DANGLING) == 1,
          "and a layer the web map no longer holds exits 1, not a clean 0  "
          "<-- pinned defect")
    check(view_ids({"dataSourceId": "dataSource_1-L-selection",
                    "mainDataSourceId": "dataSource_1-L",
                    "dataViewId": 7}) == ["dataSource_1-L"] and
          view_ids({"dataSourceId": "dataSource_1-L-selection",
                    "mainDataSourceId": "dataSource_1-L",
                    "dataViewId": ""}) == ["dataSource_1-L"],
          "a dataViewId that is not a non-empty string falls back to the "
          "one-word rule")
    top = run({"widgets": {}, "dataSources": {},
               "top": [{"dataSourceId": "dataSource_9"}]})
    check(statuses(top) == {"dataSource_9": DANGLING} and exit_code(top) == 1,
          "a dangling reference in a top-level array is DANGLING, not inert  "
          "<-- pinned defect")
    check(collect_refs({"widgets": {"w": {"config": {"byId": {
        "dataSource_5": {"dataSourceId": "dataSource_1"}}}}},
        "dataSources": {"dataSource_5": {}}})[0].path
        == "widgets.w.config.byId.dataSource_5.dataSourceId" and
        len(collect_refs({"widgets": {"w": {"config": {"byId": {
            "dataSource_5": {}}}}}, "dataSources": {"dataSource_5": {}}}))
        == 0, "a key shaped like a data source id is a reference only in "
        "configInfo  <-- pinned defect")
    action = {"widgets": {}, "dataSources": {}, "messageConfigs": {
        "messageConfig_8": {"actions": [{"config": {"actionUseDataSource": {
            "dataSourceId": "dataSource_1-L-0",
            "mainDataSourceId": "dataSource_1-L-0",
            "rootDataSourceId": "dataSource_1"}}}]}}}
    found = collect_refs(action)
    check(len(found) == 3 and found[0].owner == "messageConfig_8" and
          found[0].path.startswith("messageConfigs.messageConfig_8.actions[0]"),
          "a message action's data source is collected and owned by its "
          "message config")
    view = "widget_1-dataSource_1"
    swipe = copy(app)
    swipe["widgets"]["widget_7"] = {"label": "Swipe", "config": {
        "swipeMapViewList": {view: {
            "leadingLayersId": [view + "-18f00000099-layer-1", 5],
            "trailingLayersId": [view + "-18f00000001-layer-25-15"]}}}}
    # widget_1-dataSource_4 is a map view the map widget left behind when
    # it moved to dataSource_1. The builder keeps its block.
    old = "widget_1-dataSource_4"
    swipe["widgets"]["widget_8"] = {"label": "Map Layers", "config": {
        "customizeLayerOptions": {view: {
            "showJimuLayerViewIds": [view + "-Group_5-18f00000004-layer-6"],
            "hiddenJimuLayerViewIds": [view + "-18f00000003-layer-4"]},
            old: {"showJimuLayerViewIds": [old + "-L1", old + "-L2"]}}}}
    refs = [r for r in collect_refs(swipe)
            if r.owner.startswith(("widget_7", "widget_8"))]
    found = [(r.dsid, r.path.split(".config.")[1]) for r in refs]
    check(found == [
        ("dataSource_1", "swipeMapViewList{%s}" % view),
        ("dataSource_1-18f00000099-layer-1",
         "swipeMapViewList.%s.leadingLayersId[0]" % view),
        ("dataSource_1-18f00000001-layer-25-15",
         "swipeMapViewList.%s.trailingLayersId[0]" % view),
        ("dataSource_1", "customizeLayerOptions{%s}" % view),
        ("dataSource_1-Group_5-18f00000004-layer-6", "customizeLayerOptions."
         "%s.showJimuLayerViewIds[0]" % view),
        ("dataSource_1-18f00000003-layer-4", "customizeLayerOptions."
         "%s.hiddenJimuLayerViewIds[0]" % view),
        ("dataSource_4", "customizeLayerOptions{%s}" % old)],
          "Swipe and Map Layers layer view ids and map view keys are "
          "collected, each with its widget id stripped  <-- pinned defect")
    check([r.inert for r in refs] == [""] * 6 + [STALE_VIEW],
          "a block for a map view the map widget no longer shows is one "
          "inert key, and nothing inside it is collected  <-- pinned defect")
    report = run(swipe, webmap)
    got = statuses(report)
    check(got["dataSource_1-18f00000099-layer-1"] == DANGLING and
          got["dataSource_4"] == INERT and
          got["dataSource_1-18f00000001-layer-25-15"] == OK and
          exit_code(report) == 1,
          "a Swipe layer the web map lost exits 1, not a clean 0  "
          "<-- pinned defect")
    del swipe["widgets"]["widget_7"]
    swipe["widgets"]["widget_9"] = {"label": "Swipe", "config": {
        "swipeMapViewList": {"widget_1-dataSource_3": {
            "leadingLayersId": ["widget_1-dataSource_3-L5"]}}}}
    report = run(swipe, webmap)
    lines = describe(report)
    check(exit_code(report) == 0 and report.count(INERT) == 2 and
          report.count(DANGLING) == 0 and lines[-1] == "VERDICT: every "
          "widget binding resolves, but 2 reference(s) that no widget reads "
          "do not: see INERT." and [x for x in lines if STALE_VIEW in x],
          "a stale Map Layers or Swipe block the builder left behind is one "
          "INERT note each and exits 0, not N DANGLING and 1  "
          "<-- pinned defect")
    check(collect_refs({"widgets": {"w": 5, "v": {"useDataSources": [
        5, {"dataSourceId": 7}]}}, "dataSources": {}}) == [],
          "a widget or a useDataSources entry of the wrong type names no "
          "map view and no reference, and does not crash")
    got = run(app, webmap)
    inert = [r for _, r, _ in got.findings if r.inert]
    check(len(inert) == 3 and all("layersConfig" in r.path for r in inert),
          "references inside a MAP-mode table's layersConfig are marked inert")
    beside = {"widgets": {"t": {"config": {"tableMode": "MAP",
                                           "layersConfig": [], "other": {
                                               "useDataSource": {
                                                   "dataSourceId":
                                                   "dataSource_1-L-9"}}}}},
              "dataSources": {"dataSource_1": {"type": "WEB_MAP",
                                               "itemId": wm_id}}}
    report = run(beside, nested_wm, {svc_x: {"layers": [{"id": 0}]}})
    check(statuses(report) == {"dataSource_1-L-9": DANGLING} and
          exit_code(report) == 1,
          "a dangling reference beside layersConfig in a MAP-mode table's "
          "config is DANGLING, exit 1, not INERT  <-- pinned defect")

    # ---- inert and divergence
    broken = copy(app)
    cfg = broken["widgets"]["widget_4"]["config"]
    cfg["layersConfig"][0]["useDataSource"] = {
        "dataSourceId": "dataSource_1-18f00000003-layer-9",
        "mainDataSourceId": "dataSource_1-18f00000003-layer-9"}
    report = run(broken, webmap)
    check(report.count(INERT) == 2 and exit_code(report) == 0,
          "a stale entry a MAP-mode table ignores is INERT and does not fail "
          "the run")
    cfg["tableMode"] = "LAYERS"
    report = run(broken, webmap)
    check(report.count(DANGLING) == 2 and exit_code(report) == 1,
          "the same entry in a table that reads layersConfig is DANGLING")
    report = run(app, webmap, resource=copy(app))
    check(not report.diverged and exit_code(report) == 0,
          "two identical configuration copies do not diverge")
    styled = copy(app)
    styled["widgets"]["widget_6"]["config"]["text"] = "<p style='x'>hi</p>"
    report = run(app, webmap, resource=styled)
    check(not report.diverged,
          "copies that differ only in rich text do not diverge  "
          "<-- pinned defect")
    moved = copy(app)
    moved["widgets"]["widget_2"]["useDataSources"][1] = {
        "dataSourceId": "dataSource_1-18f00000001-layer-25-2",
        "mainDataSourceId": "dataSource_1-18f00000001-layer-25-2"}
    report = run(app, webmap, resource=moved)
    check(report.diverged and exit_code(report) == 0,
          "a widget bound to another layer in the draft diverges, and exits "
          "0 because both bindings resolve")
    check(len(report.only_data) == 3 and len(report.only_resource) == 2,
          "and both sides of the difference are reported")
    check(len(report.surfaces) == 2 and report.surfaces[1][0] == RESOURCE,
          "both copies are audited, not only the one the builder shows")
    rebound = copy(app)
    rebound["dataSources"]["dataSource_1"]["itemId"] = wm_id[::-1]
    check(run(app, webmap, resource=rebound).diverged,
          "a data source bound to another item in one copy diverges")
    retyped = copy(app)
    retyped["dataSources"]["widget_2_output_1"]["type"] = "TABLE"
    check(run(app, webmap, resource=retyped).diverged,
          "and so does a data source whose type changed in one copy")
    stored = copy(app)
    stored["dataSources"]["widget_2_output_1"]["url"] = (
        base + "/Hosted/Parks/FeatureServer?token=STORED-AAA")
    rotated = copy(stored)
    rotated["dataSources"]["widget_2_output_1"]["url"] = (
        base + "/Hosted/Parks/FeatureServer?token=STORED-BBB")
    check(not run(stored, webmap, resource=rotated).diverged,
          "a stored token that was rotated in one copy is not a divergence")
    moved_url = copy(rotated)
    moved_url["dataSources"]["widget_2_output_1"]["url"] = (
        base + "/Hosted/Other/FeatureServer?token=STORED-BBB")
    text = "\n".join(describe(run(stored, webmap, resource=moved_url)))
    check("DIVERGED" in text and "STORED" not in text,
          "and a divergence line never prints a token stored in a url  "
          "<-- pinned defect")

    # ---- unread inputs and vacuous passes
    report = run({"error": {"code": 400, "message": "Item does not exist"}})
    check(exit_code(report) == 2 and "400" in report.unread[0][1],
          "an error body where the app should be is unread, exit 2  "
          "<-- pinned defect")
    report = run({"pages": {}})
    check(exit_code(report) == 2 and report.findings == [],
          "a JSON file that is not an app config is not a clean app  "
          "<-- pinned defect")
    raises(lambda: check_app({"widgets": {}}),
           "a config with widgets and no dataSources object is unread", Unread)
    raises(lambda: check_app({"dataSources": {}}),
           "and so is one with dataSources and no widgets object", Unread)
    report = run(app, None)
    check(exit_code(report) == 2 and report.count(UNJUDGED) == 18,
          "a web map that cannot be read makes its children UNJUDGED and "
          "the run exit 2")
    only_map = {"widgets": {"widget_1": {"useDataSources": [
        {"dataSourceId": "dataSource_1"}]}},
        "dataSources": {"dataSource_1": app["dataSources"]["dataSource_1"]}}
    report = run(only_map, None)
    check(exit_code(report) == 2 and report.count(OK) == 1 and
          report.unread == [("web map %s" % wm_id, "no web map")],
          "a map widget bound to a web map that cannot be read exits 2, not "
          "0, although its one reference names no layer  <-- pinned defect")
    exc = raises(lambda: index_webmap({"error": {"code": 498, "message":
                                                 "Invalid token."}}),
                 "a web map error body is unread", Unread)
    check("error 498: Invalid token." in "%s" % exc,
          "and the portal's message is kept, not 'not a web map'  "
          "<-- pinned defect")
    raises(lambda: index_webmap({"version": "2.3"}),
           "a web map with no operationalLayers is unread", Unread)
    report = run(app, webmap, resource={"error": {"code": 404,
                                                  "message": "missing"}})
    check(exit_code(report) == 2 and report.unread[0][0] == RESOURCE,
          "an unreadable resource is named and exits 2, even when the item "
          "data is clean")
    dangling_and_unread = run(broken, webmap, {})
    check(exit_code(dangling_and_unread) == 2,
          "unread beats dangling in the exit code")
    empty = {"widgets": {}, "dataSources": {}}
    report = run(empty)
    check(exit_code(report) == 2 and report.findings == [] and
          report.unread[0][0] == DATA and "nothing was checked" in
          report.unread[0][1] and describe(report)[-1] == "VERDICT: "
          "INCOMPLETE. Something could not be read, so this run proves "
          "nothing about it.",
          "an app with no widget and no reference checked nothing, so it "
          "exits 2, not 0  <-- pinned defect")
    report = run({"widgets": {"widget_1": {"label": "Text"}},
                  "dataSources": {}})
    check(exit_code(report) == 0 and report.findings == [] and
          report.unread == [],
          "an app with a widget and no data source reference is clean with 0 "
          "references")

    # ---- the printed report
    report = run(broken, webmap, resource=moved)
    text = "\n".join(describe(report))
    check("DANGLING     dataSource_1-18f00000003-layer-9" in text,
          "the report names the dangling id")
    check("widget_4 (Hydrant table), in the published copy" in text,
          "and the widget and copy it sits in")
    check("VERDICT: 1 widget binding(s) point at a layer that does not "
          "exist. The builder draft and the published copy bind widgets "
          "differently: see DIVERGED." in text,
          "and a verdict that counts bindings, not id occurrences, and "
          "names the divergence")
    check("DIVERGED     the builder draft and the published copy" in text,
          "config/config.json is named the builder draft and the item data "
          "the published copy  <-- pinned defect")
    mixed = copy(broken)
    mixed["widgets"]["widget_6"]["config"]["bookmarks"][0][
        "mapDataSourceId"] = "widget_2_output_1-x"
    report = run(mixed, webmap)
    text = "\n".join(describe(report))
    check(exit_code(report) == 2 and "NOT AUDITED  widget_2_output_1-x" in text
          and "DANGLING     dataSource_1-18f00000003-layer-9" in text and
          "VERDICT: INCOMPLETE. 1 reference(s) are of a kind this tool does "
          "not audit" in text,
          "a reference that is not audited makes the run incomplete, exit 2, "
          "even beside a dangling one  <-- pinned defect")
    mixed = copy(broken)
    mixed["widgets"]["widget_9"] = {"config": {"tableMode": "MAP",
                                               "layersConfig": [
                                                   {"useDataSource": {
                                                       "dataSourceId":
                                                       "dataSource_1-gone"}}]}}
    text = "\n".join(describe(run(mixed, webmap)))
    check("INERT        dataSource_1-gone" in text and
          "VERDICT: 1 widget binding(s) point" in text,
          "the verdict counts only dangling bindings, not other findings")
    check("(and 1 more path(s))" in text,
          "a reference repeated at several paths is printed once")
    scene = {"widgets": {"widget_2": {"label": "Parcel search",
                                      "useDataSources": [{
                                          "dataSourceId": "dataSource_7-x-99",
                                          "rootDataSourceId": "dataSource_7"}]
                                      }},
             "dataSources": {"dataSource_7": {"type": "WEB_SCENE",
                                              "itemId": wm_id}}}
    report = run(scene)
    text = "\n".join(describe(report))
    check(exit_code(report) == 2 and report.count(NOT_AUDITED) == 1 and
          "every data source reference resolves" not in text and
          "references: 2 found," in text,
          "a web scene app bound to a layer nobody checked exits 2, never 0 "
          "with a clean verdict  <-- pinned defect")
    text = "\n".join(describe(run(broken, webmap, resource=copy(broken))))
    check("in the published copy and the builder draft" in text and
          text.count("DANGLING     ") == 1 and
          "useDataSource.dataSourceId (and 1 more path(s))" in text,
          "a reference dangling in both copies is printed once, naming both")
    single = copy(app)
    single["widgets"]["widget_6"]["config"]["bookmarks"][0][
        "mapDataSourceId"] = "dataSource_3"
    lines = describe(run(single, webmap))
    check("             at widgets.widget_6.config.bookmarks[0]."
          "mapDataSourceId" in lines,
          "a reference at one path is printed with that path alone")
    many = copy(app)
    for n in range(8):
        many["widgets"]["widget_x%d" % n] = {"useDataSources": [
            {"dataSourceId": "dataSource_1"}]}
    text = "\n".join(describe(run(app, webmap, resource=many)))
    check("... and 3 more" in text and
          text.count("only in the builder draft: ") == 6 and
          "only in the published copy" not in text,
          "a long divergence is cut to a sample")
    check("VERDICT: every data source reference resolves. The builder draft "
          "and the published copy bind widgets differently" in text,
          "and a divergence alone does not claim a dangling binding")
    lines = describe(run(app, webmap, {}))
    check("6 input(s) COULD NOT BE READ, so they are not clean, they are "
          "unknown:" in lines and lines[-1] == "VERDICT: INCOMPLETE. "
          "Something could not be read, so this run proves nothing about it.",
          "an incomplete run counts what it could not read and says it proves "
          "nothing  <-- pinned defect")
    lines = describe(run(app, webmap))
    check(lines[-1] == "VERDICT: every data source reference resolves." and
          not [x for x in lines if "DIVERGED" in x or "COULD NOT" in x],
          "a clean run says so, and nothing else  <-- pinned defect")
    # Five statuses with five different counts, so a swap of any two shows.
    mix = {"widgets": {"widget_1": {"config": {"bookmarks": [
        {"mapDataSourceId": dsid} for dsid in
        ["dataSource_1"] * 5 + ["dataSource_3"] * 4 +
        ["dataSource_11-0"] * 3 + ["dataSource_7-x"]]}},
        "widget_2": {"config": {"tableMode": "MAP", "layersConfig": [
            {"mapDataSourceId": "dataSource_1-gone"}] * 2}}},
        "dataSources": {"dataSource_1": app["dataSources"]["dataSource_1"],
                        "dataSource_11": {"type": "MAP_SERVICE"},
                        "dataSource_7": {"type": "WEB_SCENE"}}}
    report = run(mix, webmap)
    lines = describe(report)
    check("references: 15 found, 5 ok, 4 dangling, 3 unjudged, 2 inert, "
          "1 not audited" in lines,
          "the counts line names each status with its own count  "
          "<-- pinned defect")
    check(lines[-1] == "VERDICT: INCOMPLETE. Something could not be read, "
          "so this run proves nothing about it.",
          "an unjudged reference makes the verdict incomplete")
    doc = document(report, "app.json")
    check(doc["counts"] == {"found": 15, "ok": 5, "dangling": 4,
                            "unjudged": 3, "inert": 2, "notAudited": 1,
                            "warn": 0, "outOfScale": 0} and
          doc["exit"] == 2 and doc["unread"] == [] and
          [f["status"] for f in doc["findings"]] ==
          [DANGLING, UNJUDGED, NOT_AUDITED, INERT],
          "the report document carries every count, the exit and the "
          "findings worst first  <-- pinned defect")
    doc = document(run(broken, webmap), "app.json")
    check(doc["exit"] == 1 and doc["counts"]["dangling"] == 2 and
          doc["findings"][0]["status"] == DANGLING,
          "the report document carries the exit, the counts and the findings")
    lines = describe(run(broken, webmap))
    check(lines[-1] == "VERDICT: 1 widget binding(s) point at a layer that "
          "does not exist.", "a dangling run with one copy names no "
          "divergence")
    stale = copy(app)
    stale["widgets"]["widget_4"]["config"]["layersConfig"][0][
        "useDataSource"] = {"dataSourceId": "dataSource_1-18f00000003-layer-9"}
    lines = describe(run(stale, webmap))
    check(lines[-1] == "VERDICT: every widget binding resolves, but 1 "
          "reference(s) that no widget reads do not: see INERT."
          and "every data source reference resolves" not in "\n".join(lines),
          "an INERT reference is not called resolved  <-- pinned defect")
    check([x for x in lines if "so this entry makes no tab. If the layer was "
           "renumbered, its new tab lost the settings" in x],
          "and it says a renumbered layer lost the entry's settings")

    # ---- name drift and renumbers. An id alone cannot show a renumber; a
    # name the web map or the old service recorded can.
    zoning = base + "/Planning/Zoning/MapServer"
    named = copy(webmap)
    named["operationalLayers"][0]["layers"] = [
        {"id": n, "minScale": 0, "name": "Zoning %d" % n} for n in range(16)]
    same = copy(services)
    same[zoning] = {"layers": [{"id": n, "name": " zoning %d " % n}
                               for n in range(16)]}
    report = run(app, named, same)
    check(exit_code(report) == 0 and report.count(RENUMBERED) == 0 and
          report.count(DRIFTED) == 0,
          "web map sublayer names that match the service, ignoring case and "
          "spaces, read ok")
    check(service_ids(same[zoning]) == frozenset("%d" % n for n in range(16))
          and service_ids(same[zoning]).names["15"] == " zoning 15 ",
          "a service still compares equal to its id set, and carries names")
    # A republish inserted Parcels at id 1, so every later id moved up one.
    inserted = copy(services)
    inserted[zoning] = {"layers": [{"id": 0, "name": "Zoning 0"},
                                   {"id": 1, "name": "Parcels"}] +
                        [{"id": n, "name": "Zoning %d" % (n - 1)}
                         for n in range(2, 17)]}
    report = run(app, named, inserted)
    got = statuses(report)
    reason = [v.reason for _, r, v in report.findings
              if r.dsid.endswith("layer-25-15")][0]
    check(got["dataSource_1-18f00000001-layer-25-15"] == RENUMBERED and
          got["dataSource_1-18f00000001-layer-25-1"] == RENUMBERED and
          exit_code(report) == 1,
          "a republish that shifts the ids is RENUMBERED and exits 1, though "
          "every id still exists  <-- pinned defect")
    check("the web map calls it 'Zoning 15', and the service now publishes "
          "'Zoning 15' as layer 16. Layer 15 is now 'Zoning 14'" in reason,
          "and it names where the layer went and what the id names now")
    lines = describe(report)
    check(lines[-1] == "VERDICT: 3 widget binding(s) point at a layer id "
          "that now names another layer: see RENUMBERED." and
          [x for x in lines if x.startswith("RENUMBERED   dataSource_1-")] and
          "references: 33 found, 27 ok, 0 dangling, 0 unjudged, 0 inert, "
          "0 not audited, 6 renumbered, 0 drifted" in lines,
          "the verdict counts renumbered bindings, and the counts line adds "
          "them only when there are any")
    renamed = copy(same)
    renamed[zoning]["layers"][15]["name"] = "Zoning districts"
    report = run(app, named, renamed)
    lines = describe(report)
    check(statuses(report)["dataSource_1-18f00000001-layer-25-15"] == DRIFTED
          and exit_code(report) == 2 and lines[-1] == "VERDICT: INCOMPLETE. "
          "4 reference(s) resolve to a layer whose name changed, and nothing "
          "shows whether that is a rename or a renumber: see DRIFTED." and
          "every data source reference resolves" not in "\n".join(lines),
          "a name that is nowhere else is DRIFTED and exits 2: a rename and "
          "a renumber look the same, so the run cannot call it clean  "
          "<-- pinned defect")
    check(document(report, "app.json")["drift"] == {
        "renumbered": 0, "drifted": 4, "unusedBefore": []},
          "the report document carries the drift counts")
    broken_named = copy(app)
    broken_named["widgets"]["widget_6"]["config"]["bookmarks"][0][
        "mapDataSourceId"] = "dataSource_3"
    check(describe(run(broken_named, named, inserted))[-1] ==
          "VERDICT: 1 widget binding(s) point at a layer that does not exist. "
          "3 widget binding(s) point at a layer id that now names another "
          "layer: see RENUMBERED.",
          "a verdict with both names the dangling and the renumbered")
    # layerDefinition.source.mapLayerId says which service layer an entry
    # draws, so the widget reads that layer.
    drawn = index_webmap({"operationalLayers": [
        {"id": "M", "layerType": "ArcGISMapServiceLayer", "url": svc_x,
         "layers": [
             {"id": 4, "name": "Hydrants", "layerDefinition": {
                 "source": {"type": "mapLayer", "mapLayerId": 7}}},
             {"id": 5, "name": "Valves", "layerDefinition": {
                 "source": {"type": "mapLayer", "mapLayerId": 9}}},
             {"id": 6, "name": "Mains", "layerDefinition": {
                 "source": {"type": "mapLayer", "mapLayerId": 8}}},
             {"id": 11, "name": "  ", "layerDefinition": {
                 "source": {"type": "dataLayer"}}},
             {"id": 12, "layerDefinition": 5}, "junk", {"name": "no id"}]}]})
    check(drawn[1]["M"]["named"] == {"4": ("Hydrants", "7"),
                                     "5": ("Valves", "9"),
                                     "6": ("Mains", "8"),
                                     "11": (None, "11"), "12": (None, "12")},
          "a sublayer entry's name and the layer it draws are read from the "
          "web map, and a blank name counts as none")
    water = {svc_x: service_ids({"layers": [
        {"id": 4, "name": "Hydrants"}, {"id": 7, "name": "Fittings"},
        {"id": 8, "name": "Mains"}, {"id": 11, "name": "Meters"},
        {"id": 12}]})}
    got = judge_child("M-4", drawn, water)
    check(got.status == RENUMBERED and "carries the name 'Hydrants' of "
          "service layer 4 but draws layer 7, 'Fittings'" in got.reason,
          "an entry named for one layer that draws another is RENUMBERED  "
          "<-- pinned defect")
    got = judge_child("M-5", drawn, water)
    check(got.status == DANGLING and "draws service layer 9" in got.reason,
          "an entry that draws a layer the service dropped is DANGLING")
    check(judge_child("M-6", drawn, water).status == OK,
          "an entry whose own id is not published but whose drawn layer "
          "carries its name reads ok")
    check([judge_child(c, drawn, water).status for c in ("M-11", "M-12")]
          == [OK, OK], "an entry with no name, or a layer with no name, is "
          "not judged by name")
    # The service as it was before the republish closes the gap for apps
    # whose web map records no names.
    renum = copy(services)
    renum[zoning] = {"layers": [{"id": n, "name": "Zoning %d" % n}
                                for n in range(15)] +
                     [{"id": 15, "name": "Parcels"},
                      {"id": 16, "name": "Zoning 15"},
                      {"id": 17, "name": "zoning 15"}]}
    old = {"layers": [{"id": n, "name": "Zoning %d" % n} for n in range(16)]}
    report = run(app, webmap, renum, before={zoning: lambda: old})
    reason = [v.reason for _, r, v in report.findings
              if r.dsid.endswith("layer-25-15")][0]
    check(statuses(report)["dataSource_1-18f00000001-layer-25-15"] ==
          RENUMBERED and exit_code(report) == 1 and
          "the service before the republish (--before) calls it 'Zoning 15'"
          in reason and "as layer 16 and 17" in reason,
          "with --before, a republish that gives id 15 to another layer is "
          "RENUMBERED, exit 1  <-- pinned defect")
    hydrants = base + "/Hosted/Hydrants/FeatureServer"
    moved_fs = copy(services)
    moved_fs[hydrants] = {"layers": [{"id": 3, "name": "Valves"},
                                     {"id": 2, "name": "Hydrants"}]}
    report = run(app, webmap, moved_fs, before={hydrants: lambda: {
        "layers": [{"id": 3, "name": "Hydrants"}]}})
    check(statuses(report)["dataSource_1-18f00000003-layer-4"] == RENUMBERED,
          "and so is a feature layer url whose index now names another layer")
    report = run(app, webmap, services, before={
        zoning: lambda: {"error": {"code": 403, "message": "denied"}},
        base + "/Typo/MapServer": lambda: old})
    lines = describe(report)
    check(exit_code(report) == 2 and ("--before for service %s" % zoning,
                                      "error 403: denied") in report.unread,
          "a --before file that cannot be read is unread, exit 2, not a "
          "silent skip")
    check(report.unused_before == [base + "/Typo/MapServer"] and
          "NOTE         --before %s/Typo/MapServer was not compared: no "
          "reference needs that service, so check the url" % base in lines,
          "a --before url no reference needs is named, so a typo cannot pass "
          "as a clean comparison  <-- pinned defect")
    report = run(app, webmap, {}, before={zoning: lambda: old})
    check(report.unread[0][0].startswith("service ") and not [
        u for u in report.unread if u[0].startswith("--before")],
          "a --before is not read for a service that could not be read")
    report = run(app, webmap, services,
                 before={base + "/Typo/MapServer": lambda: old})
    lines = describe(report)
    check(exit_code(report) == 2 and report.unread == [] and
          lines[-1] == "VERDICT: INCOMPLETE. A --before url was not "
          "compared, so the renumber check you asked for never ran: see "
          "NOTE." and document(report, "app.json")["exit"] == 2,
          "a --before url no reference needs exits 2, not 0 with a clean "
          "verdict  <-- pinned defect")
    # The ids shifted up one, and the old name is published nowhere: the
    # most common real renumber, which no recorded name can tell from a
    # rename.
    removed = copy(services)
    removed[zoning] = {"layers": [{"id": n, "name": "Zoning %d" % n}
                                  for n in range(15)] +
                       [{"id": 15, "name": "Parcels"}]}
    report = run(app, webmap, removed, before={zoning: lambda: old})
    lines = describe(report)
    check(statuses(report)["dataSource_1-18f00000001-layer-25-15"] ==
          DRIFTED and exit_code(report) == 2 and
          "every data source reference resolves" not in "\n".join(lines) and
          [x for x in lines if "the service before the republish (--before) "
           "calls it 'Zoning 15' and the service calls it 'Parcels'" in x],
          "with --before, a name published nowhere is DRIFTED and exits 2, "
          "never a clean verdict  <-- pinned defect")
    # Without a recorded name the id is all there is to compare.
    report = run(app, webmap)
    lines = describe(report)
    check(exit_code(report) == 0 and [
        x for x in lines if x.startswith("NOTE         ") and
        "checked by id only" in x and "so a renumber would read ok" in x] and
          report.count(OK) == 33 and len([
              f for f in report.findings if f[2].reason == ID_ONLY]) == 18,
          "a run with no recorded name says so: 18 references were checked by "
          "id only  <-- pinned defect")
    report = run(app, webmap, services, before={zoning: lambda: {
        "layers": [{"id": 0, "name": "Zoning 0"}]}})
    check(exit_code(report) == 0 and statuses(report)[
        "dataSource_1-18f00000001-layer-25-15"] == OK and
          [x for x in describe(report) if "checked by id only" in x],
          "a --before file that does not list the bound layer id compares "
          "nothing, and the run says so")
    report = run(app, named, same)
    check(len([f for f in report.findings if f[2].reason == ID_ONLY]) == 12
          and [x for x in describe(report) if "NOTE         12 reference(s)"
               in x],
          "a recorded name that matches is compared, and leaves the note")

    # ---- the web map hides or omits a sublayer a widget reads: WARN
    hid = copy(webmap)
    hid["operationalLayers"][1]["visibleLayers"] = [0, 1]
    report = run(app, hid)
    lines = describe(report)
    check(statuses(report)["dataSource_1-18f00000002-layer-3-2"] == WARN and
          report.count(WARN) == 2 and exit_code(report) == 0 and
          lines[-1] == "VERDICT: every data source reference resolves. 1 "
          "widget binding(s) read a sublayer that the web map hides or "
          "omits: see WARN." and "2 warn" in [
              x for x in lines if x.startswith("references:")][0] and
          [x for x in lines if "visibleLayers for this service omits it, so "
           "it is hidden when the map loads" in x],
          "a sublayer the web map's visibleLayers omits is a WARN, exit 0, "
          "and the verdict does not read as plainly clean  <-- pinned "
          "defect")
    check(document(report, "app.json")["counts"]["warn"] == 2,
          "the report document counts the warnings")
    hid["operationalLayers"][1]["visibleLayers"] = []
    check(statuses(run(app, hid))["dataSource_1-18f00000002-layer-3-2"]
          == WARN, "a present but empty visibleLayers hides every sublayer")
    hid["operationalLayers"][1]["visibleLayers"] = [2, "1"]
    check(statuses(run(app, hid))["dataSource_1-18f00000002-layer-3-2"]
          == OK, "a sublayer visibleLayers lists, as a number or a string, "
          "is not a WARN")
    hid["operationalLayers"][1]["visibleLayers"] = "0"
    check(statuses(run(app, hid))["dataSource_1-18f00000002-layer-3-2"] == OK,
          "a visibleLayers that is no list is ignored, as an absent one is")
    check(report.count(WARN) == 2 and run(app, webmap).count(WARN) == 0,
          "an absent visibleLayers falls to the service and is not a WARN")
    wmw = copy(webmap)
    wmw["operationalLayers"][1]["layers"] = [{"id": 0}, {"id": 1}]
    got = run(app, wmw)
    check(statuses(got)["dataSource_1-18f00000002-layer-3-2"] == WARN and
          [v.reason for _, r, v in got.findings
           if r.dsid.endswith("layer-3-2")][0].endswith(
               "The service decides, because no entry sets a scale range, "
               "but a running app was seen to drop such a sublayer"),
          "a layers array that omits the sublayer and sets no scale range is "
          "an advisory WARN: the service still decides")
    # A reference no widget reads is not worth a warning.
    inert_app = {"widgets": {"widget_1": {"config": {
        "tableMode": "MAP", "layersConfig": [
            {"mapDataSourceId": "dataSource_1-18f00000002-layer-3-2"}]}}},
        "dataSources": app["dataSources"]}
    report = run(inert_app, wmw)
    check(report.count(WARN) == 0 and report.count(INERT) == 0 and
          exit_code(report) == 0, "and a WARN on an INERT reference is "
          "dropped")
    nested = index_webmap({"operationalLayers": [
        {"id": "M", "layerType": "ArcGISMapServiceLayer", "url": svc_x,
         "visibleLayers": [0], "layers": [{"id": 0}, {"id": 1}]}]})
    nest_svc = {svc_x: service_ids({"layers": [
        {"id": 0}, {"id": 1}, {"id": 2, "parentLayerId": 1}]})}
    check(judge_child("M-1-2", nested, nest_svc).status == OK and
          judge_child("M-2", nested, nest_svc).status == WARN,
          "a nested sublayer is not judged for visibility, a top-level one "
          "is")

    # ---- a filter on a layer that its scale range hides: OUT OF SCALE
    sbase = "https://gis.example.com/server/rest/services"
    parcels = sbase + "/Land/Parcels/FeatureServer"
    wells = sbase + "/Land/Wells/FeatureServer"
    roads_s = sbase + "/Land/Roads/MapServer"
    scale_wm = {"operationalLayers": [
        {"id": "P1", "layerType": "ArcGISFeatureLayer", "title": "Parcels",
         "url": parcels + "/0", "minScale": 24000},
        {"id": "W1", "layerType": "ArcGISFeatureLayer", "title": "Wells",
         "url": wells + "/0", "layerDefinition": {"maxScale": 5000}},
        {"id": "O1", "layerType": "ArcGISFeatureLayer", "title": "Open",
         "url": wells + "/1"},
        {"id": "R1", "layerType": "ArcGISMapServiceLayer", "title": "Roads",
         "url": roads_s, "layers": [{"id": 0, "minScale": 10000}, {"id": 1}]},
        {"id": "R2", "layerType": "ArcGISMapServiceLayer", "title": "Streets",
         "url": roads_s, "minScale": 8000, "layers": [{"id": 0}, {"id": 1}]},
        {"id": "G1", "layerType": "GroupLayer", "title": "Land",
         "minScale": 24000, "layers": [
             {"id": "G1C", "layerType": "ArcGISFeatureLayer",
              "title": "Child", "url": wells + "/1"}]}],
        "initialState": {"viewpoint": {"scale": 100000}}}
    scale_svc = {parcels: {"layers": [{"id": 0}]},
                 wells: {"layers": [{"id": 0}, {"id": 1}]},
                 roads_s: {"layers": [{"id": 0}, {"id": 1}]}}

    def filter_app(*dsids, **extra):
        """A Map widget, and a Filter widget with one filter per data
        source id. extra replaces the Map widget's config."""
        items = [{"dataSource": {"dataSourceId": "dataSource_1-" + dsid}}
                 for dsid in dsids]
        return {"widgets": {
            "widget_1": {"label": "Map", "useDataSources": [
                {"dataSourceId": "dataSource_1"}],
                "config": extra.get("config", {})},
            "widget_2": {"label": "Filter", "config": {
                "filterItems": items}}},
            "dataSources": {"dataSource_1": {"type": "WEB_MAP",
                                             "itemId": wm_id}}}

    def scaled(dsid, scale=0, wm_doc=scale_wm, **extra):
        got = run(filter_app(dsid, **extra), wm_doc, scale_svc, scale=scale)
        return [v for _, r, v in got.findings if r.filtered][0], got

    check([scale_value(x) for x in (0, -5, True, "24000", None,
                                    float("inf"), float("nan"), 24000,
                                    1.5)] == [0, 0, 0, 0, 0, 0, 0, 24000,
                                              1.5],
          "a scale limit is a positive finite number, and a web map's 0 "
          "means none")
    verdict, report = scaled("P1")
    lines = describe(report)
    check(verdict.status == HIDDEN and exit_code(report) == 0 and
          "its minimum scale is 1:24000" in verdict.reason and
          "1:100000 (the web map's initial viewpoint)" in verdict.reason and
          lines[-1] == "VERDICT: every data source reference resolves. 1 "
          "filter binding(s) act on a layer that its scale range hides when "
          "the app opens: see OUT OF SCALE." and
          "1 out of scale" in [x for x in lines
                               if x.startswith("references:")][0],
          "a filter on a layer whose minimum scale is smaller than the "
          "app's scale is OUT OF SCALE, exit 0, and the verdict does not "
          "read as plainly clean  <-- pinned defect")
    check(document(report, "app.json")["counts"]["outOfScale"] == 1 and
          [f["status"] for f in document(report, "app.json")["findings"]]
          == [HIDDEN], "the report document counts it")
    check(scaled("P1", 24000)[0].status == OK and
          scaled("P1", 23999)[0].status == OK and
          scaled("P1", 24001)[0].status == HIDDEN,
          "a layer is drawn at exactly its minimum scale and hidden one "
          "denominator past it")
    verdict, _ = scaled("W1", 3000)
    check(verdict.status == HIDDEN and
          "its maximum scale is 1:5000" in verdict.reason and
          "until they zoom out" in verdict.reason and
          scaled("W1", 5000)[0].status == OK and
          scaled("W1", 12000)[0].status == OK,
          "a scale smaller than the maximum scale is OUT OF SCALE, read "
          "from the layer's layerDefinition, and the maximum itself is "
          "drawn")
    ldef = copy(scale_wm)
    ldef["operationalLayers"][0]["layerDefinition"] = {"minScale": 1000}
    check(scaled("P1", 5000, ldef)[0].status == OK and
          scaled("P1", 30000, ldef)[0].status == HIDDEN,
          "the value on the layer entry wins over its layerDefinition")
    check(scaled("O1", 999999)[0].status == OK and
          scaled("O1")[0].status == OK,
          "a layer that sets no range is OK at any scale, and the scale "
          "need not be known")
    verdict, _ = scaled("R1-0", 50000)
    check(verdict.status == HIDDEN and
          "sublayer 0 of 'Roads'" in verdict.reason and
          scaled("R1-1", 50000)[0].status == OK,
          "a Map Service sublayer's own range in the web map layers array "
          "hides a filter on that sublayer and no other")
    verdict, _ = scaled("R2-1", 50000)
    check(verdict.status == HIDDEN and "layer 'Streets'" in verdict.reason
          and scaled("R2-1", 8000)[0].status == OK,
          "the range of the map service layer hides every sublayer of it")
    verdict, report = scaled("G1-G1C", 100000)
    check(verdict.status == UNJUDGED and exit_code(report) == 2 and
          "group layer 'Land'" in verdict.reason and
          "minimum scale of 1:24000" in verdict.reason and
          "maximum" not in verdict.reason and
          "reaches its children is not checked" in verdict.reason and
          scaled("G1-G1C", 24000)[0].status == OK and
          scaled("G1-G1C", 0)[0].status == UNJUDGED,
          "a range on a group layer that would hide a child is UNJUDGED, "
          "exit 2, never a clean OK; a child it cannot hide is OK  "
          "<-- pinned defect")
    near = copy(scale_wm)
    near["initialState"]["viewpoint"]["scale"] = 12000
    check(scaled("P1", 0, near)[0].status == OK and
          scaled("P1", 13000, near)[0].status == OK and
          scaled("P1", 0, scale_wm)[0].status == HIDDEN,
          "the viewpoint scale of the web map is the app's scale")
    extent = copy(scale_wm)
    extent["initialState"] = {"viewpoint": {"targetGeometry": {"xmin": 0}}}
    verdict, report = scaled("P1", 0, extent)
    check(verdict.status == UNJUDGED and exit_code(report) == 2 and
          "Give --app-scale" in verdict.reason and
          "records an extent or nothing" in verdict.reason and
          scaled("O1", 0, extent)[0].status == OK,
          "a viewpoint that records an extent gives no scale: a ranged "
          "filter layer is UNJUDGED, exit 2, and an unranged one is OK  "
          "<-- pinned defect")
    check(scaled("P1", 100000, extent)[0].status == HIDDEN and
          scaled("P1", 12000, extent)[0].status == OK,
          "--app-scale gives the verdict when the web map records only an "
          "extent")
    nostate = copy(scale_wm)
    del nostate["initialState"]
    check(scaled("P1", 0, nostate)[0].status == UNJUDGED and
          index_webmap(nostate).scale == 0 and
          index_webmap(scale_wm).scale == 100000,
          "a web map with no initialState gives no scale")
    mapcfg = {"config": {"isUseCustomMapState": True}}
    verdict, _ = scaled("P1", 0, **mapcfg)
    check(verdict.status == UNJUDGED and "sets its own initial view" in
          verdict.reason and custom_view(filter_app("P1", **mapcfg)) and
          not custom_view(filter_app("P1")) and
          scaled("P1", 0, **{"config": {"initialMapState": {}}})[0].status
          == HIDDEN, "a map widget's custom initial view makes the scale "
          "unknown, so a ranged filter layer is UNJUDGED  <-- pinned defect")
    check(scaled("P1", 100000, **mapcfg)[0].status == HIDDEN,
          "and --app-scale still wins over a custom initial view")
    check(custom_view({"widgets": {"widget_1": "not a widget",
                                   "widget_2": {"config": "x"}}}) is False,
          "a widget that is no object does not crash the view check")
    dangle = run(filter_app("P1-9"), scale_wm, scale_svc, scale=100000)
    check(dangle.count(HIDDEN) == 0 and dangle.count(DANGLING) == 1,
          "a filter on a layer the web map lacks is DANGLING, never OUT OF "
          "SCALE (Limits)")
    root_app = filter_app("P1")
    root_app["widgets"]["widget_2"]["config"]["filterItems"].append(
        {"dataSource": {"dataSourceId": "dataSource_1"}})
    root_app["dataSources"]["dataSource_2"] = {
        "type": "MAP_SERVICE", "url": roads_s}
    root_app["widgets"]["widget_2"]["config"]["filterItems"].append(
        {"dataSource": {"dataSourceId": "dataSource_2-0"}})
    got = run(root_app, scale_wm, scale_svc, scale=100000)
    check(sorted(v.status for _, r, v in got.findings if r.filtered)
          == [OK, OK, HIDDEN], "a filter bound to the web map itself, or to "
          "a map service data source, gets no scale verdict")
    table_app = filter_app("P1")
    table_app["widgets"]["widget_3"] = {"label": "Table", "useDataSources": [
        {"dataSourceId": "dataSource_1-P1"}]}
    got = run(table_app, scale_wm, scale_svc, scale=100000)
    check(sorted(v.status for _, r, v in got.findings
                 if r.dsid.endswith("P1")) == [OK, HIDDEN],
          "only a filter is checked for scale: a Table on the same layer "
          "gets no finding (Limits)")
    hidden_wm = copy(scale_wm)
    hidden_wm["operationalLayers"].append(
        {"id": "M2", "layerType": "ArcGISMapServiceLayer", "title": "Mains",
         "url": roads_s, "visibleLayers": [0], "minScale": 24000,
         "layers": [{"id": 0}]})
    got = run(filter_app("M2-1"), hidden_wm, scale_svc, scale=100000)
    check(statuses(got)["dataSource_1-M2-1"] == WARN and
          got.count(HIDDEN) == 0,
          "a reference that is WARN gets no scale verdict (Limits)")
    stale = filter_app("P1")
    stale["widgets"]["widget_3"] = {"config": {"tableMode": "MAP", "layersConfig": [
        {"filterItems": [{"dataSource": {"dataSourceId": "dataSource_1-P1"}}]}
    ]}}
    got = run(stale, scale_wm, scale_svc, scale=100000)
    check([v.status for _, r, v in got.findings if r.inert] == [HIDDEN],
          "a filter inside an inert block that is OK is still OUT OF SCALE "
          "(Limits)")
    check(sublayer_ranges({"layers": ["x", {"id": None}, {"id": 3,
                                                          "minScale": 9}]})
          == {"3": (9, 0)} and sublayer_ranges({"layers": 5}) == {},
          "a sublayer entry that is no object, or has no id, is skipped")

    # ---- a range the service publishes, and one on a group above the layer
    plain_s = sbase + "/Land/Plain/MapServer"
    pub_wm = {"operationalLayers": [
        {"id": "S1", "layerType": "ArcGISFeatureLayer", "title": "Lots",
         "url": parcels + "/0"},
        {"id": "S2", "layerType": "ArcGISFeatureLayer", "title": "Zeroed",
         "url": parcels + "/0", "minScale": 0},
        {"id": "S3", "layerType": "ArcGISFeatureLayer", "title": "Own",
         "url": parcels + "/0", "minScale": 50000},
        {"id": "S4", "layerType": "ArcGISFeatureLayer", "title": "Deep",
         "url": wells + "/0"},
        {"id": "S5", "layerType": "ArcGISFeatureLayer", "title": "Both",
         "url": parcels + "/0", "layerDefinition": {"maxScale": 0}},
        {"id": "M1", "layerType": "ArcGISMapServiceLayer", "title": "Roads",
         "url": roads_s, "layers": [{"id": 0}, {"id": 1}, {"id": 2},
                                    {"id": 3}]},
        {"id": "G2", "layerType": "GroupLayer", "title": "Outer",
         "minScale": 24000, "layers": [
             {"id": "G3", "layerType": "GroupLayer", "title": "Inner",
              "layers": [
                  {"id": "M3", "layerType": "ArcGISMapServiceLayer",
                   "title": "Nested", "url": plain_s,
                   "layers": [{"id": 2}]}]}]}],
        "initialState": {"viewpoint": {"scale": 100000}}}
    pub_svc = {
        plain_s: {"layers": [{"id": 2}]},
        parcels: {"layers": [{"id": 0, "minScale": 24000}]},
        wells: {"layers": [{"id": 0, "maxScale": 5000}]},
        roads_s: {"layers": [{"id": 0, "minScale": 10000},
                             {"id": 1, "parentLayerId": 0},
                             {"id": 2, "parentLayerId": 1},
                             {"id": 3, "parentLayerId": 3}]}}

    def published(dsid, scale=100000):
        got = run(filter_app(dsid), pub_wm, pub_svc, scale=scale)
        return [v for _, r, v in got.findings if r.filtered][0], got

    verdict, report = published("S1")
    check(verdict.status == HIDDEN and exit_code(report) == 0 and
          "layer 0 of the service at " + parcels in verdict.reason and
          "minimum scale is 1:24000" in verdict.reason and
          published("S1", 24000)[0].status == OK,
          "a filter on a layer that the web map gives no range, and whose "
          "service publishes a minimum scale, is OUT OF SCALE  "
          "<-- pinned defect")
    verdict, _ = published("S4", 3000)
    check(verdict.status == HIDDEN and "maximum scale is 1:5000" in
          verdict.reason and published("S4", 5000)[0].status == OK,
          "and so is one hidden by the maximum scale its service publishes")
    verdict, _ = published("S2")
    check(verdict.status == UNJUDGED and "writes 0 for that end" in
          verdict.reason and published("S2", 24000)[0].status == OK,
          "a web map that writes 0 where its service publishes a limit is "
          "UNJUDGED, because a 0 may override the service  <-- pinned defect")
    check(published("S3", 40000)[0].status == OK and
          published("S3")[0].status == HIDDEN and
          "layer 'Own'" in published("S3")[0].reason,
          "a nonzero range in the web map replaces the service's")
    check(published("S5")[0].status == HIDDEN,
          "a written 0 at one end does not hide the other end's service "
          "range")
    verdict, _ = published("M1-0", 50000)
    check(verdict.status == HIDDEN and "layer 0 of the service at " + roads_s
          in verdict.reason, "a map service sublayer takes the range its "
          "service publishes")
    verdict, report = published("M1-2", 50000)
    check(verdict.status == UNJUDGED and exit_code(report) == 2 and
          "group sublayer 1" not in verdict.reason and
          "group sublayer 0 of the service" in verdict.reason and
          "a group sublayer's range reaches its children" in verdict.reason
          and published("M1-2", 10000)[0].status == OK and
          published("M1-1", 50000)[0].status == UNJUDGED,
          "a range on a group sublayer above the layer is UNJUDGED, not "
          "OK: the walk up the service's groups ends at a loop  "
          "<-- pinned defect")
    verdict, _ = published("G2-G3-M3-2", 100000)
    check(verdict.status == UNJUDGED and "group layer 'Outer'" in
          verdict.reason and published("G2-G3-M3-2", 24000)[0].status == OK
          and published("G2-G3-M3-2", 30000)[0].status == UNJUDGED,
          "a range on a group layer two levels up is UNJUDGED")
    check(published("M1-3", 50000)[0].status == OK,
          "a layer that is its own parent in the service ends the walk up "
          "the groups")
    unknown = copy(pub_wm)
    unknown["initialState"] = {}
    got = run(filter_app("G2-G3-M3-2"), unknown, pub_svc)
    check([v.status for _, r, v in got.findings if r.filtered] == [UNJUDGED]
          and "Give --app-scale" in [v for _, r, v in got.findings
                                     if r.filtered][0].reason,
          "a child with only a doubtful range and an unknown app scale is "
          "UNJUDGED and asks for --app-scale")
    got = run(filter_app("S1"), pub_wm, {parcels: {"layers": [{"id": 1}]}},
              scale=100000)
    check([v.status for _, r, v in got.findings if r.filtered] == [DANGLING],
          "a layer the service dropped is DANGLING, and gets no scale "
          "verdict")
    got = run(filter_app("S1"), pub_wm, {}, scale=100000)
    check([v.status for _, r, v in got.findings if r.filtered] == [UNJUDGED]
          and exit_code(got) == 2, "a service that was not read leaves the "
          "filter UNJUDGED, as it did before")
    check(service_ids({"layers": [
        {"id": 0, "minScale": 9, "maxScale": 3}, {"id": 1, "minScale": "x",
                                                  "maxScale": -1},
        {"id": 2, "minScale": 0}, {"id": 3, "minScale": 7,
                                   "parentLayerId": 0}]}).ranges
          == {"0": (9, 3), "3": (7, 0)} and
          service_ids({"layers": [{"id": 3, "parentLayerId": 0},
                                  {"id": 0}]}).parent == {"3": "0"},
          "a service's ranges and parents are read, and junk is no range")
    check(service_ranges(parcels, "0", NO_RANGE, {}) == ([], []) and
          service_ranges(parcels, "0", NO_RANGE, {parcels: "boom"})
          == ([], []) and scaled("G1", 100000)[0].status == HIDDEN,
          "a service that was not read adds no range, and a filter on a "
          "group layer itself, which has no service, is judged by its own "
          "range")
    check(scale_range({"minScale": 0, "maxScale": 5}).explicit
          == (True, True) and
          scale_range({"layerDefinition": {"minScale": 0}}).explicit
          == (True, False) and
          scale_range({"minScale": True, "maxScale": -1}).explicit
          == (False, False) and
          scale_range({"minScale": float("nan")}).explicit == (False, False),
          "a number written in the web map, 0 included, is explicit")

    # ---- small helpers
    check(same_name(u"Caf\u00e9", u" caf\u00e9 ") and
          not same_name(u"Caf\u00e9", u"Cafe\u0301"),
          "a name compares ignoring case and spaces, not Unicode form (Limits)")
    refs = collect_refs({"widgets": {"widget_1": {"config": {
        "useMapWidgetIds": ["widget_9"], "bookmarks": [{"name": "x"}],
        "leadingLayersId": "not a list"}}}, "dataSources": {}})
    check(refs == [], "a list under a key that is not a view key is not a "
          "reference, and a view key that holds no list is skipped")
    check(service_root("https://h/a/MapServer/3/?x=1") ==
          ("https://h/a/MapServer", "3") and
          service_root("https://h/a/MapServer/3#f") ==
          ("https://h/a/MapServer", "3"), "a layer url splits into service "
          "and index, without its query string or fragment")
    check(service_root("https://u:pw@h/a/MapServer/3?x=1") ==
          ("https://h/a/MapServer", "3") and
          service_root("https://u:p@w@h/a/MapServer") ==
          ("https://h/a/MapServer", None) and
          service_root("https://h/a/MapServer?e=a@b") ==
          ("https://h/a/MapServer", None) and
          service_root("https://h/a/b@c/MapServer")[0] ==
          "https://h/a/b@c/MapServer" and
          hide_userinfo("x u:pw y", "https://u:pw@h/") == "x *** y" and
          hide_userinfo("x u:pw y", "https://h/") == "x u:pw y" and
          hide_userinfo("x tok y", "https://tok@h/") == "x *** y",
          "a user:password in a service url is dropped from the key  "
          "<-- pinned defect")
    check(service_root(None) == (None, None) and
          service_root("https://h/a/ImageServer") == (None, None),
          "a url that is not a map or feature service is not a service")
    check(rest_root("https://org.example.com/portal/home/") ==
          "https://org.example.com/portal/sharing/rest",
          "a portal url pasted from the browser still finds sharing/rest")
    check(rest_root("https://org.example.com/portal/sharing/rest") ==
          "https://org.example.com/portal/sharing/rest",
          "and one that already ends in sharing/rest is not doubled")
    check(redact("a tok+en/x b tok%2Ben%2Fx", "tok+en/x") == "a *** b ***",
          "a token is redacted raw and url-quoted")
    check(redact("t=a+b%2F u=a%20b%2F v=a b/", "a b/") == "t=*** u=*** v=***",
          "a token with a space is redacted in both url forms  "
          "<-- pinned defect")
    check(redact("x", None) == "x", "and nothing is redacted with no token")
    portal = "https://org.maps.arcgis.com"
    check(sends_token("https://org.maps.arcgis.com/x", portal),
          "the token goes to the portal")
    check(sends_token("https://services3.arcgis.com/x", portal),
          "and to an ArcGIS Online services host")
    check(not sends_token("https://services3.arcgis.com/x",
                          "https://gis.example.com/portal"),
          "but an Enterprise portal's token never goes to arcgis.com  "
          "<-- pinned defect")
    check(not sends_token("https://gis.example.com/x", portal),
          "but not to a server on another host  <-- pinned defect")
    check(not sends_token("https://services.evilarcgis.com/x", portal) and
          not sends_token("https://services3.arcgis.com/x",
                          "https://org.evilarcgis.com"),
          "nor to a host that only ends in the letters arcgis.com  "
          "<-- pinned defect")
    check(not sends_token("https://[gis.example.com/x/MapServer", portal),
          "and a url urllib cannot parse gets no token, and no crash")
    check(sends_token("https://gis.example.com/x", portal,
                      {"gis.example.com"}),
          "unless that host is trusted by name")
    check(not sends_token("http://org.maps.arcgis.com/x", portal),
          "and never over plain http  <-- pinned defect")
    check(sends_token("http://127.0.0.1:1/x", "http://127.0.0.1:1"),
          "except to this machine")
    check(reads_host("https://org.maps.arcgis.com:6443/x", portal) and
          reads_host("http://gis.example.com/x", portal, {"gis.example.com"})
          and not reads_host("http://10.0.0.5/x/MapServer", portal),
          "online mode reads the portal's host on any port and a trusted "
          "host, and nothing a web map merely names  <-- pinned defect")
    check(bind_webmaps(["wm.json"], {wm_id}) == {wm_id: "wm.json"},
          "one unnamed web map file binds to the app's one web map")
    check(bind_webmaps(["%s=a.json" % wm_id, "b.json"], {wm_id, "b" * 32})
          == {wm_id: "a.json", "b" * 32: "b.json"},
          "a named file binds to its item and the loose one to the other")
    raises(lambda: bind_webmaps(["a.json"], {wm_id, "b" * 32}),
           "an unnamed file with two web maps in the app is refused")
    exc = raises(lambda: bind_webmaps(["a.json"], set()),
                 "and so is one for an app that names no web map")
    check("web map item(s): none" in "%s" % exc,
          "and the refusal says the app names none")
    check(parse_services(["%s/x/MapServer=c.json" % base]) ==
          {base + "/x/MapServer": "c.json"},
          "--service splits at the first = after the url")
    raises(lambda: parse_services(["c.json"]), "--service with no url is "
           "refused")
    raises(lambda: parse_services(["https://h/a/ImageServer=c.json"]),
           "and so is a url that is not a map or feature service")

    # ---- the command line, offline
    tmp = tempfile.mkdtemp(prefix="deadwidget-selftest-")
    atexit.register(shutil.rmtree, tmp, True)

    def put(name, doc, raw=None):
        path = os.path.join(tmp, name)
        with io.open(path, "w", encoding="utf-8") as handle:
            handle.write(raw if raw is not None else json.dumps(doc))
        return path

    def run_cli(argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        saved = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = out, err
        try:
            try:
                code = main(argv, {} if env is None else {TOKEN_ENV: env})
            except SystemExit as exc:
                code = exc.code
        finally:
            sys.stdout, sys.stderr = saved
        return code, out.getvalue(), err.getvalue()

    app_file = put("app.json", app)
    broken_file = put("broken.json", broken)
    moved_file = put("resource.json", moved)
    wm_file = put("webmap.json", webmap)
    svc_args = []
    for url in sorted(services):
        svc_args += ["--service", "%s=%s" % (url, put(
            "svc%d.json" % len(svc_args), services[url]))]
    code, out, err = run_cli([app_file, "--webmap", wm_file] + svc_args)
    check(code == 0 and "33 data source reference(s)" in out and
          "Check only" not in out,
          "offline: the clean app exits 0 after checking 33 references")
    code, out, err = run_cli([broken_file, "--webmap", "%s=%s" % (
        wm_id, wm_file)] + svc_args)
    check(code == 1 and "DANGLING" in out,
          "offline: the broken app exits 1, with the web map named by item")
    code, out, err = run_cli([app_file, "--resource", moved_file, "--webmap",
                              wm_file] + svc_args)
    check(code == 0 and "DIVERGED" in out,
          "offline: --resource compares the two copies, and a divergence "
          "alone exits 0")
    code, out, err = run_cli([app_file, "--webmap", wm_file])
    check(code == 2 and "no --service file was given" in out,
          "offline: a service no --service file covers is unread, exit 2")
    code, out, err = run_cli([app_file])
    check(code == 2 and "no --webmap file was given" in out,
          "offline: a web map no --webmap file covers is unread, exit 2")
    code, out, err = run_cli([os.path.join(tmp, "absent.json")])
    check(code == 2 and "COULD NOT BE READ" in out,
          "offline: a missing app file exits 2")
    code, out, err = run_cli([os.path.join(tmp, "absent.json"), "--webmap",
                              wm_file])
    check(code == 2 and "COULD NOT BE READ" in out and err == "",
          "offline: a missing app with an unnamed --webmap exits 2, not as a "
          "usage error  <-- pinned defect")
    utf16 = os.path.join(tmp, "utf16.json")
    with io.open(utf16, "w", encoding="utf-16") as handle:
        handle.write(u"{}")
    code, out, err = run_cli([utf16])
    check(code == 2 and "COULD NOT BE READ" in out,
          "a UTF-16 file, as PowerShell 5 redirection writes, is unread, "
          "exit 2, not decoded (Limits)")
    deep = put("deep.json", None, raw="[" * 100000 + "]" * 100000)
    raises(lambda: read_json_file(deep),
           "a file nested too deep to parse is unread, not a crash", Unread)
    label = copy(app)
    label["widgets"]["widget_2"]["label"] = u"\u2192 Zoning \u6c34"
    label["widgets"]["widget_2"]["useDataSources"][0]["dataSourceId"] = (
        "dataSource_3")
    code, out, err = run_cli([put("label.json", label), "--webmap",
                              wm_file] + svc_args)
    check(code == 1 and "\\u2192 Zoning \\u6c34" in out and
          all(ord(c) < 128 for c in out),
          "a label outside ASCII is printed escaped, so a cp1252 stdout "
          "cannot crash the report  <-- pinned defect")
    forged = copy(app)
    forged["widgets"]["widget_2"]["label"] = (
        "\x1b]0;x\x07\x1b[2JMap\n\nVERDICT: every data source reference "
        "resolves.\r\x7f")
    forged["widgets"]["widget_2"]["useDataSources"][0]["dataSourceId"] = (
        "dataSource_3")
    code, out, err = run_cli([put("forged.json", forged), "--webmap",
                              wm_file] + svc_args)
    check(code == 1 and len([x for x in out.splitlines()
                             if x.startswith("VERDICT:")]) == 1 and
          "\\x1b]0;x\\x07\\x1b[2JMap\\x0a\\x0aVERDICT: every" in out and
          "\\x0d\\x7f)" in out and
          not [c for c in out if ord(c) < 32 and c != "\n" or ord(c) == 127],
          "a label's control characters are printed escaped, so it cannot "
          "drive the terminal or forge a VERDICT line  <-- pinned defect")
    real_audit = globals()["audit"]

    def crash(*args):
        raise TypeError("unforeseen, token %s" % "Kq7-SECRET")
    globals()["audit"] = crash
    try:
        code, out, err = run_cli([app_file, "--token", "Kq7-SECRET"])
    finally:
        globals()["audit"] = real_audit
    check(code == 2 and "could not complete" in err and
          "Kq7-SECRET" not in err,
          "a crash nobody foresaw exits 2, never 1, and is redacted  "
          "<-- pinned defect")

    class Gone(object):
        """stdout after the reader closed the pipe."""

        def __init__(self, fd):
            self.fd = fd

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

        def write(self, text):
            raise BrokenPipeError(32, "Broken pipe")

        def fileno(self):
            return self.fd
    small = put("small.json", {"widgets": {"w": {"useDataSources": [
        {"dataSourceId": "dataSource_9"}]}}, "dataSources": {}})
    clean = put("clean.json", {"widgets": {"w": {"useDataSources": [
        {"dataSourceId": "dataSource_2"}]}}, "dataSources": {
            "dataSource_2": {"type": "FEATURE_LAYER"}}})
    sink = os.open(os.path.join(tmp, "sink"), os.O_WRONLY | os.O_CREAT)
    saved = sys.stdout, sys.stderr
    try:
        check(flushed(1, Gone(sink)) == 2 and flushed(1, io.StringIO()) == 1,
              "output cut off by | head exits 2, not 1 or 120  "
              "<-- pinned defect")
        # 2>&1 | head: the error line about the dead stdout goes to the same
        # dead pipe, and that second failure must not escape main.
        sys.stdout = sys.stderr = Gone(sink)
        code = main([small])
        code = flushed(code, sys.stdout)
        sys.stdout, sys.stderr = saved
        check(code == 2, "and so does 2>&1 | head, where stderr is the same "
              "dead pipe  <-- pinned defect")
        # pythonw, or a closed fd 1 or 2, leaves the stream None.
        sys.stdout = sys.stderr = None
        codes = [flushed(main([arg]), sys.stdout)
                 for arg in (clean, small, os.path.join(tmp, "absent.json"))]
        try:
            main([clean, "--bogus"])
        except SystemExit as exc:
            codes.append(exc.code)
        sys.stdout = io.StringIO()
        codes.append(_usage("x"))
        codes.append(sys.stdout.getvalue())
    finally:
        sys.stdout, sys.stderr = saved
        os.close(sink)
    check(codes == [0, 1, 2, 64, 64, ""], "with no stdout or stderr at all, "
          "as under pythonw, each exit code stands and none becomes a "
          "traceback's 1, and no error line strays into stdout  "
          "<-- pinned defect")
    # The 120 comes from the flush at interpreter shutdown, so only a real
    # process can show it. Its pipe has no reader from the start.
    reader, writer = os.pipe()
    os.close(reader)
    try:
        code = subprocess.call([sys.executable, os.path.abspath(__file__),
                                small], stdout=writer,
                               stderr=subprocess.DEVNULL, timeout=60)
    finally:
        os.close(writer)
    check(code == 2, "and a real run whose reader is gone exits 2 at "
          "shutdown, not 1 or 120  <-- pinned defect")
    # A report larger than the pipe buffer fails mid-run, not at shutdown.
    big = put("big.json", {"widgets": dict(
        ("w%d" % n, {"useDataSources": [{"dataSourceId": "dataSource_%d" % n}]})
        for n in range(400)), "dataSources": {}})
    reader, writer = os.pipe()
    os.close(reader)
    try:
        code = subprocess.call([sys.executable, os.path.abspath(__file__),
                                big], stdout=writer, stderr=writer,
                               timeout=60)
    finally:
        os.close(writer)
    check(code == 2, "and so does a real 2>&1 run cut off mid-report  "
          "<-- pinned defect")
    bad = put("bad.json", None, raw="{not json")
    check(run_cli([bad])[0] == 2, "offline: an app file that is not JSON "
          "exits 2")
    bom = put("bom.json", None, raw=u"\ufeff" + json.dumps(app))
    check(run_cli([bom, "--webmap", wm_file] + svc_args)[0] == 0,
          "offline: a UTF-8 BOM is read, not refused  <-- pinned defect")
    code, out, err = run_cli([app_file, "--webmap", "a.json", "--webmap",
                              "b.json"])
    check(code == 64 and "ITEMID=FILE" in err,
          "offline: two unnamed web maps are a usage error naming the fix")
    code, out, err = run_cli([app_file, "--service", "nothing"])
    check(code == 64, "offline: a malformed --service is a usage error")
    wm_item = copy(webmap)
    wm_item["operationalLayers"][1]["itemId"] = layer_item
    wm_item_file = put("webmap_item.json", wm_item)
    item_file = put("layeritem.json", decides)
    code, out, err = run_cli([app_file, "--webmap", wm_item_file,
                              "--layer-item", "%s=%s" % (layer_item,
                                                         item_file)]
                             + svc_args)
    check(code == 1 and "layer item %s sets scale ranges" % layer_item in out,
          "offline: --layer-item gives a layer item's /data, and a sublayer "
          "its scale-range array omits exits 1")
    code, out, err = run_cli([app_file, "--webmap", wm_item_file,
                              "--layer-item", "%s=%s" % (
                                  layer_item, put("empty.json", None, raw=""))]
                             + svc_args)
    check(code == 0, "offline: an empty --layer-item file, which is what the "
          "portal returns for an item with no data, leaves the service to "
          "decide")
    code, out, err = run_cli([app_file, "--webmap", wm_item_file] + svc_args)
    check(code == 2 and "no --layer-item file was given" in out,
          "offline: a layer item no --layer-item file covers is unread, exit 2")
    code, out, err = run_cli([app_file, "--layer-item", layer_item])
    check(code == 64 and "--layer-item takes ITEMID=FILE" in err,
          "offline: --layer-item with an item id and no file is a usage error")
    code, out, err = run_cli([app_file, "--layer-item", "x=" + item_file])
    check(code == 64 and "--layer-item takes ITEMID=FILE" in err,
          "offline: --layer-item with a file and a bad item id is a usage "
          "error")
    code, out, err = run_cli([app_file, "--layer-item", item_file])
    check(code == 64 and "--layer-item takes ITEMID=FILE" in err,
          "offline: --layer-item with no item id is a usage error")
    report_file = os.path.join(tmp, "report.json")
    code, out, err = run_cli([broken_file, "--webmap", wm_file,
                              "--out", report_file] + svc_args)
    check(code == 1 and "Check only" in out and
          not os.path.exists(report_file),
          "--out without --apply writes nothing at all  <-- pinned defect")
    prefix_file = os.path.join(tmp, "prefix.json")
    code, out, err = run_cli([broken_file, "--webmap", wm_file,
                              "--out", prefix_file, "--ap"] + svc_args)
    check(code == 64 and "unrecognized arguments" in err and
          not os.path.exists(prefix_file),
          "a unique prefix of --apply, --ap, is refused and writes nothing  "
          "<-- pinned defect")
    secret = "SECRETTOKEN123"
    for typo, shown in (["--tok", secret], "--tok ***"), (
            ["--tokens=" + secret], "--tokens=***"), (
            ["-t", secret], "-t ***"), (["-t" + secret], "-t***"):
        code, out, err = run_cli([app_file] + typo)
        check(code == 64 and secret not in out + err and shown in err and
              err.count("\n") == 2,
              "a mistyped token flag, %s, never echoes the token and the "
              "usage is one line  <-- pinned defect" % typo[0][:6])
    saved_env = os.environ.pop(TOKEN_ENV, None)
    os.environ[TOKEN_ENV] = " ENVSECRET99 "
    try:
        code, out, err = run_cli([app_file, "--oops=ENVSECRET99"])
        check(code == 64 and "ENVSECRET99" not in out + err and
              "--oops=***" in err, "and the environment token is redacted "
              "too  <-- pinned defect")
        saved_err = sys.stderr
        sys.stderr = io.StringIO()
        try:
            raises(lambda: _Parser(prog="deadwidget.py").error(
                "bad ENVSECRET99 value"), "a parser error exits", SystemExit)
            printed = sys.stderr.getvalue()
        finally:
            sys.stderr = saved_err
        check("bad " in printed and "ENVSECRET99" not in printed,
              "a parser error message is redacted of the environment token")
        code, out, err = run_cli([app_file, "--portal"])
        check(code == 64 and "expected one argument" in err and
              "ENVSECRET99" not in err, "a usage error that echoes no "
              "argument is printed whole")
    finally:
        os.environ.pop(TOKEN_ENV, None)
        os.environ.update({TOKEN_ENV: saved_env} if saved_env else {})
    check([mask_arg(a) for a in ("--a=b", "--a", "-tX", "-t", "plain")] ==
          ["--a=***", "--a", "-t***", "-t", "***"],
          "an unrecognised argument keeps its flag name and loses its value")
    code, out, err = run_cli([broken_file, "--webmap", wm_file,
                              "--out", report_file, "--apply"] + svc_args)
    written = read_json_file(report_file)
    check(code == 1 and written["counts"]["dangling"] == 2 and
          written["source"] == broken_file,
          "--out with --apply writes the JSON report and keeps the exit code")
    code, out, err = run_cli([broken_file, "--webmap", wm_file,
                              "--out", report_file, "--apply"] + svc_args)
    check(code == 1 and "wrote" in out,
          "and a later run replaces its own earlier report")
    inputs = [broken_file, moved_file, wm_file,
              svc_args[1].split("=", 1)[1], item_file]
    kept = [read_json_file(path) for path in inputs]
    codes = [run_cli([broken_file, "--resource", moved_file, "--webmap",
                      "%s=%s" % (wm_id, wm_file), "--layer-item",
                      "%s=%s" % (layer_item, item_file), "--out",
                      os.path.join(os.path.dirname(path), ".",
                                   os.path.basename(path)), "--apply"]
                     + svc_args)[0] for path in inputs]
    check(codes == [64] * 5 and
          [read_json_file(path) for path in inputs] == kept,
          "--out naming the app, the draft, a web map, a service or a "
          "layer item file, "
          "however it is spelled, is refused and the input is kept  "
          "<-- pinned defect")
    code, out, err = run_cli([broken_file, "--webmap", wm_file, "--out",
                              os.path.join(tmp, "no", "dir", "r.json"),
                              "--apply"] + svc_args)
    check(code == 2 and "could not write" in err,
          "a report that cannot be written exits 2, not 1")
    check(run_cli([])[0] == 64, "no input at all is a usage error")
    code, out, err = run_cli([app_file, "--portal", "https://x", "--item",
                              app_id])
    check(code == 64 and "not both" in err,
          "a file and a portal together are a usage error  <-- pinned defect")
    check(run_cli([app_file, "--apply"])[0] == 64,
          "--apply without --out is a usage error")
    # ---- --app-scale, offline
    sc_app = put("sc_app.json", filter_app("P1"))
    sc_wm = put("sc_wm.json", scale_wm)
    sc_ext = put("sc_ext.json", extent)
    sc_args = ["--service", "%s=%s" % (parcels, put(
        "sc_parcels.json", scale_svc[parcels]))]
    code, out, err = run_cli([sc_app, "--webmap", sc_wm] + sc_args)
    check(code == 0 and "OUT OF SCALE" in out and "1:100000 (the web "
          "map's initial viewpoint)" in out and "--app-scale" not in out,
          "offline: a filter hidden by the web map's own viewpoint scale "
          "prints OUT OF SCALE and exits 0")
    code, out, err = run_cli([sc_app, "--webmap", sc_ext] + sc_args)
    check(code == 2 and "UNJUDGED" in out and "Give --app-scale" in out,
          "offline: an extent-only viewpoint is UNJUDGED and exits 2")
    code, out, err = run_cli([sc_app, "--webmap", sc_ext, "--app-scale",
                              "100000"] + sc_args)
    check(code == 0 and "OUT OF SCALE" in out and "(--app-scale)" in out,
          "offline: --app-scale gives the verdict, and names where the "
          "scale came from")
    code, out, err = run_cli([sc_app, "--webmap", sc_ext, "--app-scale",
                              "12000"] + sc_args)
    check(code == 0 and "OUT OF SCALE" not in out and "UNJUDGED" not in out,
          "offline: a scale inside the range is clean")
    kept = read_json_file(report_file)
    code, out, err = run_cli([sc_app, "--webmap", sc_wm, "--out",
                              report_file] + sc_args)
    check(read_json_file(report_file) == kept and "wrote" not in out,
          "--out without --apply writes nothing, even for a scale finding")
    code, out, err = run_cli([sc_app, "--webmap", sc_wm, "--out", report_file,
                              "--apply"] + sc_args)
    written = read_json_file(report_file)
    check(code == 0 and written["counts"]["outOfScale"] == 1 and
          written["findings"][0]["status"] == HIDDEN and written["exit"] == 0,
          "--apply writes the OUT OF SCALE finding and the count to the "
          "report")
    check([scale_arg(x) for x in ("24000", "1e5", " 5 ")] ==
          [24000.0, 100000.0, 5.0], "a scale argument is a plain number")
    codes = [run_cli([sc_app, "--webmap", sc_wm, "--app-scale", bad]
                     + sc_args)[0]
             for bad in ("nan", "inf", "0", "-5", "abc", "1:24000", "")]
    check(codes == [64] * 7,
          "a scale that is not a positive finite number exits 64  "
          "<-- pinned defect")
    code, out, err = run_cli([sc_app, "--webmap", sc_wm, "--app-scale",
                              "abc"] + sc_args)
    check("abc is not a scale" in err and "24000 for 1:24000" in err,
          "and the error names the fix")
    for flag in ("--service", "--before"):
        code, out, err = run_cli([sc_app, "--webmap", sc_wm, flag,
                                  parcels + "?token=QSECRET99"])
        check(code == 64 and "QSECRET99" not in out + err and
              "no query string" in err,
              "%s with a url typed with ?token= and no FILE is a usage "
              "error that does not echo the token  <-- pinned defect" % flag)
    check(run_cli([sc_app, "--dashboard", "--app-scale", "24000"])[0] == 64,
          "--app-scale is refused for a dashboard")
    secret_svc = "https://svcuser:SECRETPW99@gis.example.com/s/Wells/MapServer"
    cred_app = {"widgets": {"widget_1": {"label": "Map", "useDataSources": [
        {"dataSourceId": "dataSource_1"}]}, "widget_2": {"label": "Lookup",
        "useDataSources": [{"dataSourceId": "dataSource_2-1"}]}},
        "dataSources": {"dataSource_1": {"type": "WEB_MAP",
                                         "itemId": wm_id},
                        "dataSource_2": {"type": "MAP_SERVICE",
                                         "url": secret_svc + "/1"}}}
    cred_wm = {"operationalLayers": [
        {"id": "W1", "layerType": "ArcGISMapServiceLayer", "title": "Wells",
         "url": secret_svc, "layers": [{"id": 1, "name": "Wells 1"}]}]}
    cred_out = os.path.join(tmp, "cred_report.json")
    code, out, err = run_cli([put("cred_app.json", cred_app), "--webmap",
                              put("cred_wm.json", cred_wm), "--out", cred_out,
                              "--apply"])
    check(code == 2 and "could not be read" in out and
          "https://gis.example.com/s/Wells/MapServer" in out and
          "SECRETPW99" not in out + err + json.dumps(read_json_file(cred_out)) and
          not [x for x in signature(cred_app) if "SECRETPW99" in x],
          "a user:password in a service url reaches neither the output, "
          "the report nor a drift line  <-- pinned defect")
    code, out, err = run_cli(["--portal", "http://svcuser:SECRETPW99@127.0.0.1:1/"
                              "portal", "--item", "a" * 32, "--out",
                              cred_out, "--apply"])
    check(code == 2 and "http://127.0.0.1:1/portal item" in
          json.dumps(read_json_file(cred_out)) and
          "SECRETPW99" not in out + err + json.dumps(read_json_file(cred_out)),
          "a user:password in a --portal url reaches neither the output nor "
          "the report's source  <-- pinned defect")
    code, out, err = run_cli(["--portal", "https://svcuser:SECRETPW99@"
                              "org.example.com", "--item", "a" * 32, "--out",
                              cred_out, "--apply"])
    check(code == 2 and "SECRETPW99" not in out + err + json.dumps(
        read_json_file(cred_out)),
          "a user:password in a --portal url with no port is not quoted by "
          "urllib's error either  <-- pinned defect")
    exc = raises(lambda: http_json("ftp://svcuser:SECRETPW99@h/x"),
                 "a url that is not http is unread", Unread)
    check("SECRETPW99" not in "%s" % exc and "ftp://h/x" in "%s" % exc,
          "and its message names the url without the user:password")
    exc = raises(lambda: http_json("http://svcuser:SECRETPW99@127.0.0.1:1/x"),
                 "a refused connection is unread", Unread)
    check("SECRETPW99" not in "%s" % exc,
          "and a connection error does not repeat the user:password")
    check(run_cli([app_file, "--bogus"])[0] == 64,
          "an unknown flag exits 64, not argparse's 2  <-- pinned defect")
    code, out, err = run_cli(["--portal", "https://x"])
    check(code == 64 and "needs both --portal and --item" in err,
          "--portal without --item is a usage error that names the fix")
    check(run_cli(["--portal", "ftp://x", "--item", app_id])[0] == 64,
          "a portal url that is not http is refused")
    code, out, err = run_cli(["--portal", "https://[x", "--item", app_id])
    check(code == 64 and "not a valid url" in err,
          "and so is one urllib cannot parse, before any request")
    for tail in ("?token=PORTALTOK55", "#PORTALTOK55"):
        code, out, err = run_cli(["--portal", "https://x/arcgis" + tail,
                                  "--item", app_id])
        check(code == 64 and "PORTALTOK55" not in out + err
              and "DEADWIDGET_TOKEN" in err,
              "a portal url with a query or fragment is refused without "
              "quoting it  <-- pinned defect")
    check(run_cli(["--portal", "https://x", "--item", "abc"])[0] == 64,
          "a truncated item id is refused before any request")
    code, out, err = run_cli(["--portal", "http://gis.example.com", "--item",
                              app_id, "--token", "SECRET123"])
    check(code == 64 and "plain http" in err and "SECRET123" not in err,
          "a token is never sent to a plain http portal  <-- pinned defect")
    argv_before = sys.argv
    try:
        sys.argv = ["deadwidget.py", app_file, "--webmap", wm_file] + svc_args
        check(run_cli(None)[0] == 0,
              "main with no argv reads the arguments after the program name")
    finally:
        sys.argv = argv_before

    # ---- dashboards (dashlint): a widget bound to data it cannot read
    item_a = "a" * 32
    item_b = "b" * 32
    dash_wm = "c" * 32
    arc = "d" * 32
    orders_url = base + "/Hosted/Orders/FeatureServer"

    def dash_fixture():
        def fields(*pairs):
            return {"fields": [{"name": n, "type": "esriFieldType" + t}
                               for n, t in pairs]}

        def ds(item, lid, name="main", **extra):
            out = {"type": "serviceDataset", "name": name,
                   "dataSource": {"type": "layerDataSource", "itemId": item,
                                  "layerId": lid},
                   "groupByFields": [], "orderByFields": [],
                   "statisticDefinitions": [], "outFields": ["*"]}
            out.update(extra)
            return out

        def stat(field, alias="value", kind="count"):
            return {"onStatisticField": field, "statisticType": kind,
                    "outStatisticFieldName": alias}

        def tgt(wid, name="main", fm=None, req=False):
            out = {"targetId": "%s#%s" % (wid, name), "by": "whereClause",
                   "requiresSelection": req}
            if fm:
                out["fieldMap"] = [{"sourceName": a, "targetName": b}
                                   for a, b in fm]
            return out

        def events(*targets):
            return [{"type": "selectionChanged", "actions": [
                {"type": "filter", "targets": list(targets)}]}]
        orders = fields(("OBJECTID", "OID"), ("status", "String"),
                        ("crew", "String"), ("opened", "Date"),
                        ("cost", "Double"), ("priority", "SmallInteger"))
        crews = fields(("OBJECTID", "OID"), ("crew_name", "String"),
                       ("district", "Integer"))
        status_rule = {"type": "filterGroup", "condition": "AND", "rules": [
            {"type": "filterGroup", "rules": [
                {"type": "filterRule", "operator": "equal",
                 "field": {"name": "status", "type": "string"},
                 "constraint": {"type": "value", "value": "open"}}]}]}
        dash = {"version": 55, "desktopView": {"widgets": [
            {"id": "w-table", "type": "tableWidget", "name": "Open orders",
             "datasets": [ds(item_a, 0, filter=status_rule,
                             orderByFields=["opened DESC"])],
             "dataSettings": {"type": "features",
                              "valueFields": ["status", "crew", "cost"]}},
            {"id": "w-chart", "type": "serialChartWidget",
             "name": "Crews by district", "categoryType": "groupByValues",
             "category": {"fieldName": "district"},
             "splitBy": {"defaultColor": "#d6d6d6"},
             "graphs": [{"valueField": "value"}],
             "datasets": [ds(item_b, 1, groupByFields=["district"],
                             statisticDefinitions=[stat("ESRI_OID")],
                             orderByFields=["value DESC"])]},
            {"id": "w-ind", "type": "indicatorWidget", "name": "Open cost",
             "datasets": [ds(dash_wm, "18f00000010-layer-2",
                             statisticDefinitions=[stat("cost", "value",
                                                        "sum")])]},
            {"id": "w-map", "type": "mapWidget", "name": "Map",
             "itemId": dash_wm},
            {"id": "w-list", "type": "listWidget", "name": "Notes",
             "datasets": [{"type": "serviceDataset", "name": "main",
                           "dataSource": {"type": "arcadeDataSource",
                                          "itemId": arc}}]},
            {"id": "w-text", "type": "richTextWidget", "name": "Header"}],
            "header": {"selectors": [
                {"id": "w-crew", "type": "categorySelectorWidget",
                 "name": "Crew",
                 "datasets": [ds(item_a, 0, groupByFields=["crew"],
                                 statisticDefinitions=[stat("ESRI_OID")])],
                 "events": events(
                     tgt("w-table"), tgt("w-chart", fm=[("crew",
                                                         "crew_name")]),
                     tgt("w-map", "18f00000010-layer-2",
                         fm=[("crew", "crew")]),
                     tgt("w-ind", fm=[("crew", "crew")]))}]}},
            "mobileView": {"widgets": [
                {"id": "m-table", "type": "tableWidget", "name": "Open orders",
                 "datasets": [ds(item_a, 0)],
                 "dataSettings": {"valueFields": ["status"]}},
                {"id": "m-crew", "type": "categorySelectorWidget",
                 "name": "Crew",
                 "datasets": [ds(item_a, 0, groupByFields=["crew"],
                                 statisticDefinitions=[stat("ESRI_OID")])],
                 "events": events(tgt("m-table", req=True))}]},
            "arcadeDataSourceItems": [{"type": "arcadeItem", "itemId": arc,
                                       "name": "notes", "script": "x"}]}
        dash_map = {"operationalLayers": [
            {"id": "Group_1", "layerType": "GroupLayer", "layers": [
                {"id": "18f00000010-layer-2", "title": "Orders",
                 "layerType": "ArcGISFeatureLayer", "url": orders_url + "/0"}]},
            {"id": "18f00000011-layer-3",
             "layerType": "ArcGISMapServiceLayer", "url": base +
             "/Ref/MapServer"},
            {"id": "18f00000012-layer-4", "layerType": "SubtypeGroupLayer",
             "url": orders_url + "/0"},
            {"id": "18f00000013-layer-5", "layerType": "ArcGISFeatureLayer",
             "title": "Sketch notes"}]}
        layers = {(item_a, "0"): orders, (item_b, "1"): crews,
                  (dash_wm, "18f00000010-layer-2"): orders,
                  (dash_wm, "18f00000013-layer-5"): orders}
        svcs = {item_a: {"layers": [{"id": 0}]},
                item_b: {"layers": [{"id": 1}]}}
        return dash, dash_map, layers, svcs, stat, tgt

    dash, dash_map, dash_layers, dash_svcs, stat, tgt = dash_fixture()

    def dash_run(doc, webmaps=None, layers=None, svcs=None):
        webmaps = {dash_wm: dash_map} if webmaps is None else webmaps
        layers = dash_layers if layers is None else layers
        svcs = dash_svcs if svcs is None else svcs

        def wm_get(item):
            if item not in webmaps:
                raise Unread("no web map")
            return webmaps[item]

        def layer_get(item, lid, entry):
            if entry is None and lid not in service_ids(svcs[item]):
                raise Removed("item %s has no layer %s" % (item, lid))
            if (item, lid) not in layers:
                raise Unread("no layer")
            ident = "%s/%s" % entry["check"] if entry and entry["check"] \
                else None
            return Layer(layer_fields(layers[(item, lid)]), ident)
        return dash_audit(lambda: doc, wm_get, layer_get)

    def found(result):
        return sorted((f[0], f[1]) for f in result[0])

    result = dash_run(dash)
    check(result[0] == [] and dash_exit(result[0], result[2]) == 0 and
          result[1] == {"widgets": 9, "datasets": 7, "targets": 5} and
          result[3] == (1, 1, 3, 3),
          "dashboards: the clean dashboard has no finding and exits 0 after "
          "reading 9 widgets, 7 datasets, 5 targets, a web map and 3 layers")
    check(dash_describe(*result)[-1] == "VERDICT: every widget reads data "
          "its layer returns.", "and its verdict says so")

    def mutate(edit):
        doc = copy(dash)
        edit(doc)
        return found(dash_run(doc))
    desk = "desktopView"

    def w(doc, n):
        return doc[desk]["widgets"][n]

    def sel(doc):
        return doc[desk]["header"]["selectors"][0]
    # Labels and messages that the mutation sweep found nobody read.
    def first(edit):
        doc = copy(dash)
        edit(doc)
        return dash_run(doc)[0][0]
    hit = first(lambda d: d["mobileView"]["widgets"][0]["datasets"][0].update(
        groupByFields=["zzz"]))
    check(hit[2] == "mobile" and hit[4] == "'Open orders' (tableWidget), "
          "mobile view", "a finding in the mobile view says so")
    hit = first(lambda d: w(d, 1)["datasets"][0].update(groupByFields=["z"]))
    check(hit[2] == "desktop" and hit[4] == "'%s' (%s), desktop view" % (
        w(dash, 1)["name"], w(dash, 1)["type"]),
          "a finding is labelled with the widget's name")
    hit = first(lambda d: (w(d, 1).pop("name"), w(d, 1)["datasets"][0].update(
        groupByFields=["z"])))
    check(hit[4] == "'%s' (%s), desktop view" % (
        w(dash, 1)["id"], w(dash, 1)["type"]),
          "and with its id when it has no name")
    hit = first(lambda d: sel(d)["events"][0]["actions"][0]["targets"][0]
                .update(targetId="w-gone#main"))
    check(hit[5].startswith("it filters widget w-gone, which this view "),
          "target-gone names the widget, not the dataset after the #")
    hit = first(lambda d: sel(d)["events"][0]["actions"][0]["targets"][0]
                .update(targetId=None))
    check(hit[5].startswith("it filters widget None, which this view "),
          "and a target with no id names what it has")
    hit = first(lambda d: w(d, 2)["datasets"][0].update(dataSource=5))
    check(hit[5] == "a untyped data source is not audited" and first(
        lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
            type="featureServiceDataSource"))[5] == "a featureServiceDataSource"
          " data source is not audited",
          "a data source type is named, or called untyped")
    check("is a map image layer, which" in first(
        lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
            layerId="18f00000011-layer-3"))[5] and "is a subtype group "
          "layer, which" in first(lambda d: w(d, 2)["datasets"][0][
              "dataSource"].update(layerId="18f00000012-layer-4"))[5],
          "a layer the tool does not audit is named by its kind")
    # Rule 1, layer-gone.
    check(found(dash_run(dash, svcs={item_a: {"layers": [{"id": 5}]},
                                     item_b: dash_svcs[item_b]}))
          == [(BROKEN, "layer-gone")] * 4,
          "layer-gone: a layer its item no longer publishes is BROKEN for "
          "each of the 4 widgets that read it")
    gone_map = copy(dash_map)
    del gone_map["operationalLayers"][0]
    check(mutate(lambda d: None) == [] and found(dash_run(dash, webmaps={
        dash_wm: gone_map})) == [(BROKEN, "layer-gone"),
                                 (BROKEN, "target-gone")],
          "layer-gone and target-gone: a layer the web map dropped breaks "
          "the widget and the map filter that name it")
    # Rule 2, field-gone, in every place a dataset names a field.
    for where, edit in (
            ("groups by", lambda d: w(d, 1)["datasets"][0].update(
                groupByFields=["district", "zone"])),
            ("a statistic reads", lambda d: w(d, 2)["datasets"][0].update(
                statisticDefinitions=[stat("amount")])),
            ("asks for", lambda d: w(d, 0)["datasets"][0].update(
                outFields=["status", "*", "notes", 7])),
            ("sorts by", lambda d: w(d, 0)["datasets"][0].update(
                orderByFields=["closed ASC"])),
            ("filters on", lambda d: w(d, 0)["datasets"][0]["filter"][
                "rules"][0]["rules"][0]["field"].update(name="state")),
            ("field map emits", lambda d: sel(d)["events"][0]["actions"][0][
                "targets"][1]["fieldMap"][0].update(sourceName="status")),
            ("field map filters", lambda d: sel(d)["events"][0]["actions"][0][
                "targets"][2]["fieldMap"][0].update(targetName="crew_name"))):
        doc = copy(dash)
        edit(doc)
        result = dash_run(doc)
        check(found(result) == [(BROKEN, "field-gone")] and
              where in result[0][0][5] and dash_exit(result[0], []) == 1,
              "field-gone (%s): a field the layer does not have is "
              "BROKEN, exit 1" % where)
    check(mutate(lambda d: w(d, 0)["datasets"][0]["filter"]["rules"].extend(
        ["junk", {"type": "filterRule", "field": 5},
         {"type": "filterRule", "field": {"name": 5}}])) == [],
          "a filter rule with no field name is skipped, not a crash")
    # relative-date and stat-type.
    def dated(operator, limit):
        return mutate(lambda d: w(d, 0)["datasets"][0]["filter"][
            "rules"].append({"type": "filterRule", "operator": operator,
                             "field": {"name": "opened", "type": "date"},
                             "constraint": limit}))
    check(dated("is_on", {"type": "relativeDate", "value": "today"})
          == [(BROKEN, "relative-date")],
          "relative-date: a relative date with is_on is BROKEN  "
          "<-- pinned defect")
    check(dated("is_within_last", {"type": "relativeDate", "unit": "day",
                                   "value": 7}) == []
          and dated("is_on", {"type": "period", "value": "today"}) == []
          and dated("is_on", "junk") == [],
          "relative-date: is_within_last, a period and a constraint that is "
          "not an object are left alone")

    def summed(field, kind):
        return mutate(lambda d: w(d, 2)["datasets"][0].update(
            statisticDefinitions=[stat(field, "value", kind)]))
    check(summed("status", "avg") == [(BROKEN, "stat-type")],
          "stat-type: an average of a text field is BROKEN  "
          "<-- pinned defect")
    check(summed("status", "count") == [] and summed("status", "max") == []
          and summed("cost", "avg") == [] and summed("ESRI_OID", "sum") == [],
          "stat-type: a count or a maximum of text is allowed, and so is an "
          "average of a number")
    # Rule 3, filter-type.
    check(mutate(lambda d: w(d, 0)["datasets"][0]["filter"]["rules"][0][
        "rules"][0]["field"].update(type="integer")) ==
          [(BROKEN, "filter-type")],
          "filter-type: a string field filtered as an integer is BROKEN")
    check(mutate(lambda d: w(d, 0)["datasets"][0]["filter"]["rules"].append(
        {"type": "filterRule", "field": {"name": "OBJECTID",
                                         "type": "string"}})) == [] and
          mutate(lambda d: w(d, 0)["datasets"][0]["filter"]["rules"].append(
              {"type": "filterRule", "field": {"name": "ESRI_OID",
                                               "type": "string"}})) == [],
          "and a field of a type it does not map, or the virtual ESRI_OID, "
          "is not judged")
    # Rule 4, series-unbound.
    check(mutate(lambda d: w(d, 1)["category"].update(fieldName="crew_name"))
          == [(BROKEN, "series-unbound")] and
          mutate(lambda d: w(d, 1)["splitBy"].update(fieldName="crew_name"))
          == [(BROKEN, "series-unbound")] and
          mutate(lambda d: w(d, 1)["graphs"].append({"valueField": "total"}))
          == [(BROKEN, "series-unbound")],
          "series-unbound: a grouped chart's category, split or value that "
          "its query does not return is BROKEN")
    check(mutate(lambda d: w(d, 1).update(category="crew_name")) ==
          [(NOT_AUDITED, "")] and
          mutate(lambda d: w(d, 1).update(splitBy=["crew_name"])) ==
          [(NOT_AUDITED, "")] and
          mutate(lambda d: w(d, 1).update(splitBy="")) == [],
          "series-unbound: a category or split that is not an object is "
          "NOT AUDITED, not a clean read  <-- pinned defect")
    check(mutate(lambda d: w(d, 1).update(categoryType="features")) ==
          [(BROKEN, "series-unbound")],
          "and a features chart whose query groups its rows is BROKEN")

    def features_chart(d):
        w(d, 1).update(categoryType="features", graphs=[
            {"valueField": "crew_name"}, {"valueField": "OBJECTID"}, "junk"])
        w(d, 1)["datasets"][0].update(groupByFields=[],
                                      statisticDefinitions=[],
                                      orderByFields=[])
    check(mutate(features_chart) == [] and
          mutate(lambda d: (features_chart(d), w(d, 1)["graphs"].append(
              {"valueField": "cost"}))) == [(BROKEN, "series-unbound")],
          "and a features chart reads raw fields, so one the layer lacks "
          "is BROKEN")
    check(mutate(lambda d: w(d, 1).update(categoryType="fields",
                                          graphs=[{"valueField": "x"}])) ==
          [], "a fields chart, whose names are made up, is not judged")
    # Rule 5, column-unreturned.
    check(mutate(lambda d: w(d, 0)["dataSettings"]["valueFields"].append(
        "closed")) == [(BROKEN, "column-unreturned")],
          "column-unreturned: a table column the layer does not have is "
          "BROKEN")
    check(mutate(lambda d: w(d, 0)["datasets"][0].update(
        outFields=["status", "crew"])) == [(BROKEN, "column-unreturned")],
          "and so is one its query leaves out of outFields")

    def grouped_table(d):
        w(d, 0)["datasets"][0].update(groupByFields=["crew"],
                                      statisticDefinitions=[
                                          stat("cost", "total", "sum")],
                                      orderByFields=[])
        w(d, 0)["dataSettings"]["valueFields"] = ["crew", "total"]
    check(mutate(grouped_table) == [] and
          mutate(lambda d: (grouped_table(d), w(d, 0)["dataSettings"][
              "valueFields"].append("status"))) ==
          [(BROKEN, "column-unreturned")],
          "and a grouped table can show only its group-by fields and "
          "statistics: a raw field is BROKEN")
    # Rule 12, stat-unshown.
    check(mutate(lambda d: (grouped_table(d), w(d, 0)["dataSettings"][
        "valueFields"].remove("total"))) == [(WARN, "stat-unshown")],
          "stat-unshown: a grouped table that computes a statistic and shows "
          "no column for it is a WARN")
    # Rule 6, arcade-gone.
    check(mutate(lambda d: d.pop("arcadeDataSourceItems")) ==
          [(BROKEN, "arcade-gone")],
          "arcade-gone: an Arcade data source the dashboard no longer "
          "defines is BROKEN")
    check(mutate(lambda d: (d.pop("arcadeDataSourceItems"), d.update(
        dataExpressions=[{"id": arc}, "junk"], arcadeDataSourceItems=5)))
          == [], "and the older dataExpressions key is read too")
    # Rules 7 and 8, target-gone and target-dataset-gone.
    check(mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"][0]
                 .update(targetId="w-gone#main")) ==
          [(BROKEN, "target-gone")] and
          mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"][0]
                 .update(targetId=None)) == [(BROKEN, "target-gone")],
          "target-gone: a filter whose target widget is gone is BROKEN")
    check(mutate(lambda d: d["mobileView"]["widgets"][1]["events"][0][
        "actions"][0]["targets"][0].update(targetId="w-table#main")) ==
          [(BROKEN, "target-gone")],
          "and a mobile filter cannot reach a desktop widget  "
          "<-- pinned defect")
    check(mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"][2]
                 .update(targetId="w-map#18f00000099-layer-9")) ==
          [(BROKEN, "target-gone")],
          "and so is a map filter on a layer the web map does not hold")
    check(mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"][0]
                 .update(targetId="w-table#reference")) ==
          [(BROKEN, "target-dataset-gone")],
          "target-dataset-gone: a filter on a dataset its widget lacks is "
          "BROKEN")
    # Rule 9, cross-no-fieldmap.
    check(mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"][1]
                 .pop("fieldMap")) == [(BROKEN, "cross-no-fieldmap")],
          "cross-no-fieldmap: a filter on another layer with no field map "
          "is BROKEN  <-- pinned defect")
    check(mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"][1]
                 .update(by="geometry", fieldMap=None)) == [],
          "and a spatial filter needs no field map")
    check(mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"].append(
        tgt("w-list"))) == [(BROKEN, "cross-no-fieldmap")],
          "and so is one from a layer onto an Arcade source")
    # Rules 10 and 11, the two observed warnings.
    check(mutate(lambda d: sel(d)["events"][0]["actions"][0]["targets"][1][
        "fieldMap"].extend([{"sourceName": "value", "targetName":
                             "district"}, "junk"])) ==
          [(WARN, "fieldmap-many")],
          "fieldmap-many: a filter that maps two fields is a WARN")

    def two_required(d):
        sel(d)["events"][0]["actions"][0]["targets"][0]["requiresSelection"] \
            = True
        w(d, 1)["events"] = [{"actions": [{"targets": [
            dict(tgt("w-table"), requiresSelection=True, fieldMap=[
                {"sourceName": "district", "targetName": "priority"}])]}]}]
    check(mutate(two_required) == [(WARN, "selection-and")],
          "selection-and: a widget that requires a selection from a chart "
          "and a selector is a WARN")
    check(mutate(lambda d: (two_required(d), w(d, 1).update(
        type="categorySelectorWidget"))) == [],
          "and two selectors requiring together are fine")
    # Same layer by url: a web map layer and its feature layer item.
    ident = Layer({"crew": ("crew", "")}, orders_url + "/0")
    flagged = []
    _field_map({"by": "whereClause"},
               (("layerDataSource", item_a, "0"), ident, False, set()),
               (("layerDataSource", dash_wm, "x"), ident, False, set()),
               lambda *a: flagged.append(a))
    check(flagged == [], "a filter between two keys for the same layer url "
          "needs no field map")
    # Not audited and unjudged.
    check(mutate(lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
        layerId="18f00000012-layer-4")) == [(NOT_AUDITED, "")] and
          mutate(lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
              layerId="18f00000011-layer-3")) == [(NOT_AUDITED, "")] and
          mutate(lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
              layerId="18f00000011-layer-3-2")) == [(NOT_AUDITED, "")],
          "a subtype group layer, a map image layer and its sublayer are NOT "
          "AUDITED, never BROKEN")
    check(mutate(lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
        type="featureServiceDataSource")) == [(NOT_AUDITED, "")] and
          mutate(lambda d: w(d, 2)["datasets"][0].update(dataSource=5)) ==
          [(NOT_AUDITED, "")],
          "and so is a data source type this tool does not model")
    check(mutate(lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
        layerId="18f00000013-layer-5")) == [],
          "a web map layer read from a --dash-layer file is judged")
    check(mutate(lambda d: w(d, 2)["datasets"][0]["dataSource"].update(
        layerId=None)) == [(UNJUDGED, "")] and
          mutate(lambda d: w(d, 2)["datasets"].extend([5, {}])) ==
          [(NOT_AUDITED, "")],
          "a dataset with no layer id is UNJUDGED, and a junk entry is "
          "skipped")
    result = dash_run(dash, webmaps={})
    check(found(result) == [(UNJUDGED, "")] * 2 and
          result[2] == [("web map %s" % dash_wm, "no web map")] and
          dash_exit(result[0], result[2]) == 2 and
          dash_describe(*result)[-1] == "VERDICT: INCOMPLETE. Something "
          "could not be read, so this run proves nothing about it.",
          "a web map that cannot be read is unread, its layer and map target "
          "UNJUDGED, exit 2")
    result = dash_run(dash, layers={})
    exc = raises(lambda: layer_fields({"error": {"code": 498, "message":
                                                 "Invalid token"}}),
                 "a layer description that is an error body is unread", Unread)
    check("%s" % exc == "error 498: Invalid token",
          "and it says what the portal said, not that the layer has no fields")
    check(len(result[0]) == 7 and set(f[0] for f in result[0]) ==
          set([UNJUDGED]) and result[3] == (1, 1, 0, 3),
          "a layer that cannot be read is UNJUDGED once per dataset, never "
          "clean  <-- pinned defect")
    result = dash_run({"error": {"code": 400, "message": "gone"}})
    check(result[2] == [("dashboard", "error 400: gone")] and
          dash_exit(result[0], result[2]) == 2,
          "a dashboard error body is unread, exit 2")
    raises(lambda: check_dashboard({"widgets": {}}),
           "a document with no desktopView and no widgets array is not a "
           "dashboard", Unread)
    check(check_dashboard({"widgets": []}) == {"widgets": []},
          "an older dashboard with a top-level widgets array is read")
    for empty_dash in ({"desktopView": {}}, {"widgets": []},
                       {"desktopView": {"widgets": [
                           {"id": 101, "type": "serialChartWidget"},
                           {"id": "a", "type": "panel"}]}}):
        result = dash_run(empty_dash)
        check(result[0] == [] and dash_exit(result[0], result[2]) == 2 and
              result[2][0][0] == "dashboard" and "no widget was found" in
              result[2][0][1] and dash_describe(*result)[-1] ==
              "VERDICT: INCOMPLETE. Something could not be read, so this run "
              "proves nothing about it.",
              "a dashboard with no widget this tool recognises checked "
              "nothing, so it exits 2, not 0  <-- pinned defect")
    result = dash_run({"desktopView": {"widgets": [
        {"id": "h", "type": "richTextWidget"}]}})
    check(result[2] == [] and dash_exit(result[0], result[2]) == 0 and
          result[1]["widgets"] == 1 and result[1]["datasets"] == 0,
          "a dashboard of widgets that read no dataset has nothing to break "
          "and exits 0")
    lines = dash_describe([], {"widgets": 0, "datasets": 0, "targets": 0},
                          [("dashboard", "boom")], (0, 0, 0, 0))
    check(lines[-1] == "VERDICT: INCOMPLETE. Something could not be read, so "
          "this run proves nothing about it.",
          "an unreadable dashboard with no finding is incomplete  <-- pinned "
          "defect")
    one = {"id": "t1", "type": "tableWidget", "name": "T", "dataSettings": {
        "valueFields": ["total"]}, "datasets": [
            {"name": "main", "dataSource": {"type": "layerDataSource",
                                            "itemId": item_a, "layerId": 0},
             "statisticDefinitions": [stat("cost", "total", "sum")]}]}
    check(found(dash_run({"desktopView": {"widgets": [one]}})) == [],
          "a table over a statistics-only query shows the statistic and is "
          "clean  <-- pinned defect")
    second = {"name": "other", "outFields": ["status"], "dataSource": {
        "type": "layerDataSource", "itemId": item_a, "layerId": 0}}
    two = copy(one)
    two["dataSettings"]["valueFields"] = ["cost"]
    two["datasets"] = [{"name": "main", "dataSource": second["dataSource"]},
                       second]
    chart2 = copy(dash["desktopView"]["widgets"][1])
    chart2["datasets"].append(second)
    check(found(dash_run({"desktopView": {"widgets": [two, chart2]}})) == [],
          "the chart and table rules judge the first dataset only  <-- "
          "pinned defect")
    check(dash_webmaps({"desktopView": {"widgets": [
        {"id": "m", "type": "mapWidget"},
        {"id": "n", "type": "listWidget", "itemId": dash_wm}]}}) == set(),
          "a map widget with no item id, or a widget that is no map, names "
          "no web map")
    raises(lambda: layer_fields({"fields": []}), "a layer with no fields is "
           "unread, not a layer that has none", Unread)
    raises(lambda: layer_fields({"error": {"code": 499, "message": "x"}}),
           "a layer error body is unread", Unread)
    check(layer_fields({"fields": [{"name": "A", "type": "t"}, 5, {}]}) ==
          {"a": ("A", "t")}, "layer fields are keyed by lower-case name")
    check(_bare("value  desc") == "value" and _bare("ASC") == "ASC",
          "an order-by entry loses only a trailing ASC or DESC")
    check(dash_webmaps({"desktopView": {"widgets": [
        {"id": "m", "type": "mapWidget", "itemId": dash_wm},
        {"id": "x", "type": "listWidget", "datasets": [
            5, {"dataSource": 5},
            {"dataSource": {"itemId": item_a, "layerId": "7"}},
            {"dataSource": {"itemId": item_b, "layerId": "L-1"}}]},
        {"id": "y", "type": "listWidget", "datasets": 5}]}}) ==
          set([dash_wm, item_b]), "the web maps a dashboard reads are its "
          "map widgets' items and the items of its web map datasets")
    check(len(dash_widgets({"desktopView": {"widgets": [
        {"id": 5, "type": "listWidget"}, {"id": "a", "type": "panel"},
        {"id": "b", "type": "listWidget"}]}})) == 1,
          "only an object with a string id and a Widget type is a widget")
    # The printed lines and the report document.
    doc = copy(dash)
    sel(doc)["events"][0]["actions"][0]["targets"][1].pop("fieldMap")
    sel(doc)["events"][0]["actions"][0]["targets"][1]["fieldMap"] = [
        {"sourceName": "crew", "targetName": "crew_name"}, {}]
    w(doc, 1)["category"]["fieldName"] = "crew_name"
    result = dash_run(doc)
    lines = dash_describe(*result)
    check(lines[-1] == "VERDICT: 1 finding(s) bind a widget to data it "
          "cannot read." and "findings: 1 broken, 0 unjudged, 0 not audited, "
          "1 warn" in lines and "BROKEN       series-unbound" in lines and
          lines.index("BROKEN       series-unbound") <
          lines.index("WARN         fieldmap-many"),
          "the report puts BROKEN before WARN and counts both")
    paper = dash_document(*(result[:3] + ("dash.json",)))
    check(paper["exit"] == 1 and paper["mode"] == "dashboard" and
          paper["counts"]["broken"] == 1 and paper["counts"]["warn"] == 1 and
          paper["counts"]["datasets"] == 7 and
          paper["findings"][0]["rule"] == "series-unbound",
          "the dashboard report document carries the exit, the counts and the "
          "findings")
    lines = dash_describe([(WARN, "x", "desktop", "p", "l", "r")],
                          result[1], [], (0, 0, 0, 0))
    check(lines[-1] == "VERDICT: every widget reads data its layer returns. "
          "See the 1 WARN finding(s).", "a WARN alone does not fail the run")
    lines = dash_describe([(NOT_AUDITED, "", "desktop", "p", "l", "r")],
                          result[1], [], (0, 0, 0, 0))
    check(lines[-1] == "VERDICT: INCOMPLETE. 1 dataset(s) are of a kind this "
          "tool does not audit, so this run proves nothing about them." and
          "-" in [x.split()[-1] for x in lines if x.startswith("NOT AUDITED")],
          "a dataset that is not audited makes the run incomplete, exit 2")
    lines = dash_describe([], result[1], [("dashboard", "boom")],
                          (0, 0, 0, 0))
    check("1 input(s) COULD NOT BE READ, so they are not clean, they are "
          "unknown:" in lines, "an unread dashboard is named")
    doc = copy(dash)
    doc["mobileView"]["widgets"][1]["events"] = [5, {"actions": 5}, {
        "actions": [5, {"targets": 5}, {"targets": [5]}]}]
    check(dash_run(doc)[1]["targets"] == 4,
          "malformed events, actions and targets are skipped, not a crash")
    check(dash_run({"desktopView": {"widgets": [
        {"id": "s", "type": "listWidget", "events": [{"actions": [
            {"targets": [{"targetId": "t#main", "by": "whereClause"}]}]}]},
        {"id": "t", "type": "listWidget", "datasets": [{"name": "main"}]}]}}
    )[0][0][:2] == (NOT_AUDITED, ""),
          "a filter from a widget with no dataset, onto one that is not "
          "audited, is not judged twice")
    unjudged_map = copy(dash)
    sel(unjudged_map)["events"][0]["actions"][0]["targets"][2][
        "targetId"] = "w-map#18f00000012-layer-4"
    check(found(dash_run(unjudged_map)) == [(UNJUDGED, "")],
          "a map filter on a layer kind that is not audited is UNJUDGED")

    # ---- dashboards on the command line, offline
    dash_file = put("dash.json", dash)
    dash_map_file = put("dash_map.json", dash_map)
    dash_args = ["--webmap", dash_map_file]
    for (item, lid), body in sorted(dash_layers.items()):
        dash_args += ["--dash-layer", "%s/%s=%s" % (item, lid, put(
            "lyr_%s_%s.json" % (item[:4], lid), body))]
    for item, body in sorted(dash_svcs.items()):
        dash_args += ["--dash-service", "%s=%s" % (item, put(
            "svc_%s.json" % item[:4], body))]
    code, out, err = run_cli([dash_file, "--dashboard"] + dash_args)
    check(code == 0 and "deadwidget: dashboard, 9 widget(s), 7 dataset(s), "
          "5 action target(s)" in out and "VERDICT: every widget reads data "
          "its layer returns." in out,
          "offline: --dashboard lints the clean dashboard and exits 0, with "
          "the one web map bound without its item id")
    bad_dash = copy(dash)
    sel(bad_dash)["events"][0]["actions"][0]["targets"][1].pop("fieldMap")
    bad_dash_file = put("bad_dash.json", bad_dash)
    code, out, err = run_cli([bad_dash_file, "--dashboard"] + dash_args)
    check(code == 1 and "BROKEN       cross-no-fieldmap" in out,
          "offline: a filter with no field map onto another layer exits 1")
    code, out, err = run_cli([dash_file, "--dashboard"] + dash_args + [
        "--dash-service", "%s=%s" % (item_a, put("svc_a5.json", {"layers": [
            {"id": 5}]}))])
    check(code == 1 and "does not publish layer 0" in out,
          "offline: --dash-service tells a removed layer from an unread one")
    code, out, err = run_cli([dash_file, "--dashboard"])
    check(code == 2 and "no --dash-layer file was given for %s/0" % item_a
          in out and "no --webmap file was given" in out,
          "offline: a layer or web map no file covers is unread, exit 2")
    report_file = os.path.join(tmp, "dash_report.json")
    code, out, err = run_cli([bad_dash_file, "--dashboard", "--out",
                              report_file, "--apply"] + dash_args)
    written = read_json_file(report_file)
    check(code == 1 and written["mode"] == "dashboard" and
          written["counts"]["broken"] == 1,
          "offline: --out with --apply writes the dashboard report")
    code, out, err = run_cli([bad_dash_file, "--dashboard", "--out",
                              dash_args[3].split("=", 1)[1], "--apply"]
                             + dash_args)
    check(code == 64 and read_json_file(dash_args[3].split("=", 1)[1]) ==
          dash_layers[(item_a, "0")],
          "offline: --out naming a --dash-layer file is refused and the file "
          "is kept  <-- pinned defect")
    code, out, err = run_cli([os.path.join(tmp, "absent.json"),
                              "--dashboard", "--webmap", "x.json"])
    check(code == 2 and "COULD NOT BE READ" in out,
          "offline: a missing dashboard file exits 2, not a usage error")
    for argv, words in (
            ([dash_file, "--dashboard", "--resource", dash_file],
             "Experience Builder inputs"),
            ([dash_file, "--dash-layer", "x"], "need --dashboard"),
            ([dash_file, "--dashboard", "--dash-layer", item_a + "=f"],
             "--dash-layer takes ITEMID/LAYERID=FILE"),
            ([dash_file, "--dashboard", "--dash-service",
              item_a + "/0=f"], "--dash-service takes ITEMID=FILE"),
            ([dash_file, "--dashboard", "--dash-layer", "x/0=f"],
             "--dash-layer takes"),
            ([dash_file, "--dashboard", "--dash-layer", item_a + "/=f"],
             "--dash-layer takes"),
            ([dash_file, "--dashboard", "--webmap", "a.json", "--webmap",
              "b.json"], "cannot tell which web map"),
            ([dash_file, "--dashb"], "unrecognized arguments")):
        code, out, err = run_cli(argv)
        check(code == 64 and words in err, "offline: %s is a usage error "
              "naming the fix" % " ".join(a for a in argv[1:]
                                          if a.startswith("--")))
    # --before on the command line, offline.
    before_file = put("before.json", {"layers": [{"id": 3,
                                                  "name": "Hydrants"}]})
    after = copy(services)
    after[hydrants] = {"layers": [{"id": 3, "name": "Valves"},
                                  {"id": 4, "name": "Hydrants"}]}
    after_args = []
    for url in sorted(after):
        after_args += ["--service", "%s=%s" % (url, put(
            "after%d.json" % len(after_args), after[url]))]
    code, out, err = run_cli([app_file, "--webmap", wm_file, "--before",
                              "%s=%s" % (hydrants, before_file)] + after_args)
    check(code == 1 and "RENUMBERED   dataSource_1-18f00000003-layer-4" in out
          and "now publishes 'Hydrants' as layer 4" in out,
          "offline: --before turns a feature layer whose index moved into "
          "RENUMBERED, exit 1")
    check(run_cli([app_file, "--before", "nothing"])[0] == 64,
          "offline: a malformed --before is a usage error")

    # ---- the token gate in online mode, with http_json stubbed. The
    # loopback portal below cannot test it: loopback may have the token.
    sent = []
    real_http = globals()["http_json"]
    globals()["http_json"] = lambda url, secret, *a, **k: sent.append(
        (url, secret)) or {"layers": [{"id": 0}]}
    try:
        gate = argparse.Namespace(portal="https://gis.example.com/portal",
                                  item=app_id, trust_host=["other.example.com"])
        get = _online(gate, "TOKEN123")[2]
        for url in ("http://gis.example.com/s/X/MapServer",
                    "http://other.example.com/s/X/MapServer",
                    "https://gis.example.com/s/X/MapServer"):
            get(url)
    finally:
        globals()["http_json"] = real_http
    check([secret for _, secret in sent] == [None, None, "TOKEN123"],
          "online: a plain http url on the portal host or a trusted host is "
          "read without the token, and an https one with it  "
          "<-- pinned defect")
    token = "tok-SECRET-4f9a+/="
    routes = {}
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            parts = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(parts.query))
            seen.append((self.headers.get("Host"), parts.path, query,
                         self.headers.get("Cache-Control"),
                         self.headers.get("Referer"),
                         self.headers.get("X-Esri-Authorization"),
                         self.requestline))
            code, body = routes.get(parts.path, (404, "not found"))
            if callable(body):
                body = body(query)
            raw = body if isinstance(body, str) else json.dumps(body)
            raw = raw.encode("utf-8")
            self.send_response(code)
            if code == 302:
                self.send_header("Location",
                                 body.replace("{query}", parts.query))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()
    try:
        port = server.server_address[1]
        live = "http://127.0.0.1:%d" % port
        # One service sits on "localhost": the same stub, another host name,
        # so the token rule is tested against a real request.
        o_app, o_wm, o_services = fixture(live + "/server/rest/services",
                                          "http://localhost:%d/server/rest/"
                                          "services" % port)
        rest = "/sharing/rest/content/items/"

        def reset(resource=None):
            del seen[:]
            routes.clear()
            routes[rest + app_id + "/data"] = (200, o_app)
            routes[rest + app_id + "/resources/config/config.json"] = (
                200, o_app if resource is None else resource)
            routes[rest + wm_id + "/data"] = (200, o_wm)
            for url, body in o_services.items():
                routes[urllib.parse.urlsplit(url).path] = (200, body)

        online = ["--portal", live + "/", "--item", app_id]
        # The Hydrants service sits on localhost, a host the web map names
        # and the command line does not.
        trusting = online + ["--trust-host", "localhost"]
        reset()
        code, out, err = run_cli(online + ["--token", token])
        check(server.server_address[0] == "127.0.0.1",
              "the stand-in portal is bound to the loopback address only")
        check(code == 2 and "UNJUDGED" in out and "a host named with "
              "--trust-host, so it was not fetched" in out,
              "online: a service on a host nobody named on the command line "
              "is UNJUDGED, exit 2, and the reason names --trust-host")
        check(len(seen) == 8 and not [s for s in seen
                                      if s[0].startswith("localhost")],
              "online: and no request at all goes to a host that only web "
              "map data names  <-- pinned defect")
        portal_hits = [s for s in seen if s[0].startswith("127.0.0.1")]
        check(all(s[5] == "Bearer " + token for s in portal_hits),
              "online: every request to the portal host carries the token")
        res = [s for s in seen if s[1].endswith("config.json")][0]
        check(res[3] == "no-cache" and "_ts" in res[2],
              "online: the resource read is cache-busted")
        check(not [s for s in seen if s is not res and
                   (s[3] or "_ts" in s[2])],
              "and no other read is")
        check(all(s[4] == live for s in seen),
              "online: every request carries the portal as Referer")
        check(seen and not [s for s in seen
                            if "token=" in s[6] or "token" in s[2]],
              "online: no request line holds token=, the token travels in "
              "X-Esri-Authorization  <-- pinned defect")
        check(token not in out and token not in err,
              "online: the token never reaches stdout or stderr  "
              "<-- pinned defect")
        reset()
        code, out, err = run_cli(online + ["--token", token, "--trust-host",
                                           "LOCALHOST"])
        other = [s for s in seen if s[0].startswith("localhost")]
        check(code == 0 and "builder draft, 6 widget(s)" in out,
              "online: with that host trusted, the clean app, its resource, "
              "web map and services exit 0")
        check(len(seen) == 9, "online: nine requests, two copies, one web "
                              "map and six services")
        check(len(other) == 1 and other[0][5] == "Bearer " + token,
              "online: --trust-host lets the request and the token reach a "
              "named host")
        reset(resource={"widgets": {"widget_9": {"label": "Text"}},
                        "dataSources": {}})
        code, out, err = run_cli(trusting)
        check(code == 0 and "DIVERGED" in out,
              "online: a draft that lost its bindings diverges, exit 0")
        report_file = os.path.join(tmp, "online.json")
        reset(resource={"error": {"code": 403, "message":
                                  "Not allowed with token %s" % token}})
        code, out, err = run_cli(online + ["--out", report_file, "--apply"],
                                 env=token + " ")
        with io.open(report_file, encoding="ascii") as handle:
            raw = handle.read()
        check(code == 2 and "Not allowed with token ***" in out,
              "online: a portal error that echoes the token is printed "
              "redacted  <-- pinned defect")
        check(all(s[5] == "Bearer " + token for s in seen
                  if s[0].startswith("127.0.0.1")),
              "online: the token is read from %s, without the trailing "
              "space a Windows set line leaves  <-- pinned defect" % TOKEN_ENV)
        check(token not in raw and "item %s" % app_id in raw and
              "Not allowed with token ***" in raw,
              "online: the report file names the item and holds no token  "
              "<-- pinned defect")
        reset()
        routes[rest + app_id + "/resources/config/config.json"] = (
            404, "not found")
        code, out, err = run_cli(online)
        check(code == 2 and "HTTP Error 404" in out,
              "online: a resource that is not there exits 2")
        reset()
        routes[rest + app_id + "/data"] = (200, {"error": {
            "code": 498, "message": "Invalid token."}})
        code, out, err = run_cli(online + ["--token", token])
        check(code == 2 and "498" in out and token not in out,
              "online: an error body for the app is unread, exit 2")
        reset()
        routes[urllib.parse.urlsplit(
            live + "/server/rest/services/Planning/Zoning/MapServer").path] = (
            500, "boom")
        code, out, err = run_cli(trusting)
        check(code == 2 and "UNJUDGED" in out,
              "online: a service answering 500 leaves its sublayers UNJUDGED")
        reset()
        routes[rest + wm_id + "/data"] = (200, "<html>sign in</html>")
        code, out, err = run_cli(online)
        check(code == 2 and "not JSON" in out,
              "online: a sign-in page where JSON should be is unread")
        reset()
        with_item = copy(o_wm)
        with_item["operationalLayers"][1]["itemId"] = layer_item
        routes[rest + wm_id + "/data"] = (200, with_item)
        routes[rest + layer_item + "/data"] = (200, decides)
        code, out, err = run_cli(trusting + ["--token", token])
        check(code == 1 and "layer items read: 1 of 1" in out and [
            s for s in seen if s[1] == rest + layer_item + "/data" and
            s[5] == "Bearer " + token],
              "online: a layer item's /data is read from the portal with the "
              "token, and a sublayer it omits exits 1")
        routes[rest + layer_item + "/data"] = (200, "")
        code, out, err = run_cli(trusting)
        check(code == 0, "online: an empty body, which is what the portal "
              "returns for an item with no data, leaves the service to decide")
        reset()
        on_parcels = live + "/server/rest/services/Land/Parcels/FeatureServer"
        on_wm = {"operationalLayers": [
            {"id": "P1", "layerType": "ArcGISFeatureLayer", "title": "Parcels",
             "url": on_parcels + "/0"}],
            "initialState": {"viewpoint": {"targetGeometry": {"xmin": 0}}}}
        for path in ("/data", "/resources/config/config.json"):
            routes[rest + app_id + path] = (200, filter_app("P1"))
        routes[rest + wm_id + "/data"] = (200, on_wm)
        routes[urllib.parse.urlsplit(on_parcels).path] = (
            200, {"layers": [{"id": 0, "minScale": 24000}]})
        code, out, err = run_cli(online + ["--token", token, "--app-scale",
                                           "100000"])
        check(code == 0 and "OUT OF SCALE" in out and "(--app-scale)" in out
              and "layer 0 of the service at " + on_parcels in out,
              "online: the scale check runs over the loopback stub, reads "
              "the range the service publishes, and takes --app-scale")
        code, out, err = run_cli(online + ["--token", token])
        check(code == 2 and "Give --app-scale" in out,
              "online: an extent-only web map is UNJUDGED without "
              "--app-scale")
        reset()
        bad_app = copy(o_app)
        bad_app["dataSources"]["dataSource_1"]["itemId"] = "../../etc"
        routes[rest + app_id + "/data"] = (200, bad_app)
        routes[rest + app_id + "/resources/config/config.json"] = (200,
                                                                   bad_app)
        code, out, err = run_cli(online)
        check(code == 2 and "not an item id" in out and
              not [s for s in seen if "etc" in s[1]],
              "online: a web map id that is not an item id is never fetched")
        reset()
        routes["/big"] = (200, "12345678901234567890")
        exc = raises(lambda: http_json(live + "/big", limit=10),
                     "a body over the size limit is unread, not truncated "
                     "JSON", Unread)
        check("larger than 10 bytes" in "%s" % exc,
              "and it says so, although its first bytes are valid JSON")
        exc = raises(lambda: http_json(live + "/a b", token="Zq9+/x"),
                     "a url urllib refuses is unread, not a crash", Unread)
        check("Zq9" not in "%s" % exc and "Bearer" not in "%s" % exc,
              "and urllib's error, which quotes the whole url, holds no token  "
              "<-- pinned defect")
        exc = raises(lambda: http_json(live + "/a b", token="Zq9 x/"),
                     "and so is one whose token holds a space", Unread)
        check("Zq9" not in "%s" % exc and "Bearer" not in "%s" % exc,
              "and neither does one whose token holds a space or a +  "
              "<-- pinned defect")
        # Port 1 on the loopback address: if a check below ever lets the
        # request through, it fails fast with another message.
        for url, kind in (("file:///tmp/Secret/MapServer", "a local file"),
                          ("file:////host.invalid/share/MapServer",
                           "a network share"),
                          ("FTP://127.0.0.1:1/pub/MapServer", "an ftp"),
                          ("gis.example.com/x", "a schemeless")):
            exc = raises(lambda: http_json(url), "%s url is unread" % kind,
                         Unread)
            check("only http and https urls are fetched" in "%s" % exc,
                  "and it is refused before any request is made  "
                  "<-- pinned defect")
        routes["/hop/MapServer"] = (302, "ftp://127.0.0.1:1/pub/MapServer")
        exc = raises(lambda: http_json(live + "/hop/MapServer"),
                     "a redirect to an ftp url is unread", Unread)
        check("redirect to a url that is not http or https was refused"
              in "%s" % exc, "and the ftp url is never opened  "
              "<-- pinned defect")
        # A collected response never warns, so the close is checked on the
        # handler itself.
        body = io.BytesIO(b"")
        raises(lambda: WebOnlyRedirect().redirect_request(
            urllib.request.Request(live), body, 302, "Found", {},
            "ftp://127.0.0.1:1/x"), "the handler refuses the ftp redirect",
            urllib.error.HTTPError)
        check(body.closed, "and closes the refused response, which urllib "
              "leaves open  <-- pinned defect")
        routes["/hop/MapServer"] = (302, live + "/big")
        check(http_json(live + "/hop/MapServer") == 12345678901234567890,
              "a redirect to another http url is still followed")
        # A portal host that redirects keeps the query, token included.
        relay = copy(o_wm)
        relay["operationalLayers"][1]["url"] = live + "/relay/MapServer"

        def relayed():
            reset()
            routes[rest + wm_id + "/data"] = (200, relay)
            routes["/relay/MapServer"] = (
                302, "http://localhost:%d/server/rest/services/Utilities/"
                "Water/MapServer?{query}" % port)
        relayed()
        code, out, err = run_cli(online + ["--token", token])
        check(code == 2 and "a redirect to a host the token may not go to "
              "was refused" in out and not [
                  s for s in seen if s[0].startswith("localhost") and
                  s[5]],
              "online: a redirect never carries the token to a host that may "
              "not have it  <-- pinned defect")
        relayed()
        code, out, err = run_cli(online + ["--token", token, "--trust-host",
                                           "localhost"])
        check(code == 0 and [s for s in seen if s[1].endswith("Water/"
                                                              "MapServer")
                             and s[5] == "Bearer " + token],
              "online: and it follows one to a trusted host")
        relayed()
        code, out, err = run_cli(trusting)
        check(code == 0 and [s for s in seen if s[0].startswith("localhost")
                             and s[1].endswith("Water/MapServer")],
              "online: and a read with no token follows the redirect to a "
              "trusted host")
        relayed()
        seen_before = len(seen)
        code, out, err = run_cli(online)
        check(code == 2 and "a redirect to a host this run does not read "
              "was refused" in out and not [
                  s for s in seen[seen_before:]
                  if s[0].startswith("localhost")],
              "online: but not to a host it does not read  "
              "<-- pinned defect")
        reset()
        hostile = copy(o_wm)
        hostile["operationalLayers"][1]["url"] = (
            "file://127.0.0.1/etc/MapServer")
        routes[rest + wm_id + "/data"] = (200, hostile)
        code, out, err = run_cli(trusting)
        check(code == 2 and "service file://127.0.0.1/etc/MapServer could "
              "not be read" in out and "only http and https" in out,
              "online: a web map layer with a file: url leaves its sublayers "
              "UNJUDGED and fetches nothing  <-- pinned defect")
        # ---- widget ids and field names
        hall = live + "/server/rest/services/Hosted/Hall/FeatureServer"
        rooms = live + "/server/rest/services/Rooms/MapServer"
        small_map = {"operationalLayers": [
            {"id": "L-1", "layerType": "ArcGISFeatureLayer", "title": "Hall",
             "url": hall + "/0"},
            {"id": "M-2", "layerType": "ArcGISMapServiceLayer",
             "title": "Rooms", "url": rooms}]}

        def asks(dsid, *names, **more):
            return dict({"dataSourceId": dsid, "mainDataSourceId": dsid,
                         "fields": list(names)}, **more)
        wired = {
            "widgets": {
                "widget_1": {"label": "Map", "useDataSources": [
                    {"dataSourceId": "dataSource_1"}]},
                "widget_2": {"label": "Table", "useMapWidgetIds": ["widget_1"],
                             "useDataSources": [
                                 asks("dataSource_1-L-1", "NAME", "Status"),
                                 asks("dataSource_1-M-2-3", "room"),
                                 asks("dataSource_2", "NAME"),
                                 asks("dataSource_3-0", "NAME"),
                                 asks("dataSource_4", "count_all")]}},
            "messageConfigs": {"messageConfig_1": {
                "widgetId": "widget_2", "actions": [
                    {"widgetId": "widget_1", "messageWidgetId": "widget_2"}]}},
            "layouts": {"layout_1": {"content": {
                "0": {"widgetId": "widget_1"}, "1": {"widgetId": "widget_2"},
                "2": {"sectionId": "section_1", "widgetId": ""}}}},
            "dataSources": {
                "dataSource_1": {"type": "WEB_MAP", "itemId": wm_id},
                "dataSource_2": {"type": "FEATURE_LAYER", "url": hall + "/0"},
                "dataSource_3": {"type": "FEATURE_SERVICE", "url": hall},
                "dataSource_4": {"type": "FEATURE_LAYER", "url": hall + "/0",
                                 "isOutputFromWidget": True}}}
        hall_layer = {"fields": [{"name": "name", "type": "x"},
                                 {"name": "STATUS", "type": "x"}]}

        def wire(doc, layer=hall_layer):
            reset(doc)
            routes[rest + app_id + "/data"] = (200, doc)
            routes[rest + wm_id + "/data"] = (200, small_map)
            for url, body in ((hall, {"layers": [{"id": 0}]}),
                              (rooms, {"layers": [{"id": 3}]}),
                              (hall + "/0", layer),
                              (rooms + "/3", {"fields": [
                                  {"name": "ROOM", "type": "x"}]})):
                routes[urllib.parse.urlsplit(url).path] = (200, body)
        base_argv = ["--portal", live + "/", "--item", app_id]
        with_fields = base_argv + ["--fields"]
        wire(wired)
        code, out, err = run_cli(with_fields)
        check(code == 0 and "field names: 10 checked, 2 not checked" in out
              and len([s for s in seen if s[1].endswith("Hall/FeatureServer/0")
                       ]) == 1,
              "--fields reads each layer once and checks the fields asked of a "
              "web map layer, a sublayer, a layer and a service, whatever "
              "their case")
        check(run_cli(base_argv)[0] == 0 and "field names" not in
              run_cli(base_argv)[1],
              "without --fields no field is looked at")
        renamed_layer = {"fields": [{"name": "name", "type": "x"},
                                    {"name": "STATE", "type": "x"}]}
        wire(wired, renamed_layer)
        code, out, err = run_cli(with_fields)
        check(code == 1 and "it asks for field 'Status', which layer %s/0 "
              "does not have" % hall in out and "widget_2 (Table)" in out
              and "a layer, a field or a widget that does not exist" in out
              and out.count("asks for field") == 1,
              "a field that a republish renamed is DANGLING in the widget "
              "that asks for it  <-- pinned defect")
        wire(wired, {"error": {"code": 499, "message": "Token Required"}})
        code, out, err = run_cli(with_fields)
        check(code == 2 and "layer %s/0: error 499" % hall in out
              and "field names: 2 checked" in out,
              "a layer that would not answer is unread, not clean  "
              "<-- pinned defect")
        gone = copy(wired)
        gone["widgets"]["widget_2"]["useDataSources"].append(
            asks("dataSource_1-M-2-9", "NAME"))
        wire(gone)
        code, out, err = run_cli(with_fields)
        check(code == 1 and out.count("DANGLING ") == 1
              and "field names: 10 checked, 4 not checked" in out,
              "the fields of a binding that is dangling are not reported "
              "again")
        unmapped = copy(wired)
        wire(unmapped)
        routes[rest + wm_id + "/data"] = (404, "gone")
        check(run_cli(with_fields)[0] == 2,
              "with no web map its layers' fields are not checked, and the "
              "run is incomplete")

        lost = copy(wired)
        lost["messageConfigs"]["messageConfig_1"]["actions"][0][
            "widgetId"] = "widget_8"
        lost["messageConfigs"]["messageConfig_1"]["actions"][0][
            "messageWidgetId"] = "widget_7"
        lost["widgets"]["widget_2"]["useMapWidgetIds"] = ["widget_1",
                                                          "widget_9"]
        wire(lost)
        code, out, err = run_cli(base_argv)
        check(code == 1 and "DANGLING     widget_8" in out
              and "DANGLING     widget_7" in out
              and "at widgets.widget_2.useMapWidgetIds[1]" in out
              and "a layer, a field or a widget that does not exist" in out
              and "3 widget binding(s)" in out,
              "an action and a map setting that name a deleted widget are "
              "DANGLING  <-- pinned defect")
        hole = copy(wired)
        hole["layouts"]["layout_1"]["content"]["3"] = {"widgetId": "widget_8"}
        wire(hole)
        code, out, err = run_cli(base_argv)
        check(code == 0 and "INERT        widget_8" in out
              and "the layout cell is empty" in out,
              "a layout cell whose widget is gone is INERT and fails nothing")

        # ---- the same check with saved files
        for stem, body in (("w-app", wired), ("w-map", small_map),
                           ("w-hall", {"layers": [{"id": 0}]}),
                           ("w-rooms", {"layers": [{"id": 3}]}),
                           ("w-l0", hall_layer)):
            put(stem + ".json", body)

        def at(stem):
            return os.path.join(tmp, stem + ".json")
        saved = [at("w-app"), "--webmap", at("w-map"), "--service",
                 hall + "=" + at("w-hall"), "--service",
                 rooms + "=" + at("w-rooms"), "--fields", "--layer",
                 hall + "/0=" + at("w-l0")]
        code, out, err = run_cli(saved)
        check(code == 2 and "no --layer file was given for this url" in out
              and "field names: 4 checked" in out,
              "offline, a layer with no --layer file is unread and the others "
              "are checked")
        for bad in (["x.json", "--layer", hall + "/0=y"],
                    ["x.json", "--fields", "--layer", hall + "=y"],
                    ["x.json", "--dashboard", "--fields"]):
            check(run_cli(bad)[0] == 64, "%s is a usage error"
                  % " ".join(a for a in bad if a.startswith("--")))

        # ---- buckets
        table = [("Open", 5), ("Closed", 3), ("On hold", 2), (None, 4)]
        wheres = {"1=1": [0, 1, 2, 3], "S='Open'": [0], "S<>'Closed'": [0, 2],
                  "S='Closed'": [1], "S='Gone'": [], "S IS NULL": [3],
                  "S='On hold'": [2]}
        faults = {}

        def answer(query):
            where = query["where"]
            rows = set()
            for part in where.split(" OR "):
                rows |= set(wheres[part.strip("()")])
            stats = json.loads(query["outStatistics"])[0]
            if stats["onStatisticField"] != "FID":
                return {"error": {"code": 400, "message": "bad statistic"}}
            return dict({"features": [{"attributes": {
                "S": table[n][0], "BUCKET_ROWS": table[n][1]}}
                for n in sorted(rows)]}, **faults)

        def bucket_run(buckets, extra=(), layer=None, env=None, field="s"):
            reset()
            routes[urllib.parse.urlsplit(hall).path + "/0"] = (
                200, layer or {"objectIdField": "FID", "fields": [
                    {"name": "FID", "type": "esriFieldTypeOID"},
                    {"name": "S", "type": "esriFieldTypeString"}]})
            routes[urllib.parse.urlsplit(hall).path + "/0/query"] = (
                200, answer)
            put("buckets.json", {"layer": hall + "/0", "field": field,
                                 "buckets": buckets})
            return run_cli(["--buckets", at("buckets")] + list(extra), env)
        code, out, err = bucket_run({"Open": "S='Open'", "Done": "S='Closed'"})
        check(code == 1 and "4 row(s) in no bucket: s = null" in out
              and '2 row(s) in no bucket: s = "On hold"' in out
              and "14 row(s) in the layer, 6 in no bucket, 0 counted" in out,
              "a value nobody listed and a null are both in no bucket  "
              "<-- pinned defect")
        code, out, err = bucket_run({
            "Open": "S='Open'", "Active": "S<>'Closed'",
            "Done": "S='Closed'", "None": "S IS NULL"})
        check(code == 1 and '5 row(s) counted twice: s = "Open"' in out
              and "0 in no bucket, 5 counted" in out,
              "a row that two buckets keep is counted twice, although nothing "
              "is missing  <-- pinned defect")
        whole_set = {"Open": "S='Open'", "Hold": "S='On hold'",
                     "Done": "S='Closed'", "None": "S IS NULL",
                     "Old": "S='Gone'"}
        report_path = os.path.join(tmp, "bucket-report.json")
        code, out, err = bucket_run(whole_set, ["--out", report_path,
                                                "--apply"], env=token)
        with io.open(report_path, encoding="ascii") as handle:
            wrote = json.load(handle)
        check(code == 0 and "0 row(s) Old   EMPTY" in out
              and "every row is in exactly one bucket" in out
              and wrote["buckets"]["Open"] == 5 and wrote["inNoBucket"] == []
              and all(s[5] == "Bearer " + token for s in seen),
              "buckets that share out every row pass, an empty one is named, "
              "and the layer gets the token")
        code, out, err = bucket_run(whole_set, layer={"fields": [
            {"name": "FID", "type": "esriFieldTypeOID"},
            {"name": "S", "type": "esriFieldTypeString"}]})
        check(code == 0, "a layer that names no objectIdField is read by its "
                         "object id field's type")
        faults["exceededTransferLimit"] = True
        code, out, err = bucket_run(whole_set)
        faults.clear()
        check(code == 2 and "did not return a whole list" in out
              and "INCOMPLETE" in out,
              "a list of values that was cut short proves nothing  "
              "<-- pinned defect")
        code, out, err = bucket_run(whole_set, field="nope")
        check(code == 2 and "the layer has no field nope" in out,
              "a field the layer lacks is an error, not an empty count")
        code, out, err = bucket_run(whole_set, layer={
            "objectIdField": "X", "fields": [{"name": "S", "type": "x"}]})
        check(code == 2 and "bad statistic" in out,
              "an error inside a 200 reply is not a count of zero  "
              "<-- pinned defect")
        code, out, err = bucket_run(whole_set, layer={
            "fields": [{"name": "S", "type": "x"}]})
        check(code == 2, "a layer with no object id field cannot be counted")
        for bad in ({}, {"A": ""}, {"A": 5}):
            check(bucket_run(bad)[0] == 64,
                  "buckets %r are a usage error" % (bad,))
        check(run_cli(["--buckets", at("absent")])[0] == 64
              and bucket_run(whole_set, ["--dashboard"])[0] == 64
              and bucket_run(whole_set, ["--apply"])[0] == 64,
              "so are a missing file, a second mode and --apply without --out")

        # ---- dashboards online: the item, then its service, then the layer
        dash_id = "e" * 32
        live_base = live + "/server/rest/services"
        live_map = json.loads(json.dumps(dash_map).replace(base, live_base))
        orders_live = live_base + "/Hosted/Orders/FeatureServer"
        crews_live = live_base + "/Hosted/Crews/FeatureServer"

        def dash_routes(doc=None):
            reset()
            routes[rest + dash_id + "/data"] = (200, dash if doc is None
                                                else doc)
            routes[rest + dash_wm + "/data"] = (200, live_map)
            routes[rest + item_a] = (200, {"url": orders_live})
            routes[rest + item_b] = (200, {"url": crews_live + "/1"})
            for url, body in ((orders_live, {"layers": [{"id": 0}]}),
                              (crews_live, {"layers": [{"id": 1}]}),
                              (orders_live + "/0", dash_layers[(item_a, "0")]),
                              (crews_live + "/1", dash_layers[(item_b, "1")])):
                routes[urllib.parse.urlsplit(url).path] = (200, body)
        dash_online = ["--portal", live + "/", "--item", dash_id,
                       "--dashboard"]
        dash_routes()
        code, out, err = run_cli(dash_online + ["--token", token])
        check(code == 0 and "web maps read: 1 of 1, layers read: 3 of 3" in out
              and len(seen) == 9 and all(s[5] == "Bearer " + token
                                         for s in seen) and token not in out,
              "online: --dashboard reads the dashboard, each layer item, its "
              "service and layer, and the web map, with the token, and exits 0")
        dash_routes()
        routes[urllib.parse.urlsplit(orders_live).path] = (
            200, {"layers": [{"id": 5}]})
        code, out, err = run_cli(dash_online)
        check(code == 1 and "BROKEN       layer-gone" in out and
              "no longer publishes layer 0" in out and
              "BROKEN       target-gone" in out,
              "online: a layer the service dropped is BROKEN, not unread")
        dash_routes()
        routes[urllib.parse.urlsplit(orders_live).path] = (500, "boom")
        code, out, err = run_cli(dash_online)
        check(code == 2 and out.count("could not be read: service %s could "
                                      "not be read" % orders_live) == 5 and
              len([s for s in seen if s[1] == urllib.parse.urlsplit(
                  orders_live).path]) == 1,
              "online: a service that cannot be read leaves every dataset on "
              "it UNJUDGED, and is asked once")
        dash_routes()
        routes[rest + item_b] = (200, {"error": {"code": 403,
                                                 "message": "denied"}})
        code, out, err = run_cli(dash_online)
        check(code == 2 and "its layer could not be read: error 403: denied"
              in out, "online: a layer item that cannot be read is UNJUDGED")
        dash_routes()
        routes[rest + item_b] = (200, {"title": "no url"})
        code, out, err = run_cli(dash_online)
        check(code == 2 and "names no map or feature service url" in out,
              "online: a layer item with no service url is UNJUDGED")
        odd = copy(dash)
        odd["desktopView"]["widgets"][2]["datasets"][0]["dataSource"][
            "layerId"] = "18f00000013-layer-5"
        odd["desktopView"]["widgets"][1]["datasets"][0]["dataSource"][
            "itemId"] = "../etc"
        odd["desktopView"]["widgets"].append(
            {"id": "w-x", "type": "listWidget", "datasets": [
                {"name": "main", "dataSource": {
                    "type": "layerDataSource", "itemId": "../web",
                    "layerId": "L-1"}}]})
        dash_routes(odd)
        code, out, err = run_cli(dash_online)
        check(code == 2 and "names no feature layer url" in out and
              out.count("not an item id, so it was not fetched") == 2 and
              not [s for s in seen if ".." in s[1]],
              "online: a web map layer with no url, and an id that is not an "
              "item id, are UNJUDGED and never fetched")
    finally:
        server.shutdown()
        server.server_close()

    # ---- the harness itself. A check() that cannot record a failure would
    # report every defect above as a pass.
    quiet = sys.stdout
    sys.stdout = io.StringIO()
    mark = len(failed)
    try:
        check(False, "probe: a false condition must be recorded")
        raises(lambda: None, "probe: a call that raises nothing must fail")
        raises(lambda: [][0], "probe: the wrong exception must fail")
    finally:
        sys.stdout = quiet
    probe = failed[mark:]
    del failed[mark:]
    check(len(probe) == 3,
          "check() and raises() really do record a failure  <-- pinned defect")
    sys.stdout = io.StringIO()
    try:
        red = summary(5, ["one"])
        shown = sys.stdout.getvalue()
    finally:
        sys.stdout = quiet
    check(red == 1 and "6 assertions, 1 failed" in shown and
          "FAILED: one" in shown,
          "and a failed run prints the failures and returns 1")

    # Imported rather than run, the module must do nothing: no audit, no
    # request, no exit.
    spec = importlib.util.spec_from_file_location(
        "deadwidget_import_probe", os.path.abspath(__file__))
    module = importlib.util.module_from_spec(spec)
    pyc = importlib.util.cache_from_source(os.path.abspath(__file__))
    before = os.path.exists(pyc)
    # Only --apply writes. Without this the import leaves a .pyc behind.
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    check(module.main is not main and module.TOKEN_ENV == TOKEN_ENV,
          "importing the tool as a module runs nothing")
    check(os.path.exists(pyc) == before,
          "and writes no bytecode file next to the tool  <-- pinned defect")

    print("-" * 68)
    return summary(passed[0], failed)


if __name__ == "__main__":
    sys.exit(flushed(main(), sys.stdout))
