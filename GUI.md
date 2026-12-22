# Park Tile Archiver — the desktop app

A window with five tabs: **Download**, **Library**, **Preview**, **Verify**
and **Bounds check**. It runs
on macOS and Windows from one codebase, and it drives the same `tilearc` engine
the command line uses, so both agree on every number.

---

## Building it

You need **Python 3.11 or newer**. macOS ships 3.9, which is too old:

```bash
brew install python@3.12        # or grab an installer from python.org
```

Then, from the project folder:

```bash
PYTHON=python3.12 ./build-app.sh
```

That creates a virtual environment, installs everything into it, and builds
**`dist/Park Tile Archiver.app`**. Drag it to your Applications folder and
double-click it like anything else. Use `./build-app.sh --run` to open it
straight after building.

If `python3 --version` already reports 3.11 or newer you can drop the `PYTHON=`
prefix.

The first build takes a few minutes, mostly downloading Qt. Later builds are
quick.

### Running it without building

Useful while changing the code, since there's no build step:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[gui]"
tilearc-gui
```

### On Windows

Same idea from PowerShell, with Python 3.11+ from python.org:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[gui]"
pip install pyinstaller
pyinstaller --clean --noconfirm packaging\ParkTileArchiver.spec
```

You get `dist\ParkTileArchiver\ParkTileArchiver.exe`.

### If the app doesn't start

`build-app.sh` launches the app it just built and fails loudly if it can't
start, so a broken bundle should never reach you silently. If one does, run the
executable inside the bundle directly — that prints the real error, which
double-clicking swallows:

```bash
"dist/Park Tile Archiver.app/Contents/MacOS/ParkTileArchiver"
```

To rule out packaging entirely, run the app straight from source:

```bash
source .venv/bin/activate
tilearc-gui
```

If that works and the bundle doesn't, the problem is PyInstaller, not the app.

### If a "Choose folder…" button beach-balls

macOS draws its file and folder panels in a **separate process**, and the app
sits and waits for one. When that service is wedged — a stale network mount in
the sidebar or an unreachable iCloud item is enough — the panel never opens and
the app beach-balls until the request gives up. Nothing in the app is stuck, and
nothing in the app can unstick it.

Two ways past it.

**Don't use the panel.** Every folder in the app can be typed, pasted or
dragged: drop a folder anywhere on the Download, Library or Verify tab and it's
taken as the destination. That works whatever the system panel is doing.

**Or use Qt's own picker**, which is drawn inside the app and never contacts the
service:

```bash
TILEARC_QT_DIALOGS=1 open "dist/Park Tile Archiver.app"
```

To make that the default, set it for your login shell:

```bash
launchctl setenv TILEARC_QT_DIALOGS 1
```

It's plainer than the macOS panel — no sidebar, no favourites — but it opens
immediately.

If the panel hangs for this app it will hang for others. Restarting the Finder
(⌥-right-click the Finder icon → Relaunch) or ejecting a disconnected network
volume usually clears it.

### Gatekeeper on first launch

The app isn't code-signed, so macOS may refuse a plain double-click the first
time. **Right-click the app → Open**, then confirm. Once only. `build-app.sh`
already clears the quarantine flag, which handles most cases.

---

## Using it

### Park data

The bar at the top shows where park configs are being read from. By default
that's the live repo:

```
https://raw.githubusercontent.com/OliveFinch/WDWMap/main
```

**Use local folder…** points it at a checkout instead — handy for testing
edits to `boundsByZoom` before pushing them. Nothing about the parks is built
into the app; the park list, version lists, tile templates and bounds all come
from those files.

### Tile library

The bar under *Park data* holds **one** library folder, and everything uses it:
downloads go there, the Library tab lists it, the Preview tab draws it. Choose
it once with **Choose library…**, or drop a folder onto any of those tabs. It
is remembered next time the app opens, so normally you choose it once and never
again. A folder that has gone — an external drive left at home — is quietly
ignored rather than leaving the app pointed at nothing.

**Opening a library no longer freezes the window.** Counting what an archive
holds is one pass over every tile of every version, which on a real library is
millions of rows and takes a noticeable moment. That now happens on a
background thread: the table says *Counting what this library holds…* and fills
when it is ready, instead of the window locking up until it finishes. Picking a
different library while one is still counting is safe — the slower answer is
discarded rather than overwriting the newer one.

