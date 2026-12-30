# Model-led remediation

In this version a model decides how each page should be read aloud and changes the tags with
tools. Code still writes the PDF, and the result is read twice against the page's picture
before a page passes.

Uploads use it unless they ask for the quick version (`?pipeline=standard`), which the upload
page has a checkbox for. That holds while the Worker's `MODEL_LED_JOBS` is `on`; with it off,
every upload gets the quick version. The Worker hands out five model-led jobs at a time
(`modelLedAtOnce`), so one of the six places stays free for quick uploads and review changes, and
three at a time for one person (`modelLedPerPerson`). A runner used without the Worker needs
`USE_MODEL_LED_HARNESS=true`.

It replaces the app's separate model steps for figures, tables, reading order, headings, title
and bookmarks. Text recognition, layout, tagging, the PDF/UA check and the fidelity checks stay
as they are.

## How a document goes through

1. **Draft.** The tagger makes a file from the layout step's structure. The file is read back,
   so everything after this works from what a screen reader would speak and not from the plan.
2. **Pages.** Each page goes at its own pace, all at the same time. A fixer gets the page's
   picture, the same picture with every element and form field numbered, the spoken text, and any
   text that is never spoken. Pictures show form fields as a PDF reader does, with their boxes and
   what is already in them. A reviewer gets the fields numbered in a second picture, to see whether
   each name belongs to the field it is on.
3. **Check.** The changed pages are made again and read back. The file's own checks run, and a
   reviewer compares the page's picture with its spoken text, without being told how the page
   was made. When it finds nothing, the page is read a second time, and that reading asks how the
   page is set out: lists inside lists, lines that end where the author ended them, table headers,
   headings, boxes and descriptions. Asked only to compare words, a reviewer passed most of those.
   Of twelve readings each in December 2026, it now catches a flattened list in 12 (it was 3), code
   or verse run together in 12 (3 and 5) and a missing header column in 4 to 10 (0). Anything only
   the second reading finds is checked once more before a fixer gets it. The second reading isn't told
   what was reported before: with that in front of it, it caught the flattened list in 18 of 24. Whoever
   checks its reports is told, and says whether one would undo an earlier fix. When a page has changed,
   that check is made again, and is told if the page is no longer read the way the report quotes it.
   Without that, it went by the quote and called a mended list still flat in 12 of 24 (3 with it). The
   PDF/UA check needs the whole file, so it runs when everything else has passed.
4. **Fix again.** Every problem goes to a fixer, with what was tried before. This repeats until
   the page passes.
5. **Document.** The title, language, heading levels and bookmarks are settled the same way. This
   starts when every page has been fixed and read once, so a page that takes longer doesn't hold it
   up. The second reading waits until every page is done. Pages this changed are read again.
   Each page is fixed on its own, so a running footer can end up silent on some pages and spoken on
   others. Whoever works on the whole document is given a list of those, and whoever works on one
   page is told which of its text is printed in the same place on other pages. In the same way, pages
   of one long list of names can come out as 180 paragraphs on one and a single paragraph on the
   next. Once every page is done, the document's reviewer is told how many of each kind of thing each
   page has, and what was wrong with how a page was put together before it was fixed. Where pages alike
   are spoken in different ways it reports the ones a listener is served worse by, even if that is most
   of them. Told only to go by most, it had the one page of three that was right made like the other
   two, and it and that page's reviewer went on undoing each other. What it says of the order, a list
   or a table of one page goes to that page's fixer, who has the page's words in front of it, and
   pages are worked on side by side. Whoever looks after the whole document sees each page small; given
   five pages with their columns mixed in December 2026, it left all five for a person. A fixer can look at
   any page, and change only its own. A table that runs
   over pages has one header row, the one it began with, and one header column, as a fixer of any
   of its pages last said.
   `undo` takes back what a fixer's last reply changed, and again the one before. On a page that another
   fixer has worked on since, only what is still as that reply left it goes back. `bulk_update_elements`
   needs a type or words to go by. In a December 2026 trial the document's fixer gave it only a range of
   pages, silenced 42 of 45, saw it at once and could not put them back; making them again cost almost as
   much as the whole file had. A fixer of the whole document is also told, as a page's is, of words that
   its changes to a page left unspoken.
   A reviewer is told that a reason for silence is only what the fixer gave. In that trial one passed a page
   that said nothing but its heading, because the reason said the words were in other elements.
   After a change, a fixer is shown only what is different, as lines gone and lines new, and can ask
   for the whole page with `inspect_pages`. All that it was shown stays in the conversation and is
   paid for again with every turn. In December 2026 trials sending a changed page whole took about
   2.5 times the text.

