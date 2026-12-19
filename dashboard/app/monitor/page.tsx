"use client";

/**
 * Live call monitor.
 *
 * Subscribes to the control plane's fan-out WebSocket and renders every call in
 * progress: state, transcript as it happens, which providers are actually
 * serving, live latency and running cost.
 *
 * The socket carries a `bootstrap` message on connect containing current state,
 * so a monitor opened mid-call paints immediately instead of waiting for the
 * next event. If the socket drops it reconnects with backoff and re-bootstraps;
 * a polling fallback keeps the page useful even if the socket never connects.
 */

import {
  Activity,
  AlertTriangle,
  Bot,
  Gauge,
  PhoneOff,
  Radio,
  Wrench,
  Zap,
} from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";

import { Transcript } from "@/components/calls/Transcript";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  CardHeader,
  Dot,
  EmptyState,
  ErrorState,
  Skeleton,
  cx,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { openMonitorSocket } from "@/lib/monitor";
import { clockTime, duration, latency, latencyTone, money, titleCase } from "@/lib/format";
import type { LiveCall, LiveEvent } from "@/lib/types";

type Connection = "connecting" | "live" | "polling" | "offline";

const STATE_TONE: Record<string, "ok" | "info" | "accent" | "neutral"> = {
  listening: "info",
  thinking: "accent",
  speaking: "ok",
  idle: "neutral",
  ending: "neutral",
};

export default function MonitorPage() {
  const t = useTranslations("pages.monitor");
  const toast = useToast();
  const [calls, setCalls] = useState<Record<string, LiveCall>>({});
  const [selected, setSelected] = useState<string | null>(null);
  const [connection, setConnection] = useState<Connection>("connecting");

  // Until one request or the socket has answered, "no calls" is not known.
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const socketRef = useRef<WebSocket | null>(null);
  const retryRef = useRef(0);
  const closedRef = useRef(false);

  const replaceCalls = useCallback((list: LiveCall[]) => {
    setCalls(Object.fromEntries(list.map((c) => [c.call_id, c])));
    setLoaded(true);
    setError(null);
  }, []);

  const refresh = useCallback(
    () =>
      api.monitor.active().then(
        (data) => {
          replaceCalls(data.calls);
          return true;
        },
        (err: unknown) => {
          setError(err instanceof Error ? err.message : "Could not load live calls.");
          return false;
        },
      ),
    [replaceCalls],
  );

  const applyMessage = useCallback((message: Record<string, unknown>) => {
    const type = message.type as string;

    if (type === "bootstrap") {
      replaceCalls((message.calls as LiveCall[]) ?? []);
      return;
    }

    const callId = message.call_id as string;
    if (!callId) return;

    if (type === "call_ended") {
      setCalls((current) => {
        const next = { ...current };
        delete next[callId];
        return next;
      });
      setSelected((s) => (s === callId ? null : s));
      return;
    }

    setCalls((current) => {
      const existing =
        current[callId] ??
        ({
          call_id: callId,
          snapshot: {},
          events: [],
          started_at: Date.now() / 1000,
          updated_at: Date.now() / 1000,
        } as LiveCall);

      if (type === "snapshot") {
        return {
          ...current,
          [callId]: {
            ...existing,
            snapshot: message.snapshot as LiveCall["snapshot"],
            updated_at: Date.now() / 1000,
          },
        };
      }

      if (type === "event") {
        // Cap the retained ring so a long call cannot grow the tab's memory
        // without bound.
        const events = [...existing.events, message.event as LiveEvent].slice(-250);
        return { ...current, [callId]: { ...existing, events, updated_at: Date.now() / 1000 } };
      }

      return current;
    });
  }, [replaceCalls]);

  useEffect(() => {
    closedRef.current = false;
    let pollTimer: ReturnType<typeof setInterval> | null = null;

    const startPolling = () => {
      if (pollTimer) return;
      setConnection("polling");
      pollTimer = setInterval(() => {
        refresh().then((ok) => {
          // A reply may arrive after the socket has come back.
          if (pollTimer) setConnection(ok ? "polling" : "offline");
        });
      }, 3_000);
    };

    const stopPolling = () => {
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    };

    const connect = async () => {
      if (closedRef.current) return;
      try {
        const socket = await openMonitorSocket();
        if (closedRef.current) {
          socket.close();
          return;
        }
        socketRef.current = socket;

        socket.onopen = () => {
          retryRef.current = 0;
          stopPolling();
          setConnection("live");
        };

        socket.onmessage = (event) => {
          try {
            const message = JSON.parse(event.data);
            if (message.type !== "ping") applyMessage(message);
          } catch {
            /* ignore malformed frames */
          }
        };

        socket.onerror = () => startPolling();

        socket.onclose = () => {
          if (closedRef.current) return;
          startPolling();
          // Capped exponential backoff — a control plane restart should not
          // produce a reconnect storm.
          const delay = Math.min(1000 * 2 ** retryRef.current++, 20_000);
          setTimeout(connect, delay);
        };
      } catch {
        startPolling();
        setTimeout(connect, 5_000);
      }
    };

    // Seed immediately so the page is never blank while the socket opens.
    refresh();

    connect();

    return () => {
      closedRef.current = true;
      stopPolling();
      socketRef.current?.close();
    };
  }, [applyMessage, refresh]);

  const list = Object.values(calls).sort((a, b) => a.started_at - b.started_at);
  const active = selected ? calls[selected] : list[0];

  const hangup = async (callId: string) => {
    if (!confirm("End this call now?")) return;
    try {
      await api.calls.hangup(callId);
      toast("Hangup requested.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : "Hangup failed", "danger");
    }
  };

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <Badge
            tone={
              connection === "live"
                ? "ok"
                : connection === "polling"
                  ? "warn"
                  : connection === "connecting"
                    ? "neutral"
                    : "danger"
            }
          >
            <Dot tone={connection === "live" ? "ok" : "warn"} pulse={connection === "live"} />
            {connection === "live"
              ? "Streaming"
              : connection === "polling"
                ? "Polling (socket unavailable)"
                : connection === "connecting"
                  ? "Connecting…"
                  : "Offline"}
          </Badge>
        }
      />

      {!list.length && error ? (
        <Card>
          <ErrorState message={error} onRetry={refresh} />
        </Card>
      ) : !list.length && !loaded ? (
        <Skeleton className="h-64" />
      ) : !list.length ? (
        <Card>
          <EmptyState
            icon={<Radio className="h-8 w-8" />}
            title="No calls in progress"
            description="Live calls appear here the moment a worker picks one up, with transcript and latency streaming in real time."
            action={
              <ButtonLink href="/calls?launch=1" variant="primary">Launch a call</ButtonLink>
            }
          />
        </Card>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[300px_1fr]">
          <div className="space-y-2">
            {list.map((call) => {
              const snapshot = call.snapshot ?? {};
              const isActive = active?.call_id === call.call_id;
              return (
                <button
                  key={call.call_id}
                  onClick={() => setSelected(call.call_id)}
                  className={cx(
                    "w-full rounded-xl border p-3 text-left transition-colors",
                    isActive
                      ? "border-[rgba(99,102,241,0.45)] bg-[var(--accent-soft)]"
                      : "bg-[var(--surface-1)] hover:bg-[var(--surface-2)]",
                  )}
                >
                  <div className="flex items-center gap-2">
                    <Dot tone={STATE_TONE[snapshot.state ?? "idle"] ?? "neutral"} pulse />
                    <span className="truncate text-sm font-medium">
                      {snapshot.phone_number ?? call.call_id.slice(0, 8)}
                    </span>
                    <span className="ml-auto text-xs tabular-nums text-[var(--text-dim)]">
                      {duration(snapshot.duration_s ?? 0)}
                    </span>
                  </div>
                  <p className="mt-1 truncate text-xs text-[var(--text-muted)]">
                    {snapshot.agent ?? "—"}
                  </p>
                  <div className="mt-2 flex flex-wrap gap-1">
                    <Badge tone={STATE_TONE[snapshot.state ?? "idle"] ?? "neutral"}>
                      {titleCase(snapshot.state ?? "—")}
                    </Badge>
                    {snapshot.language && <Badge>{snapshot.language}</Badge>}
                  </div>
                </button>
              );
            })}
          </div>

          {active && <LiveCallPanel call={active} onHangup={() => hangup(active.call_id)} />}
        </div>
      )}
    </>
  );
}