### Download

1. **Park** and **Version** populate from the source above. Tick **Show
   retired** to include versions the viewer no longer lists — they usually
   still work, which is the whole reason for archiving them.
2. **Zoom levels** default to the park's whole range — z11 to z20 for WDW,
   which is the entire server. That is what archiving wants; the count
   roughly quadruples per level, so narrow it if you only need the top of
   the pyramid. Anything over 100,000 tiles gets a warning.
3. **Coverage** — leave **Only fetch tiles measured to exist** ticked. See
   below.
4. **Save to** — choose a format. The folder is the tile library from the bar
   at the top; you can also type, paste or drop one here, which repoints the
   whole app. The exact path that will be written is shown underneath; if the
   folder doesn't exist yet it says so, rather than quietly creating a tree at
   a mistyped path.
5. **Download**.

**Coverage.** The zoom bounds in the park configs are rectangles; the drawn map
is not, and the rectangles are wrong in both directions. Measured against the
real servers, the declared bounds ask for about 37% more tiles than exist and
miss around 1,700 that do. With the box ticked the job is planned from
`tools/measured-coverage.json` — the measured footprint of every zoom of every
park, including the L-shapes and the notches — instead of from the declared
rectangle. The file is built into the app, so a bundle carries its own copy;
**Choose…** points at a different one — a hand-edited copy, or a fresh file
after re-measuring a park.

**A footprint belongs to the version it was measured on.** The file in the repo
was measured against each park's current map. A park is redrawn between
versions, so pointing that footprint at an older server asks for tiles that
version never had — they come back as *no imagery* — and skips any ground the
old map covered and the new one dropped. The app says so in amber and asks
before starting. Archiving an old version exactly means tracing that version
first; carrying on archives what the two maps have in common.

Whenever a job is planned from the declared bounds instead, the estimate says
so and why: the box unticked, no file found, or a file with no measurements for
that park. It is never a silent fallback, because the difference does not show
up until you count the tiles afterwards.

**Speed.** *Parallel requests* and *Max requests/second* default to 5 and 10,
which is deliberately gentle — a full-depth park at 10 req/s takes many hours.
Raising both together is what actually speeds things up; the rate is the
binding constraint, and raising it without also raising the parallel requests
just leaves workers waiting. Keep the two roughly in proportion.

Leave **Slow down automatically if the server pushes back** ticked. It turns
the rate into a ceiling rather than a fixed speed: on HTTP 429 or 503 the job
halves its rate and creeps back up once the server settles. That way an
optimistic setting costs you time instead of your access.

The progress bar shows tiles done, bytes, throughput and time remaining, with a
breakdown of downloaded / already there / no imagery / failed.

**Asking instead of downloading.** Leave **Trust the server when it says a
tile has not changed** ticked. The library already stores a tile only where
its bytes differ from what it holds — but knowing they differ meant having
them, so every version was downloaded in full to find out.

With this on, each request carries the validator the server gave for that tile
in a version already archived. If the tile has not changed the server answers
*304 Not Modified* with no body, and it is filed as a copy of the one on disk
without ever coming down the wire.

Two things to be clear about:

- **It is the same number of requests.** Only the bytes are saved. If your
  *Max requests/second* is what is holding a run back — which it usually is —
  this will not make it finish sooner. It helps where the connection is the
  limit, and it always reduces what you pull down.
- **A server that ignores the question costs you nothing.** The tile arrives
  exactly as before. The log says which happened at the end of every run, so
  you can tell "saved nothing" from "was never on".

**If a server's word turns out to be wrong.** A tile confirmed this way is
recorded with a hash nobody computed, pointing at a real file that opens
perfectly — so a server answering *304* wrongly would fill the archive with
tiles that were never on it, and nothing downstream would notice. Every 200th
such reply is therefore checked by asking for the tile properly and comparing.
If one ever disagrees the job stops at once and says so. **Re-check tiles the
server called unchanged** is the way back: it drops exactly the records made on
the server's word and asks for them again, keeping everything genuinely
downloaded.

**Formats.** *Library* is the one to use for archiving more than one version of
a park — see the next section. *Folder of tiles* writes `{z}/{x}/{y}.jpg`
exactly as the Disney servers lay them out. *Zip archive* packs that same
structure into one file. *MBTiles database* produces a single file for map
tools — note it stores rows in TMS order, as that format requires.

