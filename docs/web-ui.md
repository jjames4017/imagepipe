# Web UI

`imagepipe serve` runs a small web page for settings, running jobs and reading
reports. It is built into the image - no extra container.

```
http://<host>:8020/
```

There is **no login**: keep it on your LAN.

## Pages

| Page | What it does |
|---|---|
| Run | Buttons for catalogue, catalogue reports/CSV, **Check PDFs** (see [Triage](stages/triage.md#check-pdfs)), **PhotoPrism export** (dry run and export, with an optional limit - see [PhotoPrism export](stages/ppexport.md)), **Phase 2** (find photos and make batches; run a batch; ready check - see [Phase 2](stages/phase2.md)), **Phase 3** (dry run and real run - see [Phase 3](stages/phase3.md)), triage scan (with a choice to re-read problem files, chosen file types, or everything), plan, apply (with an optional trial-run limit) and the notification test. Shows the running job's live progress as labelled columns - Phase, Done / total, %, Rate, Data, Elapsed, ETA, and Detail (what it is doing now: the folder being planned, the file being moved, problems found) - and its output, with **Pause**/**Resume** and **Stop** buttons. One job at a time |
| Status | The same as `imagepipe status`, `imagepipe triage status` and `imagepipe phase2 status` |
| Plan review | Every file the last triage plan placed - from, to, bucket, rule, date and smartname and where each came from - filterable by bucket and rule, and searchable. Nothing here has moved yet |
| Files | Search the files triage has placed and move them to another triage destination - see [Moving files by hand](stages/triage.md#moving-files-by-hand-files-tab) |
| Review | Phase 3's calls that need you - choose, then **Process batch** - and the last dry run's list (read-only, each marked automatic or review) - see [Phase 3](stages/phase3.md#dry-run-and-review) |
| Conflicts | Dates/times (time zone included) and locations that disagree, and photos whose ID couldn't be written, from phase 2 - see [Conflicts](#conflicts). The tab shows how many are waiting |
| Actions | Everything triage has done, newest first, filterable and searchable (the same as `actions.csv`) |
| Reports | Every report and log, to read in the page or download, and the JPEG/PNG working copies from `imagepipe layered render` (click to view the picture). **Delete** next to each removes that file; **Delete all logs** removes every log and report listed. Both ask first and are refused while a job is running. The audit trail (`actions.csv`) and the triage database are always kept, and folders left empty are removed |
| Settings | Every setting in the config file, as a form or as raw YAML. Triage shows the filestack folder read-only (it comes from `IMAGEPIPE_FILESTACK` in the compose file) and the **Categories** list: each category's extensions and the pipeline that picks it up, or none. **External tools**: the address (and login or API key) of ScanSplitter, PhotoPrism, Immich, A-Eye, digiKam, imagepipe-ml and Ollama, each with a **Test** button. The Run tab shows under each step's title what's ready for it (0.10.1, #139), and the
Files tab also finds files inside ImagePipe's flow - processing, excluded, later the library - with where each is,
its stage and what it waits on (shown, not moved; #136). (ScanSplitter also has **Delete finished ImagePipe projects** and **Wait after the last fetch (days)** - see [Triage](stages/triage.md#check-pdfs)). **Endpoints**: tick **Show in the Review tab's Move to list** for each endpoint (sorted category, excluded or quarantine folder) the Review tab's *Not a photo?* cards should offer; until you tick *use this section* the default list is used |

**Apply asks first.** It is the one job that moves files, so the page shows how
many files are planned and asks you to confirm.

**Stop** is the same as Ctrl+C in a terminal: the job stops cleanly and keeps
everything it has done; running it again carries on.

**Saving settings** checks every value with the same checks the command line
uses, and only saves if they pass. The previous file is kept beside it as
`imagepipe.yml.bak-<date>-<time>`. The form writes a clean file, so comments are
not kept; the Raw YAML view saves exactly what you type. Changes apply to the
next job you run.

## How jobs run

Each job is a separate `imagepipe ...` process, exactly as if you typed the
command - the page only starts it and shows its output. Each finished job's
output is also saved as `ui-job-<time>.log` in the log folder.

If the container is stopped while a job is running, the job is stopped the
same way as the Stop button. Triage apply finishes off any half-done move on its
next run.

## Setting it up

In the compose file:

- `command: ["serve"]` and `restart: unless-stopped`, so the page stays up
- a port, e.g. `8020:8020` (change the left-hand number to use another host port)
- the config folder mounted **read-write**, so Settings can save

`imagepipe serve --port N` changes the port inside the container;
`--host` the address it listens on (default: all).

## Pausing a job

**Pause** freezes the running job where it is - the job and all its worker
processes (and exiftool) stop using CPU and disk - and **Resume** carries on
from exactly the same point. Time spent paused doesn't count in the elapsed
time or the ETA. Nothing is lost, but a paused job still holds its place: no
other job can start until it is resumed or stopped. **Stop** works on a paused
job too (it resumes it just long enough to stop cleanly).

A pause lasts only while the container runs. If the container is restarted
while a job is paused, the job ends as if stopped; scan and apply carry on from
where they were next time, and plan starts over (keeping every ID it gave).

## External tools

Settings -> **External tools** holds where each outside tool is: ScanSplitter,
PhotoPrism (address, username, password), Immich (address, API key), A-Eye
(address, username, password), digiKam (address, username, password), imagepipe-ml
(address) and Ollama (address, model). Nothing is hard-coded, so the same image works on any system.
Apprise stays under **Notifications** and is tested with the Run tab's
"Send a test notification".

**Test** checks the tool from inside the ImagePipe container with what is in the
form (saved or not) and changes nothing in the tool:

| Tool | Test |
|---|---|
| ScanSplitter | `GET /api/health` answers `ok` |
| PhotoPrism | `GET /api/v1/status` answers `operational`; with a username and password, signs in and out again |
| Immich | `GET /api/server/ping` answers `pong`; with an API key, `GET /api/users/me` accepts it |
| A-Eye | `GET /api/health` answers; with a username and password, signs in to `GET /api/watch/status` (HTTP Basic, read-only) |
| imagepipe-ml | `GET /health` answers; shows the model, the GPU and its free memory |
| Ollama | `GET /api/tags` answers; with a model set, checks it is pulled there |
| digiKam | the web page answers; with a username and password, signs in (HTTP Basic). Without them a page that asks for a login fails the Test |

HTTPS addresses with self-signed certificates are accepted. Passwords and keys
are saved in `imagepipe.yml` in plain text.

A container on Docker's host network can't reach containers on a macvlan
network of the same host (and the reverse) - a Test that times out may mean
that, not a wrong address.

## Conflicts

Phase 2 never writes a date or location that disagrees with another source for
the same photo. Each disagreement becomes a card in the **Conflicts** tab:

- a thumbnail of the kept copy (and of the other copies, for duplicates)
- each value with where it came from: the photo's EXIF, another copy, or the
  Google Takeout `.json`
- a **recommended** value with the reason, where there is one. For a date that
  is the same moment written once in local time and once in UTC, it keeps the
  local time and adds the time zone. For a location it is the value most photos
  from the same camera within an hour agree with, with a confidence %; it is
  never applied by itself (an image-based estimate comes with stage 8)
- **Use this** next to each value, each with a **?** saying what it does, and
  **give all similar conflicts the same choice** - similar means the same field,
  the same kinds of source and, for dates, the same difference (for example
  "camera time vs Takeout time, +10:00")
- click a picture to see it about three times bigger (copies side by side); click
  or press Esc to close

**Choosing and processing (0.9.6).** Clicking **Use this** / **Do this** only
chooses it (click again to clear). Previous, Next, the Page list, the filters and
leaving the tab save the page's choices. Filters: kind, **batch** (each with *N/M
decided*) and **undecided only**; **Go to next undecided** jumps to the next page
with a card still to choose. **Process batch** refuses - doing nothing - while any
conflict in the batch (and kind, if filtered) has no choice, listing the pages to
look at; otherwise it runs as a job: the chosen values are written into the photos
with the same safe write as stage 2 (a copy is written and checked, then swapped
in; RAW files get their sidecar), and write failures are acted on. The photo waits
as `pending-conflict` until every conflict for it is resolved; the run carries on
with the other photos meanwhile. One that can't be done keeps its choice and is
listed in `<reports_dir>/decisions/process-conflicts-<batch>-<time>.csv`.

**Not the same photo - keep both (0.9.8, #116):** on a date or location conflict where
the other copy was merged in as a *similar* duplicate (it is in `08-size-dup`). When
processed, that photo comes back into its batch as a photo of its own; the keywords,
captions, faces and rating it added to this photo are taken off again (merges made
before 0.9.8 weren't recorded, so for those they stay - the report says so); the
conflict closes, and the two are never matched again.

**Every conflict on the page at once (0.9.7, #105):** the bar's list gives every
conflict on the page that has no choice yet the **recommended value**, or one source
or write-failed option, where that conflict has it. Conflicts already chosen are left
alone; any can still be changed before **Process batch**.

**Write failed** cards (filter: *write failed*) are photos whose ID couldn't be
written. Each shows why and exiftool's message, and the options **Exclude**,
**Mark corrupt**, **Convert to PNG and continue** (BMP, TIFF, single-frame GIF),
**Use an .xmp sidecar and continue** and **Retry**, each with **Do this**.
"Similar" means the same file type and cause. See
[Phase 2](stages/phase2.md#write-failures).

The **Review** tab (phase 3) works the same way - see
[Phase 3](stages/phase3.md#dry-run-and-review).

Something not working - for example *Failed to fetch* after an update? See
[Troubleshooting](troubleshooting.md).
