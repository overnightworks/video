/** What the viewer shows: waiting for a picture, the first picture painted, or over for good. */
export type WatchState = "loading" | "drawn" | "ended";

export interface Watching {
  /** Ends the viewer and deletes it at the service, once the route has answered; the page going away does the same. */
  stop(): void;
}

const SDP_TYPE = "application/sdp";
const CREATED = 201;
const OVER = new Set(["failed", "closed"]);
// The longest a start may take to connect: the service's longest ICE gathering, nine
// round trips of 300 ms to the TURN relay and the route, and one retransmit.
const START_LIMIT_MS = 5_000 + 9 * 300 + 1_000;

/**
 * What the app sees and hears of a viewer: the `<video>` appended to `host`, silent until
 * its first picture, and the states `show` is told, each once and none after `ended`.
 */
function appendView(host: HTMLElement, show: (state: WatchState) => void) {
  let state: WatchState = "loading";
  const stream = new MediaStream();
  const video = document.createElement("video");
  video.playsInline = true;
  video.srcObject = stream;
  host.append(video);
  const report = (next: WatchState): void => {
    if (state === "ended" || state === next) return;
    state = next;
    show(next);
  };
  return {
    video,
    isEnded: (): boolean => state === "ended",
    add(track: MediaStreamTrack): void {
      if (track.kind === "audio") track.enabled = false;
      stream.addTrack(track);
    },
    drawn(): void {
      report("drawn");
      for (const track of stream.getAudioTracks()) track.enabled = true;
    },
    end(): void {
      report("ended");
      video.srcObject = null;
      video.remove();
    },
  };
}

// A closed DTLS transport is the service's close of the viewer; the connection's own
// state follows it only after the ICE consent has lapsed.
function follow(connection: RTCPeerConnection, up: () => void, over: () => void): void {
  const transport = connection.getReceivers()[0]!.transport!;
  const check = (): void => {
    if (connection.connectionState === "connected") up();
    if (OVER.has(connection.connectionState) || OVER.has(transport.state)) over();
  };
  connection.onconnectionstatechange = check;
  transport.onstatechange = check;
}

/** A peer that only receives audio and video, whose tracks go to `received`; `created` sees it before it is set up. */
function receiveOnlyPeer(
  iceServers: RTCIceServer[],
  received: (track: MediaStreamTrack) => void,
  created: (connection: RTCPeerConnection) => void,
): RTCPeerConnection {
  const connection = new RTCPeerConnection({ iceServers });
  created(connection);
  connection.addTransceiver("audio", { direction: "recvonly" });
  connection.addTransceiver("video", { direction: "recvonly" });
  connection.ontrack = ({ track }) => received(track);
  return connection;
}

/** Gathers the peer's candidates, POSTs its offer to `path` and returns the viewer's location and the answer. */
async function exchangeOffer(
  connection: RTCPeerConnection,
  path: string,
): Promise<{ location: string; response: Response }> {
  const gathered = new Promise<void>((resolve) => {
    connection.onicecandidate = ({ candidate }) => {
      if (candidate === null) resolve();
    };
  });
  await connection.setLocalDescription(await connection.createOffer());
  await gathered;
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": SDP_TYPE },
    body: connection.localDescription!.sdp,
  });
  const location = response.headers.get("Location");
  if (response.status !== CREATED || location === null) throw new Error(`the route answered ${response.status}`);
  return { location, response };
}

/**
 * Watches a session through the app's own route: a receive-only peer, one POST of its
 * offer to `path`, a `<video>` in `host`, silent until `show("drawn")` has returned. Every
 * failure, a start that has not connected within its limit included, is `ended` and deletes
 * the viewer the route made, as `stop` does; after it the viewer stays ended; nothing here
 * throws.
 */
export function watch(
  host: HTMLElement,
  path: string,
  iceServers: RTCIceServer[],
  show: (state: WatchState) => void,
): Watching {
  let location: string | undefined;
  let peer: RTCPeerConnection | undefined;
  const view = appendView(host, show);

  // Every end deletes what the route made; `keepalive` lets it outlive a page going away.
  const release = async (): Promise<void> => {
    if (!view.isEnded() || location === undefined) return;
    const viewer = location;
    location = undefined;
    await fetch(viewer, { method: "DELETE", keepalive: true }).catch(() => undefined);
  };
  // Once the route has answered, the peer stays up until the delete has gone out, so the
  // service ends the viewer by it; before the answer, the peer closes at once and the
  // delete follows the answer. A second end, a `stop()` from `show` included, waits for
  // the first one's delete instead of closing the peer ahead of it.
  let finished: Promise<void> | undefined;
  const finish = (): void => {
    clearTimeout(limit);
    window.removeEventListener("pagehide", finish);
    view.end();
    finished ??= release().finally(() => peer?.close());
  };

  const begin = async (): Promise<void> => {
    const connection = receiveOnlyPeer(iceServers, view.add, (created) => {
      peer = created;
    });
    const exchange = await exchangeOffer(connection, path);
    location = exchange.location;
    void release();
    if (view.isEnded()) return;
    await connection.setRemoteDescription({ type: "answer", sdp: await exchange.response.text() });
    follow(connection, () => clearTimeout(limit), finish);
    view.video.requestVideoFrameCallback(view.drawn);
    await view.video.play();
  };

  window.addEventListener("pagehide", finish);
  // Counted from here: gathering, the POST and the connection, but not the first frame,
  // which a hidden page does not paint.
  const limit = setTimeout(finish, START_LIMIT_MS);
  show("loading");
  begin().catch(finish);
  return { stop: finish };
}
