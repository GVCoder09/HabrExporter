"""The "Library" tab: saved HTML articles as a folder tree, search and a reader."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import QEvent, QSettings, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QDesktopServices, QIcon, QKeySequence, QShortcut, QShowEvent
from PyQt6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..i18n import Bindings, tr, trn
from ..library import LibraryFile, LibraryFolder, load_texts, normalize, scan_library, search
from . import theme
from .system import open_path, reveal_path
from .widgets import (
    Card,
    ElidedLabel,
    EmptyState,
    Field,
    SegmentedControl,
    label,
    set_prop,
)
from .workers import TaskThread

#: Pause after the last keystroke before searching.
_SEARCH_DELAY_MS = 200
_PATH_ROLE = Qt.ItemDataRole.UserRole

SCOPE_TITLES = "titles"
SCOPE_ALL = "all"


def create_reader(parent: QWidget):  # type: ignore[no-untyped-def]
    """Create a web view for saved pages.

    The folder may hold pages from anywhere, so scripts are off, the view shows only the file it
    was told to open, and web links go to the system browser.
    """
    from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    from PyQt6.QtWebEngineWidgets import QWebEngineView

    class ReaderPage(QWebEnginePage):
        def acceptNavigationRequest(self, url, kind, is_main_frame):  # type: ignore[no-untyped-def]
            if not is_main_frame:
                return False
            if is_same_file(url, view.property("article")):
                return True
            if kind == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
                open_web_link(url)
            return False

    view = QWebEngineView(parent)
    page = ReaderPage(view)
    page.newWindowRequested.connect(
        lambda request: request.isUserInitiated() and open_web_link(request.requestedUrl())
    )
    view.setPage(page)
    settings = page.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, False)
    # Articles saved with "Link to Habr" load their images from habrastorage.org.
    settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
    return view


def is_same_file(url: QUrl, article: str | None) -> bool:
    """Tell whether the URL is the open article itself, possibly with an ``#anchor``."""
    return bool(article) and url.isLocalFile() and Path(url.toLocalFile()) == Path(article)


def open_web_link(url: QUrl) -> bool:
    """Open a web link in the browser; anything else (``file:``, programs) is ignored."""
    return url.scheme() in {"http", "https", "mailto"} and QDesktopServices.openUrl(url)


