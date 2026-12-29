# Watch the face live

Reader: the operator on the card host who wants to see and hear the face. One session,
one local page.

Needs: the browser package built (`pnpm run build` in `packages/browser`), the provider
prepared as in [the card proof](card-proof.md#prepare-flashhead-lite), `VIDEO_PROVIDER_ROOT`
set, a mono 16-bit WAV per sentence to speak, and `coturn` (platform's bootstrap installs
it with its system unit masked): the command starts its own relay on the loopback, which
carries the media across `probe-run`'s network namespace.

```sh
VIDEO_PROVIDER_ROOT=$PWD/providers uv run --locked python scripts/watch_live.py \
  --log service.log --audio speech.wav --look-image face.png
```

`--dry-run` drives the `fake` provider with no card guard. Several `--audio` files are
chosen by file name on the page.

The command prints `watch at http://127.0.0.1:<port>/` once the service is ready. Open it,
press "Ansehen" (a browser plays sound only after a click), then use the buttons to speak a
file, clear the sentence or end.

It stops the service at the end button, at SIGINT or SIGTERM, at the 1800 s cap and
when, after a viewer has attached, none has for a minute (a page no viewer has attached
to waits for the cap), and it writes nothing but `service.log` outside its scratch,
which it removes at the end. It exits non-zero when the session or the service ends by
itself.

When `probe-run` cannot forward a port, the command names the port that another process
holds, or both when it cannot tell.

## After a SIGKILL

A SIGKILL of `watch_live` itself leaves its scratch, `watch-live-*` in the temporary
directory (`$TMPDIR`, else `/tmp`). With a card run its largest entry is the compiler home,
which the service and the provider use as `HOME` and `TMPDIR`; a `--dry-run` leaves that
home empty. Beside it lie small state files:
`turn.log`, the relay's log, which names the per-run user; the identity directory with the
server key; the relay's port file; `watch.serving`, the marker the service start touches;
`watch.arguments`, the options the group's process was started with, which name the log, the
audio, the package and any look image by path; and, if the command was killed before the relay
listened, the relay's credential file (mode 0600).
Nothing sweeps it: another run may own a directory of that name. Check that no
`watch_live` is running, then remove the directories of the dead run:

```sh
rm -rf "${TMPDIR:-/tmp}"/watch-live-*
```
