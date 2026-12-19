"""Self-contained readers used inside the disposable document sandbox."""

import csv
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

from ..common import Fault, parse, require
from .packing import unpack


def office(raw, kind, limits):
    records = unpack(raw, limits)
    require(
        not any(n.lower().endswith((".bin", ".vba", ".exe")) for n in records),
        400,
        "active_content",
        "Embedded active content is disabled.",
    )

    def xml(name):
        data = records[name]
        # Limit the reader to UTF-8 XML without any DTD or entity declarations.
        require(b"\0" not in data and not re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", data, re.I))
        return ElementTree.fromstring(data.decode("utf-8-sig"))

    for name in records:
        if name.endswith(".rels"):
            require(
                not any(node.get("TargetMode", "").lower() == "external" for node in xml(name)),
                400,
                "external_resource",
                "External relationships are disabled.",
            )

    def texts(node):
        return "".join(t.text or "" for t in node.findall(".//{*}t"))

    if kind == ".docx":
        for p in xml("word/document.xml").findall(".//{*}p"):
            yield texts(p)
        return
    pattern = r"ppt/slides/slide(\d+)\.xml" if kind == ".pptx" else r"xl/worksheets/sheet(\d+)\.xml"
    parts = sorted((int(m[1]), name) for name in records if (m := re.fullmatch(pattern, name)))
    require(0 < len(parts) <= 512)
    shared = []
    if "xl/sharedStrings.xml" in records:
        shared = [texts(x) for x in xml("xl/sharedStrings.xml")]
    for _, name in parts:
        yield name
        if kind == ".pptx":
            for node in xml(name).findall(".//{*}p"):
                yield texts(node)
        else:
            for row in xml(name).findall(".//{*}row"):
                cells = []
                for cell in row.findall("{*}c"):
                    value = cell.findtext("{*}v", "")
                    if cell.get("t") == "s":
                        require(value.isdecimal())
                        value = shared[int(value)]
                    elif cell.get("t") == "inlineStr":
                        value = texts(cell)
                    cells.append(value)
                yield "\t".join(cells)


def lines(data, suffix, limits):
    if suffix in {".docx", ".xlsx", ".pptx"}:
        yield from office(data, suffix, limits)
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise Fault(503, "pdf_unavailable", "Install the packaged PDF reader.") from None
        pdf = PdfReader(io.BytesIO(data), strict=True)
        require(not pdf.is_encrypted and len(pdf.pages) <= 256)
        for page in pdf.pages:
            yield page.extract_text()
    else:
        text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        require("\0" not in text)
        if suffix == ".json":
            stack = [(parse(text), 0)]
            count = 0
            while stack:
                node, depth = stack.pop()
                count += 1
                require(
                    depth <= 64 and count <= limits.max_entries * 10,
                    413,
                    "json_limit",
                    "JSON structure exceeds limits.",
                )
                if isinstance(node, (list, dict)):
                    stack.extend(
                        (child, depth + 1) for child in (node.values() if isinstance(node, dict) else node)
                    )
        elif suffix in {".csv", ".tsv"}:
            for row in csv.reader(
                io.StringIO(text), strict=True, delimiter="," if suffix == ".csv" else "\t"
            ):
                require(len(row) <= 2048)
                yield "\t".join(row)
            return
        yield text


def extract(data, name, limits):
    try:
        result = bytearray()
        for index, line in enumerate(lines(data, Path(name).suffix.lower(), limits)):
            require(index < limits.max_entries, 413, "record_limit", "Document record limit exceeded.")
            if result:
                result.extend(b"\n")
            result.extend(line.encode())
            require(
                len(result) <= min(limits.max_request, limits.max_upload),
                413,
                "text_limit",
                "Document text exceeds the configured limit.",
            )
        require(result.strip(), 400, "empty_document", "No readable text. OCR is unavailable.")
        return {name + ".txt": bytes(result)}
    except Fault:
        raise
    except Exception:
        raise Fault(400, "invalid_document", "Malformed or unsupported document.") from None


def worker():
    data = Path("blob").read_bytes()
    job = json.loads(Path("job").read_text())
    limits = SimpleNamespace(**job["limits"])
    try:
        parts = extract(data, job["name"], limits) if job["name"] else unpack(data, limits)
        for i, body in enumerate(parts.values()):
            Path(f"part{i}").write_bytes(body)
        result = list(parts)
    except Fault as error:
        result = {"status": error.status, "code": error.code}
    Path("result").write_text(json.dumps(result))
