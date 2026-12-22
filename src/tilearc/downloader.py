"""The async download loop: concurrency, rate limiting, backoff, resume.

Politeness is structural here, not advisory:

* a bounded worker pool (default 5), plus a global token bucket so the request
  rate is capped no matter how fast responses come back;
* exponential backoff with jitter on 429/5xx, honouring ``Retry-After``;
* 403/404 (and 204/empty from the TDR worker) recorded as *missing* and never
  retried, on this run or any future one;
* a circuit breaker that aborts rather than grinding through a wall of errors
  caused by expired credentials or a rate-limited host.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import signal
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

import httpx

from .errors import CredentialsExpiredError, TilearcError
from .plan import JobPlan
from .progress import Progress
from .ratelimit import AdaptiveRateLimiter, build_limiter
from .state import STATUS_DONE, STATUS_FAILED, STATUS_MISSING, JobState, _pack
from .urls import Outcome, TileSource
from .writers.base import TileWriter

#: Above this, warn -- a hobby archive job has no business opening 10+ parallel
#: connections against someone else's production CDN.
CONCURRENCY_WARN_THRESHOLD = 10

#: A conditional request answered "same as the one you named". Kept apart from
#: `Outcome`, because whether 304 means this depends on what we sent, which a
#: response classifier has no way to know.
UNCHANGED = "unchanged"

#: Statuses that mean "you are going too fast" rather than "this tile is broken".
#: 429 is explicit; 503 is what CDNs return when shedding load, and treating it
#: as push-back too is the difference between easing off and being blocked.
PUSHBACK_STATUSES = frozenset({429, 503})


@dataclass
class DownloadOptions:
    concurrency: int = 5
    rps: float = 10.0
    #: Treat ``rps`` as a ceiling and back off automatically on 429/503 rather
    #: than holding the rate come what may. See :mod:`tilearc.ratelimit`.
    adaptive: bool = True
    retries: int = 5
    timeout: float = 30.0
    backoff_base: float = 1.0
    backoff_max: float = 60.0
    #: Abort after this many consecutive retryable failures across all workers.
    error_streak_limit: int = 50
    #: Abort after this many tiles fail outright with nothing yet downloaded.
    #: Much lower than the streak limit because "not one tile has ever
    #: arrived" is a different thing from "it is going badly": a version the
    #: server no longer serves looks exactly like this, and each failure has
    #: already cost its retries. 0 disables.
    early_failure_limit: int = 10
    #: After a stop is asked for, how long to let workers put down what they
    #: are holding before their requests are cancelled outright.
    stop_grace: float = 8.0
    #: Abort if the first N responses are all "missing" (see _check_all_missing).
    all_missing_probe: int = 200
    #: For a chain: abort if this many whole tile positions come back absent
    #: from *every* version before anything at all downloads. Counted in
    #: positions rather than responses because a chain asks each position of
    #: every version, so 200 responses can be only three positions -- far too
    #: little to condemn a job on. See `ChainDownloader._check_all_missing`.
    chain_absent_probe: int = 25
    #: Send the previous version's validator with each request, so a tile that
    #: has not changed comes back as 304 with no body. Costs the same number of
    #: requests; saves the transfer. Harmless where a server ignores it -- the
    #: tile simply arrives as it always did.
    conditional: bool = True
    #: Every Nth "unchanged" reply, ask for the tile properly and check the
    #: server was telling the truth. 0 disables the check, which is not
    #: advisable: see `Downloader._verify_unchanged`.
    conditional_probe: int = 200
    #: After this many consecutive "missing" responses *following* successful
    #: ones, re-request one of them to check the verdict is real. 0 disables.
    #: See :meth:`Downloader._verify_missing_run`.
    missing_run_probe: int = 400


@dataclass
class DownloadResult:
    fetched: int = 0
    missing: int = 0
    failed: int = 0
    skipped: int = 0
    #: Tiles the server confirmed unchanged without sending them.
    unchanged: int = 0
    unchanged_bytes: int = 0
    total_bytes: int = 0
    interrupted: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.interrupted and self.failed == 0


class _Aborted(Exception):
    """Internal signal: stop the pool and propagate ``reason``."""

    def __init__(self, reason: BaseException) -> None:
        super().__init__(str(reason))
        self.reason = reason


class Downloader:
    def __init__(
        self,
        plan: JobPlan,
        sources: dict[str, TileSource],
        writer: TileWriter,
        state: JobState,
        options: DownloadOptions,
        progress: Progress,
        *,
        log: Callable[[str], None] = lambda _msg: None,
    ) -> None:
        self.plan = plan
        self.sources = sources
        self.writer = writer
        self.state = state
        self.options = options
        self.progress = progress
        self.log = log

        self.result = DownloadResult()
        self._headers: dict[str, dict[str, str]] = {}
        self._stop = asyncio.Event()
        #: Set by a second stop: the polite wait is not working, take it.
        self._hard_stop = asyncio.Event()
        #: Tiles that failed for a reason other than the server asking us to
        #: slow down. A 429 means "later"; a timeout means "nothing here".
        self._dead_failures = 0
        self._abort_reason: BaseException | None = None
        self._error_streak = 0
        self._seen = 0
        self._missing_run = 0
        self._had_success = False
        #: A few of the most recent tiles called missing, kept so one can be
        #: re-requested to check the verdict. Coordinates only; nothing large.
        self._recent_missing: deque[tuple[int, int, int, str, str]] = deque(maxlen=64)
        #: The `_missing_run` length at which to next verify. Raised after each
        #: check that comes back clean, so a genuinely sparse park is not
        #: re-probed every few hundred tiles for the whole run.
        self._next_missing_check = 0
        self._verifying = False
        #: "Unchanged" replies since one was last checked against the real
        #: tile, and a guard so a check never nests inside itself.
        self._unchanged_since_check = 0
        self._verifying_unchanged = False
        self._said_waiting = False

    # -- helpers -----------------------------------------------------------

    def _source(self, mode: str) -> TileSource:
        return self.sources[mode] if mode in self.sources else next(iter(self.sources.values()))

    # -- what a subclass varies --------------------------------------------
    # A chain job fetches the same coordinate from every version of a park, so
    # the source, the destination and the resume record all depend on which
    # version is in hand. Everything else about fetching a tile -- the retries,
    # the classification, the rate limiting, the refusal detection -- is the
    # same either way, and is worth having in exactly one place.

    def _source_for(self, mode: str, version: str) -> TileSource:
        return self._source(mode)

    def _conditional_candidate(self, z: int, x: int, y: int, mode: str, version: str):
        """A row from a version already archived, to ask "still these bytes?".

        Only a library has anything to compare against; a zip or a folder of
        tiles knows nothing about other versions, so this is None there and
        every request goes out plain.
        """
        if not self.options.conditional:
            return None
        finder = getattr(self.writer, "unchanged_candidate", None)
        return finder(z, x, y, mode) if finder is not None else None

    def _store_unchanged(
        self, z: int, x: int, y: int, mode: str, version: str,
        candidate, etag: str | None, attempts: int,
    ) -> int:
        """File a tile the server says has not changed. Returns bytes saved."""
        saved = self.writer.write_unchanged(z, x, y, mode, candidate, etag)
        self.state.record(
            z, x, y, mode, STATUS_DONE,
            size=candidate["bytes"], etag=etag, sha256=candidate["sha256"],
            attempts=attempts,
        )
        return saved

    def _store_tile(
        self, z: int, x: int, y: int, mode: str, version: str,
        body: bytes, etag: str | None, digest: str, attempts: int,
    ) -> None:
        self.writer.write_tile(z, x, y, mode, body)
        self.state.record(
            z, x, y, mode, STATUS_DONE,
            size=len(body), etag=etag, sha256=digest, attempts=attempts,
        )

    def _note_missing(
        self, z: int, x: int, y: int, mode: str, version: str, attempts: int
    ) -> None:
        self.state.record(z, x, y, mode, STATUS_MISSING, attempts=attempts)

    def _note_failed(
        self, z: int, x: int, y: int, mode: str, version: str, attempts: int
    ) -> None:
        self.state.record(z, x, y, mode, STATUS_FAILED, attempts=attempts)

    async def _handle(self, client: httpx.AsyncClient, limiter, item) -> None:
        """Do one unit of queued work. For a chain that is a whole version run."""
        await self._fetch_tile(client, limiter, *item)

    def _abort(self, reason: BaseException) -> None:
        if self._abort_reason is None:
            self._abort_reason = reason
        self._stop.set()

    def _pending_tiles(self) -> Iterator[tuple[int, int, int, str]]:
        """Yield tiles still to do, skipping anything already terminal."""
        done_by_mode = {mode: self.state.completed(mode) for mode in (self.plan.modes or [""])}
        for z, x, y, mode in self.plan.iter_tiles():
            if _pack(z, x, y) in done_by_mode.get(mode, ()):
                self.result.skipped += 1
                self.progress.update(skipped=1)
                continue
            yield z, x, y, mode

    def _check_all_missing(self) -> None:
        """Catch "everything is 404/204" early instead of after 138k requests.

        For a worker-routed TDR job this is the expired-credential signal: the
        worker turns an upstream 403 into a 204, so bad cookies look exactly
        like a park with no coverage anywhere.
        """
        probe = self.options.all_missing_probe
        if self._had_success or self._seen < probe or self._missing_run < probe:
            return
        source = next(iter(self.sources.values()))
        hint = source.all_missing_hint or (
            "the first {n} tiles were all reported missing. Check the version "
            "code and zoom range -- this usually means the version does not "
            "exist at these coordinates."
        ).format(n=probe)
        error: BaseException
        if source.auth_statuses or source.uses_shared_proxy:
            error = CredentialsExpiredError(hint)
        else:
            error = TilearcError(hint)
        self._abort(error)

    def _check_all_failing(self) -> None:
        """Catch "every request fails" without waiting out the streak limit.

        `_check_all_missing` covers a server that answers "no tile here" to
        everything. This covers one that does not answer at all: a version the
        server has stopped serving times out rather than 404s, so nothing is
        ever classified missing and that check never fires. Meanwhile each
        failure has already cost its full set of retries, so the streak limit
        is a very long way off.
        """
        limit = self.options.early_failure_limit
        if limit <= 0 or self._had_success or self._dead_failures < limit:
            return
        source = next(iter(self.sources.values()))
        self._abort(TilearcError(
            f"{self._dead_failures} tiles failed outright and not one has "
            f"downloaded. The server is not answering for this version.\n"
            f"  A version the park has retired is the usual reason -- it stays "
            f"in the list long after its tiles stop being served.\n"
            f"  Try this in a browser; if it does not load, the version is "
            f"gone and there is nothing here to archive:\n"
            f"    {source.url(*self._first_coordinate())}"
        ))

    def _first_coordinate(self) -> tuple[int, int, int]:
        zoom = self.plan.zooms[0]
        return zoom.zoom, zoom.bounds.min_x, zoom.bounds.min_y

    async def _verify_missing_run(self, client: httpx.AsyncClient, limiter) -> None:
        """Check that a long run of "missing" really is missing.

        ``_check_all_missing`` only fires before the first success, which makes
        it blind to the more damaging case: a job that starts fine and is then
        refused part-way through. A CDN that answers 403 because it is rate
        limiting or blocking us looks exactly like one saying "no tile here",
        and *missing is terminal* -- recorded once, never retried, on this run
        or any future one. Left unchecked, a job carries on to the end and
        writes an archive full of holes while reporting zero failures.

        Guessing from the run length alone would be wrong: park bounds are
        rectangles and coverage is not, so a genuinely sparse map produces long
        legitimate runs. So do not guess -- re-request one of the tiles just
        called missing. If it comes back, the verdicts in this run are false
        and the run stops. If it is still missing, the map really is empty
        here; raise the bar and carry on.
        """
        probe = self.options.missing_run_probe
        if probe <= 0 or not self._had_success or self._verifying:
            return
        if self._missing_run < max(probe, self._next_missing_check):
            return
        if not self._recent_missing:
            return

        self._verifying = True
        try:
            z, x, y, mode, version = random.choice(list(self._recent_missing))
            source = self._source_for(mode, version)
            headers = self._headers.setdefault(mode, source.request_headers())
            await limiter.acquire()
            try:
                response = await client.get(source.url(z, x, y), headers=headers)
            except (httpx.TimeoutException, httpx.TransportError):
                return  # Inconclusive -- leave the threshold alone and retry later.
            outcome = source.classify(response.status_code, len(response.content))

            if outcome != Outcome.OK:
                # The verdict holds. Check again after twice as long a run, so a
                # sparse park is not re-probed every few hundred tiles all job.
                self._next_missing_check = self._missing_run + probe * 2
                self.log(
                    f"checked {z}/{x}/{y} after {self._missing_run:,} missing in a row "
                    f"— still absent, continuing"
                )
                return

            self._abort(
                TilearcError(
                    f"{self._missing_run:,} tiles in a row were recorded as having no "
                    f"imagery, but {z}/{x}/{y} downloaded fine when asked again just "
                    f"now. The server is refusing requests rather than reporting empty "
                    f"space — most likely rate limiting.\n"
                    f"  Those tiles are NOT missing, and 'missing' is normally "
                    f"permanent, so the job state now holds wrong answers.\n"
                    f"  Re-run with --retry-missing to re-ask for them (downloaded "
                    f"tiles are kept), and lower --rps."
                )
            )
        finally:
            self._verifying = False

    async def _verify_unchanged(
        self, client: httpx.AsyncClient, limiter,
        z: int, x: int, y: int, mode: str, version: str, candidate,
    ) -> None:
        """Check, now and then, that an "unchanged" reply told the truth.

        A conditional request trades the bytes for the server's word that they
        are the bytes we already have. That word is worth taking -- it is the
        whole saving -- but a wrong one files a tile into the archive that was
        never on the server, with a hash nobody computed, and nothing
        downstream would ever notice: the file it points at opens perfectly,
        because it is some other version's real tile.

        So every so often, ask for the tile properly and compare. The cost is
        one request in `conditional_probe`; what it buys is that a server which
        answers 304 wrongly is caught in the first few hundred tiles rather
        than discovered in a year.
        """
        probe = self.options.conditional_probe
        if probe <= 0 or self._verifying_unchanged:
            return
        self._unchanged_since_check += 1
        if self._unchanged_since_check < probe:
            return
        self._unchanged_since_check = 0

        self._verifying_unchanged = True
        try:
            source = self._source_for(mode, version)
            headers = self._headers.setdefault(mode, source.request_headers())
            await limiter.acquire()
            try:
                response = await client.get(source.url(z, x, y), headers=headers)
            except (httpx.TimeoutException, httpx.TransportError):
                return  # Inconclusive. Check again after the next run of them.
            if response.status_code != 200 or not response.content:
                return

            digest = hashlib.sha256(response.content).hexdigest()
            if digest == candidate["sha256"]:
                self.log(
                    f"checked {z}/{x}/{y} against the server after {probe:,} "
                    f"unchanged replies — it really is the same tile"
                )
                return

            self._abort(TilearcError(
                f"the server answered 'not modified' for {z}/{x}/{y} in version "
                f"{version}, but downloading it just now gave different bytes.\n"
                f"  Every tile this run recorded as unchanged is therefore "
                f"suspect: they were filed as copies of an earlier version "
                f"without ever being fetched.\n"
                f"  Turn off 'Trust the server when it says a tile has not "
                f"changed' and run again with 'Re-check tiles the server called "
                f"unchanged' ticked, which drops exactly those records and asks "
                f"for them properly."
            ))
        finally:
            self._verifying_unchanged = False

    # -- one tile ----------------------------------------------------------

    async def _fetch_tile(
        self, client: httpx.AsyncClient, limiter,
        z: int, x: int, y: int, mode: str, version: str = "",
    ) -> None:
        source = self._source_for(mode, version)
        url = source.url(z, x, y)
        headers = self._headers.setdefault(mode, source.request_headers())
        # Looked up once, not per attempt: it is a database read, and the
        # answer cannot change while this tile is in flight.
        candidate = self._conditional_candidate(z, x, y, mode, version)
        if candidate is not None:
            headers = {**headers, "If-None-Match": candidate["etag"]}
        attempts = 0

        while not self._stop.is_set():
            await self._wait_for_room()
            attempts += 1
            await limiter.acquire()
            try:
                response = await client.get(url, headers=headers)
                status = response.status_code
                body = response.content
                # A 304 is only an answer to a question we asked. Unsolicited,
                # it is a broken server, and classify treats it as such.
                outcome = (
                    UNCHANGED if status == 304 and candidate is not None
                    else source.classify(status, len(body))
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                status, body, outcome = 0, b"", Outcome.RETRY
                last_error: str | None = f"{type(exc).__name__}: {exc}"
            else:
                last_error = None if outcome != Outcome.RETRY else f"HTTP {status}"

            if outcome == UNCHANGED:
                self._had_success = True
                self._error_streak = 0
                self._missing_run = 0
                self._next_missing_check = 0
                self._seen += 1
                saved = self._store_unchanged(
                    z, x, y, mode, version, candidate,
                    response.headers.get("ETag") or candidate["etag"], attempts,
                )
                self.result.unchanged += 1
                self.result.unchanged_bytes += saved
                self.progress.update(ok=1)
                await self._verify_unchanged(
                    client, limiter, z, x, y, mode, version, candidate
                )
                return

            if outcome == Outcome.OK:
                self._had_success = True
                self._error_streak = 0
                self._missing_run = 0
                self._next_missing_check = 0
                self._seen += 1
                digest = hashlib.sha256(body).hexdigest()
                self._store_tile(
                    z, x, y, mode, version, body,
                    response.headers.get("ETag"), digest, attempts,
                )
                self.result.fetched += 1
                self.result.total_bytes += len(body)
                self.progress.update(ok=1, nbytes=len(body))
                return

            if outcome == Outcome.MISSING:
                self._error_streak = 0
                self._seen += 1
                self._missing_run += 1
                self._recent_missing.append((z, x, y, mode, version))
                self._note_missing(z, x, y, mode, version, attempts)
                self.result.missing += 1
                self.progress.update(missing=1)
                self._check_all_missing()
                await self._verify_missing_run(client, limiter)
                return

            if outcome == Outcome.AUTH:
                self._note_failed(z, x, y, mode, version, attempts)
                self._abort(
                    CredentialsExpiredError(
                        f"the tile server rejected our credentials (HTTP {status}) for "
                        f"{source.name}. Refresh the CloudFront signed cookies and "
                        f"re-run; already-archived tiles will not be re-fetched."
                    )
                )
                return

            # -- retryable ----------------------------------------------
            # Tell the limiter before deciding what to do with this tile: the
            # server pushed back on the *job*, and that stays true whether or
            # not we have retries left for this particular tile.
            if status in PUSHBACK_STATUSES and await limiter.penalise():
                self.log(
                    f"HTTP {status} from the server — easing off to "
                    f"{limiter.rate:.1f} req/s"
                )

            if attempts > self.options.retries:
                self._error_streak += 1
                # Push-back is not absence: a server saying "slow down" is
                # answering, and the rate limiter is already easing off.
                if status not in PUSHBACK_STATUSES:
                    self._dead_failures += 1
                self._note_failed(z, x, y, mode, version, attempts)
                self.result.failed += 1
                self.progress.update(failed=1)
                self.log(f"giving up on {z}/{x}/{y} after {attempts} attempts ({last_error})")
                self._check_all_failing()
                if self._error_streak >= self.options.error_streak_limit:
                    self._abort(
                        TilearcError(
                            f"{self._error_streak} tiles failed in a row (last: {last_error}). "
                            f"Stopping rather than hammering the server; the job is "
                            f"resumable, so re-run once things look healthy."
                        )
                    )
                return

            delay = self._retry_delay(response if status else None, status, attempts)
            self.log(f"retry {attempts}/{self.options.retries} for {z}/{x}/{y} in {delay:.1f}s")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return  # stop was set while waiting
            except asyncio.TimeoutError:
                continue

    async def _wait_for_room(self) -> None:
        """Hold off while the library's drive catches up.

        Only a writer that hands files on to somewhere slower says it is
        congested; the rest have finished by the time they return.
        """
        if not getattr(self.writer, "congested", False):
            self._said_waiting = False
            return
        if not self._said_waiting:
            self._said_waiting = True
            self.log(
                "Pausing: this computer is holding as many tiles as it should "
                "until the library's drive catches up."
            )
        while getattr(self.writer, "congested", False) and not self._stop.is_set():
            await asyncio.sleep(0.2)

    @property
    def hurried(self) -> bool:
        """A stop was asked for twice: do not wait for anything."""
        return self._hard_stop.is_set()

    def _retry_delay(self, response: httpx.Response | None, status: int, attempts: int) -> float:
        if response is not None and status == 429:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    return min(float(retry_after), self.options.backoff_max)
                except ValueError:
                    pass
        # Exponential with full jitter, so parallel workers do not resynchronise
        # into a thundering herd after a 429.
        window = min(self.options.backoff_base * (2 ** (attempts - 1)), self.options.backoff_max)
        return random.uniform(window / 2, window)

    async def _wind_down(self, running: asyncio.Future) -> None:
        """Wait for the pool — but not indefinitely once a stop is asked for.

        A worker only notices a stop between tiles. The request it is already
        on cannot be interrupted politely: it has to time out, and with a
        thirty-second timeout and retries behind it that is minutes. Waiting
        it out is not what "stopping" means to whoever pressed the button.

        So: wait for the run, and if a stop arrives first, give the workers a
        few seconds to put down what they are holding and then cancel the
        rest. Pressing stop again skips even that wait.
        """
        stopped = asyncio.ensure_future(self._stop.wait())
        hard = asyncio.ensure_future(self._hard_stop.wait())
        try:
            done, _pending = await asyncio.wait(
                {running, stopped}, return_when=asyncio.FIRST_COMPLETED
            )
            if running in done:
                await running
                return
            await asyncio.wait(
                {running, hard},
                timeout=max(0.0, self.options.stop_grace),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (stopped, hard):
                task.cancel()
            # Whatever is left is abandoned by the caller's `finally`, which
            # cancels the workers and closes the client under them.

    # -- pool --------------------------------------------------------------

    async def run(self) -> DownloadResult:
        options = self.options
        limiter = build_limiter(options.rps, adaptive=options.adaptive)
        queue: asyncio.Queue[tuple[int, int, int, str] | None] = asyncio.Queue(
            maxsize=options.concurrency * 4
        )

        limits = httpx.Limits(
            max_connections=options.concurrency,
            max_keepalive_connections=options.concurrency,
        )
        client = httpx.AsyncClient(
            limits=limits,
            timeout=httpx.Timeout(options.timeout),
            follow_redirects=True,
            http2=False,
        )

        async def worker() -> None:
            while True:
                item = await queue.get()
                try:
                    if item is None:
                        return
                    if self._stop.is_set():
                        continue
                    await self._handle(client, limiter, item)
                finally:
                    queue.task_done()

        async def feeder() -> None:
            for tile in self._pending_tiles():
                if self._stop.is_set():
                    break
                await queue.put(tile)
            for _ in range(options.concurrency):
                await queue.put(None)

        self._install_signal_handler()
        workers = [asyncio.create_task(worker()) for _ in range(options.concurrency)]
        feed = asyncio.create_task(feeder())
        running = asyncio.ensure_future(asyncio.gather(feed, *workers))
        try:
            await self._wind_down(running)
        except asyncio.CancelledError:  # pragma: no cover - defensive
            self.result.interrupted = True
            raise
        finally:
            self._remove_signal_handler()
            feed.cancel()
            for task in workers:
                task.cancel()
            await asyncio.gather(feed, *workers, return_exceptions=True)
            await client.aclose()
            self.state.flush()
            self.progress.render(force=True)

        if isinstance(limiter, AdaptiveRateLimiter) and limiter.penalties:
            self.result.warnings.append(
                f"the server pushed back {limiter.penalties} time(s); the rate was "
                f"reduced from {limiter.ceiling:g} to {limiter.rate:.1f} req/s. "
                f"Consider starting nearer {limiter.rate:.0f} req/s next time."
            )

        if self._abort_reason is not None:
            raise self._abort_reason
        return self.result

    # -- interrupt handling ------------------------------------------------

    def request_stop(self, message: str | None = None) -> None:
        """Ask the job to wind down: finish in-flight tiles, then save state.

        Safe to call from a signal handler or, via
        ``loop.call_soon_threadsafe``, from another thread -- which is how the
        GUI's Stop button reaches it.
        """
        if self._stop.is_set():
            # Asked twice. They have already waited through the polite one,
            # and a request in flight cannot be interrupted politely: it is on
            # a timeout that has to expire. So abandon it.
            if not self._hard_stop.is_set():
                self._hard_stop.set()
                self.log("Stopping now — abandoning the requests still in flight.")
            return
        self.result.interrupted = True
        self._stop.set()
        if message:
            self.log(message)

    def _install_signal_handler(self) -> None:
        self._previous: Any = None
        try:
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGINT, self._on_interrupt)
            self._handler_installed = True
        except Exception:
            # Only the main thread can own signal handlers; a GUI worker
            # thread cannot, and does not need to.
            self._handler_installed = False

    def _remove_signal_handler(self) -> None:
        if getattr(self, "_handler_installed", False):
            try:
                asyncio.get_running_loop().remove_signal_handler(signal.SIGINT)
            except Exception:  # pragma: no cover
                pass

    def _on_interrupt(self) -> None:
        self.request_stop("\ninterrupted -- finishing in-flight tiles and saving state...")
