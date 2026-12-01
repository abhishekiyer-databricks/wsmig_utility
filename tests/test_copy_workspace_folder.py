"""Offline tests for notebooks/tools/Copy_Workspace_Folder.py (core logic, fake workspaces)."""
import base64
import json
from pathlib import Path

import pytest

_NB = Path(__file__).resolve().parents[1] / "notebooks" / "tools" / "Copy_Workspace_Folder.py"


def _load():
    """Exec the notebook's logic cells (everything before the 'Connect' cell) without dbutils."""
    src = _NB.read_text().split("# MAGIC %md ## Connect")[0]
    src = "\n".join(l for l in src.splitlines() if not l.startswith("dbutils."))
    ns = {}
    exec(compile(src, str(_NB), "exec"), ns)
    return ns


NB = _load()
ApiError = NB["ApiError"]


class FakeWs:
    """A workspace tree {path: {"object_type", "language"?, "data"?, extra keys}}. Records every write."""

    def __init__(self, objects=None, fail_list=(), fail_export=(), fail_write=(), protected=()):
        self.objs = {"/": {"object_type": "DIRECTORY"}}
        self.objs.update(objects or {})
        self.fail_list, self.fail_export = set(fail_list), set(fail_export)
        self.fail_write, self.protected = set(fail_write), tuple(protected)
        self.writes = []

    # -- read --
    def list_dir(self, path):
        if path in self.fail_list:
            raise ApiError("source", "GET", "/api/2.0/workspace/list", 403,
                           json.dumps({"error_code": "PERMISSION_DENIED", "message": "no access"}))
        out = []
        for p, o in self.objs.items():
            if p != path and p.rsplit("/", 1)[0] == path:
                out.append({"path": p, **{k: v for k, v in o.items() if k != "data"}})
        return out

    def export(self, path, notebook):
        if path in self.fail_export:
            raise ApiError("source", "GET", "/api/2.0/workspace/export", 400,
                           json.dumps({"error_code": "MAX_NOTEBOOK_SIZE_EXCEEDED", "message": "too big"}))
        assert (self.objs[path]["object_type"] == "NOTEBOOK") == notebook
        return self.objs[path]["data"]

    def exists(self, path):
        return path in self.objs

    # -- write --
    def _check(self, path):
        if path in self.fail_write:
            raise ApiError("target", "POST", "/api/2.0/workspace/import", 400,
                           json.dumps({"error_code": "RESOURCE_ALREADY_EXISTS", "message": "a folder is there"}))
        if path.startswith(self.protected):
            raise ApiError("target", "POST", "/api/2.0/workspace/mkdirs", 400,
                           json.dumps({"error_code": "DIRECTORY_PROTECTED", "message": "protected"}))

    def mkdirs(self, path):
        self._check(path)
        self.writes.append(("mkdirs", path))
        parts = path.strip("/").split("/")
        for i in range(1, len(parts) + 1):
            self.objs.setdefault("/" + "/".join(parts[:i]), {"object_type": "DIRECTORY"})

    def import_notebook(self, path, data, language, overwrite):
        self._check(path)
        self.writes.append(("notebook", path, language, overwrite))
        self.objs[path] = {"object_type": "NOTEBOOK", "language": language, "data": data}

    def import_file(self, path, data, overwrite):
        self._check(path)
        self.writes.append(("file", path, overwrite))
        self.objs[path] = {"object_type": "FILE", "data": data}


SRC_ROOT = "/Users/a@x.com/proj"
TGT_ROOT = "/Users/b@x.com/restore"