class LibraryPanel(QWidget):
    """Folder tree with a search on the left, the selected article on the right."""

    #: The folder was scanned: :class:`LibraryFolder`.
    scanned = pyqtSignal(object)
    #: Texts for the full-text search were read.
    indexed = pyqtSignal()
    #: An article was opened (path).
    opened = pyqtSignal(str)

    def __init__(
        self, settings: QSettings, *, with_reader: bool = True, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.settings = settings
        self.t = Bindings()
        self.library: LibraryFolder | None = None
        self.current: LibraryFile | None = None
        self._files: list[LibraryFile] = []
        self._items: dict[Path, QTreeWidgetItem] = {}
        self._folder_items: list[tuple[QTreeWidgetItem, LibraryFolder]] = []
        #: Folders expanded by the user, remembered while a search expands everything.
        self._expanded: set[str] | None = None
        self._matches: list[LibraryFile] = []
        self._task: TaskThread | None = None
        self._cancel = threading.Event()
        self._next: Callable[[], None] | None = None
        self._stopped = False
        self._find_generation = 0
        self._found = (0, 0)
        self._find_text = ""
        #: Query already highlighted: repeating the search would skip to the next match.
        self._highlighted: str | None = None
        self._page_loaded = False
        self._error = ""
        self._search_timer = QTimer(self, singleShot=True, interval=_SEARCH_DELAY_MS)
        self._search_timer.timeout.connect(self.apply_search)
        self._build_ui(with_reader)
        self._show_folder()
        self._update_status()

        for keys, slot in (
            (QKeySequence(QKeySequence.StandardKey.Find), self.focus_search),
            (QKeySequence(Qt.Key.Key_F5), self.refresh),
        ):
            shortcut = QShortcut(keys, self, activated=slot)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)

    # --- UI ----------------------------------------------------------------------

    def _build_ui(self, with_reader: bool) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(16)
        root.addWidget(self._build_list_card())
        root.addWidget(self._build_reader_card(with_reader), 1)
        self.apply_icons()

    def _build_list_card(self) -> Card:
        card = Card(spacing=10)
        card.setFixedWidth(380)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.folder_label = ElidedLabel("", "strong")
        row.addWidget(self.folder_label, 1)
        self.refresh_button = self._tool_button("library.refresh", self.refresh)
        row.addWidget(self.refresh_button)
        self.browse_button = self.t.text(QPushButton(), "library.browse")
        self.browse_button.clicked.connect(self.browse)
        row.addWidget(self.browse_button)
        card.box.addLayout(row)

        self.search_field = Field("search")
        self.search_edit = self.search_field.edit
        self.search_edit.setClearButtonEnabled(True)
        self.t.placeholder(self.search_edit, "library.search")
        self.t.name(self.search_edit, "library.search")
        self.search_edit.textChanged.connect(lambda _text: self._search_timer.start())
        self.search_edit.returnPressed.connect(self._on_search_enter)
        card.box.addWidget(self.search_field)

        self.scope_control = SegmentedControl()
        self.t.name(self.scope_control, "library.scope")
        for scope in (SCOPE_TITLES, SCOPE_ALL):
            button = self.scope_control.add(scope, "")
            self.t.text(button, f"library.scope.{scope}")
            self.t.tip(button, f"library.scope_tip.{scope}")
        saved = self.settings.value("library/scope", SCOPE_TITLES)
        self.scope_control.set_value(saved if saved == SCOPE_ALL else SCOPE_TITLES)
        self.scope_control.changed.connect(self._on_scope_changed)
        card.box.addWidget(self.scope_control)

        status = QHBoxLayout()
        status.setSpacing(8)
        self.status_label = ElidedLabel("", "small")
        status.addWidget(self.status_label, 1)
        self.stop_button = self.t.text(QPushButton(), "library.stop")
        self.stop_button.setProperty("kind", "link")
        self.stop_button.clicked.connect(self.stop)
        self.stop_button.hide()
        status.addWidget(self.stop_button)
        card.box.addLayout(status)
        self.progress = QProgressBar()
        self.progress.setProperty("variant", "thin")
        self.progress.setTextVisible(False)
        self.progress.hide()
        card.box.addWidget(self.progress)

        self.tree = QTreeWidget()
        self.tree.setObjectName("library")
        self.t.name(self.tree, "library.tree")
        self.tree.setColumnCount(2)
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setIndentation(16)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.currentItemChanged.connect(self._on_current_changed)
        card.box.addWidget(self.tree, 1)
        return card

    def _build_reader_card(self, with_reader: bool) -> Card:
        card = Card(margins=(0, 0, 0, 0), spacing=0)
        header = QFrame()
        header.setObjectName("cardHeader")
        header.setFixedHeight(44)
        row = QHBoxLayout(header)
        row.setContentsMargins(16, 0, 10, 0)
        row.setSpacing(6)
        self.title_label = ElidedLabel("", "strong")
        row.addWidget(self.title_label, 1)
        self.find_label = label("", "small")
        row.addWidget(self.find_label)
        self.find_prev_button = self._tool_button(
            "library.find_prev", lambda: self.find_next(backward=True)
        )
        self.find_next_button = self._tool_button("library.find_next", self.find_next)
        self.browser_button = self._tool_button("library.open_browser", self.open_in_browser)
        self.reveal_button = self._tool_button("library.reveal", self.reveal)
        for button in (
            self.find_prev_button,
            self.find_next_button,
            self.browser_button,
            self.reveal_button,
        ):
            button.hide()
            row.addWidget(button)
        card.box.addWidget(header)

        body = QWidget()
        body.setObjectName("previewBody")
        body_box = QVBoxLayout(body)
        body_box.setContentsMargins(12, 12, 12, 12)
        self.reader_stack = QStackedWidget()
        self.empty = EmptyState("bookmark", "library.empty.title", "library.empty.hint", self.t)
        self.reader_stack.addWidget(self.empty)
        self.reader = create_reader(self) if with_reader else None
        if self.reader is not None:
            self.reader_stack.addWidget(self.reader)
            self.reader.loadFinished.connect(self._on_page_loaded)
        body_box.addWidget(self.reader_stack)
        card.box.addWidget(body, 1)
        return card

    def _tool_button(self, tip: str, slot: Callable[[], object]) -> QPushButton:
        button = QPushButton()
        button.setProperty("kind", "close")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(lambda _checked: slot())
        self.t.tip(button, tip)
        self.t.name(button, tip)
        return button

    def apply_icons(self) -> None:
        """Draw icons in the colors of the current theme."""
        colors, ratio = theme.of(self), self.devicePixelRatioF() or 1.0

        def icon(name: str, color: str) -> QIcon:
            return QIcon(theme.icon_pixmap(name, color, 16, ratio))

        for button, name in (
            (self.refresh_button, "refresh"),
            (self.find_prev_button, "up"),
            (self.find_next_button, "down"),
            (self.browser_button, "external"),
            (self.reveal_button, "folder"),
        ):
            button.setIcon(icon(name, colors.muted))
        self._folder_icon = icon("folder", colors.accent)
        self._file_icon = icon("document", colors.muted)
        self._count_brush = QBrush(QColor(colors.muted))
        for item in self._items.values():
            item.setIcon(0, self._file_icon)
        for item, _folder in self._folder_items:
            item.setIcon(0, self._folder_icon)
            item.setForeground(1, self._count_brush)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange:
            self.apply_icons()

    def retranslate(self) -> None:
        """Translate the tab into the current UI language."""
        self.t.refresh()
        self._show_folder()
        self._update_find_label()
        # While work is running, its next step will send a message in the new language.
        if not self.running:
            self._update_status()

    # --- Folder ------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None

    @property
    def folder(self) -> Path | None:
        """The chosen folder; until there is one, the folder of batch export if it exists."""
        value = self.settings.value("library/folder", "", type=str)
        if value:
            return Path(value)
        batch = self.settings.value("batch/folder", "", type=str)
        return Path(batch) if batch and Path(batch).is_dir() else None

    def browse(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, tr("library.folder_dialog"), str(self.folder or Path.home())
        )
        if path:
            self.set_folder(Path(path))

    def set_folder(self, folder: Path) -> None:
        self.settings.setValue("library/folder", str(folder))
        self._show_folder()
        self.refresh()

    def _show_folder(self) -> None:
        folder = self.folder
        self.folder_label.setText(folder.name or str(folder) if folder else tr("library.no_choice"))
        self.folder_label.setToolTip(str(folder or ""))
        self.refresh_button.setEnabled(folder is not None)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        # Articles may have been saved since the last visit; unchanged files are not read again.
        if not event.spontaneous() and not self.running:
            self._show_folder()
            self.refresh()

    def refresh(self) -> None:
        """Scan the folder again."""
        folder = self.folder
        if folder is None:
            return
        previous = self.library

        def job(progress):  # type: ignore[no-untyped-def]
            return scan_library(folder, previous, progress, self._cancel.is_set)

        self._run(job, self._on_scanned)

    def _on_scanned(self, library: LibraryFolder) -> None:
        self.library = library
        self._files = list(library.iter_files())
        self._fill_tree()
        self.apply_search()
        self.scanned.emit(library)

    # --- Background work -----------------------------------------------------------

    def _run(self, job, on_success: Callable[[object], None]) -> None:  # type: ignore[no-untyped-def]
        """Run ``job`` in a thread; work already running is cancelled and its result dropped."""
        if self._task is not None:
            self._next = lambda: self._run(job, on_success)
            self._cancel.set()
            return
        self._cancel.clear()
        self._stopped = False
        self._error = ""
        task = TaskThread(job, self)
        task.progress.connect(self._on_progress)
        task.succeeded.connect(lambda result: self._next is None and on_success(result))
        task.failed.connect(self._on_failed)
        task.finished.connect(self._on_task_finished)
        self._task = task
        self.progress.setRange(0, 0)
        self.progress.show()
        self.stop_button.show()
        task.start()

    def stop(self) -> None:
        """Stop reading the folder; what has been read stays."""
        if self.running:
            self._stopped = True
            self._next = None
            self._cancel.set()
            if self._search_timer.isActive():
                self.apply_search()  # now: a delayed search would start reading again

    def shutdown(self, timeout_ms: int = 5000) -> None:
        """Stop background work when the window closes."""
        self._search_timer.stop()
        self.stop()
        if self._task is not None:
            self._task.wait(timeout_ms)

    def _on_progress(self, message: str, done: int, total: int) -> None:
        self._set_status(message)
        self.progress.setRange(0, total)
        self.progress.setValue(done)

    def _on_failed(self, message: str) -> None:
        if self._next is not None:
            return
        self._error = message
        self.library = None
        self._files = []
        self._fill_tree()

    def _on_task_finished(self) -> None:
        if self._task is not None:
            self._task.deleteLater()
        self._task = None
        self.progress.hide()
        self.stop_button.hide()
        following, self._next = self._next, None
        if following is not None:
            following()
            return
        self._update_status()
        if not self._stopped:
            self._load_texts_if_needed()

    # --- Tree --------------------------------------------------------------------

    def _fill_tree(self) -> None:
        first = not self._items
        expanded = self._expanded if self._expanded is not None else self._expanded_folders()
        self.tree.blockSignals(True)
        self.tree.clear()
        self._items.clear()
        self._folder_items.clear()
        if self.library is not None:
            self._add_folder(self.tree.invisibleRootItem(), self.library)
        if first:
            self.tree.expandToDepth(0)
        else:
            self._expand_only(expanded)
        if self._expanded is not None:
            self._expanded = expanded
        if self.current is not None and self.current.path in self._items:
            self.tree.setCurrentItem(self._items[self.current.path])
        self.tree.blockSignals(False)

    def _add_folder(self, parent: QTreeWidgetItem, folder: LibraryFolder) -> None:
        for child in folder.folders:
            item = QTreeWidgetItem(parent, [child.path.name])
            item.setIcon(0, self._folder_icon)
            item.setData(0, _PATH_ROLE, str(child.path))
            item.setToolTip(0, str(child.path))
            item.setForeground(1, self._count_brush)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self._folder_items.append((item, child))
            self._add_folder(item, child)
        for file in folder.files:
            item = QTreeWidgetItem(parent, [file.title])
            item.setIcon(0, self._file_icon)
            item.setData(0, _PATH_ROLE, file)
            item.setToolTip(0, f"{file.title}\n{file.path.name}")
            item.setFirstColumnSpanned(True)
            self._items[file.path] = item

    def _expanded_folders(self) -> set[str]:
        return {str(f.path) for item, f in self._folder_items if item.isExpanded()}

    def _expand_only(self, paths: set[str]) -> None:
        for item, folder in self._folder_items:
            item.setExpanded(str(folder.path) in paths)

    # --- Search ------------------------------------------------------------------

    @property
    def query(self) -> str:
        return self.search_edit.text().strip()

    @property
    def full_text(self) -> bool:
        return self.scope_control.value() == SCOPE_ALL

    def focus_search(self) -> None:
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def _on_scope_changed(self, scope: object) -> None:
        self.settings.setValue("library/scope", scope)
        self.apply_search()

    def _on_search_enter(self) -> None:
        self._search_timer.stop()
        self.apply_search()
        if self.current in self._matches:
            self.find_next()
        elif self._matches:
            self.tree.setCurrentItem(self._items[self._matches[0].path])

    def apply_search(self) -> None:
        """Leave only the matching articles in the tree and highlight the query in the open one."""
        self._search_timer.stop()
        query = self.query
        self._matches = search(self._files, query, full_text=self.full_text)
        matching = {file.path for file in self._matches}
        self.tree.setUpdatesEnabled(False)
        for path, item in self._items.items():
            item.setHidden(path not in matching)
        for item, folder in self._folder_items:
            count = sum(file.path in matching for file in folder.iter_files())
            item.setText(1, str(count))
            item.setHidden(not count)
        if query:
            if self._expanded is None:
                self._expanded = self._expanded_folders()
            self.tree.expandAll()
        elif self._expanded is not None:
            self._expand_only(self._expanded)
            self._expanded = None
        self.tree.setUpdatesEnabled(True)
        if self.current is not None and self.current.path in matching:
            self.tree.scrollToItem(self._items[self.current.path])
        if not self.running:
            self._update_status()
            self._load_texts_if_needed()
        self._start_find()

    def _load_texts_if_needed(self) -> None:
        """Read the texts on the first full-text search; until then, titles are searched."""
        if self.running or not self.query or not self.full_text:
            return
        files = self._files
        if all(file.text is not None for file in files):
            return

        def job(progress):  # type: ignore[no-untyped-def]
            load_texts(files, progress, self._cancel.is_set)

        self._run(job, self._on_texts_loaded)

    def _on_texts_loaded(self, _result: object) -> None:
        self.apply_search()
        self.indexed.emit()

    def _set_status(self, text: str, tone: str | None = None) -> None:
        self.status_label.setText(text)
        self.status_label.setToolTip(text)
        set_prop(self.status_label, "tone", tone)

    def _update_status(self) -> None:
        if self._error:
            self._set_status(self._error, "err")
            return
        if self.library is None:
            self._set_status(tr("library.choose"))
            return
        total = trn("library.count", len(self._files))
        if not self._files:
            text = tr("library.nothing")
        elif self.query:
            text = tr("library.found", n=len(self._matches), total=len(self._files))
        else:
            text = total
        if self._stopped:
            text = f"{text} · {tr('library.stopped')}"
        self._set_status(text)

    # --- Reader ------------------------------------------------------------------

    def _on_current_changed(self, item: QTreeWidgetItem | None, _previous: object = None) -> None:
        file = item.data(0, _PATH_ROLE) if item is not None else None
        if isinstance(file, LibraryFile):
            self.open_file(file)

    def open_file(self, file: LibraryFile) -> None:
        if not file.path.is_file():
            self._set_status(tr("library.file_gone", name=file.path.name), "err")
            return
        self.current = file
        self.title_label.setText(file.title)
        self.title_label.setToolTip(str(file.path))
        self.browser_button.show()
        self.reveal_button.show()
        self._set_found(0, 0)
        self._find_generation += 1
        self._find_text = ""
        self._page_loaded = False
        if self.reader is not None:
            self.reader.setProperty("article", str(file.path))
            self.reader.load(QUrl.fromLocalFile(str(file.path)))
            self.reader_stack.setCurrentWidget(self.reader)
        self.opened.emit(str(file.path))

    def open_in_browser(self) -> None:
        if self.current is not None:
            open_path(self.current.path)

    def reveal(self) -> None:
        if self.current is not None:
            reveal_path(self.current.path)

    # --- Highlighting in the open article --------------------------------------------

    def _on_page_loaded(self, ok: bool) -> None:
        self._page_loaded = ok
        self._highlighted = None
        self._start_find()

    def _start_find(self) -> None:
        """Highlight the query in the open article.

        The browser engine highlights one string at a time, so if the page has no exact phrase, the
        words are tried one by one, starting with the longest.
        """
        if self.reader is None or not self._page_loaded or self._highlighted == self.query:
            return
        self._highlighted = self.query
        self._find_generation += 1
        self._find_text = ""
        self._set_found(0, 0)
        words = sorted(set(normalize(self.query).split()), key=len, reverse=True)
        phrase = " ".join(self.query.split())
        if phrase:
            self._try_find([phrase, *words], self._find_generation)
        else:
            self.reader.findText("")  # remove the highlighting

    def _try_find(self, candidates: list[str], generation: int) -> None:
        if not candidates or self.reader is None:
            return
        text, *rest = candidates

        def done(result) -> None:  # type: ignore[no-untyped-def]
            if generation != self._find_generation:
                return
            if result.numberOfMatches():
                self._find_text = text
                self._set_found(result.activeMatch(), result.numberOfMatches())
            else:
                self._try_find(rest, generation)

        self.reader.page().findText(text, resultCallback=done)

    def find_next(self, *, backward: bool = False) -> None:
        if self.reader is None or not self._find_text:
            return
        from PyQt6.QtWebEngineCore import QWebEnginePage

        flag = QWebEnginePage.FindFlag
        generation = self._find_generation

        def done(result) -> None:  # type: ignore[no-untyped-def]
            if generation == self._find_generation:
                self._set_found(result.activeMatch(), result.numberOfMatches())

        self.reader.page().findText(
            self._find_text, flag.FindBackward if backward else flag(0), done
        )

    def _set_found(self, active: int, total: int) -> None:
        self._found = (active, total)
        self._update_find_label()
        self.find_prev_button.setVisible(total > 0)
        self.find_next_button.setVisible(total > 0)

    def _update_find_label(self) -> None:
        active, total = self._found
        self.find_label.setText(tr("library.match", n=active, total=total) if total else "")
        self.find_label.setToolTip(self._find_text)