**Archiving versions out of order.** A library stores a tile only where its
bytes differ from what it already holds, so a version's folder reads as *what
this update changed*. That is only true if the update before it is there. If
you pick a version whose predecessors are missing from the library, the app
says which ones and how many, and names the one published immediately before.

The missing versions are named, with their dates. **Retired versions are
marked and listed first**: the Version list hides those unless *Show retired*
is ticked, so they are the ones that otherwise send you hunting for something
that is not on screen. WDW has two of them — `136` and `146`.

Nothing is lost either way — no bytes are stored twice, and downloading the
missing versions later still stores only their own differences — but with gaps
the folders stop being a history: a version is then the difference from
whatever happens to be present, which is nothing anybody chose.

**Versions served from somewhere else.** A version with its own tile URL is
served from a host that isn't the park's. Sometimes that is the real source;
DLP's `jan2026` is not — it is a copy already downloaded and re-hosted, so
archiving it captures a snapshot of the archive rather than of the map. The
estimate says so in red and the app asks before starting one.

**If a run gets rate-limited.** "No imagery" is normally permanent — the tile
is not coming back, and re-asking every run would waste tens of thousands of
requests. But a server *refusing* requests also answers 403, and that looks
identical. The app now re-requests one of the tiles after a long run of them:
if it arrives, the run was a refusal, the job stops and says so. To recover,
tick **Re-check tiles previously found to have no imagery** and download again
— tiles already saved are kept.

### Stopping and resuming

**Stop** is safe at any point. It lets in-flight tiles finish, saves state, and
leaves everything resumable.

A worker only notices a stop between tiles, and the request it is already on
has to time out first — thirty seconds, with retries behind it. So the button
becomes **Force stop**: press it again and the requests still in flight are
abandoned rather than waited out. Nothing already downloaded is lost either
way; the job stays resumable.

**Where the work happens.** A library download works on this computer's own
drive and keeps only results on the library's. The working copy of the
catalogue, the resume record and tiles waiting to be moved live in
`~/Library/Application Support/…/Working files` on a Mac (set
`TILEARC_WORK_FOLDER` to put them elsewhere).

- New tiles are moved to the library in the background while the download
  carries on. A tile that has not changed is never written there at all.
- The catalogue is copied here when a job starts, unless this computer already
  has the current one, and copied back when it ends. This computer needs room
  for it, at about 330 bytes per tile per version, plus 2 GB to spare. Without
  that the job works directly on the library's drive, and says so.
- If the library's drive sleeps, drops off or fills up, downloading continues
  until 4 GB is waiting, then pauses until the drive is back.
- If a job ends without everything reaching the library, **Save to library**
  appears at the top of the window. The next download takes it along too.
- Until a job ends, the library's own catalogue is the one from before it.
  A very long run is worth stopping now and then: stopping saves, and the job
  resumes.

The hidden `.park-tile-library` file in the library's folder is how a drive is
recognised when it comes back. Leave it there. Zip, folder and MBTiles exports
are written directly, as before.

**If a job stops dead.** After two minutes with no tile completing, the
window says so rather than sitting there looking busy. Press Stop twice, and
quit the app if that does nothing: everything downloaded is already on disk
and the job resumes where it left off.

**A version the server no longer serves** stops the job early rather than
grinding through it. A retired version times out rather than answering "no
tile here", so the empty-park check never sees it — after ten outright
failures with nothing downloaded, the job stops and names a URL to try in a
browser. A server merely asking you to slow down (429, 503) does not count
towards that: the rate limiter eases off instead. Press **Download** again with the same settings and
it carries on: tiles already on disk are skipped, and so are tiles the server
has already said don't exist.

A zip job that was stopped is deliberately **not** packed. It stays as a
`.parts` staging folder until the job actually finishes — a premature archive
would look complete while the state database marked its tiles done, so the
missing ones could never be added later.

Resume state belongs to one job: one park, one version, one zoom range. Press
Download with different settings and the app finds a resume file tracking
something else, so it asks whether to start over. Starting over discards what
that file remembers, not any tiles: everything already on disk is simply
checked again.

### Library

