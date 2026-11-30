# Excluded reasons

Every photo ImagePipe takes out of the flow goes into one of these folders
under `<filestack>/sorted/excluded/`. Folders are flat; files are renamed
`<pipelineID>_<original name>`. The CSV log records the original path and the
reason.

| Folder | Set by | Meaning |
|---|---|---|
| `01-exact-dup` | stage 2/4 | Byte-identical to a file already seen (including re-entries of a library photo) |
| `02-pixel-dup` | stage 4 | Same pixels, different metadata (metadata merged into the keeper first) |
| `06-screenshot` | stage 5 (phase 3) | Screenshot |
| `07-meme-graphic` | stage 5 | Meme, graphic or other non-photo image |
| `08-size-dup` | stage 6 (phase 3) | Same photo as a better copy: smaller, cropped, rotated or re-compressed (the `similarity` column says how alike) |
| `09-small-no-match` | stage 6 | Small image with no larger match yet; checked again on every drop |
| `10-corrupt` | stage 2, Review tab | Unreadable or truncated; or marked **Corrupt** on the Review tab |
| `12-blurry-accidental` | stage 9 | A-Eye reject: blurry, badly exposed or accidental |
| `14-sidecars` | stage 9 | A sidecar whose contents were merged into its image |
| `17-write-failed` | Conflicts tab | The ID couldn't be written and you chose **Exclude** (e.g. BMP), or the original of a photo converted to PNG. A BMP saved as PNG can be dropped back in for processing |
| `18-junk` | Review tab | Removed on purpose: you chose **Move** to `excluded/18-junk` on a *Not a photo?* card (#119) |
| `album-page-split` | Review tab (phase 3) | An album page whose photos were split out in ScanSplitter; the photos are in `sorted/images/album-pages/` |
| `album-reprocessed` | Fetch split photos | Photos from an album page approved again in ScanSplitter and exported again |
| `pdf-source` | triage | The original PDF, after ScanSplitter split its photo pages out (#58) |

Not excluded (decided 27 Nov 2026):

| Was | Goes to |
|---|---|
| `03-pdf-dup`, `04-pdf-source` | PDFs are handled by triage now (#58) |
| `05-document` | `<filestack>/sorted/documents/`, for review before Paperless |
| `11-unsupported` | `<filestack>/sorted/quarantine/unsupported/` |
| `13-uncertain` | `<filestack>/sorted/quarantine/uncertain/` |
| `15-raw` | `<filestack>/sorted/raw-processed/` (a category no pipeline picks up) |

File names: `<ID>_<original name>`, or just `<ID>.<ext>` when the file was already
named by its ID (0.9.7, #110). Files excluded before 0.9.7 as `<ID>_<ID>.<ext>` can be
renamed with Run tab → Step 4 → *Tidy excluded names* (dry run first), or
`imagepipe phase2 tidy-excluded-names`; the manifest and excluded.csv follow.

## The CSV log

One file, `<reports_dir>/excluded.csv`, appended one row per excluded file:

| Column | Meaning |
|---|---|
| `pipeline_id` | The excluded file's ID |
| `original_path` | Where it came from |
| `excluded_path` | Where it is now |
| `reason` | The folder name, plus detail (e.g. "re-entry") |
| `keeper_pipeline_id` | For duplicates: the ID of the copy that was kept |
| `similarity` | For similar duplicates: the similarity % |
| `width`, `height`, `size` | Of the excluded file |
| `timestamp` | When it was excluded |

## From triage

| Folder | Why |
|---|---|
| `sorted/excluded/triage-duplicate/` | Byte-identical copy of a file triage kept elsewhere - see [Remove duplicates](stages/triage.md#remove-duplicates) |
| `sorted/excluded/pdf-reprocessed/` | Photos from a PDF page that was approved again and exported again - see [Reprocess](stages/triage.md#reprocess-a-pdf-project) |
| `sorted/excluded/pdf-source/` | A photo PDF whose pages were split into photos - see [Check PDFs](stages/triage.md#check-pdfs) |
