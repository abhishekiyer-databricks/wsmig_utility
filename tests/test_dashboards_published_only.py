"""`dashboards_published_only` — migrate only AI/BI dashboards CONFIRMED published on source.

Export-side (bundle scope, like the migrate_* toggles). With the option ON:
  • `draft` AND `unknown` (publish state unreadable) dashboards become `skip` units with a reason —
    kept in the index (so a dashboard migrated earlier is never reported "deleted in source"), with
    no payload and `import_action=none`, and their ACLs are left out of acls.json;
  • published dashboards, their publish/schedule units and DAB-owned dashboards are untouched;
  • the `.lvdash.json` workspace twin of an excluded dashboard stays `covered` (not "manual, review").
OFF (the default) must be byte-identical to `main`.
"""
from __future__ import annotations

import json
import os
import tempfile

from src.config.config_manager import Config
from src.exporters import bundle_paths as BP
from src.exporters.artifact_writer import ArtifactWriter
from src.exporters.export_runner import ExportRunner
from src.importers.base_importer import BaseImporter
from src.importers.import_runner import ImportRunner
from src.utils.job_templates import declared_param_keys, load_template, render_template

_JOBS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "jobs")
_ACL = [{"user_name": "alice@corp.com",
         "all_permissions": [{"permission_level": "CAN_EDIT", "inherited": False}]}]


def _dash(did, name, state, *, dab=False):
    published = ({"embed_credentials": True, "warehouse_id": "w1",
                  "revision_create_time": "2026-11-01T00:00:00Z"} if state == "published" else {})
    rec = {"dashboard_id": did, "display_name": name, "warehouse_id": "w1",
           "parent_path": "/Shared/dash", "path": f"/Shared/dash/{name}.lvdash.json",
           "update_time": "2026-11-01T00:00:00Z", "deployed_by_dab": dab, "dab_scope": "",
           "serialized_dashboard": "{\"pages\": []}", "published": published,
           "schedules": [], "acl": _ACL}
    if state is not None:          # None = an inventory record with no publish_state at all
        rec["publish_state"] = state
    return rec


def _inventory():
    dashes = [_dash("d-pub", "Published", "published"),
              _dash("d-draft", "Draft", "draft"),
              _dash("d-unk", "Unknown", "unknown"),
              _dash("d-nostate", "NoState", None),
              _dash("d-dab", "DabDraft", "draft", dab=True)]
    twins = [{"object_type": "DASHBOARD", "path": d["path"], "object_id": f"o-{d['dashboard_id']}",
              "resource_id": d["dashboard_id"]} for d in dashes if not d["deployed_by_dab"]]
    return {"objects_by_type": {"lakeview_dashboard": dashes, "workspace_object": twins}}


def _export(published_only):
    tmp = tempfile.mkdtemp()
    cfg = Config.from_dict({"role": "source", "source_workspace_id": "111", "run_id": "R1",
                            "staging_location": tmp,
                            "dashboards_published_only": published_only})
    aw = ArtifactWriter(cfg)
    aw.ensure_output_path()
    aw.write_json(BP.INVENTORY_JSON, _inventory())
    ExportRunner(None, cfg, aw).run()
    read = lambda rel: json.load(open(os.path.join(aw.root, rel)))  # noqa: E731
    units = {(u["asset_type"], u["natural_key"]): u for u in read(BP.EXPORT_INDEX_JSON)["units"]}
    lakeview = os.path.join(aw.root, "export/dashboards/lakeview.json")
    payload_keys = ({u["natural_key"] for u in json.load(open(lakeview))["units"]}
                    if os.path.isfile(lakeview) else set())
    return cfg, aw, units, read(BP.EXPORT_ACLS_JSON), payload_keys


def _dash_unit(units, name):
    return units[("lakeview_dashboard", f"/Shared/dash/{name}")]


# ── config ────────────────────────────────────────────────────────────────
class _W:
    def __init__(self, vals):
        self.vals = vals

    def get(self, name):
        if name not in self.vals:
            raise ValueError(name)
        return self.vals[name]


class _DBU:
    def __init__(self, vals):
        self.widgets = _W(vals)


def test_widget_defaults_false_and_parses_true():
    base = {"connectivity_mode": "airgap", "source_workspace_id": "1",
            "staging_location": "/Volumes/c/s/v"}
    assert Config.from_dbutils(_DBU(base), None, stage="export").dashboards_published_only is False
    on = Config.from_dbutils(_DBU({**base, "dashboards_published_only": "true"}), None,
                             stage="export")
    assert on.dashboards_published_only is True
    assert Config.from_dict({}).dashboards_published_only is False


