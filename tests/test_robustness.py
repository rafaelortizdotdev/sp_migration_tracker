"""
Startup and presentation robustness: the app must start from any folder,
import quietly, and keep the dashboard consistent after user actions.
"""
import logging
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend.database import DEFAULT_DATABASE_URL
from backend.main import app
from backend.services.analyzer import SQLAnalyzer
from import_data import ImportFileError, load_records

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_default_database_path_is_inside_repo():
    path = DEFAULT_DATABASE_URL.replace("sqlite:///", "")
    assert os.path.isabs(path)
    assert os.path.normcase(os.path.normpath(path)) == os.path.normcase(
        os.path.join(REPO_ROOT, "data", "tracker.db")
    )


def test_analyzer_does_not_log_parser_warnings(caplog):
    ddl = (
        "CREATE OR REPLACE PROCEDURE DW.SP_DEMO()\nRETURNS STRING\nLANGUAGE SQL\nAS $$\n"
        "CALL DW.SP_OTHER('x' || :y);\nEXECUTE IMMEDIATE :load_sql;\n$$;"
    )
    with caplog.at_level(logging.WARNING):
        result = SQLAnalyzer.analyze_procedure("SP_DEMO", ddl, ["SP_DEMO", "SP_OTHER"])
    assert "SP_OTHER" in [c.split(".")[-1] for c in result["calls"]]
    assert not [r for r in caplog.records if r.name.startswith("sqlglot")]


def _dashboard():
    return TestClient(app).get("/").text


def test_escape_closes_code_viewer():
    html = _dashboard()
    assert "e.key === 'Escape'" in html


def test_virtual_rows_have_disabled_status():
    assert "o.is_virtual ? `disabled" in _dashboard()


def test_status_change_refreshes_waves():
    html = _dashboard()
    start = html.index("async function updateStatus")
    body = html[start:html.index("// ---- Code Viewer", start)]
    assert "renderWaves" in body


def test_graph_rebuilds_after_reload():
    html = _dashboard()
    init = html[html.index("async function init()"):html.index("// ---- Header & Progress")]
    assert "initGraph(" in init
    assert "addEventListener('change', () => buildGraph())" not in html


def test_empty_inventory_explains_how_to_load():
    html = _dashboard()
    assert "No hay objetos cargados. Ejecute <code>python import_data.py</code>" in html
    assert "Ningún objeto coincide con los filtros." in html


@pytest.mark.parametrize("content, message", [
    ("{broken", "no es un JSON válido"),
    ('{"name": "X"}', "arreglo JSON de objetos"),
    ('["just", "strings"]', "arreglo JSON de objetos"),
])
def test_importer_rejects_bad_files_cleanly(tmp_path, content, message):
    f = tmp_path / "bad.json"
    f.write_text(content, encoding="utf-8")
    with pytest.raises(ImportFileError, match=message):
        load_records(str(f))


def test_importer_accepts_bundled_dataset():
    records = load_records(os.path.join(REPO_ROOT, "data", "lab_dataset.json"))
    assert len(records) == 73


