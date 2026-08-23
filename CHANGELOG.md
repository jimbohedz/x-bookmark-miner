# Changelog

## v1.2.0

- Add a clean categorized `bookmarks_output.json` export.
- Redesign Markdown output with category links, readable titles, and collapsed details.
- Prevent scraped headings, separators, and table characters from breaking the document layout.
- Preserve category names stored by older versions and custom configurations.
- Add `--doctor` for a read-only setup check.
- Add two-stage fallback classification and `--recategorize-other`.
- Expand modern topic keywords and add Health & Wellness and Learning & Career.
- Give a clear warning when `config.yaml` exists without PyYAML.
- Ignore metadata keys and invalid values in custom category files.
- Move fake output to `example_output.md` so generated personal output does not dirty Git.
- Improve X video audio-format fallback handling.

## v1.1.0

- Add self-installing morning automation.
- Fix reply backfill, progress-file errors, timeouts, and Windows output handling.

## v1.0.0

- First public release.
