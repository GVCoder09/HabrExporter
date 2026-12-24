# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions use the `MAJOR.MINOR` format (for example `1.2`): the major number changes on incompatible changes, the minor one on everything else.

## [Unreleased]

## [1.2] - 2026-12-24

* Added the "Library" tab: choose a folder with saved HTML articles to see its subfolders and articles, search them by title or full text, and read them in the app ([#5](https://github.com/GVCoder09/HabrExporter/issues/5)).

## [1.1] - 2026-12-24

* Fixed batch export of bookmarks and author's articles, which failed with HTTP 400 after a change in the Habr API.
* Habr merged posts and news into articles: an author's articles are now loaded as a single list, and the "Новость" label is gone from exported files. Old links to posts and news still work.

## [1.0] - 2026-10-18

First public release.

* Save a Habr article with comments and images as PDF, HTML, DOCX, EPUB, FB2, Markdown or JSON.
* Batch export of a user's bookmarks, an author's articles, or a list of links from a file.
* PyQt6 window with preview, command-line mode (`habr-exporter-cli`), Russian and English interface.
