# Sending PDFs from a script

Everything the upload page does goes through an HTTP API. With a personal CUNY
AI Lab API key, a script can use it too, for example to make a folder of course
readings accessible in one go. The PDFs are the same PDFs: they appear on your
Files page, count against your own model budget, and follow the same limits.

## A folder at a time

[`scripts/pdf_batch.py`](../scripts/pdf_batch.py) needs Python 3.9 or later and
nothing else.

```bash
export CAIL_API_KEY=sk-cail-p_...
python3 pdf_batch.py my-pdfs --out accessible
```

It includes folders inside `my-pdfs`, and saves results under the same names in
`accessible`: `reading.pdf`, its report `reading.pdf.report.html`, and, when
there is one, the web page version `reading.pdf.html`. Your own files are only
read.

- **Stop it at any time.** PDFs already sent keep going. The same command
  carries on, sends nothing twice, and picks up PDFs you have added or changed.
  What it knows is in `accessible/batch.json`. Run one copy at a time for each
  `--out` folder.
- **`--at-once 20`** is how many PDFs it keeps in line; it sends more as they
  finish. The app's limit is 50 for each person.
- **`--version quick`** uses the quick version. It costs much less, but makes
  more mistakes.
- **`--retry`** sends the PDFs that could not be finished again.
- It stops sending when your model budget is used up. Run it again once the
  budget resets.

At the end it says how many PDFs are ready, how many need your review, and which
could not be finished. The exit status is 0 when every PDF is ready, 1 when some
are not, and 2 when it stopped early.

## The API

The base address is `https://tools.ailab.gc.cuny.edu/pdf-accessibility/api`.
Send your key with every request:

```bash
curl -H "Authorization: Bearer $CAIL_API_KEY" \
  -H "Content-Type: application/pdf" --data-binary @reading.pdf \
  "https://tools.ailab.gc.cuny.edu/pdf-accessibility/api/jobs?filename=reading.pdf"
```

Keep the key out of code and shared files. Anyone who has it can use your budget
and open your PDFs.

| Request | What it does |
|---|---|
| `POST /jobs?filename=NAME.pdf` | Sends one PDF as the request body, with its `Content-Length`. Up to 100 MB. Add `&pipeline=standard` for the quick version. Answers 201 with `{"jobs": [job]}`. |
| `GET /jobs` | All your PDFs: `{"jobs": [...], "total": n}`. |
| `GET /jobs/ID` | One PDF, with its steps. |
| `GET /jobs/ID/download` | The accessible PDF. |
| `GET /jobs/ID/download/report.html` | The accessibility report. `/download/report` is the same as JSON. |
| `GET /jobs/ID/download/document.html` | The web page version, when `has_html` is true. |
| `DELETE /jobs/ID` | Deletes the PDF and its results. |
| `GET /budget` | `remaining_usd` and `limit_usd`, or null when they cannot be read. |

A job's `status` is one of:

| Status | Meaning |
|---|---|
| `queued` | In line. `ahead` is how many PDFs are before it. |
| `processing` | Being worked on. |
| `complete` | Ready. |
| `manual_remediation` | Ready to download, but some of it needs a person to check. |
| `failed` | Could not be finished. `error` says why. |

Finished PDFs are deleted after 48 hours, so download them before then. While
PDFs are waiting, ask for `GET /jobs` at least once a day: that keeps their
sign-in current. Every 15 seconds is often enough to follow progress.

Errors are JSON with the reason in `detail`, or in `error.message` when the
request never reached the app.

| Status | What to do |
|---|---|
| 400, 411, 413, 422 | The file or request is not acceptable. Sending it again will not help. |
| 401, 403 | The key is wrong, has expired, or belongs to someone without access. |
| 409 | It isn't ready yet, or can't be done right now. `detail` says which. |
| 429 | You have 50 PDFs in line. Send more as they finish. |
| 503 | The line is full for everyone, or the service is briefly unavailable. Try again later. |

If the connection drops during an upload, look for the file in `GET /jobs`
before sending it again. It may have arrived, and a second copy is charged too.
