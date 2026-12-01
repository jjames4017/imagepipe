# Troubleshooting

## "Failed to fetch", or buttons stay greyed out, after an update or restart

**What you see**: a click in the web UI (for example **Process batch** on the
Review or Conflicts tab) shows *Failed to fetch* in red, or the buttons stay greyed
out.

**Why**: the browser lost its connection to ImagePipe while waiting for the answer.
This happens when the `imagepipe` container restarts under an open page - most
often right after an update (`docker compose pull && docker compose up -d`).

**What to do**: refresh the page (**F5**, or the browser's reload button). Check the
version in the page header is the new one. If the click may have gone through before
the restart, the refreshed tab shows whether it did (for example, the conflict is no
longer waiting) - do it again only if it's still there. Choices you had clicked on
the page but not yet saved (Previous, Next, the Page list or Process batch save
them) need clicking again.

If *Failed to fetch* keeps coming back without a restart, look at the end of the
container's log for an error:

```
docker logs --tail 60 imagepipe 2>&1
```

## Process batch says cards have no choice

**What you see**: *N of M card(s) in batch ... have no choice yet - nothing was done*,
with page numbers.

**Why**: Process batch only runs when every card in the chosen batch (or every batch,
with *all batches*) has a choice, so nothing is half done.

**What to do**: click a page number (or **Go to next undecided**, or tick
**undecided only**), choose for the cards there, then press **Process batch** again.
To process one batch while others are still open, pick it in the batch list first.

## Process batch says choices clash

**Why**: one photo would be moved by two cards, or moved by one card and kept as the
better copy by another (for example a duplicate card keeps photo A while a
screenshot card moves A).

**What to do**: change one of the cards named (the message gives their card
numbers, shown at the top right of each card), then process again.

## A date or location card fails with "Can't read ProfileIFD data"

**What you see**: in the Process batch report, *exiftool: Error: Can't read
ProfileIFD data ... 1 files weren't updated due to errors* (before 0.10.1 only
the second half showed).

**Why**: part of the photo's EXIF is damaged, so exiftool can't rewrite the EXIF.

**What happens now (0.10.1)**: ImagePipe rebuilds the EXIF on its temporary copy
from every tag exiftool can still read (only the damaged block is dropped), writes
the chosen value and checks the copy before it replaces the photo. The report then
says *EXIF rebuilt (damaged block dropped)*. If the rebuild fails too, the photo is
left untouched and the card keeps its choice. A choice that is already in the photo
(for example **Recommended** = the kept copy's own date) closes the card without
writing anything: *already in the file - nothing written*.
