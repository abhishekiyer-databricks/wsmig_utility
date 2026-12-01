# Databricks notebook source
# MAGIC %md
# MAGIC # 02 — Export (SOURCE side)
# MAGIC Turns the Plan 1 inventory into a portable, self-describing **bundle**: a create-ready
# MAGIC JSON payload per migratable unit, the actual notebook/file **bytes**, `export/acls.json`,
# MAGIC the `export_index.json` tie-back ledger, `export_status.xlsx`, and `manifest.json` (checksums).
# MAGIC
# MAGIC **Runs on the source-reading side** (air-gapped model — `plans/PLAN_0_master.md` §1,§3),
# MAGIC right after `01_Inventory`. Idempotent + checkpointed + fail-soft. Reads only the source;
# MAGIC writes only to `staging_location`. No target calls, no secrets.

# COMMAND ----------

# MAGIC %md ## Widgets
# MAGIC The role is DERIVED from the mode (PLAN 7 §C): `direct` (default) runs this in the TARGET,
# MAGIC reads the source over REST and writes the bundle to `staging_location`; `airgap` runs it
# MAGIC INSIDE the source and writes to `staging_location` for ops to move. No `role` widget.

# COMMAND ----------

dbutils.widgets.dropdown("connectivity_mode", "direct", ["airgap", "direct"], "Connectivity mode")
dbutils.widgets.text("source_workspace_id", "", "Source workspace id")
dbutils.widgets.text("staging_location", "", "Staging location (/Volumes/...)")
# direct-mode source connection. The secret is EITHER a scope pointer (preferred — a widget value is
# visible on the run page and kept in run history) OR spn_secret_value; scope+key wins when both set.
dbutils.widgets.text("source_workspace_url", "", "[direct] Source workspace URL")
dbutils.widgets.text("source_sp_client_id", "", "[direct] Source SP applicationId (not a secret)")
dbutils.widgets.text("source_sp_secret_scope", "", "[direct] Secret scope for the SP secret")
dbutils.widgets.text("source_sp_secret_key", "", "[direct] Secret key within that scope")
dbutils.widgets.text("spn_secret_value", "", "[direct] SP secret (only if no scope/key; redacted)")
dbutils.widgets.text("run_id", "", "Run id (blank = use LATEST_INVENTORY / resume incomplete)")
dbutils.widgets.text("max_scim", "0", "Max SCIM per type (0 = all)")
dbutils.widgets.text("max_workspace_items", "0", "Max workspace items (0 = all)")
dbutils.widgets.text("max_ws_api_calls", "0", "Max workspace/list calls (0 = unlimited)")
dbutils.widgets.text("content_fetch_workers", "8", "Parallel content-fetch workers")
dbutils.widgets.dropdown("force_full_export", "false", ["true", "false"],
                         "Ignore checkpoint/resume — re-export everything")
# Cell output level (the driver log — Compute → Driver logs → Standard error — is ALWAYS DEBUG).
dbutils.widgets.dropdown("log_level", "INFO", ["DEBUG", "INFO", "WARNING", "ERROR"],
                         "Cell log level (driver log is always DEBUG)")
# Per-asset toggles (all default true; set false to skip a family — still recorded as 'skip').
# These are BUNDLE scope and belong on the source side; import narrows with `import_assets` instead.
for _t in ["identity", "compute", "workspace", "secrets", "jobs", "sql", "dlt",
           "dashboards", "genie", "serving", "misc"]:
    dbutils.widgets.dropdown(f"migrate_{_t}", "true", ["true", "false"], f"Migrate {_t}")
# true = migrate ONLY AI/BI dashboards confirmed PUBLISHED on source; drafts AND dashboards whose
# publish state could not be read are skipped (still recorded as 'skip' with the reason).
dbutils.widgets.dropdown("dashboards_published_only", "false", ["true", "false"],
                         "Dashboards: published only")

# COMMAND ----------

# MAGIC %md ## Bootstrap `src/` onto sys.path + install requirements

# COMMAND ----------

# MAGIC %pip install -q databricks-sdk openpyxl requests

# COMMAND ----------

import os
import sys


def _add_repo_root_to_syspath() -> str:
    """Find the repo root (dir containing `src/`) and prepend it to sys.path (see 01_Inventory)."""
    candidates = []
    try:
        ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
        nb_path = ctx.notebookPath().get()
        repo_dir = os.path.dirname(os.path.dirname(nb_path))
        candidates += [repo_dir, "/Workspace" + repo_dir]
    except Exception:
        pass
    here = os.getcwd()
    candidates += [here, os.path.dirname(here), os.path.dirname(os.path.dirname(here))]
    for cand in candidates:
        if cand and os.path.isdir(os.path.join(cand, "src")):
            if cand not in sys.path:
                sys.path.insert(0, cand)
            return cand
    raise RuntimeError("Could not locate the repo root (dir containing `src/`). Tried: "
                       + ", ".join(repr(c) for c in candidates))


_REPO_ROOT = _add_repo_root_to_syspath()

