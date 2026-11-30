"""Whole-job estimate and ETA for runs of many batches (#102).

At the start of a phase 2 or phase 3 run over more than one batch, an estimate is printed for planning: how many
batches and photos, and - from the speed of the last such run - roughly how long it will take and when it should
finish. While it runs, a "Whole job" progress line counts photos across every batch, with its own rate and ETA.
The speed is remembered in the manifest (meta table, key rate:<phase>) for next time.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from imagepipe.progress import Progress


def say(msg: str) -> None:
    print(msg, flush=True)


def human(seconds: float) -> str:
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m = rest // 60
    if h:
        return f"{h} h {m:02d} min"
    return f"{max(m, 1)} min"


class JobETA:
    def __init__(self, m, key: str, label: str, batches: list[tuple[str, int]], note: str = ""):
        """m: an open Manifest; key: phase2 | phase3; batches: [(name, photos)] in the order they will run."""
        self.m, self.key = m, key
        self.total = sum(n for _b, n in batches)
        self.photos = 0
        self.start = time.monotonic()
        rate = self.rate()
        head = f"Whole job: {len(batches):,} batch(es), {self.total:,} photos{note}"
        if rate and self.total:
            secs = self.total / rate
            end = datetime.now(m.tz) + timedelta(seconds=secs)
            say(f"{head}. At the last run's speed ({rate:.2f} photos/s) that is about {human(secs)} - "
                f"done around {end:%H:%M}{'' if secs < 20 * 3600 else end.strftime(' on %a %d %b')}.")
        else:
            say(f"{head}. No earlier {label} run to estimate from yet - the Whole job line gives an ETA after the "
                "first batch.")
        self.prog = Progress("Whole job", total=self.total, unit="photos") if len(batches) > 1 else None

    def rate(self) -> float | None:
        try:
            r = self.m.db.execute("SELECT value FROM meta WHERE key=?", (f"rate:{self.key}",)).fetchone()
            return float(r[0]) if r and float(r[0]) > 0 else None
        except Exception:  # noqa: BLE001 - no figure yet
            return None

    def batch_done(self, photos: int, name: str = "") -> None:
        self.photos += photos
        if self.prog is not None:
            self.prog.update(photos, extra=name)

    def close(self) -> None:
        if self.prog is not None:
            self.prog.close()
        secs = time.monotonic() - self.start
        if self.photos >= 20 and secs > 5:
            new = self.photos / secs
            old = self.rate()
            value = new if old is None else 0.5 * old + 0.5 * new
            self.m.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"rate:{self.key}", str(value)))
            self.m.db.commit()