/* ------------------------------------------------------------------ */

function LiveCallPanel({ call, onHangup }: { call: LiveCall; onHangup: () => void }) {
  const snapshot = call.snapshot ?? {};
  const metrics = snapshot.metrics ?? {};
  const providers = snapshot.providers ?? {};

  const failovers = call.events.filter((e) => e.type === "provider.failover");
  const interruptions = call.events.filter((e) => e.type === "user.interrupted");
  const toolCalls = call.events.filter((e) => e.type.startsWith("tool."));

  const responseMs = metrics.latency?.avg_response_ms ?? 0;

  return (
    <div className="space-y-4">
      <Card>
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <div className="flex items-center gap-2">
              <Dot tone={STATE_TONE[snapshot.state ?? "idle"] ?? "neutral"} pulse />
              <h2 className="text-lg font-semibold">{snapshot.phone_number ?? "Web call"}</h2>
              <Badge tone={STATE_TONE[snapshot.state ?? "idle"] ?? "neutral"}>
                {titleCase(snapshot.state ?? "—")}
              </Badge>
            </div>
            <p className="mt-1 text-sm text-[var(--text-muted)]">
              {snapshot.agent} · {snapshot.turns ?? 0} turns · {duration(snapshot.duration_s ?? 0)}
            </p>
          </div>
          <Button variant="danger" size="sm" onClick={onHangup}>
            <PhoneOff className="h-3.5 w-3.5" /> End call
          </Button>
        </div>

        <div className="mt-4 grid grid-cols-2 gap-3 border-t pt-4 sm:grid-cols-4">
          <Metric
            label="Response latency"
            value={latency(responseMs)}
            tone={
              latencyTone(responseMs) === "ok"
                ? "var(--ok)"
                : latencyTone(responseMs) === "warn"
                  ? "var(--warn)"
                  : latencyTone(responseMs) === "danger"
                    ? "var(--danger)"
                    : undefined
            }
            icon={<Gauge className="h-3.5 w-3.5" />}
          />
          <Metric
            label="Running cost"
            value={money(metrics.cost?.total ?? 0, 4)}
            icon={<Activity className="h-3.5 w-3.5" />}
          />
          <Metric
            label="Tokens"
            value={String((metrics.tokens?.prompt ?? 0) + (metrics.tokens?.completion ?? 0))}
          />
          <Metric label="Interruptions" value={String(interruptions.length)} icon={<Zap className="h-3.5 w-3.5" />} />
        </div>

        <div className="mt-4 grid grid-cols-3 gap-2 border-t pt-4">
          {(["stt", "llm", "tts"] as const).map((modality) => (
            <div key={modality} className="rounded-lg bg-[var(--surface-2)] p-2.5">
              <p className="text-[10px] uppercase tracking-wide text-[var(--text-dim)]">
                {modality}
              </p>
              <p className="mt-0.5 truncate text-sm font-medium">{providers[modality] ?? "—"}</p>
              {modality === "llm" && snapshot.model && (
                <p className="truncate text-[10px] text-[var(--text-dim)]">{snapshot.model}</p>
              )}
            </div>
          ))}
        </div>

        {failovers.length > 0 && (
          <div className="mt-3 rounded-lg border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] px-3 py-2 text-xs text-[var(--warn)]">
            <AlertTriangle className="mr-1 inline h-3 w-3" />
            Failover: {failovers.map((f) => `${f.data.from_provider} → ${f.data.to_provider}`).join(", ")}
            {" — the call continued without dropping."}
          </div>
        )}
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader
            title="Live transcript"
            subtitle="Updates as the conversation happens"
            icon={<Bot className="h-4 w-4" />}
          />
          <div className="max-h-[26rem] overflow-y-auto pr-1">
            <Transcript
              entries={snapshot.transcript ?? []}
              autoScroll
              emptyMessage="Waiting for the first turn…"
            />
          </div>
        </Card>

        <Card>
          <CardHeader
            title="Event stream"
            subtitle={`${call.events.length} events`}
            icon={<Activity className="h-4 w-4" />}
          />
          <div className="max-h-[26rem] space-y-0.5 overflow-y-auto font-mono text-[11px]">
            {[...call.events].reverse().map((event, i) => (
              <div key={i} className="flex gap-2 py-0.5">
                <span className="shrink-0 text-[var(--text-dim)]">
                  {clockTime(event.timestamp)}
                </span>
                <span
                  className={cx(
                    "shrink-0",
                    event.type.startsWith("provider.")
                      ? "text-[var(--warn)]"
                      : event.type === "user.interrupted"
                        ? "text-[var(--info)]"
                        : event.type.startsWith("tool.")
                          ? "text-[#a5a8ff]"
                          : "text-[var(--text-muted)]",
                  )}
                >
                  {event.type}
                </span>
                <span className="truncate text-[var(--text-dim)]">
                  {typeof event.data?.text === "string"
                    ? event.data.text.slice(0, 50)
                    : Object.entries(event.data ?? {})
                        .filter(([, v]) => typeof v !== "object")
                        .slice(0, 2)
                        .map(([k, v]) => `${k}=${v}`)
                        .join(" ")}
                </span>
              </div>
            ))}
          </div>
        </Card>
      </div>

      {toolCalls.length > 0 && (
        <Card>
          <CardHeader title="Tool calls" icon={<Wrench className="h-4 w-4" />} />
          <div className="space-y-1.5">
            {toolCalls.map((event, i) => (
              <div key={i} className="flex items-center gap-2 text-xs">
                <Badge tone={event.type === "tool.failed" ? "danger" : "accent"}>
                  {String(event.data.tool)}
                </Badge>
                <span className="text-[var(--text-dim)]">
                  {event.type === "tool.started"
                    ? "invoked"
                    : `${event.type === "tool.failed" ? "failed" : "completed"} in ${Math.round(Number(event.data.duration_ms ?? 0))}ms`}
                </span>
              </div>
            ))}
          </div>
        </Card>
      )}
    </div>
  );
}

function Metric({
  label,
  value,
  tone,
  icon,
}: {
  label: string;
  value: string;
  tone?: string;
  icon?: React.ReactNode;
}) {
  return (
    <div>
      <p className="flex items-center gap-1 text-[10px] uppercase tracking-wide text-[var(--text-dim)]">
        {icon}
        {label}
      </p>
      <p className="mt-0.5 text-lg font-semibold tabular-nums" style={tone ? { color: tone } : undefined}>
        {value}
      </p>
    </div>
  );
}
