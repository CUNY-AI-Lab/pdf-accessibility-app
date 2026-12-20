# Model-led remediation

In this version a model decides how each page should be read aloud and changes the tags with
tools. Code still writes the PDF, and two models check the result against the page's picture
before a page passes.

It is off by default. Set `USE_MODEL_LED_HARNESS=true` to turn it on. It then replaces the
app's separate model steps for figures, tables, reading order, headings, title and bookmarks.
Text recognition, layout, tagging, the PDF/UA check and the fidelity checks stay as they are.

## How a document goes through

1. **Draft.** The tagger makes a file from the layout step's structure. The file is read back,
   so everything after this works from what a screen reader would speak and not from the plan.
2. **Pages.** Each page goes at its own pace. Documents over 16 pages are taken two pages at a
   time, and over 48 pages three at a time. A fixer gets the page's picture, the same picture
   with every element numbered, the spoken text, and any text that is never spoken.
3. **Check.** The file is made again and read back. Between full checks only the pages a change
   touches are made, so a fix on one page of a long document doesn't wait for the rest. The
   file's own checks and both reviewing
   models look at the same time. Reviewers see the page's picture and its spoken text, and are
   not told how the page was made.
4. **Fix again.** Every problem goes to a fixer, with what was tried before. This repeats until
   the page passes.
5. **Document.** The title, language, heading levels and bookmarks are settled the same way.
   Pages this changed are read again.

## When it stops

There is no limit on turns or rounds. Work ends only when it has stopped helping:

- A fixer that keeps making the same call from the same state is ended.
- A page with a problem that has had three rounds without getting better is put back to its best
  version. What is still wrong is named for a person.

A reviewer can be wrong. A problem that outlives a fix goes to the other model, which has not
seen it before and decides whether it is real. A fixer can also dispute a problem, which asks
for the same second reading.

## What the models can't do

- **Change how a page looks.** Pages are compared as pictures before and after.
- **Lose text.** A new reading order must list every element once. Silencing text needs a reason.
- **Correct the author.** A replacement that leaves out a word in the file's own text is sent
  back once, with the words it drops. Reviewers see the file's text beside whatever is spoken
  instead of it.
- **Leave a picture silent by accident.** A picture without text can't be turned into a table
  or a paragraph, which would drop its description. A picture without a description is a
  problem until it has one or is marked decorative.
- **Approve by failing to answer.** A review that can't be read is asked for again and never
  counts as a pass.

## How tables and lists are put right

- **Tables.** The layout step often runs rows together or puts text in the wrong column. A fixer
  can write the table out as HTML, the way the page prints it. Each word is then found on the
  page, and the cells are made from the file's own text. The HTML only says which words share a
  cell. If the page has words the fixer left out, nothing changes and it is told which ones.
- **Lists.** A list is whatever list items follow one another in the decided order. A heading or
  picture between two items ends one list and starts another.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `USE_MODEL_LED_HARNESS` | `false` | Turns this version on |
| `LLM_MODEL` | `inkling-2-small` | The fixer |
| `LLM_HARNESS_REVIEW_MODELS` | `inkling-2-small,deepseek-v4.1-flash-1214` | The reviewers |
| `LLM_HARNESS_FIXER_EFFORT`, `LLM_HARNESS_REVIEW_EFFORT` | `low` | How much each thinks first |
| `LLM_HARNESS_WORKERS` | `8` | Sections worked on at once |
| `LLM_MODEL_RPM_LIMIT` | `18` | Requests a minute to each model |

The Worker's relay has to allow every model named here (`PDF_RELAY_MODELS` in
`worker/wrangler.jsonc`).

Workers AI allows about 20 requests a minute to each model, shared by the whole account, which
sets much of the time a job takes. A DeepSeek reading that is still thinking after 60 seconds is
asked again without thinking.

## Where the code is

- `app/services/model_led_remediation.py`: the loop, the fixers and the reviewers
- `app/services/model_led_plan.py`: the document being changed, making the file and reading it back
- `app/services/model_led_tools.py`: the tools a fixer can call
- `app/services/table_writing.py`: finding the words of a written-out table on the page
- `app/services/model_led_review.py`: the accessibility rules both sides share, and the review prompts
- `tests/test_model_led_remediation.py`: what must stay true, tested without a model

## Testing it

`scripts/eval_harness_corpus.py` runs this step alone on documents whose layout is already saved.
`scripts/pipeline_bench.py` runs the whole pipeline and uses this version when
`USE_MODEL_LED_HARNESS=true`.