Archiving every version of a park separately stores the same tile once per
version, and most tiles don't change between versions — a new map usually
redraws a corner of one park. WDW alone is 575,490 tiles a version across some
ninety versions; at 25 kB a tile that is 1.3 TB of mostly the same JPEG.

Choose the **Library** format and every version goes into one tree:

```
library/
  catalogue.sqlite
  wdw/
    47/        <- oldest version archived: the full map
      11/555/851.jpg
    105/       <- only the tiles that differ from 47
      17/35712/54688.jpg
```

Download oldest first. A tile is written only when its bytes differ from what
an earlier version already holds, so a later version's folder contains exactly
what that update changed.

Which means the folders lie: `wdw/105/11/0/0.jpg` not existing does **not**
mean version 105 lacks that tile — it means 105 didn't change it. The catalogue
is what says, for every tile of every version, which folder actually holds the
bytes, and this tab is how you read it.

It lists each park and version with the date its map is from, how many tiles it
has, how many are stored in its own folder, how many are shared with an earlier
version, and whether the run finished. Underneath is what not storing the
copies has saved. **Where is…** answers the folder question for one tile: type
a park, version and `z`/`x`/`y` and it gives the path on disk, naming the
version that holds it when that isn't the one you asked about. (The *mode* box
is for Tokyo only, whose map exists twice — `daytime` and `nighttime`.)

**The Date column.** Server codes are not in order — WDW runs 47, 105, 106 …
and then jumps to 900014458 and 671203034 — so sorting by code tells you
nothing about which map came first, which with ninety-three of them spanning
nine years is most of what you want to know.

The column shows the date **as the server words it** — `May '17`,
`Aug '18 (Late)`, `April 2019` — because a single month often carries two or
three maps and *Early* / *Mid* / *Late* is the only thing that separates them.
That text cannot sort itself, so the column sorts by the date parsed out of it
instead, with the qualifier breaking ties inside a month: `Oct '18` stays ahead
of `Oct '18 (Late)`. Tokyo's code is itself a timestamp and a dated snapshot
folder is already the answer, so those are used where there is no label. Where
nothing says at all — Hong Kong lists nine servers called only `Unknown 1`
through `Unknown 9` — the cell shows what the server called it and the tooltip
says nothing in it gives a date. Hovering any cell shows the parsed date.

The table opens sorted oldest first. Click any header to sort by that column;
the counts sort as numbers and the sizes as sizes, so `1,000` doesn't come out
below `999`.

The library is the one chosen in the bar at the top of the window, shared with
the Download and Preview tabs; dropping a folder on this tab points all three
at it. **Refresh** re-reads it after something has changed on disk.

### Initial copy — every version

Archiving a park a version at a time means starting, watching and resuming
ninety-three separate jobs. **Initial copy — every version…** on the Download
tab does the lot in one run. It takes one tile position and walks it through
every version oldest first —

```
47/19/90412/209771.jpg → 105/19/90412/209771.jpg → … → 671203034/19/90412/209771.jpg
```

— storing a tile only where its bytes differ from what an earlier version
already holds, and then moves to the next position. It always writes a library,
because that sharing is the whole point of it.

**It is not fewer requests.** Ninety-three versions of 575,490 tiles is
53,520,570 either way round; turning the loop inside out does not shrink the
product. At 10 requests/second that is about two months, at 21 about a month.
What it saves is the babysitting, not the fetching — the button says so before
it starts, with the arithmetic for the park and zoom range you picked.

The two things to weigh:

- **Stopping half way leaves every version part-archived**, rather than the
  oldest ones finished and the rest untouched. That is the price of this order.
  Nothing is lost — it resumes exactly, including part-way through a tile's
  chain — but a half-finished chain is not a usable archive of anything yet.
- **Only one version's footprint has been measured**, so the others will report
  tiles they never had as *no imagery*. That is the park's history rather than a
  fault: the map grew, and the versions that predate a corner of it genuinely
  have nothing there. Those absences are recorded in the catalogue, which is
  what makes a resume skip them instead of asking again every run — and what
  lets you ask later when a given tile first appeared.

