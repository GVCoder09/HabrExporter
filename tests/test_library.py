"""Library of saved articles: scanning, text extraction and search."""

import os

import pytest

from habr_exporter.exporters import ExportFormat, ExportOptions, get_exporter
from habr_exporter.images import ImageMode
from habr_exporter.library import (
    extract_text,
    load_texts,
    normalize,
    read_title,
    scan_library,
    search,
)


def page(title, body=""):
    return (
        f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title} / Хабр</title></head>'
        f"<body>{body}</body></html>"
    )


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "articles"
    files = {
        "Яблоко.html": page("Яблоко", "<p>Про фрукты</p>"),
        "python/101 - Asyncio.html": page("Asyncio &amp; друзья", "<p>Цикл событий</p>"),
        "python/web/Django.htm": page("Django", "<p>Ещё один цикл</p>"),
        "python/index.html": "<title>Habr Exporter — Закладки @alice</title>",
        "python/~102 - Unfinished.html": page("Unfinished"),
        "empty/notes.txt": "text",
        ".git/hidden.html": page("Hidden"),
        "site/index.html": page("Своя страница"),
    }
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return folder


def titles(files):
    return [file.title for file in files]


def test_scan_builds_tree(root):
    library = scan_library(root)
    assert [f.path.name for f in library.folders] == ["python", "site"]
    assert titles(library.files) == ["Яблоко"]
    python = library.folders[0]
    assert titles(python.files) == ["Asyncio & друзья"]
    assert [f.path.name for f in python.folders] == ["web"]
    assert titles(library.iter_files()) == ["Django", "Asyncio & друзья", "Своя страница", "Яблоко"]


def test_scan_missing_folder(tmp_path):
    with pytest.raises(FileNotFoundError, match="Папка не найдена"):
        scan_library(tmp_path / "nowhere")


def test_rescan_reuses_unchanged_files(root):
    first = scan_library(root)
    load_texts(list(first.iter_files()))
    changed = root / "Яблоко.html"
    changed.write_text(page("Груша", "<p>Новый текст</p>"), encoding="utf-8")
    os.utime(changed, ns=(1, 1))
    (root / "python/web/Django.htm").unlink()

    second = scan_library(root, first)

    old = {file.path: file for file in first.iter_files()}
    new = {file.path: file for file in second.iter_files()}
    kept = root / "python/101 - Asyncio.html"
    assert new[kept] is old[kept]
    assert new[changed].title == "Груша"
    assert new[changed].text is None
    assert root / "python/web/Django.htm" not in new


def test_cancellation(root):
    assert not list(scan_library(root, cancelled=lambda: True).iter_files())
    files = list(scan_library(root).iter_files())
    calls = iter([False, True])
    load_texts(files, cancelled=lambda: next(calls))
    assert [file.text is not None for file in files] == [True, False, False, False]


def test_search(root):
    files = list(scan_library(root).iter_files())
    assert titles(search(files, "ДРУЗЬЯ asyncio")) == ["Asyncio & друзья"]
    assert titles(search(files, "101")) == ["Asyncio & друзья"]  # article number in the file name
    assert search(files, "цикл") == []
    assert len(search(files, "  ")) == len(files)
    load_texts(files)
    assert search(files, "цикл") == []
    assert titles(search(files, "цикл", full_text=True)) == ["Django", "Asyncio & друзья"]
    assert titles(search(files, "еще django", full_text=True)) == ["Django"]


def test_unreadable_file_is_found_by_title(root):
    files = list(scan_library(root).iter_files())
    files[0].path.unlink()
    load_texts(files)
    assert files[0].text == ""
    assert titles(search(files, "django", full_text=True)) == ["Django"]


def test_title_fallbacks(tmp_path):
    path = tmp_path / "Имя файла.html"
    path.write_text("<p>no title</p>", encoding="utf-8")
    assert read_title(path) == "Имя файла"
    path.write_bytes('<meta charset="windows-1251"><title>Привет</title>'.encode("cp1251"))
    assert read_title(path) == "Привет"
    path.write_bytes('<meta charset="nonsense"><title>Привет</title>'.encode())
    assert read_title(path) == "Привет"
    assert read_title(tmp_path / "missing.html") == "missing"


def test_extract_text_words_and_images():
    text = extract_text(
        "<?xml version='1.0' encoding='utf-8'?><html><body><p>Пер<b>вый</b></p><p>второй</p>"
        '<img src="data:image/png;base64,QUJDsecret="><script>evil()</script><!-- note --></body>'
    )
    assert text == "первый второй"
    assert extract_text("") == ""
    assert extract_text("<!-- only a comment -->") == ""
    assert normalize("Ёл\u00adка\u00a0 И  ель") == "елка и ель"


def test_text_of_exported_article(article, tmp_path):
    path = tmp_path / "article.html"
    options = ExportOptions(format=ExportFormat.HTML, image_mode=ImageMode.LINK)
    get_exporter(ExportFormat.HTML).export(article, path, options, None)
    library = scan_library(tmp_path)
    load_texts(library.files)
    file = library.files[0]
    assert file.title == article.title
    comment = next(c for c in article.iter_comments() if c.author)
    for word in (article.author.alias, article.tags[0], comment.author.alias):
        assert normalize(word) in file.text
    for caption in ("количество просмотров", "сохранено с", "в закладках", "карма"):
        assert caption not in file.text
