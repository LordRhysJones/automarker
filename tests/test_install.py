"""Where an installed copy keeps its data."""
import pytest

from automarker import config


@pytest.fixture
def program(tmp_path, monkeypatch):
    root = tmp_path / "program"
    root.mkdir()
    monkeypatch.delenv("AUTOMARKER_DATA", raising=False)
    monkeypatch.setattr(config, "app_root", lambda: root)
    return root


def test_installed_copy_uses_the_chosen_folder(program, tmp_path):
    chosen = tmp_path / "Müsic däta"
    (program / "data").mkdir()
    (program / "data-folder.txt").write_text(f"{chosen}\n", "utf-8-sig")
    assert config.data_dir() == chosen and chosen.is_dir()


def test_unavailable_folder_is_reported_not_replaced(program, tmp_path):
    (tmp_path / "file").write_text("x")
    (program / "data-folder.txt").write_text(str(tmp_path / "file" / "data"), "utf-8")
    with pytest.raises(config.DataFolderError):
        config.data_dir()
    assert not (program / "data").exists()


def test_portable_copy_keeps_data_beside_the_program(program):
    assert config.data_dir() == program / "data"


def test_bug_report_hides_the_windows_user_name(tmp_path):
    import os
    from automarker.config import Settings
    from automarker.db import Database
    from automarker.playout import CsvService
    from automarker.support import report
    service, home = CsvService(Settings()), os.path.expanduser("~")
    db = Database(tmp_path / "a.db")
    for path in (home + "\\Music\\a.mp3", home.upper().replace("\\", "/") + "/Music/b.mp3"):
        db.event(f"{path}: The audio file is missing", "error")
    text = report(service, db)
    db.close()
    assert text.count("%USERPROFILE%") == 2 and "a.mp3" in text and home.lower() not in text.lower()
