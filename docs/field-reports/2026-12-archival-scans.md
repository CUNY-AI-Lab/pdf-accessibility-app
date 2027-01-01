# Field report: archival scans, December 2026

We ran 51 archival documents through the production app on December 16–17, 2026. That was after the last commit on `main` (`706e8ac`, December 10), so what follows describes current behaviour. Six jobs ended in manual remediation. We finished all six outside the app, and every finished file passes veraPDF PDF/UA-1. The review of the rest found the problems below, worst first.

Code links point at `706e8ac`. The job IDs are listed at the end, so each finding can be reproduced.

## What we uploaded

Every document is a scan of paper, usually one image per page:

- Newspaper clippings: most were saved from Newspapers.com and carry that site's printed header and footer, in embedded fonts. One came from ABBYY Recognition Server.
- Theatre programs, scanned on a Mac (producer: macOS Quartz PDFContext).
- Two FBI files released under the Freedom of Information Act, on Alice Childress and Langston Hughes. The Hughes file is 556 pages of low-contrast photocopies, with handwriting, stamps and redactions. It is over the upload limits (300 pages, 75 image-heavy pages, 1000 MP of images). We uploaded it as eight parts of at most 75 pages, then merged the tagged parts.

## 1. Descriptions written for regions of a page scan never reach the PDF, and the job still reports compliant

On part 4 of the Hughes file (pages 211–280), we described 11 regions the app had hidden and corrected 7 others. We used "Edit multiple figure descriptions", then "Apply all descriptions". The reprocessed PDF had one Figure tag. Yet the job came back complete and compliant, and the "Verify figure descriptions" and "Describe figures that have no description" tasks were cleared.

Example: page 43 is a handwritten 1954 letter to J. Edgar Hoover (card "Hid figure 85"). Its OCR text reads `a a “Siege ae ee tt ete`. The output has no Figure on that page, so a screen reader gets the OCR text and nothing else.

Likely cause:

