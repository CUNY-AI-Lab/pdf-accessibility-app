# Screen-reader testing

Two automatic checks compare what a screen reader presents from a tagged PDF
with the reading the tags intend. Nobody listens; both run unattended.

- **PDFKit (macOS):** what Apple's PDFKit, the engine behind Preview, exposes
  to VoiceOver. Runs on any Mac, on any number of PDFs, in seconds per
  document. Use it on evaluation outputs before and after a change.
- **NVDA (Windows, GitHub Actions):** what NVDA, a real screen reader, says
  when it reads three public test PDFs line by line and moves through them by
  heading. Runs weekly and on demand.

## What is compared

The intended reading comes from the tag tree: the text a tag-following
screen reader hears (`backend/app/services/structure_text.py`, the same
reading the evaluation scores), and the headings with their levels, Figure
descriptions (`/Alt`), list items with their labels (`Lbl`), and table cells
with their rows and columns.

`backend/scripts/screen_reader_compare.py` compares it with what the screen
reader presents and scores each part from 0 to 1:

| Part | Score | Mismatches listed |
|---|---|---|
| text | F1 of the words read, as a multiset | missing words, extra words |
| order | share of the shared words read in the intended order | words read out of order, runs of three or more as order inversions |
| headings | F1 of headings with the intended text and level | missing, extra, level differs |
| figures | share of described Figures whose description is presented | descriptions not spoken, images presented without a description |
| lists | share of list items presented as items, with their label | items missing, labels lost (NVDA: lists whose announced size differs) |
| tables | share of cells presented in the intended row and column (NVDA: tables whose announced size matches) | tables missing, size differs |

