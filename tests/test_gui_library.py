"""The "Library" tab."""

from pathlib import Path

import pytest
from PyQt6.QtCore import QSettings, QUrl

from habr_exporter.gui import library_panel
from habr_exporter.gui.library_panel import LibraryPanel, is_same_file, open_web_link
from habr_exporter.gui.main_window import MainWindow
from habr_exporter.gui.theme import ThemeMode
from habr_exporter.i18n import Language
from test_library import page


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "articles"
    for name, title, body in (
        ("a/one.html", "Первая", "<p>общее слово и ещё одно слово</p>"),
        ("a/b/two.html", "Вторая", "<p>общее дело</p>"),
        ("three.html", "Третья", '<p id="x">пусто</p>'),
    ):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(page(title, body), encoding="utf-8")
    return folder


@pytest.fixture
def settings(tmp_path):
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


def _scan(qtbot, panel, folder):
    with qtbot.waitSignal(panel.scanned, timeout=5000):
        panel.set_folder(folder)
    qtbot.waitUntil(lambda: not panel.running, timeout=5000)


@pytest.fixture
def panel(qtbot, settings, root):
    widget = LibraryPanel(settings, with_reader=False)
    qtbot.addWidget(widget)
    _scan(qtbot, widget, root)
    yield widget
    widget.shutdown()


def visible(panel):
    return {path.stem for path, item in panel._items.items() if not item.isHidden()}


def test_no_folder_chosen(qtbot, settings):
    panel = LibraryPanel(settings, with_reader=False)
    qtbot.addWidget(panel)
    panel.refresh()
    assert not panel.running
    assert not panel.refresh_button.isEnabled()
    assert panel.status_label.text() == "Выберите папку со статьями"


def test_batch_folder_is_the_default(qtbot, settings, root, tmp_path):
    settings.setValue("batch/folder", str(root))
    panel = LibraryPanel(settings, with_reader=False)
    qtbot.addWidget(panel)
    assert panel.folder == root
    settings.setValue("batch/folder", str(tmp_path / "nowhere"))
    assert panel.folder is None


def test_title_search_filters_tree_and_restores_folders(panel):
    assert panel.status_label.text() == "3 статьи"
    counts = {f.path.name: item.text(1) for item, f in panel._folder_items}
    assert counts == {"a": "2", "b": "1"}
    before = panel._expanded_folders()

    panel.search_edit.setText("втор")
    panel.apply_search()
    assert visible(panel) == {"two"}
    assert panel.status_label.text() == "Найдено: 1 из 3"
    assert len(panel._expanded_folders()) == 2

    panel.search_edit.clear()
    panel.apply_search()
    assert visible(panel) == {"one", "two", "three"}
    assert panel._expanded_folders() == before


def test_full_text_search_reads_texts_once(qtbot, panel, settings, monkeypatch):
    panel.search_edit.setText("общее")
    with qtbot.waitSignal(panel.indexed, timeout=5000):
        panel.scope_control.set_value("all")
    assert visible(panel) == {"one", "two"}
    assert settings.value("library/scope") == "all"
    qtbot.waitUntil(lambda: not panel.running, timeout=5000)
    monkeypatch.setattr(library_panel, "load_texts", lambda *_a: pytest.fail("read again"))
    panel.search_edit.setText("дело")
    panel.apply_search()
    assert not panel.running
    assert visible(panel) == {"two"}


def test_stop_keeps_title_results(qtbot, panel, monkeypatch):
    def slow(_files, progress, cancelled):
        progress("Чтение", 1, 3)
        while not cancelled():
            pass

    monkeypatch.setattr(library_panel, "load_texts", slow)
    panel.search_edit.setText("первая")
    panel.scope_control.set_value("all")
    qtbot.waitUntil(lambda: panel.status_label.text() == "Чтение", timeout=5000)
    assert panel.stop_button.isVisibleTo(panel)
    panel.search_edit.setText("вторая")  # the delayed search is still pending when stopping
    panel.stop_button.click()
    qtbot.waitUntil(lambda: not panel.running, timeout=5000)
    qtbot.wait(2 * library_panel._SEARCH_DELAY_MS)
    assert not panel.running  # does not start again by itself
    assert visible(panel) == {"two"}
    assert panel.status_label.text().endswith("чтение остановлено")


def test_new_folder_replaces_running_scan(qtbot, panel, root, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "new.html").write_text(page("Новая"), encoding="utf-8")
    panel.set_folder(root)
    panel.set_folder(other)
    qtbot.waitUntil(lambda: not panel.running and visible(panel) == {"new"}, timeout=5000)