def test_importer_cli_prints_one_line_error(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text("{broken", encoding="utf-8")
    env = {**os.environ, "DATABASE_URL": "sqlite:///" + str(tmp_path / "t.db").replace("\\", "/"),
           "PYTHONIOENCODING": "utf-8"}  # same result whatever the console's code page
    r = subprocess.run([sys.executable, os.path.join(REPO_ROOT, "import_data.py"), str(f)],
                       capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(tmp_path))
    assert r.returncode == 1
    assert "[ERROR]" in r.stdout and "no es un JSON válido" in r.stdout
    assert "Traceback" not in r.stdout + r.stderr


def test_dockerignore_keeps_proprietary_files_out_of_images():
    lines = open(os.path.join(REPO_ROOT, ".dockerignore"), encoding="utf-8").read().split("\n")
    assert "data/*" in lines
    assert "!data/lab_dataset.json" in lines
    assert "kpi/" in lines
    assert "*.db" in lines


def test_container_imports_sample_data_before_serving():
    dockerfile = open(os.path.join(REPO_ROOT, "Dockerfile"), encoding="utf-8").read()
    compose = open(os.path.join(REPO_ROOT, "docker-compose.yml"), encoding="utf-8").read()
    for text in (dockerfile, compose):
        assert "python import_data.py && uvicorn backend.main:app" in text


def test_counts_use_singular_for_one():
    html = _dashboard()
    assert "n === 1 ? '' : 's'" in html
    assert "objects)</span>" not in html


def test_no_inline_click_handlers_built_from_names():
    """Names go in data-* attributes; inline onclick broke on apostrophes/backslashes."""
    html = _dashboard()
    assert "onclick=" not in html
    assert "closest('[data-view],[data-split],[data-unsplit],[data-delete]')" in html


def test_category_filter_keeps_selection_on_reload():
    html = _dashboard()
    body = html[html.index("function populateCategoryFilter"):html.index("function getFilteredObjects")]
    assert "const previous = sel.value" in body
    assert "cats.includes(previous) ? previous : ''" in body


def test_status_change_rerenders_table_and_handles_network_errors():
    html = _dashboard()
    body = html[html.index("async function updateStatus"):html.index("// ---- Code Viewer")]
    assert "renderInventory()" in body
    assert "catch (err)" in body


def test_code_viewer_newest_request_wins_and_scrolls_to_top():
    html = _dashboard()
    body = html[html.index("async function viewCode"):html.index("async function splitObject")]
    assert "if (seq !== _viewSeq) return;" in body
    assert ".modal-body').scrollTop = 0" in body


def test_graph_stops_previous_simulation():
    html = _dashboard()
    assert "if (currentSim) currentSim.stop();" in html
    assert "if (_stopGraph) _stopGraph();" in html


def test_graph_touch_preview_then_open():
    """Touch has no hover: the first tap previews a node, a second tap opens it."""
    html = _dashboard()
    assert "Toque de nuevo para abrir" in html
    assert "if (touch && graphTap.id !== d.id)" in html
    assert "svg.on('pointerdown.kind'" in html
    # double-tap zoom would move the nodes between the two taps
    assert "svg.call(zoom).on('dblclick.zoom', null)" in html


def test_graph_taps_pick_the_nearest_node_at_any_zoom():
    html = _dashboard()
    assert "Math.max(d.r * t.k, 22 / pxPerUnit)" in html
    # a shape hit wins; labels, which run over neighbours, come last
    assert "onShape ? hit : (nodeAt(e) || (isNode ? hit : null))" in html
    assert "hit-area" not in html  # enlarged invisible circles stole neighbours' taps


def test_graph_tooltip_stays_on_screen_and_dismisses():
    html = _dashboard()
    assert "document.documentElement.clientWidth - w - 8" in html
    assert "closest('#graph-container svg')) graphTap.hide()" in html


def test_virtual_rows_explain_disabled_status_without_hover():
    """Touch screens have no hover, so the reason is shown as text, not only as a title."""
    html = _dashboard()
    assert 'class="status-note">Dividido de ${esc(o.parent_name||\'\')}: revierta la división para cambiarlo' in html


# ---- Spanish interface --------------------------------------------------------

ENGLISH_UI = [
    'lang="en"', ">Full Inventory<", ">Migration Order<", ">DAG Pipelines<", ">Call Graph<",
    "Search by name", "All Types", "All Categories", "All Statuses", ">Not Started</option>",
    ">Name</th>", ">Category</th>", ">Status</th>", "Change History", "No changes recorded",
    "No objects", "Failed to", "Show Dependencies", "Show Clusters", "Tap again", "Split into",
    "Unsplit (", "Virtual node from", "Circular dependencies", "Wave ${", "Orchestration Chains",
    ">View</button>", "Dynamic SQL", "Refs Legacy", "References Legacy", "calls →", "Cluster node",
    "API error", "toLocaleString()",
]


def test_dashboard_has_no_english_interface_text():
    html = _dashboard()
    assert 'lang="es"' in html
    left = [s for s in ENGLISH_UI if s in html]
    assert left == []


def test_dashboard_translates_every_api_value_it_shows():
    html = _dashboard()
    for status in ["Not Started", "In Progress", "Migrated", "Blocked", "Deprecated"]:
        assert f"'{status}': '" in html
    for category in SQLAnalyzer.CATEGORIES + SQLAnalyzer.VIEW_CATEGORIES + ["Table", "Logic"]:
        assert f"'{category}': '" in html, category
    assert "toLocaleString('es')" in html


def test_api_docs_are_in_spanish():
    spec = TestClient(app).get("/openapi.json").json()
    assert spec["info"]["title"] == "Seguimiento de Migración"
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            assert op.get("summary") and not op["summary"].startswith(("Get ", "List ", "Update ", "Split ")), (method, path)


def test_explanations_agree_in_number():
    one = SQLAnalyzer.classify_procedure(
        "P", "CREATE PROCEDURE P() RETURNS STRING LANGUAGE SQL AS $$ INSERT INTO A SELECT 1; $$;", 0, 0)
    assert one == ("Transformation", "Solo SQL (1 operación, candidato a dbt)")
    assert SQLAnalyzer.classify_procedure("P", "CREATE PROCEDURE P() AS $$ SELECT 1; $$;", 0, 3)[1] == \
        "Auxiliar (lo llaman 3 procedimientos)"


def test_api_errors_are_in_spanish():
    from backend.database import Base
    from tests.conftest import engine
    Base.metadata.create_all(bind=engine)
    c = TestClient(app)
    assert c.get("/api/objects/NO_EXISTE").json()["detail"] == "Objeto no encontrado"
    r = c.patch("/api/objects/NO_EXISTE/status", json={"status": "Nope"})
    assert "Estado no válido" in r.json()["detail"]


def test_graph_controls_wrap_on_phones():
    """Spanish labels are longer: the control bar must wrap instead of widening the page."""
    html = _dashboard()
    block = html[html.index(".graph-controls {"):]
    assert "flex-wrap: wrap" in block[:block.index("}")]


def test_history_shows_sentences_not_json():
    html = _dashboard()
    assert "esc(historyText(h))" in html
    assert "return nodes.length ? `en ${nodes.join(' y ')}` : '';" in html
    assert "'se restauró el objeto original'" in html


# ---- roles in the dashboard -----------------------------------------------------------
def test_dashboard_gates_actions_by_role():
    html = _dashboard()
    assert "const can = role =>" in html
    assert "!can('editor') ? `disabled title=\"Su rol" in html             # status selects for lectores
    assert "if (data.category === 'Hybrid' && can('editor'))" in html       # split
    assert "if (can('editor')) actions.push(`<button class=\"btn-action btn-unsplit\"" in html
    assert "if (can('administrador'))" in html and 'data-delete="' in html  # delete
    assert "style.display = can('editor') ? '' : 'none'" in html            # Nuevo objeto
    assert "style.display = can('administrador') ? '' : 'none'" in html     # Usuarios tab


def test_dashboard_has_create_delete_and_users_ui_in_spanish():
    html = _dashboard()
    for text in ["+ Nuevo objeto", "Crear objeto", "Eliminar objeto", "Usuarios y roles", "Crear usuario",
                 "Cambiar contraseña", "Cerrar sesión", 'action="/logout"',
                 "create: 'creación'", "delete: 'eliminación'", "se registró como"]:
        assert text in html, text


def test_dashboard_sends_expired_sessions_to_login():
    html = _dashboard()
    assert "if (r.status === 401) { toLogin();" in html
    assert "await fetch(" not in html.replace("const r = await fetch(url, opts);", "")  # every call goes through apiFetch


def test_generated_secrets_stay_out_of_git():
    lines = open(os.path.join(REPO_ROOT, ".gitignore"), encoding="utf-8").read().splitlines()
    assert "data/credenciales.txt" in lines and "data/clave_sesion.txt" in lines


@pytest.mark.parametrize("method,path,kwargs,expected", [
    ("post", "/api/objects", {}, "Datos no válidos: falta el cuerpo de la petición (JSON)."),
    ("patch", "/api/objects/X/status", {"json": {}}, "Datos no válidos: falta el campo «status»."),
    ("post", "/api/objects", {"content": "no-json", "headers": {"Content-Type": "application/json"}},
     "Datos no válidos: el cuerpo no es un JSON válido."),
    ("post", "/api/objects", {"json": {"object_type": 3, "name": "T"}},
     "Datos no válidos: el campo «object_type» tiene un tipo no válido."),
    ("post", "/api/objects", {"json": [1]}, "Datos no válidos: el cuerpo de la petición debe ser un objeto JSON."),
])
def test_validation_errors_are_in_spanish(method, path, kwargs, expected):
    r = getattr(TestClient(app), method)(path, **kwargs)
    assert r.status_code == 422
    assert r.json() == {"detail": expected}