## When it stops

There is no limit on turns or rounds. Work ends only when it has stopped helping:

- A fixer that keeps making the same call from the same state is ended.
- A page with a problem that has had three rounds without getting better is put back to its best
  version.
- A fixer that says a problem is real but beyond its tools or its page is done with it.

Once every page is finished, what is left on a page in either of those ways goes to a fixer who can
change that page and the ones on either side. Fixers keep to one page only because others are at
work on the rest. What is still wrong after that is named for a person.

A reviewer can be wrong. A problem that outlives a fix gets a fresh look, from a reviewer that is
only asked whether it is real. A fixer can also dispute a problem, which asks for the same look.
If fixing it would undo an earlier fix to the same words, or to how the same page is put together,
that look decides between the two, and
the decision stands for the rest of the job. A decision made about the whole document counts for the
page it named. A report of the same kind that quotes the same words about another page gets the same look,
because what is printed on every page is what reports on quite different things quote: in a December 2026
trial, 15 pages with two columns heard mixed were dropped, unseen by anyone, because a running header they
all quoted had been decided to be no problem. A report about spelling or missing words is judged
with a close-up and the file's own letters, because a model reads past an author's misspelling.

## What the models can't do

- **Change how a page looks.** Pages are compared as pictures before and after.
- **Lose text.** A new reading order must list every element once. Silencing text needs a reason.
- **Correct the author.** A replacement that leaves out a word in the file's own text is sent
  back once, with the words it drops. Reviewers see the file's text beside whatever is spoken
  instead of it.
- **Leave a picture silent by accident.** A picture without text can't be turned into a table
  or a paragraph, which would drop its description. A picture without a description is a
  problem until it has one or is marked decorative. So is a description, or any other words a
  fixer gave, that the finished file never speaks, down to one replaced word.
- **Hide text behind a picture unseen.** The layout step can take a poster, or a page of tables,
  for one picture. The fixer is shown the text the file has inside it from the start, and
  is asked once how a listener should take each such picture in. Before that question, its first
  move was a description in 34 of 36 trials on tables in pictures, and many stayed one. Text left in a
  decorative picture is spoken until a fixer says with `keep_silent` why it shouldn't be. When a
  description is heard in place of that text, the fixer and the reviewers are told which of the
  picture's words are not in it. Reviewers are also told that the file has those words, so they
  can ask for text or a table where a description isn't enough.
- **Approve by failing to answer.** A review that can't be read is asked for again and never
  counts as a pass.

## How tables, lists and text are put right

