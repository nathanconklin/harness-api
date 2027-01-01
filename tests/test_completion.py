"""Completion coverage using an in-process gateway and synthetic user data."""

import base64
import io
import json
import sys
import zipfile
from types import SimpleNamespace

import pytest

from harness_api import client
from harness_api.adapters.mock import Mock
from harness_api.services.files import fixture_png
from harness_api.services.planning import questions


def archive(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return out.getvalue()


def upload(c, name, data):
    r = c.post("/v1/files", data={"purpose": "user_data"}, files={"file": (name, data)})
    assert r.is_success, r.text
    return r.json()["id"]


def test_checkpoint_corruption_stops_replacement(env):
    c, svc, _, _ = env
    cid = c.post("/v1/responses", json={"input": "hello"}).headers["x-harness-conversation-id"]
    assert c.post(f"/v1/harness/sessions/{cid}/stop").is_success
    path = svc.db.workspace(cid).parent / "state" / "checkpoint.json"
    path.write_text("{}")
    for path, body in [
        (f"/v1/harness/sessions/{cid}/start", {}),
        ("/v1/responses", dict(conversation=cid, input="again")),
    ]:
        r = c.post(path, json=body)
        assert r.status_code == 409 and r.json()["error"]["code"] == "checkpoint_invalid"
    assert len(svc.router.registry.commands) == 1


@pytest.mark.parametrize(
    "filename,body,expected",
    [
        ("work.md", b"\xef\xbb\xbfhello", "hello"),
        ("table.csv", b'first,"second,field"', "first\tsecond,field"),
        (
            "document.docx",
            archive({"word/document.xml": "<document><p><t>one</t><t>two</t></p></document>"}),
            "onetwo",
        ),
        (
            "book.xlsx",
            archive(
                {
                    "xl/sharedStrings.xml": "<s><si><t>Name</t></si></s>",
                    "xl/worksheets/sheet1.xml": '<sheet><row><c t="s"><v>0</v></c><c><v>38</v></c></row></sheet>',
                }
            ),
            "Name\t38",
        ),
        (
            "slides.pptx",
            archive({"ppt/slides/slide1.xml": "<slide><p><t>Slide title</t></p></slide>"}),
            "Slide title",
        ),
        ("v.json", b'{"n":3}', '{"n":3}'),
    ],
)
def test_document_inspection_and_explicit_attachment(env, filename, body, expected):
    c, svc, auth, _ = env
    fid = upload(c, filename, body)
    endpoint = f"/v1/harness/files/{fid}/inspect"
    assert c.post(endpoint, headers=auth[2]).status_code == 404
    assert expected in c.post(endpoint).json()["text"]
    data = {"input": "read project", "harness": {"attachments": [{"file_id": fid, "text": True}]}}
    headers = {"Idempotency-Key": "test-doc"}
    r = c.post("/v1/responses", json=data, headers=headers)
    assert r.is_success, r.text
    workspace = svc.db.workspace(r.headers["x-harness-conversation-id"])
    assert expected in (workspace / "uploads" / (filename + ".txt")).read_text()
    assert c.delete("/v1/files/" + fid).is_success
    assert c.post("/v1/responses", json=data, headers=headers).content == r.content


@pytest.mark.parametrize(
    "filename,data",
    [
        ("malformed.json", b'{"dup":1,"dup":2}'),
        ("bad.docx", archive({"word/document.xml": "<!DOCTYPE x><document/>"})),
        ("bad.docx", archive({"word/document.xml": "<x/>", "_rels/.rels": '<r TargetMode="External"/>'})),
        ("bad.xlsx", archive({"xl/vbaProject.bin": "macro"})),
        ("invalid.pdf", b"missing header"),
    ],
)
def test_invalid_documents(env, filename, data):
    c, *_ = env
    fid = upload(c, filename, data)
    assert c.post(f"/v1/harness/files/{fid}/inspect").status_code in {400, 503}


def test_portable_pending_and_tamper(env):
    c, svc, auth, _ = env
    fid = upload(c, "test.txt", b"portable")
    r = c.post(
        "/v1/responses", json={"input": "[ask] question", "harness": {"attachments": [{"file_id": fid}]}}
    )
    cid = r.headers["x-harness-conversation-id"]
    export = c.post(f"/v1/harness/conversations/{cid}/export")
    assert export.is_success
    with zipfile.ZipFile(io.BytesIO(export.content)) as z:
        files = {n: z.read(n) for n in z.namelist()}
    m = json.loads(files["manifest.json"])
    assert m["format"] == 2 and m["pending"][0]["kind"] == "question"
    assert "native" not in m and "grants" not in m and "kid" not in m["runs"][0]
    files["workspace/uploads/test.txt"] = b"different"
    url = "/v1/harness/conversations/import"
    assert c.post(url, content=archive(files)).status_code == 409
    result = c.post(url, content=export.content, headers=auth[1])
    assert result.is_success, result.text
    new = result.json()["id"]
    assert new != cid and len(svc.router.registry.commands) == 1
    interaction = c.get(f"/v1/harness/conversations/{new}/interactions").json()["data"][0]
    assert interaction["run_id"] != r.headers["x-harness-run-id"]
    answered = c.post("/v1/responses", json={"conversation": new, "input": "sqlite"}, headers=auth[1])
    assert answered.is_success, answered.text
    assert svc.db.run(interaction["run_id"])["status"] == "completed"
    assert svc.db.pending(cid)[0]["status"] == "awaiting_input"


def test_schema_contract_failure_and_success(env, monkeypatch):
    c, svc, _, _ = env

    async def turn(self, conv, run):
        yield {"type": "text", "text": run["prompt"]}

    monkeypatch.setattr(Mock, "turn", turn)
    spec = {
        "name": "reply",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"n": {"type": "integer"}},
            "required": ["n"],
            "additionalProperties": False,
        },
    }
    result = c.post(
        "/v1/chat/completions",
        json=dict(
            messages=[dict(role="user", content='{"n":3}')],
            response_format={"type": "json_schema", "json_schema": spec},
        ),
    )
    assert result.is_success, result.text
    assert result.json()["choices"][0]["message"]["content"] == '{"n":3}'
    payload = {"input": "{}", "text": {"format": {"type": "json_schema", **spec}}}
    invalid = c.post("/v1/responses", json=payload)
    assert invalid.status_code == 502 and invalid.json()["error"]["code"] == "invalid_structured_output"
    payload["text"]["format"]["schema"] = {"$ref": "https://invalid.invalid/external"}
    assert c.post("/v1/responses", json=payload).status_code == 400
    r = c.post("/v1/responses", json={"input": "one two three", "max_output_tokens": 2})
    assert (
        r.json()["status"] == "incomplete"
        and r.json()["output"][0]["content"][0]["text"].strip() == "one two"
    )
    assert r.json()["usage"] is None


