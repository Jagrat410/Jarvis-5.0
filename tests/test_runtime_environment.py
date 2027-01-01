from core.runtime_environment import (
    is_project_venv,
    project_root,
    project_venv_interpreter,
)


def test_project_root_comes_from_entrypoint_not_current_directory(tmp_path, monkeypatch):
    project = tmp_path / "jarvis"
    entrypoint = project / "main.py"
    entrypoint.parent.mkdir()
    entrypoint.touch()
    other_directory = tmp_path / "elsewhere"
    other_directory.mkdir()
    monkeypatch.chdir(other_directory)

    assert project_root(entrypoint) == project.resolve()


def test_project_venv_interpreter_prefers_gui_python_and_is_absolute(tmp_path):
    root = tmp_path / "jarvis"
    scripts = root / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    pythonw = scripts / "pythonw.exe"
    python = scripts / "python.exe"
    pythonw.touch()
    python.touch()

    assert project_venv_interpreter(
        root, tmp_path / "global" / "pythonw.exe", windows=True
    ) == pythonw.resolve()
    assert project_venv_interpreter(
        root, tmp_path / "global" / "python.exe", windows=True
    ) == python.resolve()


def test_project_venv_is_detected_by_prefix(tmp_path):
    root = tmp_path / "jarvis"

    assert is_project_venv(root, root / "venv")
    assert not is_project_venv(root, tmp_path / "global-python")
