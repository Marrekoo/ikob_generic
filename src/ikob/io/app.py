# app.py
from nicegui import ui, events, run
from pathlib import Path
import tempfile
import json
import traceback

# --- Bump Socket.IO max message size so big GeoJSON payloads don't kill the socket.
# Default is 1 MB; that's nowhere near enough for ~14k buurten.
try:
    from nicegui import core as _ng_core
    _ng_core.sio.eio.max_http_buffer_size = 200 * 1024 * 1024  # 200 MB
except Exception as _e:
    print(f'Could not raise socket.io buffer size: {_e}', flush=True)


class State:
    gpkg_path: Path | None = None
    layers: list[dict] = []
    selected_layer: str | None = None
    log: list[str] = []


state = State()


def log(msg: str):
    print(msg, flush=True)
    state.log.append(msg)
    render_log.refresh()


@ui.refreshable
def render_log():
    if not state.log:
        return
    with ui.column().classes('w-full bg-gray-50 p-2 rounded text-xs font-mono gap-0'):
        for line in state.log[-20:]:
            ui.label(line)


@ui.refreshable
def render_layer_table():
    if not state.layers:
        ui.label('No layers loaded yet.').classes('text-gray-500 italic')
        return

    columns = [
        {'name': 'name',       'label': 'Layer',    'field': 'name',       'align': 'left'},
        {'name': 'geom_type',  'label': 'Geometry', 'field': 'geom_type',  'align': 'left'},
        {'name': 'n_features', 'label': 'Features', 'field': 'n_features', 'align': 'right'},
        {'name': 'crs',        'label': 'CRS',      'field': 'crs',        'align': 'left'},
    ]

    table = ui.table(
        columns=columns,
        rows=state.layers,
        row_key='name',
    ).classes('w-full')

    table.add_slot('body-cell-name', '''
        <q-td :props="props">
            <q-btn flat dense color="primary" :label="props.value"
                   @click="$parent.$emit('pick', props.row)" />
        </q-td>
    ''')

    async def pick(e):
        row = e.args
        state.selected_layer = row['name']
        log(f'Selected layer: {row["name"]}')
        await update_map()

    table.on('pick', pick)


# Persistent container — managed by hand, no @ui.refreshable here.
map_container: ui.column | None = None


def _round_coords(coords, decimals: int):
    if not coords:
        return coords
    if isinstance(coords[0], (int, float)):
        return [round(c, decimals) for c in coords]
    return [_round_coords(c, decimals) for c in coords]


def _compact_geojson(gdf, decimals: int = 5) -> dict:
    """Drop properties and round coordinates to keep payload small."""
    geojson = json.loads(gdf[['geometry']].to_json())
    for feat in geojson.get('features', []):
        geom = feat.get('geometry')
        if geom and 'coordinates' in geom:
            geom['coordinates'] = _round_coords(geom['coordinates'], decimals)
        feat['properties'] = {}
    return geojson


def _load_layer_for_map(path: str, layer: str, max_features: int):
    """Heavy work — runs in a worker thread via run.io_bound."""
    import geopandas as gpd

    gdf = gpd.read_file(path, layer=layer)
    n_total = len(gdf)
    if gdf.empty:
        return None, n_total, None

    if gdf.crs is not None and gdf.crs.to_epsg() != 4326:
        gdf = gdf.to_crs(4326)

    sampled = False
    if n_total > max_features:
        gdf = gdf.sample(max_features, random_state=0)
        sampled = True

    n_shown = len(gdf)

    # Adaptive simplification: more features -> coarser polygons.
    if n_shown > 10000:
        tol, decimals = 0.002, 4   # ~200 m, 4 decimal digits (~10 m)
    elif n_shown > 3000:
        tol, decimals = 0.001, 5   # ~100 m, 5 decimal digits (~1 m)
    else:
        tol, decimals = 0.0005, 5  # ~50 m

    geom_kind = str(gdf.geometry.iloc[0].geom_type) if n_shown else ''
    if geom_kind in ('Polygon', 'MultiPolygon', 'LineString', 'MultiLineString'):
        gdf['geometry'] = gdf.geometry.simplify(tol, preserve_topology=True)

    minx, miny, maxx, maxy = gdf.total_bounds
    center = [(miny + maxy) / 2.0, (minx + maxx) / 2.0]

    geojson = _compact_geojson(gdf, decimals=decimals)
    payload_bytes = len(json.dumps(geojson))

    return geojson, n_total, {
        'center': center,
        'sampled': sampled,
        'shown': n_shown,
        'tol': tol,
        'bytes': payload_bytes,
    }


# How many features we'll actually try to render. Tuneable from the UI.
PREVIEW_LIMIT_DEFAULT = 20000


async def update_map():
    if map_container is None:
        return

    map_container.clear()

    if state.gpkg_path is None or state.selected_layer is None:
        with map_container:
            ui.label('Select a layer to preview it.').classes('text-gray-500 italic')
        return

    with map_container:
        ui.label(f'Loading "{state.selected_layer}"…').classes('text-gray-500 italic')
        ui.spinner(size='lg')

    try:
        geojson, n_total, info = await run.io_bound(
            _load_layer_for_map,
            str(state.gpkg_path),
            state.selected_layer,
            int(preview_limit.value),
        )
    except Exception as exc:
        log('Map preview failed:\n' + traceback.format_exc())
        map_container.clear()
        with map_container:
            ui.label(f'Map preview failed: {exc}').classes('text-red-500')
        return

    map_container.clear()

    if geojson is None:
        with map_container:
            ui.label('Layer is empty.').classes('text-amber-600')
        return

    log(f'Read {n_total} features; rendering {info["shown"]} '
        f'(tol={info["tol"]}, payload≈{info["bytes"]/1_000_000:.1f} MB)')

    with map_container:
        if info['sampled']:
            ui.label(
                f'Sampled {info["shown"]} of {n_total} features for preview.'
            ).classes('text-xs text-amber-600')
        else:
            ui.label(
                f'Rendering all {info["shown"]} features '
                f'(payload≈{info["bytes"]/1_000_000:.1f} MB).'
            ).classes('text-xs text-gray-500')

        m = ui.leaflet(center=info['center'], zoom=8).classes('w-full h-96 rounded border')
        # Lightweight styling so 14k polygons don't murder the browser.
        style = {'weight': 0.5, 'color': '#2563eb', 'fillOpacity': 0.15}
        m.generic_layer(name='geoJSON', args=[geojson, {'style': style}])


