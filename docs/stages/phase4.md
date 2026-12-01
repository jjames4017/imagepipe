# Phase 4 - dates and location (stages 7 and 8)

Added in 0.10.0 (#130). Runs batch by batch once phase 3 has finished a batch: stage 7 over the whole batch first,
then stage 8. Run tab → **Step 6 - Phase 4**: **Phase 4 (dry run)** (writes nothing; report on the Reports tab),
then **Phase 4 - writes into the photos**. CLI: `imagepipe phase4 run [--batch B | --count N | --all] [--dry-run]`.
Settings → **Phase 4**.

## Stage 7 - dates

Sources, first good one wins:

1. **Set by hand** - a date chosen on the Conflicts tab (PhotoPrism manual dates were already written into EXIF).
2. **Camera EXIF** date taken.
3. **Google Takeout** JSON "photo taken" time (converted to local time).
4. **XMP sidecar** date.
5. A full date in the photo's **first file name** (phone and app names such as `IMG_20190101_123456`,
   `IMG-20190101-WA0001`, `Screenshot_...`).
6. **Folder / album name / caption** - year or month: a guess, tagged `date/possible`; never overwrites a real date.

The file's modified time is **never** used: a photo with no date from these is `undated`.

**Scans** (a scanner as the "camera", and photos split from album pages): the scanner's date is when the print was
scanned, so EXIF, file-name and sidecar dates are ignored and removed; only folder / album / caption years count.

**Clearly wrong** dates are removed and the next source is used:

- a date in the future - and a future **create date** is removed with nothing put in its place;
- a date before **Digital-camera dates before this year are wrong** (1990) on a photo from a digital camera;
- a camera's unset clock (1 January 1970/1980/2000-2010 at midnight, 1 am or noon).

A camera date and a file-name date more than a day apart aren't decided: a **date** card goes to the Conflicts tab.

## Stage 8 - location

Existing GPS is never overwritten.

- **Applied automatically:** the same camera has a GPS photo **before and after** within
  **Time neighbours: within** (2 hours), and those two are within **before and after within** (5 km) of each
  other. The photo gets GPS between them (by time), tagged `location/estimated`.
- **Review (Conflicts tab, *locations*):** only one such photo within 2 hours, or the two are more than 5 km
  apart. Choose one of them, or *leave it without a location*.
- **Place guesses (Conflicts tab, *place guesses*):** for photos still without a location, GeoCLIP (in
  imagepipe-ml) guesses from the picture; Ollama is asked when GeoCLIP is unsure (landmarks, signs). A guess at
  **Place guesses: review from** (60 %) or more becomes a card; below that nothing is written. Accepting one writes
  a **place keyword** (`Places/<place>`), `location/possible` and `location/confidence-<n>` - **never GPS
  coordinates**.
- GeoCLIP isn't asked about photos the image model calls indoors or close-ups, nor - unless **Also guess places
  for scans and album photos** is ticked - about scans and album-split photos.

GeoCLIP's confidence is the share of its top 50 guesses lying within 200 km of its best one: how sure it is of
the area, not of the exact spot. It needs the imagepipe-ml image from 0.10.0 or later.

## The GeoCLIP test

Run tab → Step 6 → **GeoCLIP test** (`imagepipe phase4 geotest [--count 200]`) changes nothing. It finds about 200
scans whose place is known from a keyword, caption, title, album or folder name (one unambiguous GeoNames town),
and about 200 camera photos with real GPS, asks GeoCLIP about each, and reports per confidence band how many were
right within 25 km, within 200 km and in the same country (`reports/phase4/geotest-*.md` and `.csv`). The result
decides whether scans get place guesses.