- **Tables.** The layout step often runs rows together or puts text in the wrong column. A fixer
  can write the table out as HTML, the way the page prints it. Each word is then found on the
  page, and the cells are made from the file's own text. The HTML only says which words share a
  cell. Printed words the fixer left out are never dropped: one between two words of a cell stays
  there, and the fixer is told it is still spoken; for any other, nothing changes until the fixer
  writes it or sends the same table again. `replace_words` is what makes words silent.
  In a scan the file's text is only what a machine read from the picture, so there a cell says what
  the fixer wrote. The table is made at once, and the fixer is told which words that changed. Where
  it wrote nothing in place of a word that was read, that one cell keeps what it had until the fixer
  answers for it. Words the machine misread are matched to the most similar word written near them.
  A cell with several paragraphs or items says what was written for each of them.
  A cell it read nothing in is heard for the part of the picture where its row and column put it.
  Where it drew one cell's words over the next cell's, a box can't tell them apart, so each cell keeps
  the points its own letters are drawn at.
  Several tables can be written in one call, in the order they are read, whether they are printed one
  below the other or side by side.
  A title printed with a table is an element of its own, of type `caption`.
  A list inside a cell is written with `<ul>` and `<li>`, and becomes a real list in that cell,
  as does a list inside its items. A heading in a cell is written with `<h1>` to `<h6>`,
  separate paragraphs with `<p>`, and a table printed inside the cell with a `<table>` of its
  own. A list or table in a cell that a page break cuts is one list or table in the file.
  Once the file is made, the fixer is told of any cell whose words it has in another order than
  they were written in.
  `update_cells` takes one cell, or several, written the same way. Cells written in one call share
  their words, so a word in the wrong cell moves when both are written. Words
  of the old table that the new one doesn't have become elements of their own. Words the file has no text for, such as a check mark
  drawn as a shape or a row a scan's text recognition missed, are first made an element with
  `add_drawn_element` and then written in their cell like any others.
  Unlike printed words, they can leave again: written without them, a table or cell lets them go,
  and they become an element of their own. The app reads part of a picture aloud only where the
  picture is opaque, so a box over two pictures, such as a screenshot and its shadow, is matched to
  the opaque one.
- **Words that stay silent.** After each change the file is made again, and the fixer is told at
  once of any words it gave that the file does not say.
- **Repeated headers.** A table's header printed again where the table goes on is silent. The two are
  compared column by column, since a label can stand in another of the header's rows the second time.
- **Words.** `replace_words` changes some words of an element and `mark_language` marks some as
  another language. The two work on the same words: a corrected word inside a French title is
  read in French, where it stands. An element's `actual_text` replaces all its words as one
  piece, so it is refused where it would swallow a link or a language mark, or move a form field
  to after all the words, and the fixer is told to use `replace_words`. Neither needs the row and
  column of a table's cell when only one cell has the words. Words a computer read from a scan can be
  given back as they are, which says they are right. Where a replacement has nothing in the place
  of some of them, the fixer is asked once whether the picture shows any.
- **Corrected words that are divided.** A replacement stays with the letters it is for. When those end
  up in two elements, cells, or paragraphs of a cell, each says its own share. Said whole, the
  replacement was heard twice in a cell split in two, and no edit could mend it. What is kept
  with a replacement is what the file prints there, also when the fixer gives the words as they are heard.
- **Drawn words over the file's own.** Where words added for a picture lie over text the file also
  has, a listener hears the added ones only.
- **What a reply says.** A change that alters nothing is answered with what is heard there now, and
  each part of a split element with what that part says. A listener hears an element's `actual_text`
  and not its own words, so a split shares it out between the parts. A fixer that was told only
  "done" or "it was like this already" believed the page was right.
- **Raised figures.** A screen reader says 10³ as "103". Figures and letters printed small and
  raised are found by their size and the line they stand on, and those still heard as if they were
  on the line are listed for the fixer and the reviewers. They decide which change what is said, as
  a power does and the mark of a note does not. Letters behind a scan are left out: their sizes are
  a computer's guess.
- **Form fields.** Fields with the same name are pointed out, since a listener who hears "Employer
  name" three times can't tell which is which.
- **Lists.** A list is whatever list items follow one another in the decided order. A heading or
  picture between two items ends one list and starts another.
  An item's level says how deep its list is, so a list can sit inside another.
  Lines given a level belong to the item they are read after, in the order they are read, whatever
  order the file draws them in.
  A level can go unheard, as when an equation between a question and its choices ends their list. The
  fixer is told so, with what stands in the way and what would let the list go on (`level_in_the_file`).
  A list goes on over a page break when nothing is read between its items. The layout step groups
  items a page at a time, and in 42 sample documents with items on both sides of a break, about 36
  were one list. Two of its groups on the same page stay two lists. A fixer can say otherwise for
  either (`begins_list`), and a reading shows `<new list>` where a second list begins straight after
  the first, as a screen reader would announce it, and `<list continued>` where one goes on from an
  earlier page. Before that second mark, reviewers asked for a cue, and the only one a fixer could
  give was to make the item the rest of the one before.
