# Phase 36 · Private document workspace

Use the verified owner's private Telegram chat or the existing authenticated web text chat. The backend needs its next normal startup and the web client needs its updated build. No startup scan runs. Type `workspace init` once to create the folder under the current Windows account's Documents directory. The path is `%USERPROFILE%\Documents\Friday Workspace`. Place copies of documents or project folders there. The system does not crawl the rest of the computer.

| Phase | Example | Result |
| --- | --- | --- |
| 36.1 | `workspace find quarterly targets` | Filename, approximate stem and text matches |
| 36.2 | `workspace summary notes.md` | Up to five selected excerpts |
| 36.3 | `workspace summary Results/Q1.xlsx` | Visible worksheet preview with stored values |
| 36.4 | `workspace organize` | Review moves of loose documents into PDF, Word, Sheets or Text |
| 36.5 | `workspace duplicates` | Groups by size and SHA-256, without deletion |
| 36.6 | `workspace project Demo` | File types, manifests, recognized package dependencies, likely entry points and test count |
| 36.7 | `workspace report Q1.pdf \| Q2.docx` | Review an unencrypted Word report in Reports |
| 36.8 | `workspace compare Q1.pdf \| Q2.docx` | Shared terms, distinct terms and sample numerical values |
| 36.9 | `workspace history` | Last 15 journal entries |
| 36.10 | `tests/test_phase36.py` | Temporary fixtures for file handling, private routing, rejection and recovery |

Use a literal vertical bar to separate two to four filenames. Reports can also use a single file. Use relative paths only. Project inspection never runs project code. The workspace does not pass file text to AI or execute instructions inside documents. Results are returned to the requesting chat. A Telegram reply may contain private excerpts. Only place documents intended for that chat in this folder.

## Approval and recovery

Review the entire move list or report input list. Use `workspace approve ID` within five minutes or `workspace cancel ID`. Organization moves at most 12 top-level documents per preview and skips project metadata. Existing destinations, links and modified inputs stop execution. A Word export is created exclusively. Keep the ID for `workspace undo ID`. Undo restores unchanged moved documents to their original locations. Undoing a generated report moves it to Undone. Empty category directories may remain. If interrupted, inspect history and undo a partial operation before retrying. Manifests are encrypted under the existing owner vault key. The source files and Word reports are ordinary local files.

## Limits

Supported documents are PDF, DOCX, XLSX, UTF-8 CSV, TXT and Markdown. Individual files are limited to 5 MiB. Directory discovery examines up to 1,500 entries and five nested levels. Content search previews up to 20 documents with a 24 MiB read budget. Duplicates use the same read budget. The scanner skips hidden and sensitive names, link targets and build directories. Summaries and comparisons work on previews, not exhaustive semantic analysis. Limits include the first 20 PDF pages, 200 CSV rows, six worksheets with 100 rows and 24 columns, and 60,000 characters. No OCR, formula recalculation or macros. A single dedicated worker handles workspace commands. Another concurrent request returns busy.