def _source(**kw):
    return FakeWs({
        "/Users": {"object_type": "DIRECTORY"},
        "/Users/a@x.com": {"object_type": "DIRECTORY"},
        SRC_ROOT: {"object_type": "DIRECTORY"},
        f"{SRC_ROOT}/nb_py": {"object_type": "NOTEBOOK", "language": "PYTHON", "data": b"print(1)"},
        f"{SRC_ROOT}/conf.yml": {"object_type": "FILE", "data": b"a: 1", "size": 4},
        f"{SRC_ROOT}/empty": {"object_type": "DIRECTORY"},
        f"{SRC_ROOT}/sub": {"object_type": "DIRECTORY"},
        f"{SRC_ROOT}/sub/nb_sql": {"object_type": "NOTEBOOK", "language": "SQL", "data": b"SELECT 1"},
        f"{SRC_ROOT}/sub/deep": {"object_type": "DIRECTORY"},
        f"{SRC_ROOT}/sub/deep/nb_scala": {"object_type": "NOTEBOOK", "language": "SCALA", "data": b"1"},
        f"{SRC_ROOT}/sub/deep/nb_r": {"object_type": "NOTEBOOK", "language": "R", "data": b"1"},
        f"{SRC_ROOT}/repo": {"object_type": "REPO"},
        f"{SRC_ROOT}/gitdir": {"object_type": "DIRECTORY", "directory_info": {"is_git_folder": True}},
        f"{SRC_ROOT}/gitdir/inside": {"object_type": "NOTEBOOK", "language": "PYTHON", "data": b"x"},
        f"{SRC_ROOT}/dash.lvdash.json": {"object_type": "DASHBOARD"},
        f"{SRC_ROOT}/exp": {"object_type": "MLFLOW_EXPERIMENT"},
        f"{SRC_ROOT}/.db_internal": {"object_type": "DIRECTORY"},
        f"{SRC_ROOT}/.db_internal/x": {"object_type": "FILE", "data": b"x"},
    }, **kw)


def _run(source, target, **kw):
    kw.setdefault("dry_run", False)
    return NB["copy_folder"](source, target, SRC_ROOT, TGT_ROOT, **kw)


def _by(rows, status):
    return sorted(r["source"] for r in rows if r["status"] == status)


def test_full_copy_rebuilds_the_tree_with_contents_straight_into_target():
    src, tgt = _source(), FakeWs()
    rows = _run(src, tgt)
    assert tgt.objs[f"{TGT_ROOT}/nb_py"] == {"object_type": "NOTEBOOK", "language": "PYTHON", "data": b"print(1)"}
    assert tgt.objs[f"{TGT_ROOT}/sub/nb_sql"]["language"] == "SQL"
    assert tgt.objs[f"{TGT_ROOT}/sub/deep/nb_scala"]["language"] == "SCALA"
    assert tgt.objs[f"{TGT_ROOT}/sub/deep/nb_r"]["language"] == "R"
    assert tgt.objs[f"{TGT_ROOT}/conf.yml"] == {"object_type": "FILE", "data": b"a: 1"}
    assert tgt.objs[f"{TGT_ROOT}/empty"]["object_type"] == "DIRECTORY"      # empty folders recreated
    assert f"{TGT_ROOT}/proj" not in tgt.objs                                # contents, not the folder itself
    assert not _by(rows, "FAILED")
    assert len(_by(rows, "COPIED")) == 9       # root, empty, sub, deep, conf.yml + 4 notebooks


def test_unsupported_types_git_and_internal_are_skipped_and_never_descended():
    src, tgt = _source(), FakeWs()
    rows = _run(src, tgt)
    skipped = {r["source"]: r["detail"] for r in rows if r["status"] == "SKIPPED"}
    assert set(skipped) == {f"{SRC_ROOT}/{n}" for n in ("repo", "gitdir", "dash.lvdash.json", "exp", ".db_internal")}
    assert "Git folder" in skipped[f"{SRC_ROOT}/gitdir"]
    assert "DASHBOARD" in skipped[f"{SRC_ROOT}/dash.lvdash.json"]
    assert not any("gitdir" in p or ".db_internal" in p or "repo" in p for p in tgt.objs)