def test_vision_file_and_remote_denial(env):
    c, svc, auth, _ = env
    fid = upload(c, "input.png", fixture_png())

    def send(item, headers=None):
        return c.post(
            "/v1/responses",
            json={"input": [{"role": "user", "content": [{"type": "input_image", **item}]}]},
            headers=headers,
        )

    assert send({"file_id": fid}, auth[2]).status_code == 404
    assert send({"image_url": "https://example.invalid/image"}).status_code == 400
    assert send({"image_url": "data:image/png;base64,invalid"}).status_code == 400
    r = send({"image_url": "data:image/png;base64," + base64.b64encode(fixture_png()).decode()})
    assert r.is_success, r.text
    run = svc.db.run(r.headers["x-harness-run-id"])
    assert len(run["input_images"]) == 1 and "base64" not in json.dumps(run)
    assert (svc.db.workspace(run["conversation_id"]) / run["input_images"][0]).is_file()


def test_grouped_questions_and_approval(env, monkeypatch):
    c, svc, auth, _ = env

    async def turn(self, conv, r):
        if not r.get("answer"):
            yield {
                "type": "question",
                "questions": questions(
                    [
                        dict(id="ok", text="Proceed?", type="yes_no"),
                        dict(
                            id="items",
                            text="Which?",
                            type="multiple_select",
                            options=[dict(id="a", label="A")],
                        ),
                    ]
                ),
            }
        else:
            yield {
                "type": "proposal",
                "value": {
                    "criteria": ["success"],
                    "tasks": ["implement"],
                    "checks": [["check", "result"]],
                    "check_descriptions": ["Check the result."],
                },
            }
            yield {"type": "text", "text": "My plan"}

    monkeypatch.setattr(Mock, "turn", turn)
    r = c.post("/v1/responses", json={"input": "/plan feature"})
    cid = r.headers["x-harness-conversation-id"]
    item = c.get(f"/v1/harness/conversations/{cid}/interactions").json()["data"][0]
    path = "/v1/harness/interactions/" + item["id"]
    assert c.post(path + "/ack", headers=auth[1]).is_success
    for bad in [{"ok": "yes"}, {"ok": "yes", "items": ["a", "a"]}, {"ok": "no", "items": "a"}]:
        assert c.post(path + "/answer", json={"answers": bad}).status_code == 400
    assert c.post(
        path + "/answer", headers=auth[1], json={"answers": {"ok": "yes", "items": ["a"]}}
    ).is_success
    if cid in svc.tasks:
        c.runner.run(wait(svc.tasks[cid]))
    plan = svc.db.conv(cid)["plans"][-1]
    assert not plan["approved"] and plan["checks"] == [["check", "result"]]
    assert c.post(
        "/v1/harness/plans/" + plan["id"] + "/approve",
        json={"conversation_id": cid, "revision": 1},
        headers=auth[1],
    ).is_success
    assert svc.db.conv(cid)["plans"][0]["approved_by"]
    data = c.post(f"/v1/harness/conversations/{cid}/export").content
    cid2 = c.post("/v1/harness/conversations/import", content=data).json()["id"]
    assert not svc.db.conv(cid2)["plans"][0]["approved"]
    assert svc.db.conv(cid2)["plans"][0]["check_descriptions"] == ["Check the result."]