**If it stops early saying positions are absent.** A chain refuses to grind
through 31 million requests when nothing at all is coming back, so it stops
once 25 tile positions in a row turn out to be absent from every version with
nothing yet downloaded. It names a URL when it does — open that in a browser.
If it loads, the tiles are there and the fault is in the app; if it 404s, those
coordinates are genuinely not on the server and the zoom range or the coverage
file is what to look at.

Positions the library already holds never count towards that: starting a chain
over a folder that already has some versions archived means those are skipped
rather than fetched, so nothing downloads while the older versions legitimately
report nothing — which is not the same as a job asking for coordinates that do
not exist.

Resume is coordinate by coordinate. The state database holds one row per tile
position rather than one per position per version, which is the difference
between 575,490 rows and 53,520,570; within a position it is the catalogue that
remembers which versions are already settled.

**Check files…** walks the tree and sets it against the catalogue. Downloading
versions out of order wastes nothing — dedup is by content, so no order can
duplicate anything — but a run cut off between commits can leave litter:

- **tile files nothing points at**, from a run that stopped before recording them
- **half-written files**, from a write cut off mid-rename
- **rows whose file has gone**, which are not litter but a hole in the archive;
  it names them rather than offering to delete anything

It reports first and asks before removing anything, and only ever removes what
the catalogue does not reference. Afterwards it compacts the catalogue, which
is what hands back the space that deleting rows leaves behind.

**Parks with no version history.** DLP has no selectable servers — it is always
"current". Filing every download of it under `current` would have each one
overwrite the last, so those go into a folder named for the date instead:
`dlp/2026-07-27/`. Download it again in six months and you get a second
snapshot, with only the tiles that changed stored in it.

### Missing tiles are normal

Park bounds are rectangles; the drawn map is not. A 403 or 404 means "no tile
here", so those are counted under **no imagery** rather than treated as errors.
A full WDW job legitimately reports thousands.

### Preview

The archive drawn back into a map. Pick a park and a version, then move around
it the way you would any map:

- **Drag** with the left button to pan — the map follows the hand.
- **Scroll** to zoom. Three notches of a mouse wheel make one zoom level, and
  the steps between are drawn scaled rather than snapped, so a trackpad moves
  it as smoothly as it was pushed. It zooms on the pointer: whatever is under
  the cursor stays under it.
- **Double-click** to zoom in a level.

There are no scrollbars. The zoom dropdown still works for jumping straight to
a level, and follows the wheel.

**Changing version keeps your place.** Both the zoom level and the part of the
map you are looking at survive, so you can step through versions and watch one
corner change rather than being thrown back to the whole park each time. The
level is kept whenever the next version has it; changing *park* starts afresh,
there being nothing to come back to.

**Highlight what changed in this version** outlines in red the tiles that
version holds in its own folder — the ones whose imagery differs from every
version archived before it. It is the same test the library used when deciding
whether to write the file at all, so it is exactly what that update redrew. The
status line counts them. The oldest version archived has nothing behind it, so
all of it reads as changed; that is true rather than a fault.

It reads the **catalogue**, not the folders, which is the only way this can
work: a version's folder holds just the tiles that changed in it, so drawing
the folder would show a handful of squares in a sea of gaps. The catalogue
knows where every tile of every version really is, so a version shows its whole
map — composed, for most tiles, from some older version's files. Hover a tile
and the status line names it and says which version actually stores it.

Nothing is loaded in bulk. A z20 layer is 344,064 tiles; the canvas asks only
for the rectangle on screen, so panning across the deepest zoom costs what
panning across the shallowest does.

**Shanghai draws upside down** until you tick *Rows count up from the south
(TMS)*. SHDR numbers its tile rows from the bottom where every other park
numbers them from the top, and the catalogue stores server coordinates as the
server gives them.

It shows the library chosen at the top of the window, the same one the Download
and Library tabs use; dropping a folder here points all three at it.

### Verify

Point it at a zip, folder or MBTiles archive. It checks every tile is a
complete, readable image and that the counts match the archive's manifest. Deep
checking is on by default — that is what catches a truncated download.

### Bounds check

Runs the same checks as `tilearc doctor`. The zoom bounds in the park configs
are maintained by hand and have drifted, and this lists what looks wrong:

| Check | Meaning |
|---|---|
| `span` | A zoom is less than 2× its parent's width or height |
| `coverage` | The child rectangle doesn't cover the parent's footprint |
| `aspect` | The width:height ratio inverts — the signature of swapped X/Y |
| `zoom-range` | Bounds outside `minZoom`/`maxZoom`, or a zoom with no bounds |