- **Headings and bookmarks.** The bookmarks are the headings unless a fixer lists others. In 59 lists
  from trials, 610 of 660 entries only repeated a heading, and went out of date when the heading
  changed. So an entry with a heading's words belongs to that heading and changes with it, and a list
  that says what the headings say is not kept. The PDF/UA rules allow no heading before the first
  level 1 and no skipped levels, so a heading can come out at another level than a fixer gave it. The
  fixer is told that level and why, for a heading in a table cell too, and so is the reviewer.
- **Over a page.** A table or text can be said to continue from the page before or on the next one,
  and is then one table or paragraph over both pages. A page break belongs to both of its pages, so
  the fixer of either can say so, or that it isn't so, and what is said last counts. The two
  directions are separate fields: with one called `continues`, 10 of 53 joins in December 2026
  trials were set on a page's last text, and so joined it to the page before. A table row cut by the
  page break can be said to be one row too. A table goes on only from one that ends its page: text
  after it means it ended there. The rest of a list
  item looks like a paragraph to whoever sees only its page, so between those two the first part
  says which the text is; any other type begins a new text. A list item said to be the rest of a
  paragraph is refused with the reason, as it can't be both. What a fixer says holds from when the page allows it, since the
  fixer of the other page may be about to put that right. The tagger's own rules for all this apply only when nobody has
  said. Fixers and reviewers of a page are shown how the page before it ends and how the next one
  begins, so they can tell a new paragraph from the rest of one.
- **In two columns.** Text with several boxes is read in the order of its boxes, whatever order the
  file draws them in. Elements that are joined are read in the order given.
- **Where letters stand.** A word belongs to the element whose box holds the middle of its letters.
  Letters are placed on the line they are written on, not by how deep the font says its deepest
  symbol goes. Word's old heading font, Cambria, says two and a half letters, and its headings were
  read two lines too low.
- **Drawn twice.** Text drawn again over itself to look bold is tagged once, and the second copy is
  left out of what is read.
- **Replaced words.** Words spoken in place of some of an element's own stay with those letters when
  the element is split, joined or written into a table.
- **Hyphens at a line end.** A tagged PDF has to say which hyphens are only there because the line
  ends (ISO 32000-1, 14.8.2.2.3), and most files don't. While the draft is made, the model is given
  every such word once and writes it as it would be in the middle of a line: "student-created",
  "evaluation". Those without the hyphen are spoken whole. A word it leaves out keeps the hyphen.
- **Accents.** An accent drawn as a character of its own is read with the letter it sits over.
  Only that word is respelled, so the rest of the text can still be changed.
- **Links.** Links to the same place with nothing between their words are one link, as when a link
  runs over a line. So is a link with no words beside one that has them. A link in a footer that
  stays silent is still announced, once, by its label: every link has to stay in reach.

## After the reviewers finish

The finished plan is tagged, checked by veraPDF and compared with the upload. What a listener hears
stays as the reviewers left it (`app/services/settled_plan.py`):

- No model is asked about the plan's words, tables or reading order again. The advisory notes on
  suspicious words and complex tables cover only pages that didn't pass the review.
  A model can still be asked which character a font fails to name, and its answer is treated as a
  font repair.
- A font repair is kept only when every page still sounds the same: words, order, headings, lists,
  table headers, links and descriptions. Text recognition isn't run again, since it would replace the
  words that were checked. In 171 files from earlier tests, 48 needed a font repair, and all 49
  repairs that were kept left the reading as it was (December 2026).
- Problems the reviewers left open stay with the plan, so the file is held for a person.
- When a person changes a description, tagging starts from the same copy of the file the models
  worked on, which may have characters repaired that the upload lacks.