# ── export ON ─────────────────────────────────────────────────────────────
def test_on_skips_draft_and_unknown_keeps_published():
    _cfg, _aw, units, _acls, payload_keys = _export(True)
    assert _dash_unit(units, "Published")["export_status"] == "success"
    assert _dash_unit(units, "Published")["import_action"] != "none"
    for name, why in (("Draft", "is a draft"), ("Unknown", "could not be read"),
                      ("NoState", "could not be read")):
        u = _dash_unit(units, name)
        assert u["export_status"] == "skip", name
        assert u["import_action"] == "none", name
        assert "dashboards_published_only=true" in u["note"] and why in u["note"], u["note"]
    # Only the published one carries a create payload.
    assert payload_keys == {"/Shared/dash/Published"}
    # Its publish unit is still exported.
    assert units[("lakeview_dashboard_publish", "/Shared/dash/Published#published")][
        "export_status"] == "success"


def test_on_leaves_dab_dashboards_untouched():
    _cfg, _aw, units, _acls, _p = _export(True)
    u = _dash_unit(units, "DabDraft")
    assert u["migration_mode"] == "dab" and u["export_status"] != "skip"


def test_on_drops_acls_of_excluded_dashboards_only():
    _cfg, _aw, units, acls, _p = _export(True)
    dash_acl_ids = {e["source_id"] for e in acls if e["asset_type"] == "lakeview_dashboard"}
    assert dash_acl_ids == {"d-pub", "d-dab"}
    assert _dash_unit(units, "Draft")["acl_grants"] == 0


def test_on_twin_files_stay_covered():
    _cfg, _aw, units, _acls, _p = _export(True)
    twins = [u for (at, _nk), u in units.items() if at == "lakeview_dashboard_file"]
    assert twins and all(u["export_status"] == "covered" for u in twins)


def test_on_fingerprint_unchanged_vs_off():
    """Excluding a dashboard must not move its fingerprint (turning the option back off later must
    not mass-UPDATE everything)."""
    _c, _a, on, _x, _p = _export(True)
    _c, _a, off, _x, _p = _export(False)
    for k in on:
        assert on[k]["fingerprint"] == off[k]["fingerprint"], k


# ── export OFF = main ─────────────────────────────────────────────────────
def test_off_migrates_every_dashboard_like_main():
    _cfg, _aw, units, acls, payload_keys = _export(False)
    for name in ("Published", "Draft", "Unknown", "NoState"):
        assert _dash_unit(units, name)["export_status"] == "success", name
    assert payload_keys == {f"/Shared/dash/{n}" for n in ("Published", "Draft", "Unknown",
                                                           "NoState")}
    assert {e["source_id"] for e in acls if e["asset_type"] == "lakeview_dashboard"} == {
        "d-pub", "d-draft", "d-unk", "d-nostate", "d-dab"}
    assert not any("dashboards_published_only" in (u.get("note") or "") for u in units.values())


# ── import side ───────────────────────────────────────────────────────────
class _FakeState:
    enabled = True

    def __init__(self, keys):
        self.keys = keys
        self.marked = {}

    def mark_missing_in_source(self, at, present):
        gone = [k for (a, k) in self.keys if a == at and k not in present]
        if gone:
            self.marked[at] = gone
        return gone

    def flush(self):
        pass


class _Probe(BaseImporter):
    def load(self):
        return []

    def create_one(self, unit):
        return {}


def test_import_skips_excluded_and_never_flags_previously_migrated_as_deleted():
    cfg, aw, _units, _acls, _p = _export(True)
    runner = ImportRunner.__new__(ImportRunner)
    runner.aw, runner.config, runner.context = aw, cfg, {}
    ubt = runner._units_from_bundle()

    # The dashboards importer never sees the excluded drafts.
    imp = object.__new__(_Probe)
    imp.units_by_type = ubt
    assert sorted(u["natural_key"] for u in imp.units_for("lakeview_dashboard")) == [
        "/Shared/dash/DabDraft", "/Shared/dash/Published"]

    # A draft migrated by an EARLIER run (state row) is not reported deleted-in-source.
    runner.state = _FakeState({("lakeview_dashboard", "/Shared/dash/Draft"),
                               ("lakeview_dashboard", "/Shared/dash/Published")})
    runner._report_deleted_in_source(ubt, ["dashboards"])
    assert "lakeview_dashboard" not in runner.state.marked