def test_depth_first_name_order_and_parent_before_child():
    src, tgt = _source(), FakeWs()
    _run(src, tgt)
    paths = [w[1] for w in tgt.writes]
    assert paths[0] == TGT_ROOT
    assert paths.index(f"{TGT_ROOT}/sub") < paths.index(f"{TGT_ROOT}/sub/deep") < paths.index(f"{TGT_ROOT}/sub/deep/nb_r")
    # a folder's own objects first (name order), then its sub-folders one by one
    assert paths.index(f"{TGT_ROOT}/nb_py") < paths.index(f"{TGT_ROOT}/sub/nb_sql")
    assert paths.index(f"{TGT_ROOT}/sub/nb_sql") < paths.index(f"{TGT_ROOT}/sub/deep/nb_r") < paths.index(f"{TGT_ROOT}/sub/deep/nb_scala")


def test_dry_run_writes_nothing_and_lists_everything():
    src, tgt = _source(), FakeWs()
    rows = _run(src, tgt, dry_run=True)
    assert tgt.writes == []
    would = _by(rows, "WOULD_COPY")
    assert f"{SRC_ROOT}/sub/deep/nb_r" in would and f"{SRC_ROOT}/conf.yml" in would and SRC_ROOT in would
    assert next(r for r in rows if r["source"] == f"{SRC_ROOT}/conf.yml")["size"] == 4


def test_overwrite_true_is_default_and_replaces_existing():
    src = _source()
    tgt = FakeWs({f"{TGT_ROOT}/nb_py": {"object_type": "NOTEBOOK", "language": "PYTHON", "data": b"old"}})
    NB["copy_folder"](src, tgt, SRC_ROOT, TGT_ROOT, dry_run=False)
    assert tgt.objs[f"{TGT_ROOT}/nb_py"]["data"] == b"print(1)"
    assert ("notebook", f"{TGT_ROOT}/nb_py", "PYTHON", True) in tgt.writes


def test_overwrite_false_skips_existing_and_copies_the_rest():
    src = _source()
    tgt = FakeWs({f"{TGT_ROOT}/nb_py": {"object_type": "NOTEBOOK", "language": "PYTHON", "data": b"old"}})
    rows = _run(src, tgt, overwrite=False)
    assert tgt.objs[f"{TGT_ROOT}/nb_py"]["data"] == b"old"
    r = next(r for r in rows if r["source"] == f"{SRC_ROOT}/nb_py")
    assert r["status"] == "SKIPPED" and "overwrite=false" in r["detail"]
    assert tgt.objs[f"{TGT_ROOT}/conf.yml"]["data"] == b"a: 1"


def test_failures_are_reported_with_server_message_and_the_copy_continues():
    src = _source(fail_export={f"{SRC_ROOT}/nb_py"}, fail_list={f"{SRC_ROOT}/sub/deep"})
    tgt = FakeWs(fail_write={f"{TGT_ROOT}/conf.yml"})
    rows = _run(src, tgt)
    failed = {r["source"]: r["detail"] for r in rows if r["status"] == "FAILED"}
    assert set(failed) == {f"{SRC_ROOT}/nb_py", f"{SRC_ROOT}/conf.yml", f"{SRC_ROOT}/sub/deep"}
    assert "MAX_NOTEBOOK_SIZE_EXCEEDED: too big" in failed[f"{SRC_ROOT}/nb_py"] and "read failed" in failed[f"{SRC_ROOT}/nb_py"]
    assert "RESOURCE_ALREADY_EXISTS" in failed[f"{SRC_ROOT}/conf.yml"] and "write failed" in failed[f"{SRC_ROOT}/conf.yml"]
    assert "PERMISSION_DENIED" in failed[f"{SRC_ROOT}/sub/deep"]
    assert tgt.objs[f"{TGT_ROOT}/sub/nb_sql"]["data"] == b"SELECT 1"      # the rest still copied
    _, bad = NB["summarize"](rows, False)
    assert len(bad) == 3


def test_failed_subfolder_create_skips_only_its_subtree():
    src, tgt = _source(), FakeWs(fail_write={f"{TGT_ROOT}/sub"})
    rows = _run(src, tgt)
    assert _by(rows, "FAILED") == [f"{SRC_ROOT}/sub"]
    assert not any(p.startswith(f"{TGT_ROOT}/sub") for p in tgt.objs)
    assert f"{TGT_ROOT}/nb_py" in tgt.objs


