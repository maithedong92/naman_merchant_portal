"""Regression tests ensuring the unified orders table never overflows or clips the THAO TAC column."""

from pathlib import Path
import re
import subprocess
import tempfile

ROOT_DIR = Path(__file__).resolve().parent.parent
ORDERS_HTML_PATH = ROOT_DIR / "app" / "templates" / "orders.html"
TAILWIND_CSS_PATH = ROOT_DIR / "app" / "static" / "css" / "tailwind.css"

EXPECTED_COL_CLASSES = [
    "col-order",
    "col-store",
    "col-customer",
    "col-items",
    "col-total",
    "col-status",
    "col-actions",
]


def _extract_function_block(html: str, fn_signature: str) -> str:
    start = html.index(fn_signature)
    next_fn = re.search(r"\n    function [A-Za-z0-9_]+\(", html[start + len(fn_signature) :])
    end = start + len(fn_signature) + next_fn.start() if next_fn else len(html)
    return html[start:end]


def test_orders_table_responsive_css_contract():
    """Verify orders.html declares fixed responsive table rules and column widths summing to 100%."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")

    style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
    assert style_match is not None, "Missing <style> block in orders.html"
    style_css = style_match.group(1)

    required_rules = [
        ".orders-table-wrapper",
        ".orders-table-scroll",
        "overflow-x: auto;",
        ".orders-table",
        "min-width: 1040px;",
        "table-layout: fixed;",
        ".orders-cell-truncate",
        "min-width: 0;",
        ".orders-actions-group",
        "flex-wrap: wrap;",
    ]
    for snippet in required_rules:
        assert snippet in style_css, f"Missing expected CSS rule/property in orders.html: {snippet}"

    total_pct = 0.0
    for col_cls in EXPECTED_COL_CLASSES:
        m = re.search(rf"\.orders-table col\.{col_cls}\s*\{{[^}}]*width:\s*([0-9.]+)%", style_css)
        assert m is not None, f"Missing column width definition for .orders-table col.{col_cls}"
        total_pct += float(m.group(1))
    assert abs(total_pct - 100.0) < 0.01, f"Table column percentages must sum to 100%, got {total_pct}%"


def test_orders_tables_render_colgroup_and_non_clipping_actions_cell():
    """Verify both platform and Haravan table renderers emit <colgroup>, .orders-actions-group, and wrapping actions cell."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")

    for fn_sig in ["function renderOrdersTable(", "function renderHaravanOrdersTable("]:
        block = _extract_function_block(html, fn_sig)
        assert "orders-table-wrapper" in block, f"{fn_sig} missing .orders-table-wrapper"
        assert "orders-table-scroll" in block, f"{fn_sig} missing .orders-table-scroll"
        assert "<colgroup>" in block, f"{fn_sig} missing <colgroup>"
        assert 'class="orders-actions-group"' in block, f"{fn_sig} missing .orders-actions-group"

        for col_cls in EXPECTED_COL_CLASSES:
            assert f'<col class="{col_cls}">' in block, f"{fn_sig} missing <col class=\"{col_cls}\">"

        actions_td = re.search(r'<td([^>]*)>\s*\$\{actionsHtml\}\s*</td>', block)
        assert actions_td is not None, f"{fn_sig} missing actions <td> wrapper"
        assert "whitespace-nowrap" not in actions_td.group(1), (
            f"{fn_sig} must NOT place whitespace-nowrap on the actions <td>"
        )


def test_orders_table_utility_classes_present_in_compiled_tailwind():
    """Verify utility classes used in table cells and badges exist in static compiled tailwind.css."""
    css = TAILWIND_CSS_PATH.read_text(encoding="utf-8")
    for escaped_cls in [
        "px-2",
        "px-2\\.5",
        "py-2\\.5",
        "py-1",
        "py-0\\.5",
        "gap-1",
        "flex-wrap",
        "flex-1",
        "shrink-0",
        "truncate",
        "text-\\[11px\\]",
        "text-\\[10\\.5px\\]",
        "text-\\[10px\\]",
        "tracking-wide",
    ]:
        assert escaped_cls in css, f"Tailwind utility class {escaped_cls} missing from tailwind.css"


def test_orders_html_inline_scripts_valid_js():
    """Ensure all inline <script> blocks in app/templates/orders.html pass node --check."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.DOTALL | re.IGNORECASE)
    assert scripts, "Expected inline <script> blocks in orders.html"

    for idx, script_body in enumerate(scripts):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
            tmp.write(script_body)
            tmp_path = Path(tmp.name)
        try:
            proc = subprocess.run(["node", "--check", str(tmp_path)], capture_output=True, text=True)
            assert proc.returncode == 0, f"JS syntax error in orders.html script #{idx}: {proc.stderr}"
        finally:
            tmp_path.unlink(missing_ok=True)