A file that would need a different repair to meet PDF/UA is held.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `MODEL_LED_JOBS` (Worker) | off when unset; `on` in production | `on` gives uploads this version unless they ask for the quick one |
| `USE_MODEL_LED_HARNESS` | `false` | Turns this version on for every job |
| `LLM_MODEL` | `inkling-2-small` | The fixer |
| `LLM_HARNESS_REVIEW_MODELS` | `inkling-2-small,inkling-2-small` | Who reads each page, in turn. A model named twice reads twice |
| `LLM_HARNESS_JUDGE_MODEL` | empty | Who decides whether a reported problem is real. Empty: a reader that did not report it |
| `LLM_HARNESS_FIXER_EFFORT`, `LLM_HARNESS_REVIEW_EFFORT` | `low` | How much each thinks first |
| `LLM_HARNESS_WORKERS` | `24` | Requests each model may have open at once for one document |
| `LLM_MODEL_RPM_LIMIT` | `0` | Requests a minute to each model; 0 sets no pace |

The Worker's relay has to allow every model named here (`PDF_RELAY_MODELS` in
`worker/wrangler.jsonc`).

Cloudflare publishes a limit of 20 requests a minute to each model, shared by the whole account,
but allowed far more when tested in December 2026: a first burst of about 85 Inkling requests,
then about 80 a minute. Each answer took about 2 seconds however many were open, so a long
document's time is mostly its number of requests over that rate. When Cloudflare does refuse a
request, every request to that model waits before trying again. 

Everything asked about one page, by its fixers and its readers, goes under one name in
`X-CAIL-Session-Id`. The Gateway turns it into Cloudflare's session affinity, so those requests
reach the same copy of the model, and what it has already read costs a third as much. Without a
name, four of 18 turns in a December 2026 test were charged in full; with one, none were.

Answers are streamed. A model still thinking after four minutes, with nothing of its answer
begun, is asked again to think less, which for Inkling 2 Small is only a request. An answer that
has begun may take as long as it needs: writing out a page of large tables takes most of a minute.

Pictures of pages are 2,200 pixels on their longer side. From one that size Inkling 2 Small copied
every number we asked for from two dense pages of tables; at 1,210 it got a third of the rows
wrong or more, and thought for longer (December 2026). The picture with each element numbered has
to be that size too: at 1,100 it put 7% of a table's and a program's numbers on the wrong words,
against none. `zoom` draws an element, or any part of a
page, just as large. A conversation holds up to 17 or so, so the Worker relays requests of up to
16 MiB, the Gateway's own limit. Above `LLM_MAX_REQUEST_BYTES` the client shrinks every picture in
a request, which blurs them.

Everything said in a conversation, including all the model thought, is read and paid for again at every
turn. So once reading again what has been added since the opening costs more than the opening did,
the model writes a note on what it tried and learned, and starts again with that note and the page as
it is now. In the 29 test files that happens to 17 of 2,693 conversations, in which 14% of what the
fixers cost was spent (December 2026). One with 16 more pictures than it began with does the same, and
so does one the model refuses, without a note. Inkling 2 Small refuses one of more than about a million
tokens.

A run of empty table cells or rows is shown once with a count of the others. One scanned program came
from the layout step as a table of 176 rows and 154 columns with words in 496 of its cells, and took
206,000 tokens to show in full.

Showing fixers the id of the element that says each thing was tried and left out. On the two pages
where fixers go round in circles most, ten runs with the ids and ten without took about as many turns
and cost the same (December 2026).

## Where the code is

- `app/services/model_led_remediation.py`: the loop, the fixers and the reviewers
- `app/services/model_led_plan.py`: the document being changed, making the file and reading it back
- `app/services/model_led_tools.py`: the tools a fixer can call
- `app/services/table_writing.py`: finding the words of a written-out table on the page
- `app/services/page_letters.py`: the file's own letters where some words are quoted
- `app/services/model_led_review.py`: the accessibility rules both sides share, and the review prompts
- `app/services/settled_plan.py`: what may still change once they are done
- `tests/test_model_led_remediation.py`: what must stay true, tested without a model

## Testing it

`scripts/eval_harness_corpus.py` runs this step alone on documents whose layout is already saved.
`scripts/pipeline_bench.py` runs the whole pipeline and uses this version when
`USE_MODEL_LED_HARNESS=true`.