def test_protected_target_home_stops_with_a_clear_hint():
    src, tgt = _source(), FakeWs(protected=("/Users/b@x.com",))
    rows = _run(src, tgt)
    assert len(rows) == 1 and rows[0]["status"] == "FAILED"
    assert "DIRECTORY_PROTECTED" in rows[0]["detail"] and "exists in THIS workspace" in rows[0]["detail"]


def test_path_helpers():
    assert NB["norm_path"](" /Users/a/proj/ ") == "/Users/a/proj"
    assert NB["norm_path"]("/") == "" and NB["norm_path"]("") == ""
    assert NB["map_path"](f"{SRC_ROOT}/sub/x", SRC_ROOT, TGT_ROOT) == f"{TGT_ROOT}/sub/x"
    assert NB["skip_reason"]({"path": "/Users/a/Trash/x", "object_type": "NOTEBOOK"}) == "trash"
    assert NB["skip_reason"]({"path": "/Users/a/.ide/x", "object_type": "FILE"}) == "Databricks-internal folder"
    assert NB["skip_reason"]({"path": "/Users/a/x.ide", "object_type": "FILE"}) is None


# ---- the real Api class, against a fake HTTP session -----------------------------------------------

class _Resp:
    def __init__(self, status, body=b"", headers=None):
        self.status_code, self.content, self.headers = status, body, headers or {}
        self.text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body

    def json(self):
        return json.loads(self.text)


class _Session:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)


def _api(responses):
    api = NB["Api"]("target", "https://t.example", lambda: "tok")
    api.session = _Session(responses)
    return api


def test_api_small_file_goes_base64_and_big_file_streams(monkeypatch):
    api = _api([_Resp(200, b"{}"), _Resp(200, b"{}")])
    api.import_file("/Users/b/f.txt", b"hi", True)
    method, url, kw = api.session.calls[0]
    body = json.loads(kw["data"])
    assert url.endswith("/api/2.0/workspace/import") and body["format"] == "AUTO"
    assert base64.b64decode(body["content"]) == b"hi" and body["overwrite"] is True
    big = b"x" * (NB["BASE64_IMPORT_CAP"] + 1)
    api.import_file("/Users/b/my file.bin", big, False)
    method, url, kw = api.session.calls[1]
    assert url.endswith("/api/2.0/workspace-files/import-file/Users/b/my%20file.bin")
    assert kw["params"] == {"overwrite": "false"} and kw["data"] is big
    assert kw["headers"]["Content-Type"] == "application/octet-stream"


def test_api_notebook_import_and_source_export():
    api = _api([_Resp(200, b"SELECT 1"), _Resp(200, b"{}")])
    assert api.export("/Users/a/nb", notebook=True) == b"SELECT 1"
    assert api.session.calls[0][2]["params"] == {"path": "/Users/a/nb", "direct_download": "true", "format": "SOURCE"}
    api.import_notebook("/Users/b/nb", b"SELECT 1", "SQL", True)
    body = json.loads(api.session.calls[1][2]["data"])
    assert body["format"] == "SOURCE" and body["language"] == "SQL" and body["object_type"] == "NOTEBOOK"


def test_api_retries_429_then_raises_server_message_on_4xx(monkeypatch):
    monkeypatch.setattr(NB["time"], "sleep", lambda s: None)
    api = _api([_Resp(429, b""), _Resp(200, b'{"objects": [{"path": "/a"}]}')])
    assert api.list_dir("/") == [{"path": "/a"}]
    api = _api([_Resp(404, json.dumps({"error_code": "RESOURCE_DOES_NOT_EXIST", "message": "nope"}).encode())])
    assert api.exists("/missing") is False
    api = _api([_Resp(400, json.dumps({"error_code": "DIRECTORY_PROTECTED", "message": "no"}).encode())])
    with pytest.raises(ApiError) as e:
        api.mkdirs("/Users/zz")
    assert e.value.code == "DIRECTORY_PROTECTED" and "HTTP 400" in str(e.value)
