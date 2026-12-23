// The page of a stand-in app: it calls `watch` and records what the browser shows and plays.
import { watch } from "/dist/index.js";

const BRIGHT = 128;
const SAMPLED_PIXELS = 8;
const POLL_MILLISECONDS = 20;

const host = document.getElementById("host");
const states = [];
const thrown = [];
const flashes = [];
const heard = [];
const arrived = [];
const heldFrames = [];
let presented = 0;
let appended = 0;
let mutedSets = 0;
let soundingInDrawn = null;
let videosInEnded = null;
let videosAfterEnded = null;
let statesOnReturn = null;
let watching;

new MutationObserver((records) => {
  const added = records.flatMap((record) => [...record.addedNodes]);
  appended += added.filter((node) => node instanceof HTMLVideoElement).length;
}).observe(host, { childList: true });

const mutedProperty = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "muted");
Object.defineProperty(HTMLMediaElement.prototype, "muted", {
  ...mutedProperty,
  set(value) {
    mutedSets += 1;
    mutedProperty.set.call(this, value);
  },
});

const requestFrame = HTMLVideoElement.prototype.requestVideoFrameCallback;

function show(state) {
  states.push(state);
  if (state === "drawn") {
    soundingInDrawn = host.querySelector("video").srcObject.getAudioTracks().some((track) => track.enabled);
  }
  if (state === "ended") {
    videosInEnded = host.querySelectorAll("video").length;
    // Runs once the task that called `show` has no more of its own code to run.
    queueMicrotask(() => (videosAfterEnded = host.querySelectorAll("video").length));
  }
}

window.addEventListener("error", (event) => thrown.push(String(event.message)));
window.addEventListener("unhandledrejection", (event) => thrown.push(String(event.reason)));

const until = async (condition) => {
  while (!condition()) await new Promise((resolve) => setTimeout(resolve, POLL_MILLISECONDS));
};

function recordFrames(video) {
  const context = new OffscreenCanvas(SAMPLED_PIXELS, SAMPLED_PIXELS).getContext("2d", { willReadFrequently: true });
  let wasBright = false;
  const onFrame = (_now, metadata) => {
    presented = metadata.presentedFrames;
    context.drawImage(video, 0, 0, SAMPLED_PIXELS, SAMPLED_PIXELS);
    const bright = context.getImageData(0, 0, 1, 1).data[0] > BRIGHT;
    if (bright && !wasBright) flashes.push(metadata.presentationTime);
    wasBright = bright;
    video.requestVideoFrameCallback(onFrame);
  };
  video.requestVideoFrameCallback(onFrame);
}

async function recordSound(stream, onsets) {
  await until(() => stream.getAudioTracks().length > 0);
  const context = new AudioContext();
  await context.audioWorklet.addModule("/onset-worklet.js");
  const onset = new AudioWorkletNode(context, "onset");
  // A beep is heard once it has passed the output path the page can see, `outputLatency`.
  onset.port.onmessage = ({ data: contextTime }) => {
    const output = context.getOutputTimestamp();
    onsets.push(output.performanceTime + (contextTime - output.contextTime + context.outputLatency) * 1000);
  };
  // Chromium gives a MediaElementAudioSourceNode only silence for a MediaStream source, so
  // the onset node taps the stream the element plays and passes it on to the speakers.
  context.createMediaStreamSource(stream).connect(onset).connect(context.destination);
}

window.stage = {
  begin(path, iceServers = []) {
    try {
      watching = watch(host, path, iceServers, show);
      statesOnReturn = [...states];
    } catch (error) {
      thrown.push(String(error));
    }
  },
  stop: () => watching.stop(),
  async measure() {
    const video = host.querySelector("video");
    recordFrames(video);
    await recordSound(video.srcObject, heard);
  },
  // Listens to a copy of the sound track, which stays enabled whatever the viewer does with its own.
  async measureArriving() {
    const stream = host.querySelector("video").srcObject;
    await until(() => stream.getAudioTracks().length > 0);
    const copy = stream.getAudioTracks()[0].clone();
    copy.enabled = true;
    await recordSound(new MediaStream([copy]), arrived);
  },
  // Holds every frame callback back until released, as a page that paints nothing does.
  holdFrames() {
    HTMLVideoElement.prototype.requestVideoFrameCallback = function (callback) {
      heldFrames.push([this, callback]);
      return heldFrames.length;
    };
  },
  releaseFrames() {
    HTMLVideoElement.prototype.requestVideoFrameCallback = requestFrame;
    for (const [video, callback] of heldFrames.splice(0)) video.requestVideoFrameCallback(callback);
  },
  read: () => ({
    states,
    states_on_return: statesOnReturn,
    thrown,
    presented,
    flashes,
    heard,
    arrived,
    appended,
    muted_sets: mutedSets,
    sounding_in_drawn: soundingInDrawn,
    videos_in_ended: videosInEnded,
    videos_after_ended: videosAfterEnded,
  }),
};

// A page that begins on load has had no user activation, as an app's page has not.
const requested = new URLSearchParams(location.search).get("watch");
if (requested !== null) window.stage.begin(requested);
