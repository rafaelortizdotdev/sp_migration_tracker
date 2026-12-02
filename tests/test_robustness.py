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
    assert "No objects loaded. Run <code>python import_data.py</code>" in html
    assert "No objects match the current filters." in html


@pytest.mark.parametrize("content, message", [
    ("{broken", "not valid JSON"),
    ('{"name": "X"}', "JSON array of objects"),
    ('["just", "strings"]', "JSON array of objects"),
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
    env = {**os.environ, "DATABASE_URL": "sqlite:///" + str(tmp_path / "t.db").replace("\\", "/")}
    r = subprocess.run([sys.executable, os.path.join(REPO_ROOT, "import_data.py"), str(f)],
                       capture_output=True, text=True, env=env, cwd=str(tmp_path))
    assert r.returncode == 1
    assert "[ERROR]" in r.stdout and "not valid JSON" in r.stdout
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
    assert "closest('[data-view],[data-split],[data-unsplit]')" in html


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
    assert "Tap again to open" in html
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
    assert 'class="status-note">Split from ${esc(o.parent_name||\'\')}: unsplit to change' in html
