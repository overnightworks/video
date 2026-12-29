# Run the card proof

Reader: the operator on a host with the card. The proof drives the service through
the wire as an app does and writes a record of figures; a dry run drives the `fake`
provider and proves only that the drive works.

Needs: `setpriv` and `probe-run` on the host, `uv`, and a mono 16-bit WAV of at least
a second (`speech.wav`).

## Prepare FlashHead lite

From the repository root:

```sh
git submodule update --init
uv sync --locked --all-groups
uv sync --locked --all-groups --project providers/flashhead-lite
uv run --locked --project providers/flashhead-lite video-flashhead-lite-fetch-weights
```

The fetch fills `providers/flashhead-lite/weights` (about 8.2 GB) and, beside the
weights, `weights/notices`, the licence notices to keep when you pass the files on. It
ends non-zero naming the file it could not fetch, and a second run skips the
files it holds.

## Run

```sh
uv run --locked python scripts/prove_card.py --dry-run --audio speech.wav --record record.json
VIDEO_PROVIDER_ROOT=$PWD/providers VIDEO_CARD_MEMORY_MB=7168 \
  uv run --locked python scripts/prove_card.py --audio speech.wav --record record.json \
  --look-image face.png --lag-ms 500 1000
```

- `--record` must lie below the folder the command starts in; any other path is refused
  before anything runs. To write the record elsewhere, start in its folder and name the
  project and the checkout's paths absolutely:
  `cd <record's folder> && VIDEO_PROVIDER_ROOT=<checkout>/providers uv run --locked --project <checkout> python <checkout>/scripts/prove_card.py --audio speech.wav --record record.json`.
- `--look-image` serves a head-and-shoulders, centred, square PNG, JPEG or WebP as the
  look `alpha`; without it the cells use a stand-in square.
- `--cells` picks cells (`sentences`, `clear`, `looks`, `viewer`, `viewers`, `lag`,
  `hold`, `voice`); the default leaves out `hold` and `voice`.
- `hold` runs one session alternating speech and idle for `--hold-seconds` (default 300)
  in a group of its own at the largest `--lag-ms`. `--cpus` (such as `0,1` or `0-1`)
  pins the group to those CPUs and `--busy-workers` (which needs `--cpus`) starts that
  many spinning processes on them, all ended with the group. It records fps, `ended_by`, `max_behind_ms`,
  `max_idle_call_ms`, the group's thread count, the busy workers per CPU and the
  service's and the provider's CPU seconds (`service_cpu_seconds`, `provider_cpu_seconds`:
  the time on a CPU) and run-queue delay over the hold, each its own figure. A
  dry run's hold drives the fake at the card's cost (512x512, 24 frames and 0.6 s a
  render), so give it a lag above one render. A session that ends early (`late_frame`
  after a few seconds) is the hold's measured figure in the record (`ended_by`,
  `max_behind_ms`), not a failed cell: the command still exits 0.
- A hold runs at the lag the live page runs with (`MAX_LAG_MS` in
  `scripts/watch_live.py`); a smaller lag ends the record within seconds:

  ```sh
  VIDEO_PROVIDER_ROOT=$PWD/providers VIDEO_CARD_MEMORY_MB=7168 \
    uv run --locked python scripts/prove_card.py --audio speech.wav --record record.json \
    --cells hold --lag-ms 2400
  ```
- `voice` measures the voice's three lines while one session renders idle on the same
  card, in a group of its own at the largest `--lag-ms`. It needs a speech checkout and
  three options: `--voice-command`, the command line that starts speech's
  `scripts/voice_lines.py` without `--two-halves`, `--route` or the three line flags
  (the cell appends those, with the lines of `scripts/card_record.py`);
  `--voice-signal`, the line speech's command writes on standard error after its idle
  half; and `--voice-wait-seconds`, how long that command waits for the line that starts
  its loaded half. The last two are read from speech's `HALF_SIGNAL` and
  `CALLER_WAIT_SECONDS`. The command starts before the service, so the card's memory
  guard counts the voice's memory as in use before the face loads. Once the viewer has
  its first frame the cell writes the line, keeps the session open until the command
  ends, and records the command's document and exit status as it left them, the
  viewer's frames per second over the loaded half and the span they cover. A cell with
  a missing or contradictory option, or a `--voice-wait-seconds` the face's own bounds
  may outlast, ends the command with one line before any service starts. The cell is
  `not_measured` when the command ends before its signal or before its line, ends with
  no document, or when the session ends before the command does. The command judges the
  lines: its exit status 0 (met) or 3 (a line missed) is in the record beside its
  document, and the proof exits 0 for a miss, as it does for any judged figure.
- `--memory-floor-mb` is the free card memory the run keeps beside the cap.
- The command ends with one line naming the argument or setting it refuses, before any
  service starts.

## See it worked

The command exits 0 and prints the paths below. It exits non-zero when a cell, a group,
the memory guard or the kill fails; the record is written all the same, with each figure
that was not measured marked `not_measured` and its reason.

- `record.json`: the figures.
- `record.viewer.mp4` and `record.viewer-sheet-<n>.png`: one viewer's audio and
  video, and contact sheets of it; judge the picture by eye.
- `record.<group>.log`: each group's service log. After a stop (INT or TERM) whose
  teardown outlasts 25 seconds it also holds every stack of the group's process.
  `record.voice-command.log` is the voice command's standard error; a slow teardown
  of a stop before the command's signal, when no service log exists yet, leaves the
  stacks there.

A dry run's figures are the fake's (a 256x256 picture on any host, the hold's at the
card's cost): only a run on the card shows timing, memory and the picture.

## Run the released image on the card

Proves the image `VIDEO_IMAGE` names reaches READY on the card as the deployment runs it
(read-only root, `/tmp` writable and executable, no network), and that a cap too small for the model ends
in the worker's `provider.failed`. It needs `docker` (without sudo, with the card's runtime),
a gh login with the `read:packages` scope, and the operator's free card: the run refuses
before any container starts when the card's free memory minus the cap is below the floor.

```sh
uv run --locked python scripts/pull_image.py <image>
VIDEO_IMAGE=<image> VIDEO_CARD_MEMORY_MB=7168 \
  probe-run uv run --locked pytest -q -m image_card tests/e2e/test_image_card.py
```

`scripts/pull_image.py` takes a ghcr.io image with its tag or digest. It logs in to ghcr as
your gh login inside a temporary `DOCKER_CONFIG`
that it removes when it ends, so the login lives only for that run and your
`~/.docker` stays untouched.

A missing `VIDEO_IMAGE` fails the run naming it first; with that set, a missing cap fails
naming the cap. Every container the run starts is removed when its test ends.

It worked when pytest passes both tests and `docker ps -a` lists no container the run
started.
