import json
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastmcp import FastMCP
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

load_dotenv()

SAMPLES_DIR = Path(__file__).parent / "samples"

# Short, human-readable descriptions for the bundled sample datasets, keyed by
# file stem. Used by list_sample_datasets() and the landing-page dropdown.
SAMPLE_DESCRIPTIONS = {
    "pharmaverse_dm": "CDISCPILOT01 (pharmaverseraw) — 5 subjects, all 24 DM columns",
    "dm": "Hand-crafted valid DM — 5 subjects, common variables",
    "dm_missing_studyid": "Error case — DM missing STUDYID identifier",
}

SDTM_REQUIRED_IDENTIFIERS = ["STUDYID", "DOMAIN", "USUBJID"]

DM_REQUIRED_VARIABLES = [
    "SUBJID", "AGE", "AGEU", "SEX", "RACE", "ETHNIC", "COUNTRY",
    "ARMCD", "ARM", "ACTARMCD", "ACTARM", "RFSTDTC"
]

CT_CODELISTS = {
    "SEX": {"F", "M", "U", "UNDIFFERENTIATED"},
    "ETHNIC": {"HISPANIC OR LATINO", "NOT HISPANIC OR LATINO", "NOT REPORTED", "UNKNOWN"},
    "RACE": {
        "WHITE", "BLACK OR AFRICAN AMERICAN", "ASIAN",
        "AMERICAN INDIAN OR ALASKA NATIVE", "NATIVE HAWAIIAN OR OTHER PACIFIC ISLANDER",
        "MULTIPLE", "NOT REPORTED", "UNKNOWN"
    },
    "AGEU": {"YEARS", "MONTHS", "WEEKS", "DAYS", "HOURS"},
    "DTHFL": {"Y"},
}

LANDING_HTML = (Path(__file__).parent / "landing.html").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Sample data loading
#
# The sample datasets live in samples/*.json (CDISC Dataset JSON 1.1.0). The
# server reads them from disk on every request, so editing a sample file is
# reflected immediately — there is no copy of the data baked into the front-end.
# ---------------------------------------------------------------------------

def load_sample(name: str) -> dict:
    """Load a sample Dataset JSON file by name.

    Args:
        name: Sample file stem (e.g. "pharmaverse_dm") or filename
            ("pharmaverse_dm.json"). Path separators are rejected.

    Returns:
        The parsed Dataset JSON object.

    Raises:
        FileNotFoundError: If no matching sample exists.
    """
    stem = name[:-5] if name.endswith(".json") else name
    if not stem or "/" in stem or "\\" in stem or stem.startswith("."):
        raise FileNotFoundError(f"Invalid sample name: {name!r}")
    path = SAMPLES_DIR / f"{stem}.json"
    if not path.is_file():
        raise FileNotFoundError(f"No sample dataset named {stem!r}")
    return json.loads(path.read_text(encoding="utf-8"))


def extract_columns(dataset: dict) -> list[str]:
    """Extract column names from a Dataset JSON object."""
    return [col["name"] for col in dataset.get("columns", [])]


def extract_values_by_column(dataset: dict) -> dict[str, list]:
    """Group a Dataset JSON object's row values by column name."""
    columns = extract_columns(dataset)
    values_by_col: dict[str, list] = {col: [] for col in columns}
    for row in dataset.get("rows", []):
        for col_idx, col_name in enumerate(columns):
            if col_idx < len(row):
                values_by_col[col_name].append(row[col_idx])
    return values_by_col


def _sample_metadata(dataset: dict, name: str) -> dict:
    """Build dropdown/listing metadata for a loaded Dataset JSON object."""
    return {
        "name": name,
        "label": dataset.get("label", name),
        "study": dataset.get("studyOID"),
        "records": dataset.get("records", len(dataset.get("rows", []))),
        "columns": len(dataset.get("columns", [])),
        "description": SAMPLE_DESCRIPTIONS.get(name, ""),
    }

mcp = FastMCP(
    name="CDISC SDTM Validator",
    instructions=(
        "CDISC SDTM validation server. Validates SDTM datasets against "
        "SDTMIG 3.4 specifications. Start with validate_dataset to run the full "
        "suite on a bundled sample (see list_sample_datasets) or inline Dataset "
        "JSON. Granular tools: check_required_variables (universal identifiers), "
        "check_dm_required_variables (DM-specific requirements), "
        "check_controlled_terminology (CDISC CT validation for SEX, ETHNIC, RACE, "
        "AGEU, DTHFL). Bundled samples are also available as sample://<name> resources."
    ),
)

def check_required_variables(columns: list[str], domain: str = "DM") -> dict:
    """Check whether SDTM identifier variables required in every domain are present.

    Args:
        columns: Column names from the dataset (case-insensitive).
        domain: Two-letter SDTM domain code, used only in the response label.

    Returns:
        {"domain", "required", "missing", "ok"}
    """
    present = {c.upper() for c in columns}
    missing = [v for v in SDTM_REQUIRED_IDENTIFIERS if v not in present]
    return {
        "domain": domain.upper(),
        "required": SDTM_REQUIRED_IDENTIFIERS,
        "missing": missing,
        "ok": not missing,
    }


def check_dm_required_variables(columns: list[str]) -> dict:
    """Check whether all DM domain-specific required variables are present.

    The DM domain has additional required variables beyond the universal three
    identifiers (STUDYID, DOMAIN, USUBJID), per SDTMIG 3.4 specifications.

    Args:
        columns: Column names from the DM dataset (case-insensitive).

    Returns:
        {"required", "missing", "ok"}
    """
    present = {c.upper() for c in columns}
    missing = [v for v in DM_REQUIRED_VARIABLES if v not in present]
    return {
        "required": DM_REQUIRED_VARIABLES,
        "missing": missing,
        "ok": not missing,
    }