It never edits a config. A rectangle silently widened would add thousands of
404s to every future job; one silently narrowed would drop part of the map
without telling you.

**These checks guess.** `span` and `coverage` assume a pyramid covers the same
ground at every zoom, and WDW does not — it crops as you zoom in, from about
172 km across at z11 to 13 km at z19. Most of what they report for WDW is that
legitimate cropping, which is why the next button exists.

### Measure from server…

If the measurement comes back clean and the park's footprint is **rectangles
at every zoom**, it offers to record that version in `measured-coverage.json`
as the one the footprint was confirmed against. That is what stops the
Download tab warning about a version mismatch it has just checked.

Only offered for a rectangular footprint, because four edges per zoom is all
this measures. Where there is an L or a notch — Hong Kong, Disneyland — the
edges can match while the inside has moved, so a clean measurement would not
be the evidence it looks like, and the file is left alone.

Stops guessing and asks. For each zoom it checks the four declared edges
against the real tile server and walks outward or inward until it finds where
the map actually stops.

It tells you the cost and asks first, changes nothing, and hands back a
`boundsByZoom` block to paste into
`parks/{id}/{id}_config.json`. Measuring all of WDW is about 1,100 requests;
probes ask for one byte per tile, not the whole image.

Once that block is committed to the viewer repo, **both apps pick it up** — the
archiver stops requesting tiles that were never there, and the viewer stops
hiding parts of the map that were.

Tokyo Disney Resort can't be measured here: it needs credentials and a proxy.

---

## Tokyo Disney Resort

Pick Tokyo Disney Resort in the Park list and an extra panel appears. TDR has
no public tile URL, so it needs three things the other parks don't:

- **Map** — the resort is drawn twice, daytime and nighttime. "Both" fetches
  two complete sets, so it doubles the job.
- **Fetch via** — the viewer's Cloudflare Worker (the default, and what the
  live site uses) or direct from the origin. Direct needs all three CloudFront
  signed cookies and the mobile-app User-Agent.
- **Credentials** — leave blank to look in the usual places
  (`./tdr_credentials.json`, the `TILEARC_TDR_*` environment variables, then
  the park config), or point at a file. The line under the box says where the
  credentials were found and when they expire.

**Watch the quota.** The Worker is on Cloudflare's free tier — 100,000
requests a day — and it also serves everyone using the live map. Jobs over
10,000 tiles are refused unless you confirm, because a full TDR run is ~138,000
tiles *per mode* and would take the map down for the rest of the day. Fetching
directly bypasses the Worker entirely and doesn't touch that quota.

**If every tile comes back missing,** the cookies have almost certainly
expired. Through the Worker an upstream 403 arrives as `204 No Content`, which
is indistinguishable from a tile that genuinely isn't there — so dead
credentials look like a successful download of nothing. The app checks expiry
before starting and says so in the panel.

---

## Checking it works

The tile arithmetic has known-good answers. Set the zoom range to a park's full
span and compare:

| Park | Full depth | To z18 | To z17 |
|---|---|---|---|
| wdw | 575,450 | 145,370 | 37,850 |
| dlr | 484,008 | 28,840 | 7,336 |
| dlp | 131,064 | 32,760 | 8,184 |
| hkdl | 21,852 | 1,372 | 348 |
| shdr | 12,897 | 1,233 | 633 |

Two more worth a glance, because they're the easiest things to get wrong:

- **DLP ▸ Jan 2026** — the example URL must start `https://pub-…r2.dev/`, not
  `media.disneylandparis.com`. That version overrides the park's tile server.
- **SHDR at z17 only** — must end `/17/26447/7084.jpg`. SHDR's `yScheme` is
  `tms`, but its stored bounds are already in server space; flipping them would
  fetch `/124051.jpg`, a mirrored band from the wrong part of the world.

Both are covered by automated tests (`tests/test_gui.py`), which run headless:

```bash
pip install -e ".[dev]"
pytest tests/test_gui.py
```

---

## What the app doesn't do

Use the `tilearc` command line for:

- **`--bbox`** clipping to a geographic area.
- Scripting anything, via `--json` on most commands.