# ── job templates ─────────────────────────────────────────────────────────
def test_every_export_template_declares_the_param_defaulting_false():
    for name in ("export", "airgap_source", "direct_end_to_end_dry_run", "direct_end_to_end_live"):
        tpl = load_template(os.path.join(_JOBS, f"{name}.job.json"))
        assert "dashboards_published_only" in declared_param_keys(tpl), name
        rendered = render_template(tpl, tokens={"REPO_PATH": "/Repos/x", "RUN_AS_SP": "sp"},
                                   params={"dashboards_published_only": "true"})
        vals = [t["notebook_task"]["base_parameters"]["dashboards_published_only"]
                for t in rendered["tasks"]
                if "dashboards_published_only" in t["notebook_task"].get("base_parameters", {})]
        # A pinned template default ("false") is respected; the customer flips it on the job.
        assert vals == ["false"], (name, vals)


# ── import report rows (report-only; option A) ────────────────────────────
def _dash_importer(ubt, retry_keys=None):
    from src.importers.base_importer import ImportResult
    from src.importers.dashboards_importer import DashboardsImporter
    imp = object.__new__(DashboardsImporter)
    imp.units_by_type, imp.retry_keys = ubt, retry_keys
    imp.component, imp.result = "dashboards", ImportResult("dashboards")
    return imp


def test_import_report_gets_a_skipped_row_per_excluded_dashboard():
    from src.reports.import_report import _status_label
    cfg, aw, _u, _a, _p = _export(True)
    runner = ImportRunner.__new__(ImportRunner)
    runner.aw, runner.config, runner.context = aw, cfg, {}
    imp = _dash_importer(runner._units_from_bundle())
    imp._report_not_published()
    rows = {r["natural_key"]: r for r in imp.result.units}
    assert set(rows) == {"/Shared/dash/Draft", "/Shared/dash/Unknown", "/Shared/dash/NoState"}
    r = rows["/Shared/dash/Draft"]
    assert r["import_status"] == "skipped" and r["skip_reason"] == "not_published"
    assert r["source_id"] == "d-draft" and r["target_id"] == "" and r["dry_run"] is False
    assert "is a draft" in r["note"] and "nothing was created or changed on target" in r["note"]
    assert "could not be read" in rows["/Shared/dash/Unknown"]["note"]
    assert _status_label(r)[0] == "Skipped — not published"
    assert imp.result.skipped == 3 and imp.result.failed == 0


def test_import_report_rows_need_no_state_and_skip_retry_runs():
    cfg, aw, _u, _a, _p = _export(True)
    runner = ImportRunner.__new__(ImportRunner)
    runner.aw, runner.config, runner.context = aw, cfg, {}
    ubt = runner._units_from_bundle()
    imp = _dash_importer(ubt, retry_keys=set())          # a retry_mode run
    imp._report_not_published()
    assert imp.result.units == []
    # no `state` attribute was ever needed (report-only: nothing recorded in the state table)
    assert not hasattr(imp, "state") or imp.__dict__.get("state") is None


def test_import_report_no_rows_when_option_off():
    cfg, aw, _u, _a, _p = _export(False)
    runner = ImportRunner.__new__(ImportRunner)
    runner.aw, runner.config, runner.context = aw, cfg, {}
    imp = _dash_importer(runner._units_from_bundle())
    imp._report_not_published()
    assert imp.result.units == []


def test_run_appends_the_rows_after_the_phase(monkeypatch):
    from src.importers.base_importer import BaseImporter as _B
    from src.importers.base_importer import ImportResult
    calls = []
    monkeypatch.setattr(_B, "run", lambda self: calls.append("phase") or self.result)
    cfg, aw, _u, _a, _p = _export(True)
    runner = ImportRunner.__new__(ImportRunner)
    runner.aw, runner.config, runner.context = aw, cfg, {}
    imp = _dash_importer(runner._units_from_bundle())
    res = imp.run()
    assert calls == ["phase"] and isinstance(res, ImportResult) and res.skipped == 3


def test_export_marks_excluded_units_with_skip_reason():
    _cfg, _aw, units, _acls, _p = _export(True)
    assert _dash_unit(units, "Draft")["skip_reason"] == "not_published"
    assert "skip_reason" not in _dash_unit(units, "Published")
    _cfg, _aw, units, _acls, _p = _export(False)
    assert all("skip_reason" not in u for u in units.values()
               if u["asset_type"] == "lakeview_dashboard")
