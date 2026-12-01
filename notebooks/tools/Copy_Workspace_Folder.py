# Databricks notebook source
# MAGIC %md
# MAGIC # Copy ONE workspace folder: SOURCE → TARGET (notebooks + files, recursively)
# MAGIC
# MAGIC Run this notebook **in the TARGET workspace**, as a **target workspace admin** (or an identity that can write
# MAGIC `target_path`). It reads the **source** workspace with a source workspace-admin service principal (OAuth M2M).
# MAGIC
# MAGIC **What it does**, one object at a time (same API calls as the migration utility):
# MAGIC 1. Walks `source_path` recursively (`workspace/list`), depth-first, in name order.
# MAGIC 2. Every sub-folder is recreated under `target_path` (`workspace/mkdirs`), empty folders included.
# MAGIC 3. **Notebooks** are exported as `SOURCE` and imported with their language, so they land as notebooks
# MAGIC    (code only, cell outputs are not copied).
# MAGIC 4. **Files** are copied byte for byte (`format=AUTO`); a file over 10 MB uses the streaming
# MAGIC    `workspace-files/import-file` route.
# MAGIC 5. The **contents** of `source_path` land directly in `target_path`
# MAGIC    (`/Users/a@x.com/proj/nb` → `<target_path>/nb`). `target_path` is created if missing (for a
# MAGIC    `/Users/<user>` path this also creates that user's home folder, if the user is in this workspace).
# MAGIC
# MAGIC **Existing objects on the target** are overwritten when `overwrite=true` (default); with `overwrite=false`
# MAGIC they are left alone (`SKIPPED (exists)`). Nothing on the target is ever deleted.
# MAGIC
# MAGIC **Not copied** (shown as `SKIPPED`): Git folders, dashboards, MLflow experiments, libraries and any other
# MAGIC object type, the trash, and Databricks-internal folders (`.db_internal`, `.ide`, `.databricks`).
# MAGIC **Permissions are not copied**: everything created belongs to whoever runs this notebook.
# MAGIC
# MAGIC Every object gets one output line (`COPIED` / `WOULD_COPY` / `SKIPPED` / `FAILED`). A failure shows the HTTP
# MAGIC status and the server's own message, and the copy carries on. The run **fails at the end** if anything failed.
# MAGIC
# MAGIC **Test first** with `dry_run=true` (default): it lists exactly what would be copied, with no writes.

# COMMAND ----------

dbutils.widgets.text("source_workspace_url", "", "1. Source workspace URL (https://adb-....azuredatabricks.net)")
dbutils.widgets.text("source_sp_client_id", "", "2. Source SP client id (application id)")
dbutils.widgets.text("source_sp_secret_scope", "", "3a. Secret scope holding the SP secret (preferred)")
dbutils.widgets.text("source_sp_secret_key", "", "3b. Secret key in that scope")
dbutils.widgets.text("spn_secret_value", "", "3c. OR the SP secret itself (fallback)")
dbutils.widgets.text("source_path", "", "4. Source folder (e.g. /Users/someone@x.com/project)")
dbutils.widgets.text("target_path", "", "5. Target folder to rebuild it in (e.g. /Users/someone@x.com/project)")
dbutils.widgets.dropdown("overwrite", "true", ["true", "false"], "6. Overwrite objects that already exist")
dbutils.widgets.dropdown("dry_run", "true", ["true", "false"], "7. Dry run (no writes)")

# COMMAND ----------

import base64
import json
import time
import urllib.parse

import requests

HTTP_TIMEOUT = 120
UPLOAD_TIMEOUT = 600
MAX_ATTEMPTS = 5                          # for 429 / 5xx / connection errors only
BASE64_IMPORT_CAP = 10 * 1024 * 1024      # workspace/import body limit; bigger FILES stream instead
INTERNAL_SEGMENTS = ("/.db_internal", "/.ide", "/.databricks")   # Databricks-owned, never copied
DIRECTORY, NOTEBOOK, FILE = "DIRECTORY", "NOTEBOOK", "FILE"


class ApiError(Exception):
    """An API call that did not succeed. Always carries the HTTP status and the server's own message."""

    def __init__(self, side, method, path, status, body):
        self.status = status
        self.code = ""
        message = body
        try:
            parsed = json.loads(body)
            message = parsed.get("message") or parsed.get("detail") or parsed.get("error_description") or body
            self.code = parsed.get("error_code") or parsed.get("error") or ""
            if self.code:
                message = f"{self.code}: {message}"
        except Exception:
            pass
        super().__init__(f"[{side}] {method} {path} → HTTP {status}: {str(message)[:500]}")


