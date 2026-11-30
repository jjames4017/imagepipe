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
   and so on) doesn't count as a camera (#96).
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
page-shaped scan is never kept over an ordinary photo in a crop pair - the photo is. Shots of one burst (same camera, within 5 s) are
never duplicates of each other. Within a batch the biggest photos are checked
first, so a smaller copy finds its original.

**Album pages** (#93) - a scan holding two or more photos - aren't compared with
other photos as duplicates or crops, and nothing is compared with them. Each goes
to review as **Album page?**: **Yes** keeps it and flags it `album-page` (for
splitting, e.g. with ScanSplitter, later); **Not an album page** keeps it as an
ordinary photo and it isn't asked again.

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
proposed and **Reject** keeps the photo where it is (for a duplicate or crop: keeps
both). Duplicates and crops also have **Keep the other one instead**: the copy shown
as "would move" is kept, and the other one's metadata is merged into it before it
moves to `08-size-dup`. Deciding is refused while a job is running.

## Commands

| Command | What it does | Changes files? |
|---|---|---|
| `imagepipe phase3 run --dry-run [--count N \| --all \| --batch NAME]` | Decide and report | No |
| `imagepipe phase3 run [--count N \| --all \| --batch NAME]` | Decide and apply the automatic decisions | **Yes** |
| `imagepipe phase3 status` | Batches done, reviews waiting | No |

Run tab: **Phase 3** - *Phase 3 (dry run)* and *Phase 3 - moves files* (asks first),
with Batch and Number of batches. Live progress, Pause and Stop as for any job;
one notification at the end.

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