from src.config.config_manager import Config, STAGE_EXPORT
from src.auth.token_manager import build_clients
from src.exporters.artifact_writer import ArtifactWriter
from src.exporters.bundle_state import resolve_export_run_id
from src.exporters.export_runner import ExportRunner
from src.utils import logger as _logger

# Every line below goes to BOTH outputs: the cell (at `log_level`) and the driver log (always DEBUG).
_say = _logger.get_logger("notebook").info
_say(f"repo root on sys.path: {_REPO_ROOT}")

# COMMAND ----------

# MAGIC %md ## Build config + resolve which run to export

# COMMAND ----------

# Role is DERIVED from stage + mode (PLAN 7 §C): export reads the source, so role=source in airgap
# (runs inside the source) and role=target in direct (runs in the target, reads the source over
# REST). Config.validate() enforces the source connection widgets in direct mode.
cfg = Config.from_dbutils(dbutils, spark, stage=STAGE_EXPORT)

# Resolve the run_id (Plan 2 §2b): explicit widget → task-value (2-task job) → incomplete-bundle
# resume → LATEST_INVENTORY.json pointer → fail loudly. Never invent a run_id (empty bundle).
_widget_run_id = (dbutils.widgets.get("run_id") or "").strip()
if not _widget_run_id:
    try:
        _tv = dbutils.jobs.taskValues.get(taskKey="inventory", key="run_id", debugValue="")
        if _tv:
            _widget_run_id = str(_tv).strip()
            _say(f"run_id taken from Inventory task values: {_widget_run_id}")
    except Exception as _exc:  # expected: not a 2-task job / no task values → pointer/resume
        _logger.get_logger("notebook").debug(f"no inventory task value for run_id: {_exc}")

_force_full = (dbutils.widgets.get("force_full_export") or "false").strip().lower() == "true"
_run_id, _how = resolve_export_run_id(cfg, _widget_run_id, _force_full)
cfg.run_id = _run_id

# (source_client, target_client) — the SAME local client in `airgap`, an M2M-bound client on
# source_workspace_url in `direct`. The exporter is unchanged either way; only which client it gets.
source_client, local_client = build_clients(cfg, dbutils=dbutils, spark=spark)
client = source_client
_say(f"Source workspace : {client.base_url}"
     + (f"   (read over REST from {cfg.ctx.workspace_url})" if cfg.is_direct else ""))
_say(f"Run id           : {cfg.run_id}  (resolved via: {_how})")
_say(f"Bundle           : {cfg.output_path}")

# COMMAND ----------

# MAGIC %md ## Run export → bundle in staging

# COMMAND ----------

aw = ArtifactWriter(cfg, dbutils=dbutils, spark=spark)
aw.ensure_output_path()
# PLAN 16.1: the log is the run output itself — the cell (log_level) + the driver log (always DEBUG).
# No log file is written.
_logger.configure_logging(run_id=cfg.run_id, stage="EXPORT",
                          level=dbutils.widgets.get("log_level") or "INFO")

_workers = int((dbutils.widgets.get("content_fetch_workers") or "8") or 8)
with _logger.live_run("EXPORT"):
    result = ExportRunner(client, cfg, aw, dbutils=dbutils,
                          content_fetch_workers=_workers,
                          force_full_export=_force_full).run()

_say("=== Export complete ===")
_say(f"  total            {result['total']:>6}")
for k in ("success", "failure", "skipped_oversize", "manual", "dab", "skip"):
    _say(f"  {k:<16} {result.get(k, 0):>6}")
# Export status says what we CAPTURED; import action says what the target side will DO with it.
# They're different questions — a "Skipped (DAB)" unit still lands on target, via the customer's
# bundle redeploy — so print both. Same two columns as every sheet in export_status.xlsx.
_say("=== Import actions (what the TARGET side will do) ===")
for _act, _n in sorted((result.get("action_counts") or {}).items(), key=lambda kv: -kv[1]):
    _say(f"  {_act or '(none)':<20} {_n:>6}")
_say(f"Bundle: {result['output_path']}")
_say("  export/ + misc/export_index.json + export/acls.json + reports/export_status.xlsx + "
     "misc/manifest.json")

# Verify the manifest we just wrote checksums cleanly (handoff-integrity self-check).
_verify = aw.verify_manifest()
_say(f"Manifest self-check: {'OK' if _verify['ok'] else 'PROBLEM'}")
if not _verify["ok"]:
    _logger.get_logger("notebook").error(f"  missing: {_verify['missing'][:10]}")
    _logger.get_logger("notebook").error(f"  mismatched: {_verify['mismatched'][:10]}")
_say(_logger.FULL_LOG_HINT)

# PLAN 16.3 §1: the run's folder again at the very END of the output, so the operator does not have
# to scroll back to the header for it.
_say(f"Run id : {cfg.run_id}")
_say(f"Folder : {cfg.output_path.rstrip('/')}/   (reports/ = the xlsx, misc/ = the JSON + logs)")
