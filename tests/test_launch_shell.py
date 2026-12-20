"""Exercise the shared launcher in a terminal without WSL interop or a live model."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="WSL shell launcher")
ENTRY = Path(__file__).resolve().parents[1] / "start.sh"


def executable(path, commands):
    path.write_text("#!/bin/bash\nset -eu\n" + commands + "\n")
    path.chmod(0o700)


@pytest.fixture
def launch(tmp_path):
    import pty

    commands = tmp_path / "bin"
    commands.mkdir()
    record = tmp_path / "args"
    env = dict(os.environ, HOME=str(tmp_path), PATH=f"{commands}:/usr/bin:/bin", RECORD=str(record))
    env.pop("HARNESS_HOME", None)
    executable(commands / "uname", "echo 6.1-microsoft-standard-WSL2")
    executable(commands / "systemctl", '[[ "$*" == "--user show-environment" ]]')
    executable(commands / "python3", '[[ "$1" == "-c" ]]')
    executable(
        commands / "systemd-run",
        """printf '%s\\n' "$@" > "$RECORD"
exit 17""",
    )
    for name in ("powershell.exe", "wsl.exe", "wslpath"):
        executable(commands / name, "exit 91")

    def invoke(*args, interactive=True):
        record.unlink(missing_ok=True)
        master, slave = pty.openpty()
        try:
            result = subprocess.run(
                ["/bin/bash", ENTRY, *args],
                env=env,
                cwd=tmp_path,
                timeout=10,
                text=True,
                stdin=slave if interactive else subprocess.DEVNULL,
                stdout=slave,
                stderr=subprocess.PIPE,
            )
        finally:
            os.close(slave)
            os.close(master)
        return result, record.read_text().splitlines() if record.exists() else []

    return invoke


@pytest.mark.parametrize("mode", ["wsl", "powershell", "custom"])
@pytest.mark.skipif(not Path("/usr/bin/bwrap").exists(), reason="WSL bubblewrap prerequisite")
def test_foreground_terminal_launch(launch, tmp_path, mode):
    base = tmp_path / ".local/share/harness-api"
    args = []
    notice = ""
    if mode != "wsl":
        base = tmp_path / "private installation"
        args = ["--qualify", "--root", str(base)]
    if mode == "powershell":
        notice = str(tmp_path)
        executable(
            tmp_path / "bin/wslpath", '[[ "$1" == "-u" && "$2" == "Windows notice" ]] && echo "$HOME"'
        )
        args.extend(["--notice", "Windows notice"])
    base.mkdir(mode=0o700, parents=True)
    runtime = base / "runtime/bin"
    runtime.mkdir(parents=True)
    (base / "harness.yaml").touch()
    executable(runtime / "python", '[[ "$1" == "-I" && "$2" == "-c" ]]')
    executable(runtime / "harness-admin", "exit 92")
    result, forwarded = launch(*args)
    assert result.returncode == 17, result.stderr
    assert forwarded[-4:] == [
        str(runtime / "harness-admin"),
        "--config",
        str(base / "harness.yaml"),
        "start",
    ]
    assert {"--user", "--wait", "--collect", "--pty", "--property=NoNewPrivileges=yes"} <= set(forwarded)
    assert f"--setenv=HARNESS_START_NOTICE={notice}" in forwarded
    assert f"--setenv=HARNESS_QUALIFY={int(mode != 'wsl')}" in forwarded
    assert any(item.startswith("--setenv=HARNESS_LAUNCHER_PID=") for item in forwarded)


def test_reject_invalid_launch_before_install(launch, tmp_path):
    for args, message in [
        (["--root"], "Missing path"),
        (["--root", "/mnt/c/state"], "private Linux"),
        (["--root", "relative"], "absolute"),
        (["--unknown"], "Unknown launch argument"),
    ]:
        result, forwarded = launch(*args)
        assert not forwarded and result.returncode == 2 and message in result.stderr
    result, forwarded = launch(interactive=False)
    assert not forwarded and result.returncode == 2 and "interactive terminal" in result.stderr
    assert not (tmp_path / ".local").exists()


@pytest.mark.skipif(not Path("/usr/bin/bwrap").exists(), reason="WSL bubblewrap prerequisite")
def test_simultaneous_first_launch_installs_once(launch, tmp_path):
    # Keep the real bootstrap and installation lock. Substitute the venv and pip
    # so that no provider, network or systemd user manager is needed.
    commands = tmp_path / "bin"
    executable(commands / "wslpath", 'echo "$HOME"')
    executable(
        commands / "python3",
        """
        if [[ "$1" == "-c" ]]; then exit 0; fi
        [[ "$1 $2" == "-m venv" ]]
        if flock -n "$HARNESS_HOME" true; then exit 93; fi
        echo install >> "$HOME/installs"
        sleep 0.15
        mkdir -p "$3/bin"
        ln -s /bin/true "$3/bin/harness-admin"
        cp "$HOME/bin/venv-python" "$3/bin/python"
        """,
    )
    executable(commands / "venv-python", 'if [[ "$1" == "-" ]]; then touch "$3/harness.yaml"; fi')
    executable(commands / "systemd-run", '[[ -f "$HOME/.local/share/harness-api/harness.yaml" ]]')
    with ThreadPoolExecutor(max_workers=2) as pool:
        direct = pool.submit(launch)
        windows = pool.submit(launch, "--notice", "Windows notice")
        for future in (direct, windows):
            result, _ = future.result()
            assert result.returncode == 0, result.stderr
    assert (tmp_path / "installs").read_text().splitlines() == ["install"]