class Api:
    """Minimal REST client for ONE workspace. `token_fn()` returns a currently valid bearer token."""

    def __init__(self, side, host, token_fn):
        self.side = side
        self.host = host.rstrip("/")
        self.token_fn = token_fn
        self.session = requests.Session()

    def _send(self, method, path, *, params=None, data=None, content_type="application/json",
              raw=False, timeout=HTTP_TIMEOUT):
        last_error = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self.session.request(
                    method, self.host + path, params=params, data=data, timeout=timeout,
                    headers={"Authorization": f"Bearer {self.token_fn()}", "Content-Type": content_type})
            except requests.RequestException as exc:
                last_error = ApiError(self.side, method, path, "no response", repr(exc))
                time.sleep(min(2 ** attempt, 30))
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = ApiError(self.side, method, path, resp.status_code, resp.text)
                time.sleep(int(resp.headers.get("Retry-After") or 0) or min(2 ** attempt, 30))
                continue
            if resp.status_code >= 400:
                raise ApiError(self.side, method, path, resp.status_code, resp.text)
            if raw:
                return resp.content
            return resp.json() if resp.text.strip() else {}
        raise last_error

    def call(self, method, path, params=None, body=None):
        return self._send(method, path, params=params,
                          data=json.dumps(body) if body is not None else None)

    # ---- read side -------------------------------------------------------------------------------
    def get_status(self, path):
        return self.call("GET", "/api/2.0/workspace/get-status", params={"path": path})

    def list_dir(self, path):
        return self.call("GET", "/api/2.0/workspace/list", params={"path": path}).get("objects") or []

    def export(self, path, notebook):
        """Raw bytes of a notebook (SOURCE = code only) or a workspace file (verbatim)."""
        params = {"path": path, "direct_download": "true"}
        if notebook:
            params["format"] = "SOURCE"
        return self._send("GET", "/api/2.0/workspace/export", params=params, raw=True)

    # ---- write side ------------------------------------------------------------------------------
    def mkdirs(self, path):
        self.call("POST", "/api/2.0/workspace/mkdirs", body={"path": path})

    def import_notebook(self, path, data, language, overwrite):
        self.call("POST", "/api/2.0/workspace/import", body={
            "path": path, "format": "SOURCE", "language": language, "object_type": NOTEBOOK,
            "content": base64.b64encode(data).decode("ascii"), "overwrite": bool(overwrite)})

    def import_file(self, path, data, overwrite):
        if len(data) > BASE64_IMPORT_CAP:
            # workspace/import caps its base64 body at 10 MB; this route streams the raw bytes.
            self._send("POST", "/api/2.0/workspace-files/import-file/" + urllib.parse.quote(path.lstrip("/")),
                       params={"overwrite": "true" if overwrite else "false"}, data=data,
                       content_type="application/octet-stream", timeout=UPLOAD_TIMEOUT)
        else:
            self.call("POST", "/api/2.0/workspace/import", body={
                "path": path, "format": "AUTO", "content": base64.b64encode(data).decode("ascii"),
                "overwrite": bool(overwrite)})

    def exists(self, path):
        try:
            self.get_status(path)
            return True
        except ApiError as exc:
            if exc.status == 404:
                return False
            raise