def check_controlled_terminology(column: str, values: list[str]) -> dict:
    """Check whether values in a column conform to CDISC controlled terminology.

    Validates values against known CDISC CT codelists for key DM variables
    (SEX, ETHNIC, RACE, AGEU, DTHFL).

    Args:
        column: Column name to validate (e.g., "SEX", "ETHNIC", "RACE").
        values: List of values to check (case-sensitive, should be uppercase).

    Returns:
        {"column", "codelist_id", "valid_values", "invalid", "ok"}
    """
    column = column.upper()
    if column not in CT_CODELISTS:
        return {
            "column": column,
            "codelist_id": None,
            "valid_values": [],
            "invalid": [],
            "ok": False,
            "error": f"No CT codelist defined for column '{column}'",
        }

    codelist = CT_CODELISTS[column]
    unique_values = set(v for v in values if v and v.strip())
    invalid = [v for v in unique_values if v not in codelist]

    return {
        "column": column,
        "codelist_id": f"C{len(codelist)}",
        "valid_values": sorted(codelist),
        "invalid": sorted(invalid),
        "ok": len(invalid) == 0,
    }


# Columns checked for controlled terminology when validating a whole dataset.
CT_DEFAULT_COLUMNS = ["SEX", "ETHNIC", "RACE", "AGEU", "DTHFL"]


def list_sample_datasets() -> list[dict]:
    """List the sample SDTM datasets bundled with this server.

    Each sample is a CDISC Dataset JSON file under samples/. Use the returned
    "name" with validate_dataset or load it via the sample://<name> resource.

    Returns:
        A list of {"name", "label", "study", "records", "columns", "description"}.
    """
    samples = []
    for path in sorted(SAMPLES_DIR.glob("*.json")):
        try:
            dataset = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        samples.append(_sample_metadata(dataset, path.stem))
    return samples


def validate_dataset(dataset_name: str | None = None, dataset: dict | None = None) -> dict:
    """Run the full SDTM validation suite on a dataset and return one report.

    Provide either a bundled sample name (see list_sample_datasets) or an inline
    Dataset JSON object. Runs all three checks — universal required identifiers,
    DM-specific required variables, and controlled terminology for the codelist
    columns that are present — and assembles a combined pass/fail report.

    Args:
        dataset_name: Name of a bundled sample (e.g. "pharmaverse_dm").
        dataset: An inline Dataset JSON object (used if dataset_name is omitted).

    Returns:
        {"dataset": {metadata}, "checks": [{"tool", ...result}], "summary":
        {"ok", "passed", "failed"}}
    """
    if dataset_name is not None:
        dataset = load_sample(dataset_name)
        name = dataset_name
    elif dataset is not None:
        name = dataset.get("name", "inline")
    else:
        raise ValueError("Provide either dataset_name or dataset.")

    columns = extract_columns(dataset)
    values_by_col = extract_values_by_column(dataset)
    domain = dataset.get("name", "DM")

    checks = [
        {"tool": "check_required_variables",
         **check_required_variables(columns, domain=domain)},
        {"tool": "check_dm_required_variables",
         **check_dm_required_variables(columns)},
    ]
    for col in CT_DEFAULT_COLUMNS:
        if col in values_by_col and values_by_col[col]:
            checks.append({"tool": "check_controlled_terminology",
                           **check_controlled_terminology(col, values_by_col[col])})

    passed = sum(1 for c in checks if c.get("ok"))
    return {
        "dataset": _sample_metadata(dataset, name),
        "checks": checks,
        "summary": {
            "ok": all(c.get("ok") for c in checks),
            "passed": passed,
            "failed": len(checks) - passed,
        },
    }


# Register the functions as MCP tools. We register the plain callables here
# (rather than using @mcp.tool decorators) so they remain directly importable
# and callable from other Python code.
mcp.tool()(check_required_variables)
mcp.tool()(check_dm_required_variables)
mcp.tool()(check_controlled_terminology)
mcp.tool()(list_sample_datasets)
mcp.tool()(validate_dataset)


# Expose each bundled sample as an MCP resource (sample://<name>) so agents can
# discover and load them through the native MCP resource primitive. A factory
# captures each path so every resource reads its own file (no closure pitfall),
# and keeps the reader parameter-less so FastMCP registers a static resource.
def _make_sample_reader(path: Path):
    def read_sample() -> str:
        return path.read_text(encoding="utf-8")
    return read_sample


for _sample_path in sorted(SAMPLES_DIR.glob("*.json")):
    mcp.resource(
        f"sample://{_sample_path.stem}",
        name=_sample_path.stem,
        description=SAMPLE_DESCRIPTIONS.get(_sample_path.stem, "Sample SDTM dataset"),
        mime_type="application/json",
    )(_make_sample_reader(_sample_path))


def landing_page(request):
    return HTMLResponse(LANDING_HTML)


def list_samples_route(request):
    """GET /samples — metadata for the landing-page dropdown."""
    return JSONResponse(list_sample_datasets())


def sample_route(request):
    """GET /samples/{name} — the raw Dataset JSON for one sample."""
    try:
        return JSONResponse(load_sample(request.path_params["name"]))
    except FileNotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)


app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)
app.router.routes.append(Route("/", landing_page))
app.router.routes.append(Route("/samples", list_samples_route))
app.router.routes.append(Route("/samples/{name}", sample_route))

# Add CORS middleware to allow browser requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

connect_server = os.environ.get("CONNECT_SERVER", "")
if connect_server:
    parsed = urlparse(connect_server)
    host = (parsed.netloc or parsed.path).rstrip("/")
    if host:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=[host])
