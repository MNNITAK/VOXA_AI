/**
 * Drives a browser call: LiveKit media in one direction, engine events in the
 * other.
 *
 * Two channels, because they carry different things. LiveKit carries audio and
 * nothing else. The transcript, the thinking/speaking states and barge-in all
 * come from the engine's own event bus over the monitor socket — the same feed
 * the monitor page consumes, so a web call needs no bespoke reporting path on
 * the worker side.
 *
 * The connect order is deliberate and is the one thing not to "simplify": the
 * agent greets the instant it joins, so it is dispatched only after the browser
 * is in the room and listening. Reversed, the greeting plays to an empty room
 * and the caller hears silence. See `services/calls.start_web_call`.
 */

"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Room, RoomEvent, Track, type RemoteTrack } from "livekit-client";

import { api } from "./api";

export type CallPhase =
  | "idle"
  /** Waiting on the browser's microphone prompt. Its own phase because it is
   *  the only step that waits on a human, and it is where a stuck call almost
   *  always is — a dismissed prompt never resolves and never rejects. */
  | "permission"
  | "connecting"
  | "listening"
  | "thinking"
  | "speaking"
  | "ended"
  | "error";

export interface TranscriptLine {
  id: string;
  role: "user" | "agent";
  text: string;
  /** Interim lines are replaced in place as speech recognition firms up. */
  interim: boolean;
}

interface EngineEvent {
  type: string;
  timestamp: number;
  data: Record<string, unknown>;
}

/**
 * Fail loudly instead of spinning.
 *
 * Every remote step here can hang rather than reject — an unreachable media
 * host, a proxy that accepts and never answers. During a live demo a spinner
 * that never resolves is worse than an error, because there is nothing to act
 * on. Each step therefore carries its own deadline and names itself.
 */
function withTimeout<T>(work: Promise<T>, ms: number, label: string): Promise<T> {
  return Promise.race([
    work,
    new Promise<never>((_, reject) =>
      setTimeout(() => reject(new Error(`${label} timed out after ${ms / 1000}s.`)), ms),
    ),
  ]);
}

/**
 * Ask for the microphone as an explicit first step.
 *
 * LiveKit would request it implicitly, but then a refusal surfaces as a vague
 * connection failure. Asking up front means the three outcomes a caller can
 * actually cause — denied, no device, dismissed — each get their own sentence.
 */
async function requestMicrophone(): Promise<void> {
  if (!navigator.mediaDevices?.getUserMedia) {
    throw new Error("This browser cannot access the microphone.");
  }

  let stream: MediaStream;
  try {
    stream = await withTimeout(
      navigator.mediaDevices.getUserMedia({ audio: true }),
      45_000,
      "Microphone permission",
    );
  } catch (cause) {
    const name = (cause as { name?: string })?.name;
    if (name === "NotAllowedError") {
      throw new Error(
        "Microphone access was blocked. Allow it in the address bar, then try again.",
      );
    }
    if (name === "NotFoundError") {
      throw new Error("No microphone was found on this device.");
    }
    throw cause;
  }

  // Released immediately: this was a permission probe, and LiveKit opens its
  // own track. Holding it would leave the browser's recording indicator lit.
  stream.getTracks().forEach((track) => track.stop());
}

/** Reads whichever key the engine used for the utterance text. */
function textOf(data: Record<string, unknown>): string {
  for (const key of ["text", "transcript", "content", "message"]) {
    const value = data[key];
    if (typeof value === "string" && value.trim()) return value;
  }
  return "";
}