async def wait(task):
    await task


def test_grant_revocation(env):
    c, svc, auth, _ = env
    r = c.post("/v1/responses", json={"input": "[permission]"})
    cid = r.headers["x-harness-conversation-id"]
    path = f"/v1/harness/conversations/{cid}"
    i = c.get(path + "/interactions").json()["data"][0]
    response = c.post(
        "/v1/harness/interactions/" + i["id"] + "/decision",
        json={"operation_digest": i["operation_digest"], "decision": "allow_conversation"},
    )
    assert response.is_success
    if cid in svc.tasks:
        c.runner.run(wait(svc.tasks[cid]))
    assert c.delete(path + "/grants", headers=auth[2]).status_code == 404
    assert c.delete(path + "/grants").json() == {"revoked": 1}
    assert not svc.db.conv(cid)["grants"]


def test_client_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr("harness_api.profiles.home", lambda: tmp_path)
    monkeypatch.setenv("HARNESS_API_KEY", "ambient-secret")
    monkeypatch.setenv("HARNESS_BASE_URL", "https://elsewhere.invalid/v1")
    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_password=lambda service, key: "saved" if key == "one@https://localhost/v1" else None
        ),
    )

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["harness-client", *args])
        client.main()

    invoke("profile", "one", "https://localhost/v1")
    invoke("--profile", "one", "bookmark", "work", "conv_123")
    assert "secret" not in (tmp_path / "client.json").read_text()
    assert client.Profiles().aliases("one") == {"work": "conv_123"}
    with client.client("one") as api:
        assert api.headers["authorization"] == "Bearer saved"
    with pytest.raises(SystemExit):
        invoke("profile", "bad", "http://insecure.invalid/v1")


def test_parser_package_and_result_validation(env, monkeypatch):
    import asyncio
    import subprocess

    from harness_api.services.parsing import isolated

    c, svc, _, _ = env
    svc.cfg.runtime_root.mkdir(exist_ok=True)

    async def execute(cfg, workspace, argv, readonly):
        assert not readonly and argv[1:4] == ["-I", "-B", "-c"]
        # Only synthetic inputs in this test. Exercise the packaged minimal reader without host imports.
        safe_script = argv[-1].replace("'/workspace'", repr(str(workspace)))
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, *argv[1:-1], safe_script], cwd=workspace, check=True
        )
        return dict(exit_code=result.returncode)

    monkeypatch.setattr("harness_api.services.parsing.execute", execute)
    assert c.runner.run(isolated(svc.cfg, b"x,y", "sample.csv")) == {"sample.csv.txt": b"x\ty"}
    assert c.runner.run(isolated(svc.cfg, archive({"folder/example.py": "text"}))) == {
        "folder/example.py": b"text"
    }
    from harness_api.common import Fault

    with pytest.raises(Fault):
        c.runner.run(isolated(svc.cfg, archive({"../unsafe": "test"})))
    assert not list(svc.cfg.runtime_root.iterdir())


def test_encoding_boundaries(monkeypatch):
    from harness_api.common import Fault
    from harness_api.services import contracts

    with pytest.raises(Fault, match="Qualify"):
        contracts.limit_text("hello", 1, None)
    # Synthetic byte vocabulary makes the split fall inside a non-ASCII character.
    codec = SimpleNamespace(encode_ordinary=lambda value: list(value.encode()), decode_bytes=bytes)
    monkeypatch.setattr(contracts, "tokenizer", lambda name: codec)
    assert contracts.limit_text("A🌻B", 3, "o200k_base") == ("A", True)
    assert contracts.limit_text("A🌻B", 5, "o200k_base") == ("A🌻", True)


def test_qualified_image_normalization():
    from PIL import Image

    from harness_api.config import Limits
    from harness_api.services.files import validate_image

    buf = io.BytesIO()
    Image.new("RGBA", (80, 40), (60, 100, 240, 128)).save(buf, format="PNG")
    raw, meta = validate_image(
        base64.b64encode(buf.getvalue() + b"unused data").decode(), "1024x1024", Limits()
    )
    assert b"unused data" not in raw and meta == {"source": [80, 40], "normalized": True}
    with Image.open(io.BytesIO(raw)) as image:
        assert image.size == (1024, 1024) and image.mode == "RGB"
        assert image.getpixel((0, 0)) == (255, 255, 255)


def test_pdf_extraction_and_encrypted_rejection(env):
    reader = pytest.importorskip("pypdf")
    c, *_ = env
    writer = reader.PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 10 100 Td (Readable PDF) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    for encrypted in (False, True):
        if encrypted:
            writer.encrypt("test")
        out = io.BytesIO()
        writer.write(out)
        fid = upload(c, "example.pdf", out.getvalue())
        r = c.post(f"/v1/harness/files/{fid}/inspect")
        if encrypted:
            assert r.status_code == 400
        else:
            assert r.is_success and "Readable PDF" in r.json()["text"]
