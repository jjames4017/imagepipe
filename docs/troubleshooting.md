# Troubleshooting

## "Failed to fetch", or buttons stay greyed out, after an update or restart

**What you see**: a click in the web UI (for example **Do this** on the Conflicts
tab) shows *Failed to fetch* in red, and the buttons on that card stay greyed out.

**Why**: the browser lost its connection to ImagePipe while waiting for the answer.
This happens when the `imagepipe` container restarts under an open page - most
often right after an update (`docker compose pull && docker compose up -d`).

**What to do**: refresh the page (**F5**, or the browser's reload button). Check the
version in the page header is the new one. If the click may have gone through before
the restart, the refreshed tab shows whether it did (for example, the conflict is no
longer waiting) - do it again only if it's still there.

If *Failed to fetch* keeps coming back without a restart, look at the end of the
container's log for an error:

```
docker logs --tail 60 imagepipe 2>&1
```
