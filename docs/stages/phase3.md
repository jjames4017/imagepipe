# Phase 3 (stages 5, 6 and RAW working copies)

Phase 3 takes the batches phase 2 has finished (PhotoPrism `pp-` batches first)
through:

- **Stage 5 - classify:** is it a photo, a screenshot, a meme/graphic or a document?
- **Stage 6 - similar duplicates:** resized, re-compressed, rotated, mirrored and
  cropped copies of photos already seen.
- **RAW working copies:** the JPEG a RAW file is processed as.

It needs **imagepipe-ml**, a small GPU helper (SigLIP 2) - see [Setting up](#setting-up).
**Ollama** (a vision model) is optional and decides the images the image model is
unsure about.

## Stage 5 - classify

Signals, cheapest first:

1. File clues - "Screenshot" in the name, an exact phone/computer screen size with
   no camera, camera EXIF (makes a non-photo call less sure). A **scanner's** make
   and model in the EXIF (Epson Perfection, CanoScan, HP Scanjet, ScanSnap, Coolscan
   and so on) doesn't count as a camera (#96). **A photo with camera EXIF is only a
   screenshot or meme if Ollama agrees** (0.9.8, #114): Ollama is asked whatever the
   image model's score; if it doesn't agree (or isn't set up) the photo is kept
   (counted `camera-kept-as-photo`). Phone screenshots carry no camera make or model,
   so they aren't affected.
2. The image model's scores for: photograph, scanned old print, photo-album page
   with handwritten captions (all count as **photo**), screenshot, meme, graphic,
   document/letter/receipt, ID card or passport (document).
3. OCR (Tesseract) for document calls - many words support it, almost none weaken it.
   A document call with **OCR words** (`ocr_words`, 20) or more words read is at
   least as sure as **Not a photo: automatic at or above** (`classify_auto`, 90 %)
   (#95) - it still goes to review if it carries your work.
4. Ollama, for calls below **Not a photo: unsure below** (`classify_review`).

| Call | Goes to | When |
|---|---|---|
| photo | stays | |
| screenshot | `excluded/06-screenshot` | automatic at or above `classify_auto`, else review |
| meme / graphic | `excluded/07-meme-graphic` | same |
| document | `sorted/documents` (for review before Paperless) | same |
| can't tell | `sorted/quarantine/uncertain` | always review |

**Photos carrying your work** - named faces, albums or keywords, captions, a title,
a rating - are never moved automatically: they go to review.

## Stage 6 - similar duplicates

Every photo is compared with all earlier photos (finished batches, earlier batches
in the same run, and small photos waiting in `09-small-no-match`):

1. Candidates by the image model's fingerprint (cosine similarity).
2. Confirmed with a perceptual hash in all 8 rotations/mirrors.

**Copies must agree on when and where to be merged automatically (0.9.8, #116).**
Two photos that score as an automatic duplicate are only merged without asking when
their "date taken" is the same (within a second), one has none, or they differ by an
exact number of quarter-hours (a time-zone fix), **and** their locations are within
50 m (or one has none). Otherwise the pair goes to the Review tab first (counted
`auto-held:dates-differ`): the card shows each image's date and place with **Use
this date** / **Use this place**, and when you keep one image the date and place
picked there (else the kept image's own) are used - no separate conflict card. Pairs
you have said are different photos (see *Not the same photo* on the Conflicts tab)
are never matched again.

| Result | What happens |
|---|---|
| both checks >= **Duplicates: automatic at or above** (`auto_similarity`, 97 %) | the weaker copy's metadata (faces, keywords, captions, rating, a date/GPS only it has) is merged into the better one, and it moves to `excluded/08-size-dup` |
| both >= **Duplicates: review from** (`review_similarity`, 90 %) | review |
| the model says same scene, the hash disagrees, and feature matching finds one image inside the other | **crop** - always review |
| below | different photos |

For speed, only the 3 most similar "same scene, different hash" candidates of a
photo are checked for a crop (exact and near duplicates are looked for among the
10 most similar), each image's feature points are worked out once and remembered,
and the checks run in parallel (`workers`). The summary counts `crop-checks`.

The better copy is chosen as in stage 4: pixel count, format, metadata, file size;
on a tie the one with faces wins. For a **crop**, the copy that shows **more of the
scene** (the one the other is cut from) is kept, even if it has fewer pixels; the
review card says why and notes when the kept copy has fewer pixels (#94). A
photo lying on a **page scan** (#103) is kept over the page: when the crop covers
less than 70 % of the bigger image **and** the bigger image is a sheet of paper
(A4 or Letter proportions, 2,400 px or more on the short edge - A4 at 300 dpi is
2480 x 3508), the photo is kept and the page moves. A camera photo and a crop of
it keep the usual rule (the one showing more of the scene). Shots of one burst (same camera, within 5 s) are
never duplicates of each other. Within a batch the biggest photos are checked
first, so a smaller copy finds its original.

**Album pages** (#93) - a scan holding two or more photos - aren't compared with
other photos as duplicates or crops, and nothing is compared with them. Each goes
to review as **Album page?** with these choices:

- **ScanSplitter** - sent to ScanSplitter when the batch is processed, into one
  project per batch (*ImagePipe album pages &lt;batch&gt;*) with the ScanSplitter
  settings from Settings → External tools. **With Ollama set up (0.9.7, #109)**,
  Ollama is asked where each photo on the page is (ScanSplitter often sees prints
  that touch as one photo) and its boxes **replace** ScanSplitter's; such a page is
  never approved automatically - it waits for you to check (and fix) the boxes in
  ScanSplitter. Without Ollama, **Approval: auto** approves a page where ScanSplitter
  found photos and raised no check; the rest wait for you. The page waits meanwhile
  (status `splitting`). See [Split photos](#split-photos-from-album-pages).
- **Document** - moves to `sorted/documents` (for Paperless).
- **Ignore** - stays one photo, carries on to the library, and is never asked
  about as an album page again (flag `not-album-page`).
- **Corrupt** - the whole file is corrupt (see below). If only one photo on the
  page is damaged, use ScanSplitter and leave that photo out there.

Which photos are looked at, and who decides (0.9.5, from a test on 2,500 of your
photos on 30 Nov):

- **Looked at**: every photo with **no camera in its EXIF** - scans; scanners,
  printer-scanners (Epson WorkForce, HP PSC, Canon PIXMA ...) and photo-lab film
  scanners (Noritsu, Fuji Frontier) count as no camera - and camera photos whose
  image-model **album score** (how much it looks like "a scanned page holding
  several separate photographs", "a collage of several different photos" or "a
  photo album page with several photo prints on it", 0-100) reaches **Album pages:
  also ask about camera photos scoring at least** (`album_score`, 0.05). That
  catches phone photos of album pages. In the test this found 50 of the 55 pages
  Ollama recognised, with about 44 % of photos asked.
- **Ollama decides**: it is asked how many separate photographs the image holds;
  2 or more = album page. The **shape check** (prints on light paper, straight
  seams between prints) only decides when Ollama isn't set up or doesn't answer -
  on its own it flags about 1 photo in 5 and misses about 1 album page in 3.
- The card shows Ollama's answer, the shape check, what decided it, and for camera
  photos the camera and album score.

**Small photos** (long edge below phase 2's `low_res_pixels`) with no bigger match
move to `excluded/09-small-no-match` (review if they carry your work). They stay
in the comparison: when a bigger copy arrives in a later batch, the small one moves
on to `08-size-dup`.

## RAW working copies

For each RAW file, in this order: the camera JPEG of a RAW+JPEG pair (same folder,
same name before any renaming, same time) → the full-size preview inside the RAW →
a darktable render (if `darktable-cli` is installed). A new working copy is a
full-size JPEG (quality 95) with the RAW's EXIF, its own ID (`XMP-dc:Identifier`)
and the RAW's first name (`XMP-xmpMM:PreservedFileName`), linked to the RAW in the
manifest. The RAW (and its `.xmp` sidecar) then moves to `sorted/raw-processed`.
With no way to make one, the RAW stays and is flagged `raw-no-working-copy`.

## Dry run and review

**The dry run moves nothing.** Every decision goes into
`<reports_dir>/phase3/phase3-dry-<time>/decisions-dry-run.csv` and onto the
**Review** tab (choose *last dry run*), each marked **would be automatic** or
**would go to review** with its scores and reasons. A new dry run replaces the
last one's list. The image model's results are kept, so the real run doesn't
repeat that work.

**A real run** applies the automatic decisions; the rest wait on the Review tab
(*waiting for you*) and never hold a batch up. There, **Accept** does what was
proposed and **Reject** keeps the photo where it is. Every button has a **?**
saying what it will do. Click a picture to see it bigger (0.9.9, #121): one or two
pictures open side by side as large as the screen allows; three or more open about
three times bigger in a box you scroll sideways. Click outside the pictures to close.
**Previous**, **Next**, **Go to next undecided** and the links from Process batch go
to the top of the page (#120).

- **Not a photo? cards (0.9.9, #119)** - screenshots, memes, documents and other
  non-photos - have a **Move to** list of endpoints (sorted categories, excluded and
  quarantine folders), preselected to what ImagePipe proposed. **Move** sends the
  file there (to its own category it simply stays); **Ignore** keeps it where it is.
  `excluded/18-junk` is for files you just want removed. The list is set in
  **Settings → Endpoints** (see the [web UI](../web-ui.md)); the proposed endpoint is
  always offered.

- **Duplicates and crops (0.9.7, #107)** show **Image 1** and **Image 2**; the one
  ImagePipe recommends keeping is marked *recommended*, with the reason. Buttons:
  **Keep image 1**, **Keep image 2** (the other one's metadata is merged into the
  kept one and it moves to `08-size-dup`), **Keep both** (not a duplicate - since
  0.9.10 the two are recorded as different photos and never matched again). Once
  chosen, the kept picture is outlined and tagged **KEEP**, the other dimmed and
  tagged **MOVES to 08-size-dup**.
- **Groups (#108)** - duplicate and crop cards that share photos and link **three
  or more** photos are shown as **one group card** with every picture. Each picture
  has **Keep this one / Move this one** and **Keep only this one**; at least one
  is always kept. Processing merges every moved picture into the recommended kept
  one (or the first kept one) and moves it to `08-size-dup`. One choice per group,
  so chains of copies can't clash. Pairs stay ordinary cards.
- **Keep all and Moves to (0.9.10, #123).** A group card has **Keep all**: every
  picture stays, nothing is merged, and they are recorded as different photos, never
  matched as duplicates again (a burst of 28 shots is one click). Pair and group cards
  have a **Moves to** list, one per card: the picture(s) the card moves go there
  instead of `08-size-dup` (for example `18-junk` or documents). Their metadata is
  still merged into the kept picture first. The list is the Move to list from
  **Settings → Endpoints** without the pictures' own category.
- **PDF cards (0.9.10, #125)** - *PDF - send to ScanSplitter again?* - are photo PDFs
  whose ScanSplitter project was deleted before every page was fetched (batch
  `pdfs`). **ScanSplitter** checks the PDF again and sends it into a new project
  (pages already fetched keep their photos and aren't sent again); **Document** keeps
  it in `sorted/documents` as a document; **Ignore** leaves it where it is;
  **Corrupt** moves it to `sorted/quarantine/corrupt`. An album page whose project
  went early comes back as an ordinary *Album page?* card with the same note.
- **Corrupt (#106)** on every card: the whole file moves to
  `sorted/excluded/10-corrupt` (on a duplicate or crop card: image 1).
- **Every card without a choice on the page at once (#105)**: the bar's list gives
  them the **recommended choice** (Move to the proposed endpoint for *Not a photo?*
  cards; Accept for small photos, duplicates and crops - keeping the recommended image; ScanSplitter for album
  pages; the recommended photo only for a group), **move nothing** (keep / keep
  both / ignore), **ScanSplitter**, **Document** or **Corrupt**, where that card has
  it. Cards already chosen are left alone; any card can still be changed. The
  Conflicts tab has the same control (the recommended value, or any option on the
  page).

**Choices are saved, then processed per batch (0.9.6).** Clicking a button only
*chooses* it (click it again to clear it); the card's border turns dashed until the
choice is saved and green once it is. **Previous**, **Next**, the **Page** list,
changing the filters and leaving the tab all save the page's choices, so you can
stop part way and come back; the browser warns if you close it with choices not
saved. The bar above the cards shows *N of M decided* for the chosen batch (or
every batch), with **Go to next undecided**; **undecided only** shows just the cards
without a choice.

**Process batch** saves the page, then refuses - and does nothing - while any card
in the batch has no choice (it lists the pages to look at, each a link) or while
two choices clash: a photo moved by two cards, or moved by one and kept as the
better copy by another; each card in the message has a link to its page. Otherwise
it runs as a job (progress and log on the Run tab; report
`<reports_dir>/decisions/process-reviews-<batch>-<time>.csv`): photos move as chosen,
duplicates are merged into the kept copy, then album pages for ScanSplitter are sent
last, with their own progress line (pages, rate and ETA).

A card with **nothing left to do** - you chose keep / keep both / ignore and another
card has already moved its photo - is closed as done (0.9.7, #111). A card whose
choice **can never be done** any more (the photo, or the copy to keep, was moved
meanwhile) is **closed** with the reason, shown on the card under *decided* and in
the report. A card that fails for another reason keeps its choice and stays waiting.
The Conflicts tab works the same way.

**One card per photo (0.10.0, #129).** Duplicate/crop cards that share a photo are one card: the same pair
twice becomes one pair card, 3 or more photos one group card (moved into the first card's batch). A new card isn't
made for a pair that already waits. Choices that agree are kept; clashing ones are cleared with a note showing
them (on every start and before each Process batch). A duplicate/crop card on a photo that also has a *Not a
photo?* or *Album page?* card waits, hidden, until that card is processed - and closes by itself if the photo was
moved or split. If a clash still turns up at **Process batch**, everything else is done and only the clashing cards
come back, choices cleared, with a note.

**Cards made under older rules (0.9.10, #124).** Every card records the rules
version that made it (cards from before 0.9.10 count as version 1). When an update
changes a rule that affects cards, the Review or Conflicts tab shows *N waiting
card(s) without a choice were made under older rules* with **Re-check (dry run)** and
**Re-check** (`imagepipe phase3 recheck --scope reviews|conflicts [--dry-run]`). It
looks again at each such card with today's rules: a card today's rules wouldn't make
is closed with a note (the photo stays where it is), a changed proposal is updated,
the rest stay. Cards you have chosen for are never touched; it never runs by itself
(some re-checks ask Ollama). Report: `reports/recheck/`. First use: *Not a photo?*
cards from before 0.9.8 on photos with camera EXIF, which today are only made when
Ollama agrees (#114).

## Split photos from album pages

**Fetch split photos** (Run tab → Phase 3, `imagepipe phase3 fetch-albums`, and at
the start of every phase 2 run) exports every album page approved in ScanSplitter:

- Its photos go to `sorted/images/album-pages/<page ID>/album-<page ID>-<n>.jpg`,
  where the next phase 2 run picks them up as new photos (each gets its own ID).
- Each photo carries the page's keywords, albums, caption, title, rating, date,
  location and scanner make/model; the page's ID in `XMP-dc:Source` and the page's
  original name in `XMP-xmpMM:PreservedFileName`. The page's own ID is never copied.
- Named faces whose centre is inside a photo are moved into it. When it isn't
  certain which box a photo came from or how it was turned (a box rotated, a photo
  not the shape of its box, the page marked as rotated), the faces are left out and
  the manifest's note says so.
- The page then moves to `sorted/excluded/album-page-split`.
- A page approved with no photos (or deleted in ScanSplitter) stays a photo and
  isn't asked about again. With **Approval: project**, nothing from a project is
  exported until every page in it is approved.
- **Boxes (0.9.11, #127).** ScanSplitter places a box by its **centre**; 0.9.7-0.9.10
  sent Ollama's boxes by their top-left corner, so they sat up and to the left of their
  photos by half their size. Boxes are now placed by the centre and made smaller on
  every side by **Settings → Phase 3 → Shrink Ollama's photo boxes** (`ollama_box_shrink_mm`,
  3 mm; from the scan's DPI, else an A4-wide page; never below half size).
  One-off fixes on the Run tab (dry run first):
  **Fix boxes in ScanSplitter** (`imagepipe scansplitter-fix-boxes [--dry-run]`) moves
  the old boxes onto their photos (and shrinks them) on pages **not approved yet** -
  approved pages are left, so fetch those first; it never moves a box twice.
  **Place faces again on album photos** (`imagepipe phase3 replace-album-faces
  [--dry-run]`) works the named faces out again for every split page and writes them
  into its photos wherever they are now (only faces ImagePipe placed are replaced).
- A page whose ScanSplitter project was deleted before it was fetched goes back to
  the Review tab as an *Album page?* card with a note, to send again into a new
  project (0.9.10, #125).
- A page approved again in ScanSplitter (within 30 days of its export) is exported
  again; the earlier photos move to `sorted/excluded/album-reprocessed` - unless
  phase 2 has already taken them, which the note says.

## Commands

| Command | What it does | Changes files? |
|---|---|---|
| `imagepipe phase3 run --dry-run [--count N \| --all \| --batch NAME]` | Decide and report | No |
| `imagepipe phase3 run [--count N \| --all \| --batch NAME]` | Decide and apply the automatic decisions | **Yes** |
| `imagepipe phase3 process --scope reviews\|conflicts [--batch NAME] [--field date\|gps\|write]` | Do the saved choices (refused while any card has none) | **Yes** |
| `imagepipe phase3 fetch-albums` | Export album pages approved in ScanSplitter | **Yes** |
| `imagepipe phase3 recheck --scope reviews\|conflicts [--dry-run]` | Re-check waiting cards made under older rules (#124) | Closes / updates cards |
| `imagepipe scansplitter-fix-boxes [--dry-run]` | Move 0.9.7-0.9.10 boxes onto their photos on pages not approved yet (#127) | Changes ScanSplitter boxes |
| `imagepipe phase3 replace-album-faces [--dry-run]` | Place named faces again on split album photos (#127) | **Yes - writes face regions** |
| `imagepipe scansplitter-cleanup [--dry-run]` | Delete finished ImagePipe projects from ScanSplitter (#125) | Deletes ScanSplitter projects only |
| `imagepipe phase2 tidy-excluded-names [--dry-run]` | Rename excluded `<ID>_<ID>.<ext>` files to `<ID>.<ext>` (#110) | **Yes** |
| `imagepipe phase3 status` | Batches done, reviews waiting | No |

Run tab: **Phase 3** - *Phase 3 (dry run)* and *Phase 3 - moves files* (asks first),
with Batch and Number of batches. Live progress, Pause and Stop as for any job;
one notification at the end.

**Whole job (0.9.7, #102):** a run of more than one batch first prints an estimate
for planning - batches, photos, and from the last run's speed roughly how long and
when it should finish - then shows a **Whole job** progress line (photos across all
batches, rate and ETA) beside each batch's own lines. Phase 2 runs of several
batches do the same. The speed is remembered in the manifest for next time.

**One bad photo never stops a run (0.9.8, #113):** a photo that fails (for example
damaged EXIF that can't be used to turn it upright - it is then used as stored) is
recorded as `error` in the report and the run carries on. A batch run again after a
stop doesn't make a second card for a photo that already has one waiting (#117).

**Ollama or imagepipe-ml stops answering (0.9.8, #115)** - for example while a backup
restarts it: phase 3 waits, trying every minute, for up to **Ollama / imagepipe-ml
down: wait up to** (`service_wait_minutes`, 60) minutes, with a phone message when it
starts waiting and when it carries on. It checks both before every batch too. Still
down after that: the run stops cleanly (status *stopped*), everything done is kept,
and the next run carries on with the same batch.

**GPU check:** each run first asks imagepipe-ml how much GPU memory is free and
won't start below **Free GPU memory needed** (`min_free_gpu_mb`). Check with
`nvidia-smi` on the host what else is using the GPU.

## Setting up

1. **imagepipe-ml** - the image `ghcr.io/<owner>/imagepipe-ml:latest` (built from
   `ml/` in the repository), on a host with an NVIDIA GPU and the NVIDIA container
   toolkit. The model (SigLIP 2, about 2 GB) is downloaded on first start into
   `/models` - keep that as a volume. Port 8030. See `compose.example.yml`.
2. **Ollama** (optional) - the official `ollama/ollama` image, on any host, with a
   vision model pulled (for example `qwen2.5vl:7b`).
3. Settings → External tools → **imagepipe-ml** and **Ollama**: the addresses (and
   Ollama's model), each with **Test**.
