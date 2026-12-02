import { useEffect, useRef, useState, type FormEvent } from "react";
import { useSearchParams } from "react-router";
import { Button } from "@nous-research/ui/ui/components/button";

import { useProfileScope } from "@/contexts/useProfileScope";
import { api, type SessionInfo, type SessionMessage } from "@/lib/api";
import { GatewayClient } from "@/lib/gatewayClient";

type Load<T> = { value: T } | { error: string };

function useSessions(generation: number) {
  const [load, setLoad] = useState<Load<SessionInfo[]> | null>(null);
  useEffect(() => {
    let current = true;
    void api.getSessions(30, 0, "", "recent").then(
      ({ sessions }) => { if (current) setLoad({ value: sessions }); },
      () => { if (current) setLoad({ error: "Could not load sessions." }); },
    );
    return () => { current = false; };
  }, [generation]);
  return load;
}

function Transcript({ session }: { session: string }) {
  const [load, setLoad] = useState<Load<SessionMessage[]> | null>(null);
  const [reload, setReload] = useState(0);
  const [draft, setDraft] = useState("");
  const [reply, setReply] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const active = useRef<GatewayClient | null>(null);

  useEffect(() => {
    let current = true;
    void api.getSessionMessages(session, "").then(
      ({ messages }) => { if (current) setLoad({ value: messages }); },
      () => { if (current) setLoad({ error: "Could not load the transcript." }); },
    );
    return () => { current = false; };
  }, [session, reload]);
  useEffect(() => () => {
    const client = active.current;
    active.current = null;
    client?.close();
  }, []);

  async function send(event: FormEvent) {
    event.preventDefault();
    const text = draft.trim();
    if (!text || active.current || !load || !("value" in load)) return;
    const client = new GatewayClient();
    active.current = client;
    let attempted = false;
    let liveId: string | undefined;
    setBusy(true);
    setReply("");
    setSubmitted("");
    setStatus("Connecting to Ares…");

    function finish(message: string) {
      if (active.current !== client) return;
      active.current = null;
      client.close();
      setBusy(false);
      setStatus(message);
      setReload((value) => value + 1);
    }

    // Register before sending: a fast turn can finish before the submit response.
    client.on<{ text?: string }>("message.delta", (event) => {
      const text = event.payload?.text;
      if (attempted && active.current === client && event.session_id === liveId && typeof text === "string") {
        setReply((previous) => previous + text);
      }
    });
    client.on<{ status?: string }>("message.complete", (event) => {
      if (attempted && event.session_id === liveId) {
        setReply("");
        setSubmitted("");
        finish(event.payload?.status === "error" ? "Ares reported a turn error. Refresh the transcript to review it." : "Turn finished.");
      }
    });
    client.on("approval.request", (event) => {
      if (attempted && active.current === client && event.session_id === liveId) {
        setStatus("This turn needs approval. The Workspace preview cannot approve it.");
      }
    });
    client.on("error", (event) => {
      if (attempted && event.session_id === liveId) {
        setReply("");
        setSubmitted("");
        finish("Ares reported a turn error. Check the transcript.");
      }
    });
    client.onState((state) => {
      if (active.current === client && (state === "closed" || state === "error")) {
        setReply("");
        setSubmitted("");
        if (attempted) setDraft(text);
        finish(attempted ? "Connection lost. Check the transcript before sending again." : "Could not connect to Ares.");
      }
    });

    try {
      await client.connect();
      if (active.current !== client) { client.close(); return; }
      const resumed = await client.request<{ session_id?: string; running?: boolean; status?: string }>(
        "session.resume",
        { session_id: session, defer_history: true, omit_messages: true },
      );
      if (active.current !== client) return;
      if (!resumed.session_id || resumed.running || resumed.status === "streaming") {
        finish("This session is already running or could not be resumed. Try again when it is idle.");
        return;
      }
      liveId = resumed.session_id;
      attempted = true;
      setSubmitted(text);
      setDraft("");
      setStatus("Waiting for Ares…");
      const result = await client.request<{ status?: string }>("prompt.submit", { session_id: liveId, text });
      if (active.current === client && result.status !== "streaming" && result.status !== "queued") {
        setSubmitted("");
        finish("Ares did not start a streamed turn. Check the transcript.");
      }
    } catch {
      if (active.current !== client) return;
      setSubmitted("");
      if (attempted) setDraft(text);
      finish(attempted ? "Send not confirmed. Check the transcript before retrying." : "Could not resume the session.");
    }
  }

  return (
    <section className="min-w-0 flex-1 space-y-4" aria-label="Conversation">
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-lg">Conversation</h2>
        <Button type="button" onClick={() => setReload((value) => value + 1)} disabled={busy}>Refresh</Button>
      </div>
      {!load && <p role="status">Loading transcript…</p>}
      {load && "error" in load && <p role="alert">{load.error}</p>}
      {load && "value" in load && (
        <ol className="space-y-3">
          {load.value.filter((message) => message.role === "user" || message.role === "assistant").map((message, index) => (
            <li key={index} className="rounded-lg border p-3">
              <strong>{message.role === "user" ? "You" : "Ares"}</strong>
              <p className="mt-1 whitespace-pre-wrap break-words">{message.content}</p>
            </li>
          ))}
          {submitted && <li className="rounded-lg border p-3 whitespace-pre-wrap break-words"><strong>You</strong><p>{submitted}</p></li>}
          {reply && <li className="rounded-lg border p-3 whitespace-pre-wrap break-words"><strong>Ares</strong><p>{reply}</p></li>}
        </ol>
      )}
      <p role="status">{status}</p>
      <form className="space-y-2" onSubmit={send}>
        <label className="block" htmlFor="workspace-message">Message Ares</label>
        <textarea id="workspace-message" className="w-full rounded-lg border bg-transparent p-3" rows={3}
          value={draft} onChange={(event) => setDraft(event.target.value)} disabled={busy} />
        <Button type="submit" disabled={busy || !draft.trim() || !load || !("value" in load)}>Send</Button>
      </form>
    </section>
  );
}

