import os
import sys
from pathlib import Path

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import bot_launcher


def test_resolve_python_executable_prefers_venv_scripts(tmp_path: Path):
    venv_python = tmp_path / "venv" / "Scripts" / "python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")

    assert bot_launcher.resolve_python_executable(tmp_path) == venv_python


def test_resolve_python_executable_falls_back_to_sys_executable(tmp_path: Path):
    assert bot_launcher.resolve_python_executable(tmp_path) == Path(sys.executable)


def test_validate_launch_prerequisites_reports_missing_files(tmp_path: Path):
    missing = bot_launcher.validate_launch_prerequisites(tmp_path)
    assert len(missing) == 2
    assert any("main.py" in item for item in missing)
    assert any(".env" in item for item in missing)


def test_validate_launch_prerequisites_passes_when_files_exist(tmp_path: Path):
    (tmp_path / "main.py").write_text("", encoding="utf-8")
    (tmp_path / ".env").write_text("BOT_TOKEN=1\n", encoding="utf-8")
    assert bot_launcher.validate_launch_prerequisites(tmp_path) == []


def test_start_bot_sets_create_new_process_group_on_windows(tmp_path: Path, monkeypatch):
    from unittest.mock import MagicMock

    (tmp_path / "main.py").write_text("", encoding="utf-8")
    (tmp_path / ".env").write_text("BOT_TOKEN=1\n", encoding="utf-8")

    app = object.__new__(bot_launcher.BotLauncherApp)
    app.base_dir = tmp_path
    app.process = None
    app._stopping = False
    app._set_status = MagicMock()
    app._append_log = MagicMock()
    app._update_buttons = MagicMock()
    app._reader_loop = MagicMock()

    fake_proc = MagicMock(pid=4242)
    fake_proc.poll.return_value = None
    popen_mock = MagicMock(return_value=fake_proc)

    monkeypatch.setattr(bot_launcher.sys, "platform", "win32")
    monkeypatch.setattr(bot_launcher.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(bot_launcher.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, raising=False)
    monkeypatch.setattr(bot_launcher.subprocess, "Popen", popen_mock)
    monkeypatch.setattr(bot_launcher.threading, "Thread", MagicMock())

    app.start_bot()

    assert popen_mock.call_args.kwargs["creationflags"] == (0x08000000 | 0x00000200)


def test_terminate_process_sends_ctrl_break_and_exits_gracefully(monkeypatch):
    from unittest.mock import MagicMock

    app = object.__new__(bot_launcher.BotLauncherApp)
    proc = MagicMock()
    proc.poll.side_effect = [None, None, 0, 0, 0]

    monkeypatch.setattr(bot_launcher.sys, "platform", "win32")
    monkeypatch.setattr(bot_launcher.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    monkeypatch.setattr(bot_launcher.time, "sleep", MagicMock())

    app._terminate_process(proc)

    proc.send_signal.assert_called_once_with(1)
    proc.terminate.assert_not_called()
    proc.kill.assert_not_called()


def test_terminate_process_falls_back_to_terminate_after_timeout(monkeypatch):
    from unittest.mock import MagicMock

    app = object.__new__(bot_launcher.BotLauncherApp)
    proc = MagicMock()
    # Alive for CTRL_BREAK wait, exits after terminate().
    proc.poll.side_effect = [None, None, None, None, 1, 1]
    clock = iter([0.0, 1.0, 6.0])

    monkeypatch.setattr(bot_launcher.sys, "platform", "win32")
    monkeypatch.setattr(bot_launcher.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    monkeypatch.setattr(bot_launcher.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(bot_launcher.time, "sleep", MagicMock())

    app._terminate_process(proc)

    proc.send_signal.assert_called_once_with(1)
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once_with(timeout=2.0)
    proc.kill.assert_not_called()