def oauth_m2m_token_fn(host, client_id, client_secret):
    """Token function for a service principal (OAuth client-credentials), refreshed before expiry."""
    state = {"token": None, "expires_at": 0}

    def token():
        if state["token"] and time.time() < state["expires_at"] - 300:
            return state["token"]
        resp = requests.post(f"{host.rstrip('/')}/oidc/v1/token",
                             auth=(client_id, client_secret),
                             data={"grant_type": "client_credentials", "scope": "all-apis"},
                             timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            err = ApiError("source", "POST", "/oidc/v1/token", resp.status_code, resp.text)
            if resp.status_code in (400, 401):
                err.args = (str(err) + " | Check source_sp_client_id is the SP's application id and the "
                            "secret is a current OAuth secret of THAT SP.",)
            raise err
        payload = resp.json()
        state["token"] = payload["access_token"]
        state["expires_at"] = time.time() + int(payload.get("expires_in") or 3600)
        return state["token"]

    return token


def log(msg):
    print(msg, flush=True)


def fmt_size(n):
    return f"{n} B" if n < 1024 else f"{n / 1024:.1f} KB" if n < 1024 ** 2 else f"{n / 1024 ** 2:.1f} MB"


def norm_path(p):
    p = (p or "").strip()
    return "/" + p.strip("/") if p.strip("/") else ""


def map_path(src, source_root, target_root):
    """Source path → target path: the CONTENTS of source_root land directly in target_root."""
    return target_root + src[len(source_root):]


def skip_reason(obj):
    """Why a listed object is not copied, or None to copy it."""
    path = obj.get("path") or ""
    otype = obj.get("object_type") or ""
    if any(seg + "/" in path.rstrip("/") + "/" for seg in INTERNAL_SEGMENTS):
        return "Databricks-internal folder"
    if path.startswith("/Users/") and "/Trash" in path:
        return "trash"
    if otype == "REPO" or (obj.get("directory_info") or {}).get("is_git_folder"):
        return "Git folder (not copied)"
    if otype not in (DIRECTORY, NOTEBOOK, FILE):
        return f"object type {otype or 'unknown'} is not copied"
    return None


def home_hint(path, exc):
    """Extra explanation for the classic 'target home folder cannot be created' error."""
    parts = [p for p in path.split("/") if p]
    if getattr(exc, "code", "") == "DIRECTORY_PROTECTED" and len(parts) >= 2 and parts[0] == "Users":
        return (f" | /Users/{parts[1]} can only be created for a user / service principal that exists in THIS "
                f"workspace. Add '{parts[1]}' to the target workspace first, or choose another target_path.")
    return ""


def copy_folder(source, target, source_root, target_root, overwrite=True, dry_run=True):
    """Copy every notebook / file / sub-folder under source_root into target_root, one by one.

    Returns the result rows: {"status", "type", "source", "target", "size", "detail"}."""
    rows = []

    def record(status, otype, src, tgt, size=None, detail=""):
        rows.append({"status": status, "type": otype, "source": src, "target": tgt, "size": size,
                     "detail": detail})
        line = f"{status:<11} {otype:<9} {src}  →  {tgt}"
        if size is not None:
            line += f"  ({fmt_size(size)})"
        if detail:
            line += f"  | {detail}"
        log(line)

    # The target root itself: created if missing (mkdirs is a no-op on an existing folder).
    if dry_run:
        record("WOULD_COPY", DIRECTORY, source_root, target_root, detail="target root folder (mkdirs)")
    else:
        try:
            target.mkdirs(target_root)
            record("COPIED", DIRECTORY, source_root, target_root, detail="target root folder")
        except ApiError as exc:
            record("FAILED", DIRECTORY, source_root, target_root, detail=str(exc) + home_hint(target_root, exc))
            return rows     # nothing can be written below a root that does not exist

    pending = [source_root]
    while pending:
        folder = pending.pop()
        try:
            listed = sorted(source.list_dir(folder), key=lambda o: o.get("path") or "")
        except ApiError as exc:
            record("FAILED", DIRECTORY, folder, map_path(folder, source_root, target_root),
                   detail=f"cannot list this folder, its contents are NOT copied: {exc}")
            continue
        sub_folders = []
        for obj in listed:
            src = obj.get("path") or ""
            otype = obj.get("object_type") or "UNKNOWN"
            tgt = map_path(src, source_root, target_root)
            reason = skip_reason(obj)
            if reason:
                record("SKIPPED", otype, src, tgt, detail=reason)
                continue
            if otype == DIRECTORY:
                if dry_run:
                    record("WOULD_COPY", DIRECTORY, src, tgt)
                    sub_folders.append(src)
                    continue
                try:
                    target.mkdirs(tgt)
                    record("COPIED", DIRECTORY, src, tgt)
                    sub_folders.append(src)
                except ApiError as exc:
                    record("FAILED", DIRECTORY, src, tgt,
                           detail=f"folder not created, its contents are NOT copied: {exc}")
                continue
            copy_object(source, target, obj, tgt, overwrite, dry_run, record)
        pending.extend(reversed(sub_folders))     # depth-first, in name order
    return rows


def copy_object(source, target, obj, tgt, overwrite, dry_run, record):
    src = obj["path"]
    otype = obj["object_type"]
    is_nb = otype == NOTEBOOK
    language = (obj.get("language") or "PYTHON").upper() if is_nb else ""
    label = f"{language.lower()} notebook" if is_nb else "file"
    try:
        if not overwrite and target.exists(tgt):
            record("SKIPPED", otype, src, tgt, detail="already exists on target (overwrite=false)")
            return
        if dry_run:
            record("WOULD_COPY", otype, src, tgt, size=obj.get("size"), detail=label)
            return
        data = source.export(src, notebook=is_nb)
    except ApiError as exc:
        record("FAILED", otype, src, tgt, detail=f"read failed: {exc}")
        return
    try:
        if is_nb:
            target.import_notebook(tgt, data, language, overwrite)
        else:
            target.import_file(tgt, data, overwrite)
    except ApiError as exc:
        record("FAILED", otype, src, tgt, size=len(data), detail=f"write failed: {exc}")
        return
    record("COPIED", otype, src, tgt, size=len(data), detail=label)


def summarize(rows, dry_run):
    counts = {}
    for r in rows:
        counts[(r["status"], r["type"])] = counts.get((r["status"], r["type"]), 0) + 1
    copied_bytes = sum(r["size"] or 0 for r in rows if r["status"] == "COPIED")
    log("-" * 110)
    log(("DRY RUN " if dry_run else "") + "SUMMARY: "
        + (", ".join(f"{s} {t}={n}" for (s, t), n in sorted(counts.items())) or "nothing found")
        + ("" if dry_run else f" | {fmt_size(copied_bytes)} copied"))
    failed = [r for r in rows if r["status"] == "FAILED"]
    if failed:
        log(f"\nFAILED ({len(failed)}):")
        for r in failed:
            log(f"  - {r['type']} {r['source']}: {r['detail']}")
    return counts, failed

# COMMAND ----------

# MAGIC %md ## Connect + pre-checks

# COMMAND ----------

def _w(name):
    return dbutils.widgets.get(name).strip()

source_url = _w("source_workspace_url").rstrip("/")
client_id = _w("source_sp_client_id")
scope, key, secret_value = _w("source_sp_secret_scope"), _w("source_sp_secret_key"), _w("spn_secret_value")
source_root = norm_path(_w("source_path"))
target_root = norm_path(_w("target_path"))
overwrite = _w("overwrite").lower() != "false"
dry_run = _w("dry_run").lower() != "false"

if not source_url.startswith("https://"):
    raise ValueError("source_workspace_url must start with https://")
if not client_id:
    raise ValueError("source_sp_client_id is required")
if not source_root or not target_root:
    raise ValueError("source_path and target_path are both required (absolute workspace paths, not '/')")
if scope and key:
    client_secret, secret_from = dbutils.secrets.get(scope, key).strip(), f"secret scope '{scope}' / key '{key}'"
elif secret_value:
    client_secret, secret_from = secret_value, "the spn_secret_value widget"
else:
    raise ValueError("Provide the SP secret: source_sp_secret_scope + source_sp_secret_key, or spn_secret_value")

_ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
target_url = _ctx.apiUrl().get().rstrip("/")
_target_token = _ctx.apiToken().get()

source = Api("source", source_url, oauth_m2m_token_fn(source_url, client_id, client_secret))
target = Api("target", target_url, lambda: _target_token)

try:
    _target_name = "https://" + spark.conf.get("spark.databricks.workspaceUrl")
except Exception:
    _target_name = target_url
print(f"Source : {source_url}  (SP {client_id}, secret from {secret_from})")
print(f"Target : {_target_name}  (this workspace)")
if source_url in (target_url, _target_name):
    raise ValueError("source_workspace_url is THIS workspace; run the notebook in the TARGET workspace")

_root = source.get_status(source_root)      # also proves the SP credential works
if _root.get("object_type") != DIRECTORY or (_root.get("directory_info") or {}).get("is_git_folder"):
    raise ValueError(f"source_path {source_root} is a {_root.get('object_type')}"
                     f"{' (Git folder)' if (_root.get('directory_info') or {}).get('is_git_folder') else ''}"
                     f", not a folder; give a workspace folder")
print(f"Copy   : {source_root}  →  {target_root}  | overwrite={overwrite} | dry_run={dry_run}")

# COMMAND ----------

# MAGIC %md ## Copy

# COMMAND ----------

_t0 = time.time()
rows = copy_folder(source, target, source_root, target_root, overwrite=overwrite, dry_run=dry_run)
counts, failed = summarize(rows, dry_run)
print(f"Elapsed: {time.time() - _t0:.0f} s")
if failed:
    raise RuntimeError(f"{len(failed)} object(s) FAILED to copy; see the FAILED list above")