async def handle_upload(e: events.UploadEventArguments):
    upload = getattr(e, 'file', None)
    if upload is None:
        log(f'No .file on event. attrs={[a for a in dir(e) if not a.startswith("_")]}')
        ui.notify('Upload event has no file payload.', type='negative')
        return

    name = getattr(upload, 'name', None) or 'upload.gpkg'
    ftype = getattr(upload, 'content_type', '?')
    size_hint = getattr(upload, 'size', '?')
    log(f'Upload received: name={name}, type={ftype}, size={size_hint}')

    try:
        tmpdir = Path(tempfile.gettempdir()) / 'ikob_uploads'
        tmpdir.mkdir(exist_ok=True)
        out = tmpdir / name

        if hasattr(upload, 'save'):
            result = upload.save(str(out))
            if hasattr(result, '__await__'):
                await result
        else:
            data = upload.read()
            if hasattr(data, '__await__'):
                data = await data
            with open(out, 'wb') as f:
                f.write(data)

        size = out.stat().st_size
        log(f'Wrote {size} bytes to {out}')
        if size == 0:
            ui.notify('Uploaded file is empty.', type='negative')
            return
    except Exception:
        log('File write failed:\n' + traceback.format_exc())
        ui.notify('File write failed (see log).', type='negative')
        return

    state.gpkg_path = out
    state.selected_layer = None
    state.layers = []
    render_layer_table.refresh()
    await update_map()

    try:
        layers = await run.io_bound(_inspect_layers, str(out))
    except Exception as exc:
        log('Layer inspection failed:\n' + traceback.format_exc())
        ui.notify(f'Could not read file: {exc}', type='negative')
        return

    state.layers = layers
    log(f'state.layers now has {len(state.layers)} entries')
    render_layer_table.refresh()
    ui.notify(f'Loaded {len(layers)} layer(s) from {name}', type='positive')


def _inspect_layers(path: str) -> list[dict]:
    layer_names = None
    backend = None

    try:
        import fiona
        layer_names = fiona.listlayers(path)
        backend = 'fiona'
    except Exception as exc_f:
        print(f'fiona.listlayers failed: {exc_f}', flush=True)
        import pyogrio
        info = pyogrio.list_layers(path)
        layer_names = [row[0] for row in info]
        backend = 'pyogrio'

    print(f'Found {len(layer_names)} layer(s) via {backend}', flush=True)

    layers = []
    for lname in layer_names:
        rec = {'name': lname, 'geom_type': '—', 'n_features': 0, 'crs': '—'}
        try:
            if backend == 'fiona':
                import fiona
                with fiona.open(path, layer=lname) as src:
                    rec['n_features'] = len(src)
                    if src.schema:
                        rec['geom_type'] = str(src.schema.get('geometry', '—'))
                    if src.crs:
                        rec['crs'] = src.crs.to_string()
            else:
                import pyogrio
                meta = pyogrio.read_info(path, layer=lname)
                rec['n_features'] = int(meta.get('features', 0))
                rec['geom_type'] = str(meta.get('geometry_type', '—'))
                rec['crs'] = str(meta.get('crs', '—'))
        except Exception as exc:
            print(f'Inspecting layer "{lname}" failed: {exc}', flush=True)
        layers.append(rec)
    return layers


def download_current():
    if state.gpkg_path is None:
        ui.notify('Nothing to download yet.', type='warning')
        return
    ui.download(state.gpkg_path)


with ui.column().classes('w-full max-w-5xl mx-auto p-6 gap-4'):
    ui.label('GPKG Inspector').classes('text-2xl font-bold')
    ui.label('Upload a GeoPackage, list its layers, preview on a map.') \
        .classes('text-gray-600')

    with ui.row().classes('w-full items-center gap-2'):
        ui.upload(
            label='Choose .gpkg',
            on_upload=handle_upload,
            max_files=1,
            max_file_size=500 * 1024 * 1024,
            auto_upload=True,
        ).classes('flex-1')

        ui.button('Download current', icon='download', on_click=download_current).props('outline')

    with ui.row().classes('w-full items-center gap-4'):
        ui.label('Preview cap (max features):')
        preview_limit = ui.number(value=PREVIEW_LIMIT_DEFAULT, min=100, max=200000, step=500) \
            .classes('w-32')
        ui.button('Re-render map', icon='refresh', on_click=lambda: update_map()).props('outline')

    ui.separator()
    ui.label('Layers').classes('text-lg font-semibold')
    render_layer_table()

    ui.label('Map preview').classes('text-lg font-semibold mt-4')
    map_container = ui.column().classes('w-full')
    with map_container:
        ui.label('Select a layer to preview it.').classes('text-gray-500 italic')

    ui.separator()
    ui.label('Log').classes('text-lg font-semibold')
    render_log()


ui.run(title='IKOB GPKG Test', port=8080, reload=False)