export function useWebCall(agentId: string | null) {
  const [phase, setPhase] = useState<CallPhase>("idle");
  const [error, setError] = useState<string | null>(null);
  const [transcript, setTranscript] = useState<TranscriptLine[]>([]);
  /** 0–1 loudness of whoever currently holds the floor, for the orb. */
  const [level, setLevel] = useState(0);
  /** Briefly true when the caller talks over the agent. */
  const [bargedIn, setBargedIn] = useState(false);

  const roomRef = useRef<Room | null>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const audioRef = useRef<AudioContext | null>(null);
  const frameRef = useRef<number | null>(null);
  const callIdRef = useRef<string | null>(null);

  const stop = useCallback(async () => {
    if (frameRef.current !== null) cancelAnimationFrame(frameRef.current);
    frameRef.current = null;

    socketRef.current?.close();
    socketRef.current = null;

    await roomRef.current?.disconnect();
    roomRef.current = null;

    // Closing the AudioContext matters: browsers cap how many a page may hold,
    // and a demo that is started and stopped a dozen times would hit it.
    await audioRef.current?.close().catch(() => {});
    audioRef.current = null;

    setLevel(0);
  }, []);

  /** Drive the orb from the agent's audio, sampled once per animation frame. */
  const meter = useCallback((track: RemoteTrack) => {
    const stream = new MediaStream([track.mediaStreamTrack]);
    const ctx = new AudioContext();
    audioRef.current = ctx;

    const analyser = ctx.createAnalyser();
    analyser.fftSize = 256;
    // Without smoothing the orb strobes on every consonant; this reads as a
    // voice rather than a VU meter.
    analyser.smoothingTimeConstant = 0.75;
    ctx.createMediaStreamSource(stream).connect(analyser);

    const bins = new Uint8Array(analyser.frequencyBinCount);
    const tick = () => {
      analyser.getByteFrequencyData(bins);
      let sum = 0;
      for (const value of bins) sum += value * value;
      const rms = Math.sqrt(sum / bins.length) / 255;
      // Speech sits low in a linear scale; the curve lifts normal talking into
      // the visible range without pinning loud passages at 1.
      setLevel(Math.min(1, Math.pow(rms, 0.6) * 1.9));
      frameRef.current = requestAnimationFrame(tick);
    };
    tick();
  }, []);

  const onEngineEvent = useCallback((event: EngineEvent) => {
    const text = textOf(event.data);

    switch (event.type) {
      case "agent.thinking":
        setPhase("thinking");
        break;

      case "agent.speech_started":
        setPhase("speaking");
        break;

      case "agent.speech_ended":
        setPhase("listening");
        break;

      case "user.interrupted":
        // The moment worth showing off: the caller cut in and the agent
        // stopped. Cleared on a timer so it reads as a flash, not a state.
        setBargedIn(true);
        setTimeout(() => setBargedIn(false), 1600);
        break;

      case "user.transcript_interim":
      case "user.transcript_final": {
        if (!text) break;
        const final = event.type === "user.transcript_final";
        setTranscript((lines) => {
          const last = lines[lines.length - 1];
          // Interim results arrive repeatedly for the same utterance, so the
          // open line is rewritten rather than appended to.
          if (last?.role === "user" && last.interim) {
            return [...lines.slice(0, -1), { ...last, text, interim: !final }];
          }
          return [
            ...lines,
            { id: `u-${event.timestamp}`, role: "user", text, interim: !final },
          ];
        });
        break;
      }

      case "agent.transcript": {
        if (!text) break;
        setTranscript((lines) => [
          ...lines,
          { id: `a-${event.timestamp}`, role: "agent", text, interim: false },
        ]);
        break;
      }
    }
  }, []);

  /** Subscribe to engine events for this call only. */
  const listen = useCallback(
    async (callId: string) => {
      const { url } = await fetch("/api/ws-url").then((r) => r.json());
      const socket = new WebSocket(url);
      socketRef.current = socket;

      socket.onmessage = (message) => {
        const payload = JSON.parse(message.data);
        // One socket carries every live call on the platform.
        if (payload.call_id && payload.call_id !== callId) return;

        if (payload.type === "event") onEngineEvent(payload.event as EngineEvent);
        else if (payload.type === "call_ended") {
          setPhase("ended");
          void stop();
        }
      };
    },
    [onEngineEvent, stop],
  );

  const start = useCallback(async () => {
    if (!agentId) return;

    setError(null);
    setTranscript([]);

    try {
      // 1. Microphone first. It is the only step that waits on a person, and
      //    doing it before anything is reserved means a refusal costs nothing
      //    server-side — no orphaned room, no call row.
      setPhase("permission");
      await requestMicrophone();

      setPhase("connecting");

      // 2. Reserve the room. The agent is not in it yet.
      const session = await withTimeout(
        api.calls.startWeb({ agent_id: agentId }),
        20_000,
        "Starting the call",
      );
      callIdRef.current = session.call_id;

      // The browser needs the LiveKit host directly — media does not go
      // through the Next.js proxy the REST calls use.
      const url = process.env.NEXT_PUBLIC_LIVEKIT_URL || session.livekit_url;
      if (!url) throw new Error("NEXT_PUBLIC_LIVEKIT_URL is not set.");

      // 3. Join and publish the microphone.
      const room = new Room({ adaptiveStream: false, dynacast: false });
      roomRef.current = room;

      room.on(RoomEvent.TrackSubscribed, (track: RemoteTrack) => {
        if (track.kind !== Track.Kind.Audio) return;
        // attach() returns an element already wired for playback; it is kept
        // out of the DOM deliberately — nothing needs to see it.
        track.attach();
        meter(track);
      });
      room.on(RoomEvent.Disconnected, () => setPhase("ended"));

      await withTimeout(room.connect(url, session.token), 20_000, `Connecting to ${url}`);
      await withTimeout(
        room.localParticipant.setMicrophoneEnabled(true),
        15_000,
        "Publishing the microphone",
      );

      await listen(session.call_id);

      // 4. Only now bring the agent in, so its greeting has an audience.
      await withTimeout(
        api.calls.connectWeb(session.call_id),
        20_000,
        "Starting the agent",
      );
      setPhase("listening");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not start the call.");
      setPhase("error");
      await stop();
    }
  }, [agentId, listen, meter, stop]);

  const hangUp = useCallback(async () => {
    await stop();
    setPhase("ended");
  }, [stop]);

  // Leaving the page mid-call must not leave a room open and billing.
  useEffect(() => () => void stop(), [stop]);

  return { phase, error, transcript, level, bargedIn, start, hangUp };
}