def test_missing_folder_and_file(qtbot, panel, root, tmp_path):
    (root / "three.html").unlink()
    panel.tree.setCurrentItem(panel._items[root / "three.html"])
    assert panel.current is None
    assert "Файл не найден" in panel.status_label.text()
    panel.set_folder(tmp_path / "nowhere")
    qtbot.waitUntil(lambda: not panel.running, timeout=5000)
    assert "Папка не найдена" in panel.status_label.text()
    assert not panel._items


def test_open_article_and_actions(qtbot, panel, root, monkeypatch):
    calls = []
    monkeypatch.setattr(library_panel, "open_path", calls.append)
    monkeypatch.setattr(library_panel, "reveal_path", calls.append)
    panel.open_in_browser()
    panel.reveal()
    assert not calls
    panel.search_edit.setText("третья")
    with qtbot.waitSignal(panel.opened, timeout=1000):
        panel.search_edit.returnPressed.emit()  # Enter opens the first result
    assert panel.title_label.text() == "Третья"
    panel.browser_button.click()
    panel.reveal_button.click()
    assert calls == [root / "three.html"] * 2
    with qtbot.waitSignal(panel.scanned, timeout=5000):
        panel.refresh()
    assert panel.tree.currentItem() is panel._items[root / "three.html"]


def test_only_web_links_leave_the_reader(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(
        library_panel.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True
    )
    assert open_web_link(QUrl("https://habr.com/"))
    assert not open_web_link(QUrl("file:///C:/Windows/System32/calc.exe"))
    assert not open_web_link(QUrl("javascript:alert(1)"))
    assert opened == ["https://habr.com/"]
    article = tmp_path / "Статья #1.html"
    url = QUrl.fromLocalFile(str(article))
    url.setFragment("x")
    assert is_same_file(url, str(article))
    assert not is_same_file(QUrl.fromLocalFile(str(tmp_path / "other.html")), str(article))
    assert not is_same_file(url, None)


def test_reader_highlights_and_blocks_scripts(qtbot, settings, root):
    (root / "script.html").write_text(
        page("Скрипт", "<p>текст</p><script>document.title='взлом'</script>"), encoding="utf-8"
    )
    panel = LibraryPanel(settings)
    qtbot.addWidget(panel)
    panel.resize(1000, 700)
    panel.show()  # the engine searches only in a page that is laid out
    _scan(qtbot, panel, root)
    panel.search_edit.setText("слово")
    with qtbot.waitSignal(panel.reader.loadFinished, timeout=20_000):
        panel.tree.setCurrentItem(panel._items[root / "a" / "one.html"])
    qtbot.waitUntil(lambda: panel._found == (1, 2), timeout=10_000)
    panel.find_next_button.click()
    qtbot.waitUntil(lambda: panel._found == (2, 2), timeout=10_000)
    panel.find_prev_button.click()
    qtbot.waitUntil(lambda: panel._found == (1, 2), timeout=10_000)
    assert panel.find_label.text() == "1 из 2"
    # No such phrase: the longest word that occurs is highlighted instead.
    panel.search_edit.setText("слово нетакого")
    panel._start_find()
    qtbot.waitUntil(lambda: panel._find_text == "слово", timeout=10_000)

    with qtbot.waitSignal(panel.reader.loadFinished, timeout=20_000):
        panel.tree.setCurrentItem(panel._items[root / "script.html"])
    assert panel.reader.title().startswith("Скрипт")
    panel.shutdown()


def test_window_tab_scans_on_show_and_translates(qtbot, client, settings, root):
    settings.setValue("library/folder", str(root))
    window = MainWindow(client, with_preview=False, settings=settings)
    qtbot.addWidget(window)
    window.show()
    panel = window.library_panel
    assert panel.library is None
    with qtbot.waitSignal(panel.scanned, timeout=5000):
        window.nav.set_value("library")
    assert window.tabs.currentWidget() is panel
    qtbot.waitUntil(lambda: not panel.running, timeout=5000)
    window.apply_theme(ThemeMode.DARK)
    window.apply_language(Language.EN)
    assert window.nav_library_label.text() == "Library"
    assert panel.status_label.text() == "3 articles"
    (Path(root) / "four.html").write_text(page("Четвёртая"), encoding="utf-8")
    window.nav.set_value("single")
    with qtbot.waitSignal(panel.scanned, timeout=5000):
        window.nav.set_value("library")
    assert visible(panel) == {"one", "two", "three", "four"}
    window.close()
