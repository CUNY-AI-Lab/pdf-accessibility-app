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
this tree, but adds its own announcements and navigation.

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
   (`backend/eval/screen_reader/nvda/read_pdfs.mjs`). It does this in two
   viewers that follow tags: Chrome with its experimental `PdfTags` feature
   turned on, and Firefox, whose PDF viewer (pdf.js) maps tags to ARIA roles
   by default. Then it compares the speech with the intended readings and
   fails when any part of any document falls more than 0.02 below its floor
   in `backend/eval/screen_reader/baseline-<viewer>.json`.

The transcripts and reports are kept as the run's `nvda-transcripts`
artifact for 30 days. NVDA is set not to start reading when a document opens
and to put up to 250 characters on a browse-mode line; everything else is
NVDA's default, so its extra words include the names it speaks for symbols
("slash", "dot", "bullet").
The parser knows NVDA's English announcements ("heading, level 2", "graphic",
"list, with 4 items", "table, with 9 rows and 4 columns") and starts reading
at the first page landmark, after the viewer's toolbar.

When a change to the tagger is meant to change what NVDA says, download the
reports from the run, check the transcripts, and set the floors in the
baseline files to the new part scores.

### Viewers left out

- **Adobe Acrobat Reader**, the reference viewer for PDF screen-reader users,
  installs unattended (`choco install adobereader`), but the install accepts
  Adobe's license agreement (the package passes `EULA_ACCEPT=YES`). Whether
  the Lab accepts it for a CI runner is a decision for the Lab, so the
  workflow does not install Reader.
- **JAWS** needs the licensed JAWS Inspect for automation.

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
