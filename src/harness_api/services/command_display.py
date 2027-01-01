"""Bounded public command evidence. Render only recognized syntax and vocabulary."""

import re

from ..security import SENSITIVE

PROGRAMS = {
    "ls": "List workspace files",
    "pwd": "Show working directory",
    "cat": "Read workspace files",
    "head": "Read the beginning of a file",
    "tail": "Read the end of a file",
    "wc": "Count file contents",
    "find": "Find workspace files",
    "rg": "Search workspace files",
    "grep": "Search workspace files",
    "git": "Run Git",
    "python": "Run Python",
    "python3": "Run Python",
    "pytest": "Run Python tests",
    "ruff": "Check Python code",
    "npm": "Run npm",
    "node": "Run Node.js",
    "npx": "Run a package command",
    "cargo": "Run Cargo",
    "go": "Run Go",
    "make": "Run Make",
    "tsc": "Run TypeScript",
    "which": "Locate installed tools",
    "command": "Check a command",
    "file": "Inspect file type",
    "unzip": "Inspect or extract an archive",
    "pandoc": "Run Pandoc",
    "libreoffice": "Run LibreOffice",
    "soffice": "Run LibreOffice",
    "pdftotext": "Read PDF text",
    "pdfinfo": "Inspect PDF metadata",
}
WORDS = frozenset(
    "test tests run build lint check status diff log -q -l -a -la -al -n -m -v -V -B -I -c -t --short --stat --version --files --headless --convert-to --check pytest ruff vitest tsc . src docs pdf docx".split()
)
MODULES = r"docx|docx\.shared|docx\.text\.paragraph|importlib|importlib\.util|shutil|zipfile|pathlib|pypdf|PIL|lxml|openpyxl|reportlab|pandas|numpy|sys|os|json|re|pytest"
PATH = re.compile(
    r"(?:[\w-][\w.-]{0,49}/){0,6}[\w-][\w.-]{0,63}\.(?:py|ts|tsx|js|jsx|md|css|html|rs|go|docx|pdf|txt|csv|xlsx|pptx|odt|zip)"
)
PRIVATE = re.compile(
    r"(?i)secret|token|passw|credential|key|private|auth|cookie|session|config|\.env|\.\.|[a-z0-9]{24}"
)


def safe_path(value):
    path = value.removeprefix("/workspace/").removeprefix("./")
    return (
        len(path) <= 144
        and PATH.fullmatch(path)
        and not PRIVATE.search(path)
        and not SENSITIVE.search(path)
    )


def python_preview(source):
    # No evaluation, arbitrary literal values, variable names or unrecognized expressions.
    parts = []
    for line in re.split(r"[;\n]", source):
        line = line.strip()
        if not line:
            continue
        if re.fullmatch(rf"import (?:{MODULES})(?:, *(?:{MODULES}))*", line):
            parts.append(line)
        elif re.fullmatch(
            rf"from (?:{MODULES}) import (?:Document|Path|ZipFile|find_spec|which|PdfReader)", line
        ):
            parts.append(line)
        elif match := re.fullmatch(
            r"""print\(((?:importlib\.util\.)?find_spec|(?:shutil\.)?which)\((['"])([\w.]+)\2\)\)""", line
        ):
            fn, _, name = match.groups()
            if (fn.endswith("which") and name in PROGRAMS) or (
                fn.endswith("find_spec") and re.fullmatch(MODULES, name)
            ):
                parts.append(line)
            else:
                return None
        elif line in {
            "print(sys.version)",
            "print(docx.__version__)",
            "print(os.getcwd())",
            "print(os.listdir('.'))",
            "print(os.listdir())",
        }:
            parts.append(line)
        else:
            return None
    preview = "; ".join(parts)
    return preview if 0 < len(preview) <= 220 else None


def shell_preview(source):
    # Permit only simple inspections, with no expansions, redirects, substitutions or quoting.
    if not re.fullmatch(r"[\w./ -]+(?:(?:;|&&|\|\|)[\w./ -]+)*", source):
        return None
    for part in re.split(r";|&&|\|\|", source):
        argv = part.split()
        if argv == ["true"]:
            continue
        if not argv or argv[0] not in {
            "ls",
            "pwd",
            "which",
            "command",
            "cat",
            "head",
            "tail",
            "wc",
            "file",
            "git",
            "python3",
            "python",
        }:
            return None
        if argv[0] in {"python", "python3"} and argv[1:] not in (["--version"], ["-V"]):
            return None
        if display(argv) != argv:
            return None
    return source.strip()


def evidence(argv):
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        return {}
    program = argv[0]
    shell = program in {"sh", "bash", "/bin/sh", "/bin/bash"}
    program = program.removeprefix("/usr/bin/").removeprefix("/bin/")
    if shell:
        if len(argv) == 3 and argv[1] in {"-c", "-lc"} and len(argv[2]) <= 220:
            if preview := shell_preview(argv[2]):
                return dict(
                    argv=argv[:2], description="Inspect the workspace or installed tools", preview=preview
                )
        switch = argv[1] if len(argv) > 1 and argv[1] in {"-c", "-lc"} else ""
        return dict(
            description=f"Run a shell command ({program} {switch})" if switch else f"Run {program}",
            redacted=True,
        )
    if program not in PROGRAMS:
        return dict(redacted=True)
    result = [argv[0]]
    data = dict(argv=result, description=PROGRAMS[program])
    python = program in {"python", "python3"}
    for i, arg in enumerate(argv[1:16], 1):
        if python and arg == "-c":
            result.append(arg)
            data["description"] = "Run inline Python"
            if i + 2 == len(argv) and len(argv[-1]) <= 4096 and (preview := python_preview(argv[-1])):
                data["preview"] = preview
                if (
                    "find_spec(" in preview
                    or "which(" in preview
                    or re.fullmatch(r"(?:from|import) [^;]+", preview)
                ):
                    data["description"] = "Check Python imports or installed tools"
                return data
            if i + 1 < len(argv) and len(argv[i + 1]) <= 4096:
                # Even when the remaining script is private, the initial import can identify the task.
                first = re.split(r"[;\n]", argv[i + 1], maxsplit=1)[0].strip()
                if first.startswith(("from ", "import ")) and python_preview(first):
                    data["description"] = "Inline Python starts with " + first
            result.append("[withheld]")
            data["redacted"] = True
            return data
        if arg in WORDS or arg in {"/workspace", "/workspace/"}:
            result.append(arg)
        elif program in {"command", "which"} and arg in PROGRAMS:
            result.append(arg)
        elif program in {
            "cat",
            "ls",
            "head",
            "tail",
            "wc",
            "pytest",
            "ruff",
            "file",
            "python",
            "python3",
            "unzip",
            "pdfinfo",
            "pdftotext",
            "libreoffice",
            "pandoc",
            "soffice",
        } and safe_path(arg):
            result.append(arg)
        else:
            result.append("[withheld]")
            data["redacted"] = True
            return data
    if len(argv) > 16:
        result.append("…")
        data["redacted"] = True
    return data


def display(argv):
    return evidence(argv).get("argv")
