import io
import os
import zipfile

import pytest

from harness_api.adapters import Registry
from harness_api.common import Fault
from harness_api.config import load_config
from harness_api.services.files import local, safe, unpack
from harness_api.storage import Store


@pytest.mark.parametrize(
    "name",
    [
        "../file",
        "//host",
        "/tmp",
        "dir/../",
        "a:b",
        "C:/root",
        "\\\\unc",
        "file.",
        "nul.txt",
        "dir/.agents/hook.json",
        "x\x00",
        "a/.git/config",
    ],
)
def test_paths(name):
    with pytest.raises(Fault):
        safe(name)


def test_archive_and_link(env):
    c, svc, auth, t = env
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        z.writestr("A", "a")
        z.writestr("a", "b")
    with pytest.raises(Fault):
        unpack(stream.getvalue(), svc.cfg.limits)
    if os.name == "posix":
        root = svc.db.root
        (root / "link").symlink_to(root.parent, target_is_directory=True)
        with pytest.raises(Fault):
            local(root, "link/data")


def test_revocation(env):
    c, svc, auth, t = env
    cid = c.post("/v1/conversations", json={}).json()["id"]
    kid = auth[0]["Authorization"].split("_")[1].split(".")[0]
    svc.db.sql("UPDATE keys SET revoked=? WHERE id=?", t.now(), kid)
    assert c.get("/v1/models").status_code == 401
    assert c.get("/v1/conversations/" + cid, headers=auth[1]).status_code == 200
    svc.cfg.verifier_secret.unlink()
    assert c.get("/v1/models", headers=auth[1]).status_code == 503


def test_fail_closed(env):
    c, svc, auth, t = env
    with pytest.raises(RuntimeError):
        Store(svc.cfg, t, supervisor=True)
    cfg = load_config("config/harness.example.yaml")
    assert len(Registry(cfg).errors) == 4
    assert c.post("/v1/responses", content='{"input":"hello","input":"bye"}').status_code == 400
    assert c.post("/v1/responses", json={"input": auth[0]["Authorization"]}).status_code == 400
    assert not svc.router.registry.commands


def test_import_export_files(env):
    c, svc, auth, t = env

    def create():
        return c.post("/v1/conversations", json={}).json()["id"]

    a, b = create(), create()

    def attach(cid, data):
        file = c.post("/v1/files", files={"file": ("x.py", data)}, data={"purpose": "user_data"}).json()
        r = c.post("/v1/harness/conversations/" + cid + "/attachments", json={"file_id": file["id"]})
        assert r.status_code == 200, r.text
        return r.json()["data"][0]["id"]

    fid = attach(a, b"original")
    other = attach(b, b"two")
    assert (
        c.put(
            f"/v1/harness/conversations/{a}/files/{other}", content=b"new", headers={"If-Match": "1"}
        ).status_code
        == 404
    )
    path = f"/v1/harness/conversations/{a}/files/{fid}"
    assert c.put(path, content=b"new", headers={"If-Match": "1"}).status_code == 200
    assert c.put(path, content=b"bad", headers={"If-Match": "1"}).status_code == 409
    raw = c.post(f"/v1/harness/conversations/{a}/export").content
    imported = c.post("/v1/harness/conversations/import", content=raw)
    assert imported.status_code == 200, imported.text
    assert (svc.db.workspace(imported.json()["id"]) / "uploads/x.py").read_bytes() == b"new"
    assert (svc.db.workspace(b) / "uploads/x.py").read_bytes() == b"two"
    revision = c.get("/v1/conversations/" + a).headers["etag"]
    assert c.delete("/v1/conversations/" + a, headers={"If-Match": revision}).status_code == 200
    assert c.get("/v1/files/" + fid).status_code == 404