A document's score is the mean of the parts that apply to it. Words are
compared after Unicode compatibility normalization (ligatures to letters),
in lower case, without punctuation, with words hyphenated at a line end
joined, and with inner capitals split as NVDA speaks them ("DocEng" as "Doc
Eng").

## PDFKit check (macOS)

```bash
cd backend
PYTHONPATH=. UV_NO_CONFIG=1 uv run --frozen python scripts/screen_reader_check.py pdfkit \
    <pdf or folder>... --out report.json
```

A folder is searched for PDFs at any depth, and each document is named by
its path inside the folder. `scripts/pdfkit_reading.py` loads each PDF into
an unshown PDFKit view in its own process and dumps the accessibility tree;
`uv run --script` installs PyObjC for it outside the backend's lock file.
Reading a process's own accessibility objects needs no macOS permission. A
document PDFKit takes longer than `--timeout` seconds (default 300) to expose
is reported as failed.

To compare two versions of the tagger, re-tag the evaluation's saved inputs
with each (`scripts/retag_bench.py`; set `LLM_API_KEY` to any value) and
check both output folders:

```bash
PYTHONPATH=. UV_NO_CONFIG=1 uv run --frozen python scripts/screen_reader_check.py pdfkit \
    <bench>/retag_before --out before.json
PYTHONPATH=. UV_NO_CONFIG=1 uv run --frozen python scripts/screen_reader_check.py pdfkit \
    <bench>/retag_after --out after.json --against before.json
```

`--against` lists every document whose score changed by 0.005 or more and
every total that changed. The JSON report holds each document's part scores,
counts and up to eight examples of each kind of mismatch.

PDFKit is close to, not the same as, VoiceOver in Preview: VoiceOver reads
this tree, but adds its own announcements and navigation. The check reads a
paragraph's own value. PDFKit also splits each paragraph into runs, but the
runs can overlap and repeat lines (on 196 evaluation outputs, reading runs
instead gave about 227,000 extra words). Whether VoiceOver speaks the
paragraph or its runs has not been checked with VoiceOver itself.

## NVDA check (Windows)

`.github/workflows/screen-reader.yml` runs every Monday and from the Actions
tab (workflow dispatch; GitHub offers dispatch only for workflows on the
default branch). It has two jobs:

1. **Tag** (Ubuntu): re-tags the saved inputs in
   `backend/eval/screen_reader/inputs/` with the checked-out tagger and writes
   their intended readings (`screen_reader_check.py intended`).
2. **Read with NVDA** (Windows): installs a portable NVDA through
   [Guidepup](https://www.guidepup.dev/) (`@guidepup/setup`), opens each PDF,
   and records what NVDA says for each Down Arrow from the top of the
   document and for each H (next heading)
   (`backend/eval/screen_reader/nvda/read_pdfs.mjs`). It does this in three
   viewers that follow tags: Adobe Acrobat Reader, Chrome with its
   experimental `PdfTags` feature turned on, and Firefox, whose PDF viewer
   (pdf.js) maps tags to ARIA roles by default. Then it compares the speech
   with the intended readings and
   fails when any part of any document falls more than 0.02 below its floor
   in `backend/eval/screen_reader/baseline-<viewer>.json`.

The transcripts and reports are kept as the run's `nvda-transcripts`
artifact for 30 days. NVDA is set not to start reading when a document opens
and to put up to 250 characters on a browse-mode line; everything else is
NVDA's default, so its extra words include the names it speaks for symbols
("slash", "dot", "bullet").
The parser knows NVDA's English announcements ("heading, level 2", "graphic",
"list, with 4 items", "table, with 9 rows and 4 columns") and starts reading
at the first page landmark, after the viewer's toolbar. Each transcript also
keeps what NVDA said while the document opened and the titles of the open
windows, and the artifact holds a screenshot of each opened document.

### Acrobat Reader

The workflow installs Reader with `choco install adobereader` (a pinned
package version). The package's silent install accepts Adobe's license
agreement (`EULA_ACCEPT=YES`), which the Lab approved for this test machine.
`backend/eval/screen_reader/nvda/acrobat_setup.ps1` then sets machine
policies from Adobe's Preference Reference before Reader first starts:
Protected Mode off (`bProtectedMode`), the default PDF handler locked, and
no first-run tour, What's New screen, upgrade messages, online services or
notifications. It also stops two prompts that the first runs showed over
every document: the Accessibility Setup Assistant, which Reader opens the
first time it runs with a screen reader (`iWizardRun`, from an Adobe
community answer), and the question whether to make Reader the default PDF
application (`iAppDoNotTakePDFOwnershipAtLaunch`, also from Adobe's
community forum). Reader's reading preferences stay at their defaults,
under which it follows the tags ("Override the reading order in tagged
documents" is off).

For every viewer, the script waits until the viewer's window shows the
document's title. If another window of the viewer is then in front, such as
a dialog, it presses Escape, then Alt+F4, and looks again after each.

When a change to the tagger is meant to change what NVDA says, download the
reports from the run, check the transcripts, and set the floors in the
baseline files to the new part scores.

### Viewers left out

**JAWS** needs the licensed JAWS Inspect for automation.

## First results (main at 0c4f922, 2026-12-19)

| Viewer | ref_invoice | ref_academic_abstract | ref_brochure |
|---|---|---|---|
| Chrome, NVDA | 0.861 | 0.733 | 0.723 |
| Firefox, NVDA | 0.966 | 0.991 | 0.926 |

Chrome gives NVDA no heading levels, presents the abstract's "ABSTRACT"
heading as a link, and does not announce the invoice's logo or the
brochure's PDF Association logo. Firefox announces heading levels, every
description and table column headers; its remaining mismatches are words
NVDA speaks for symbols ("dot", "at", "slash"), which also make four
brochure headings ("Using PDF/UA", spoken "Using PDF slash UA") fail to
match. The pdfium reading the evaluation uses runs some words together
("bearthis"), so a few words count as missing in every viewer.

On the 196 evaluation documents, re-tagged by the same commit, the PDFKit
check scored 195 (one 33-page scan took PDFKit more than 300 seconds): mean
score 0.949, median 0.983. Part means: text 0.946, order 0.991, headings
0.927, figures 0.898, lists 0.973, tables 0.951. PDFKit did not present 267
of 1,998 Figure descriptions. In 103 of them another Figure on the same page
draws the same image (regions clipped from one image), and in 39 the
Figure's content is in a Form XObject; the other 125 have no cause found
yet.

## Test documents

The three documents are from the PDF/UA Reference Suite 1.1 by the PDF
Association (<https://pdfa.org/resource/pdfua-reference-suite/>), "freely
available under a CC-BY 4.0 license": `PDFUA-Ref-2-02_Invoice.pdf`,
`PDFUA-Ref-2-03_AcademicAbstract.pdf` and `PDFUA-Ref-2-06_Brochure.pdf`.
They were changed: their tags were stripped (`scripts/strip_accessibility.py`)
and the app's pipeline captured what its tagger is given (`input.pdf`,
`structure.json` from Docling, and in `arguments.json` the figure
descriptions a vision model wrote; `capture.json` names the versions). The
workflow tags them again on every run. Re-tagging does not replay the font
repairs the pipeline makes afterwards.