- [`tagger_content.py:759`](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/backend/app/pipeline/tagger_content.py#L759) runs `_scan_figure_overlay_targets`, the code that turns a region of a full-page scan into a clipped Figure. It runs only when `_text_runs_look_like_hidden_ocr_layer(text_runs)` is true for the page's own content stream.
- After OCRmyPDF, the page's own stream holds no text. This is page 43's whole content stream in the app's output:

  ```
  q … cm /OCR-OCWXlBEWDbbEPLacZfay_w Do Q
  /Artifact BMC q … cm /Im0 Do Q EMC
  ```

  The OCR text is inside the `/OCR-…` form XObject.
- With no text runs, [`tagger_content_geometry.py:525`](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/backend/app/pipeline/tagger_content_geometry.py#L525) returns False. The overlay is skipped, and the scan stays an Artifact.

Suggested fixes:

- When deciding whether a page is a scan under a hidden OCR layer, also count the text runs inside the page's `/OCR` form XObjects.
- Whatever the fix, keep the figure task open, and do not report compliant, while an approved description has no Figure in the output.

How we worked around it, in case it is useful as a test case:

- On each page with a description, we changed the scan's `/Artifact BMC` to `/Figure <</MCID 0>> BDC`.
- We added a Figure element, with the description as `/Alt`, first in that page's reading order.
- We gave the page a `/StructParents` entry in the ParentTree.

The extracted text was unchanged, and veraPDF PDF/UA-1 passed. This describes the whole page rather than a region, so the overlay is the better fix.

## 2. Unreadable pages and a handwritten letter were proposed as decorative

In the same job, the app proposed "mark decorative" for 48 regions. They included the full-page scans on pages 13–24, whose OCR is mostly noise, and the handwritten letter on page 43. Accepting those proposals would have left a screen-reader user nothing for those pages. One region it proposed hiding is a handwritten "BEST COPY AVAILABLE" note, which tells the reader why the page is hard to read.

Suggestion: before proposing "decorative" for a full-page scan, check the quality of its OCR. Where the OCR is poor, propose a short description such as "Page too degraded to read" instead.

## 3. Alt text misread handwriting, stamps and redaction codes

We checked the descriptions the app wrote for part 4 against the pages. Errors we found:

- **Passport application:** the date of birth was given as July 1, 1902 and the occupation as "Cantor". The form reads February 1, 1902 and "Author".
- **Signature block:** the FOIA exemption code (b)(7)(C) was given as "(6)(7)(C)".
- **1950s date stamp:** it was described as dated 1996.

Suggestions:

- Transcribe only text the model can read clearly.
- Mark facts read from handwriting as uncertain.
- Tell the model that FBI releases carry exemption codes such as (b)(6) and (b)(7)(C).

## 4. A Figure covering a whole clipping got the description of one region in it

Two of the Newspapers.com clippings had the same problem. The app tagged the whole clipping image as one Figure, but its alt text described only one region of it. On one, the alt text describes a Blumstein department-store advertisement, while the clipping's main content is a theatre review.

Suggestion: when a Figure's bounding box is the whole image, describe the whole image.

## 5. A dead text layer stops the app from running OCR

A three-page program scanned on a Mac had an invisible text layer (rendering mode 3). All 645 of its glyphs used code `0001` in a glyphless font, so nothing meaningful could be extracted.

- [`classify.py:132`](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/backend/app/pipeline/classify.py#L132) counts any text-showing operator with non-blank bytes as text.
- So `classify_pdf` returns `digital` (3 of 3 pages with text), and OCR is skipped. We re-ran `classify_pdf` from current `main` on the original file to confirm this.
- The job ended in manual remediation with 645 failures of rule 7.21.7 (ToUnicode).
- After we removed the layer and uploaded the file again, the app ran OCR. The new job was compliant and had real text.

Suggestion: treat a page whose text decodes to one repeated code, or to nothing through ToUnicode, as a page without text, so that it gets OCR.

## 6. Two font faults stopped jobs that could be fixed automatically

These four jobs went to manual remediation over font rules alone. Each passed the app's own "Check an externally repaired PDF" once repaired.

- **7.21.5, glyph widths (57–60 failures each, three Newspapers.com clippings).** The site's header and footer use embedded CIDFontType2 fonts (Rokkitt, DejaVu Sans), whose `/W` widths disagree with the font program's `hmtx`.
  - [`fonts/widths.py`](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/backend/app/pipeline/fonts/widths.py#L84) aligns program advances with `/Widths` for simple TrueType fonts, and with `/W` for CID-keyed CFF ([line 179](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/backend/app/pipeline/fonts/widths.py#L179)). It has no case for CIDFontType2.
  - We rewrote `/W` from `hmtx`, scaled to 1000/unitsPerEm and mapped through `/CIDToGIDMap`.
  - The approach `widths.py` already takes, setting the program's advances from `/W`, would keep the page layout untouched. Extending it to CIDFontType2 is probably the right fix.
- **7.21.6, glyph names (1 failure, the ABBYY clipping).** A TimesNewRomanPSMT `/Differences` array names the soft hyphen `uni00AD`. Renaming it to the Adobe Glyph List name `sfthyphen` passed.

## 7. Review workflow

- **The repaired-PDF check disappears once a job is complete.** "Check an externally repaired PDF" shows only while a job is in manual remediation ([`ReviewPage.tsx:292`](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/frontend/src/pages/ReviewPage.tsx#L292)). We needed it after the job completed, to check the fix for finding 1.
- **Saving one figure description reprocesses the whole job.** Batch editing ("Edit multiple figure descriptions") avoids that, but it is easy to miss.
- **Batch mode loses features.** The cards have no Keep or Undo, and drafts are listed only in the panel at the top.

## Smaller points

- **Uploads refused as invalid.** Five Newspapers.com downloads were refused as "File is not a valid PDF". The files begin with HTTP response headers, with `%PDF-` a few hundred bytes in. [`user-api.ts:273`](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/worker/src/user-api.ts#L273) requires `%PDF-` at byte 0, but PDF readers accept it anywhere in the first 1024 bytes.
- **Black-and-white scans grow.** The output re-encodes 1-bit scans at about 3.5 times their uploaded JBIG2 size. Re-encoding part 4's images as lossless JBIG2 took it from 13.7 MiB to 5.4 MiB.
- **Titles taken from OCR noise.** On degraded scans the document title comes from the first OCR line, for example "f z". [`select_document_title`](https://github.com/CUNY-AI-Lab/pdf-accessibility-app/blob/706e8ac/backend/app/pipeline/document_title.py#L209) ranks the prominent first-page block above XMP and Info metadata. A quality check on that block, or falling back to the file's existing title or name, would avoid this.

## Jobs

| File | What it is | Job | How it ended | Findings |
| --- | --- | --- | --- | --- |
| Doc5-1967-Holt-Obituary-TheVillager-Aug-31.pdf | Newspaper obituary (ABBYY) | `1d2eb191-9dc0-4cff-8dbe-8641d1871a40` | Manual remediation: 7.21.6 ×1 | 6 |
| Doc9-1954-Time of Storm-The_New_York_Age_Mar_6.pdf | Newspapers.com clipping | `6fd8a448-0dbf-4452-bc69-f978f26c1843` | Manual remediation: 7.21.5 ×58 | 4, 6 |
| Doc16-1955-Chekhov-Pergament-The_New_York_Age-Jun_25 copy.pdf | Newspapers.com clipping | `faa104d0-9874-4c1d-924c-ade79ca376ad` | Manual remediation: 7.21.5 ×60 | 6 |
| Doc18-1957-Land Beyond Review-The_New_York_Age_Apr_6 copy.pdf | Newspapers.com clipping | `7a7299a9-9485-412d-975b-95882025623e` | Manual remediation: 7.21.5 ×57 | 4, 6 |
| Doc-35-Mondays Heroes Program-ALP-SNY_extracted.pdf | Three-page program, dead text layer | `52129e9d-6b30-4cbd-8310-7ef171770fe3` | Manual remediation: 7.21.7 ×645 | 5 |
| Same, text layer removed | | `c2158818-891e-43d7-8cf1-191366ecc68c` | Complete, compliant | 5 |
| Doc50-hugheslangston-pdfs.part04-of-08.pdf | FBI file on Langston Hughes, pages 211–280 | `c3464148-9fb5-40d4-82b0-a517a7804e5d` | Manual remediation: 7.3 ×1; complete and compliant after review | 1, 2, 3 |
