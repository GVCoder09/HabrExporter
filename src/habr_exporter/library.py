"""Library of saved articles: a folder tree of ``.html`` files and a search over it.

:func:`scan_library` walks the folder and reads only the beginning of each file, where the title is.
Full texts are read by :func:`load_texts` before the first full-text search and kept in memory; a
rescan reuses everything known about files whose size and modification time have not changed.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path

from lxml import etree
from lxml import html as lhtml

from .i18n import tr

Progress = Callable[[str, int, int], None]

#: File extensions shown in the library.
EXTENSIONS = {".html", ".htm"}
#: How much of a file is read to find its title.
_HEAD_BYTES = 64 * 1024
#: Title of the page that batch export writes to the folder (see ``batch.render_index``).
_INDEX_TITLE = "Habr Exporter — "
_TITLE_SUFFIX = " / Хабр"

_CHARSET_RE = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([\w-]+)""", re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_DATA_URI_RE = re.compile(r"data:[\w/+.-]+;base64,[A-Za-z0-9+/=]+")

#: Captions and counters present on every saved page: a search for "рейтинг" must not find them all.
_SERVICE_CLASSES = (
    "article-meta",
    "author-badge",
    "caption",
    "card-counters",
    "card-sub",
    "comment-deleted",
    "comment-foot",
    "comments-title",
    "data-icons",
    "saved-from",
)
_SERVICE_XPATH = "//script | //style | //head | " + " | ".join(
    f"//*[contains(concat(' ', normalize-space(@class), ' '), ' {name} ')]"
    for name in _SERVICE_CLASSES
)
#: Tags that do not break a word: ``<b>H</b>abr`` is one word, ``<p>a</p><p>b</p>`` are two.
_INLINE_TAGS = {
    "a", "abbr", "b", "code", "del", "em", "font", "i", "ins", "mark", "s", "small", "span",
    "strike", "strong", "sub", "sup", "u",
}  # fmt: skip


@dataclass(slots=True, eq=False)
class LibraryFile:
    """A saved article."""

    path: Path
    title: str
    size: int
    mtime_ns: int
    #: Normalized title and file name (the latter may contain the article number).
    title_key: str = ""
    #: Normalized full text; ``None`` until :func:`load_texts` reads it.
    text: str | None = None


@dataclass(slots=True, eq=False)
class LibraryFolder:
    """A folder that contains articles, directly or in subfolders."""

    path: Path
    folders: list[LibraryFolder] = field(default_factory=list)
    files: list[LibraryFile] = field(default_factory=list)

    def iter_files(self) -> Iterator[LibraryFile]:
        """Yield all articles, including those in subfolders."""
        for folder in self.folders:
            yield from folder.iter_files()
        yield from self.files


def _noop(_message: str, _done: int, _total: int) -> None:
    pass


def _never() -> bool:
    return False


def normalize(text: str) -> str:
    """Prepare text for comparison: lower case, "ё" as "е", single spaces, no soft hyphens."""
    text = text.replace("\u00ad", "").casefold().replace("ё", "е")
    return " ".join(text.split())


def _decode(data: bytes) -> str:
    match = _CHARSET_RE.search(data[:4096])
    encoding = match.group(1).decode("ascii", "replace") if match else "utf-8"
    try:
        return data.decode(encoding, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def read_title(path: Path) -> str:
    """Return the page title, or the file name if there is none."""
    try:
        with path.open("rb") as file:
            head = _decode(file.read(_HEAD_BYTES))
    except OSError:
        return path.stem
    match = _TITLE_RE.search(head)
    title = " ".join(unescape(match.group(1)).split()) if match else ""
    return title.removesuffix(_TITLE_SUFFIX) or path.stem


def extract_text(markup: str) -> str:
    """Return the normalized searchable text of a page: the article, tags, authors, comments."""
    # Embedded images are megabytes of base64: without them parsing is many times faster.
    markup = _DATA_URI_RE.sub("", markup)
    # An encoding declaration in a str is an error for lxml.
    markup = re.sub(r"^\s*<\?xml[^>]*\?>", "", markup)
    if not markup.strip():
        return ""
    try:
        root = lhtml.document_fromstring(markup)
    except (etree.ParserError, ValueError):
        return ""
    for element in root.xpath(_SERVICE_XPATH):
        if element.getparent() is not None:
            element.drop_tree()
    for element in root.iter(etree.Element):
        if element.tag not in _INLINE_TAGS:
            element.text = f" {element.text or ''}"
            element.tail = f" {element.tail or ''}"
    return normalize("".join(root.itertext(etree.Element)))


def scan_library(
    root: Path,
    previous: LibraryFolder | None = None,
    progress: Progress = _noop,
    cancelled: Callable[[], bool] = _never,
) -> LibraryFolder:
    """Build the tree of saved articles in ``root``.

    Folders without articles, hidden folders, unfinished files of a running export and the
    ``index.html`` of batch export are left out. ``previous`` is the result of the last scan: its
    unchanged files are reused. After cancellation the tree holds what was found so far.
    """
    if not root.is_dir():
        raise FileNotFoundError(tr("library.no_folder", path=root))
    known = {file.path: file for file in previous.iter_files()} if previous else {}
    folders = {root: LibraryFolder(root)}
    found = 0
    for current, dirnames, filenames in os.walk(root):
        if cancelled():
            break
        path = Path(current)
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        folder = folders.setdefault(path, LibraryFolder(path))
        for name in filenames:
            if cancelled():
                break
            if name.startswith(("~", ".")) or Path(name).suffix.lower() not in EXTENSIONS:
                continue
            file = _scan_file(path / name, known)
            if file is None:
                continue
            folder.files.append(file)
            found += 1
            if found % 25 == 0:
                progress(tr("library.scanning", n=found), 0, 0)

    # Children come after parents in os.walk, so in reverse order every folder is already complete.
    for path, folder in reversed(folders.items()):
        folder.files.sort(key=lambda file: (normalize(file.title), file.path.name))
        folder.folders.sort(key=lambda child: normalize(child.path.name))
        if path != root and (folder.files or folder.folders):
            folders[path.parent].folders.append(folder)
    return folders[root]


def _scan_file(path: Path, known: dict[Path, LibraryFile]) -> LibraryFile | None:
    try:
        stat = path.stat()
    except OSError:  # deleted or renamed during the scan
        return None
    old = known.get(path)
    if old is not None and (old.size, old.mtime_ns) == (stat.st_size, stat.st_mtime_ns):
        return old
    title = read_title(path)
    if path.name.lower() == "index.html" and title.startswith(_INDEX_TITLE):
        return None
    key = normalize(f"{title} {path.stem}")
    return LibraryFile(path, title, stat.st_size, stat.st_mtime_ns, key)


def load_texts(
    files: list[LibraryFile],
    progress: Progress = _noop,
    cancelled: Callable[[], bool] = _never,
) -> None:
    """Read the texts of the articles that do not have one yet; cancellation keeps those read."""
    pending = [file for file in files if file.text is None]
    for number, file in enumerate(pending, 1):
        if cancelled():
            return
        progress(tr("library.indexing", done=number, total=len(pending)), number, len(pending))
        try:
            file.text = extract_text(_decode(file.path.read_bytes()))
        except OSError:  # the file is gone or locked: it is still found by title
            file.text = ""


def search(files: list[LibraryFile], query: str, *, full_text: bool = False) -> list[LibraryFile]:
    """Return the articles that contain every word of the query (as a substring, in any order)."""
    words = normalize(query).split()
    return [
        file
        for file in files
        if all(w in file.title_key or (full_text and w in (file.text or "")) for w in words)
    ]
