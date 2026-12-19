"""Never mount the conversation, credentials or supervisor into a live parser."""

import importlib.util
import shutil
import tempfile
from pathlib import Path

from ..common import Fault, encode, parse, require
from ..platforms.linux import execute
from .documents import extract
from .files import clean_bytes, read_file, safe, unpack


async def isolated(cfg, data, name=None):
    limits = cfg.limits
    with tempfile.TemporaryDirectory(dir=cfg.runtime_root) as directory:
        root = Path(directory)
        target = root / "harness_api"
        (target / "services").mkdir(parents=True)
        for sub in (target, target / "services"):
            (sub / "__init__.py").touch()
        for item in ("common.py", "services/packing.py", "services/documents.py"):
            shutil.copyfile(Path(__file__).parents[1] / item, target / item)
        if name and name.lower().endswith(".pdf"):
            spec = importlib.util.find_spec("pypdf")
            require(spec and spec.origin, 503, "pdf_unavailable", "Install the PDF reader.")
            shutil.copytree(
                Path(spec.origin).parent, root / "pypdf", ignore=shutil.ignore_patterns("__pycache__")
            )
        (root / "blob").write_bytes(data)
        (root / "job").write_text(encode(dict(name=name, limits=limits.model_dump())))
        script = "import sys;sys.path.insert(0,'/workspace');from harness_api.services.documents import worker;worker()"
        try:
            status = await execute(cfg, root, ["python3", "-I", "-B", "-c", script], False)
        except TimeoutError:
            raise Fault(408, "parser_timeout", "Processing took too long.") from None
        require(status["exit_code"] == 0, 400, "parser_failed", "Document processing failed.")
        names = parse(read_file(root / "result", limits.max_request))
        if isinstance(names, dict):
            code = names.get("code", "")
            raise Fault(
                413 if names.get("status") == 413 else 400,
                code
                if isinstance(code, str) and code.isidentifier() and len(code) < 50
                else "invalid_document",
                "Document rejected by isolated reader.",
            )
        require(
            isinstance(names, list)
            and 0 < len(names) <= limits.max_entries
            and (not name or names == [name + ".txt"])
        )
        size = (
            min(limits.max_request, limits.max_upload)
            if name
            else min(limits.max_expanded, limits.max_ratio * len(data))
        )
        output = {}
        seen = set()
        for i, entry in enumerate(names):
            require(safe(entry).casefold() not in seen, 409, "collision", "Duplicate output path.")
            seen.add(entry.casefold())
            body = read_file(root / f"part{i}", min(size, limits.max_upload))
            size -= len(body)
            clean_bytes(body)
            output[entry] = body
        return output


async def process(svc, data, name=None):
    async with svc.parsers:
        if svc.router.registry.simulation:
            parts = extract(data, name, svc.cfg.limits) if name else unpack(data, svc.cfg.limits)
            for body in parts.values():
                clean_bytes(body)
            return parts
        return await isolated(svc.cfg, data, name)


async def prepare(svc, who, refs):
    require(isinstance(refs, list) and len(refs) <= 64, param="attachments")
    prepared = {}
    total = 0
    for ref in refs:
        require(isinstance(ref, dict) and isinstance(ref.get("file_id"), str))
        if not (ref.get("extract") or ref.get("text")):
            continue
        who.need("files:read", "files:write")
        fid = ref["file_id"]
        require(fid not in prepared and not (ref.get("extract") and ref.get("text")))
        row = svc.files.row(who.owner, fid)
        name = Path(row["path"]).name if ref.get("text") else None
        group = await process(svc, svc.files.read(row), name)
        total += sum(map(len, group.values()))
        require(total <= svc.cfg.limits.max_expanded, 413, "attachment_limit", "Too many attachment bytes.")
        prepared[fid] = (row["sha"], group)
    if prepared:
        svc.auth.current(who.kid)
    return prepared