function LocalWorkspace() {
  const [params, setParams] = useSearchParams();
  const [generation, setGeneration] = useState(0);
  const load = useSessions(generation);
  const selected = params.get("session") ?? "";
  const valid = load && "value" in load && load.value.some(({ id }) => id === selected);
  return (
    <div className="mx-auto w-full max-w-5xl space-y-5 p-4 md:p-6">
      <header>
        <h1 className="text-2xl font-semibold">Ares Workspace</h1>
        <p>Continue an existing session on this computer. Pick an idle session and keep this tab open until the turn finishes before resuming in Desktop.</p>
      </header>
      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-0 flex-1 space-y-1">
          <label className="block" htmlFor="workspace-session">Recent sessions</label>
          <select id="workspace-session" className="w-full rounded-lg border bg-background p-2"
            value={valid ? selected : ""} onChange={(event) => setParams(event.target.value ? { session: event.target.value } : {})}>
            <option value="">Choose a session</option>
            {load && "value" in load && load.value.map((item) => (
              <option key={item.id} value={item.id}>{item.title?.trim() || item.preview?.trim() || item.id}</option>
            ))}
          </select>
        </div>
        <Button type="button" onClick={() => setGeneration((value) => value + 1)}>Refresh sessions</Button>
      </div>
      {!load && <p role="status">Loading sessions…</p>}
      {load && "error" in load && <p role="alert">{load.error}</p>}
      {valid && <Transcript key={selected} session={selected} />}
    </div>
  );
}

export default function WorkspacePage() {
  const { profile, currentProfile } = useProfileScope();
  if (!["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname)) {
    return <p className="p-6">Workspace preview is available only on this computer.</p>;
  }
  if (profile && profile !== currentProfile) {
    return <p className="p-6">Switch to the dashboard’s running profile to use Workspace.</p>;
  }
  return <LocalWorkspace key={currentProfile} />;
}
