// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import WorkspacePage from "./WorkspacePage";

const mocks = vi.hoisted(() => ({
  sessions: vi.fn(),
  messages: vi.fn(),
  request: vi.fn(),
  connect: vi.fn(),
  close: vi.fn(),
  events: new Map<string, (value: unknown) => void>(),
  profile: "",
}));

vi.mock("@/contexts/useProfileScope", () => ({
  useProfileScope: () => ({ profile: mocks.profile, currentProfile: "default" }),
}));
vi.mock("@/lib/api", () => ({
  api: { getSessions: mocks.sessions, getSessionMessages: mocks.messages },
}));
vi.mock("@/lib/gatewayClient", () => ({
  GatewayClient: class {
    connect = mocks.connect;
    close = mocks.close;
    request = mocks.request;
    on(event: string, handler: (value: unknown) => void) { mocks.events.set(event, handler); }
    onState(handler: (value: unknown) => void) { mocks.events.set("state", handler); }
  },
}));

let host: HTMLElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  host = document.createElement("main");
  document.body.append(host);
  root = createRoot(host);
  mocks.sessions.mockResolvedValue({ sessions: [{ id: "stored-1", title: "Existing chat" }] });
  mocks.messages.mockResolvedValue({ messages: [{ role: "assistant", content: "Previous desktop reply" }] });
  mocks.request.mockImplementation(async (method) => method === "session.resume" ? { session_id: "live-1" } : { status: "streaming" });
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  mocks.events.clear();
  mocks.profile = "";
});

async function mount(id = "stored-1") {
  await act(async () => root.render(
    <MemoryRouter initialEntries={[`/workspace?session=${id}`]}><WorkspacePage /></MemoryRouter>,
  ));
}

async function submit() {
  const input = host.querySelector("textarea")!;
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
  await act(async () => {
    setter.call(input, "Hello from the browser");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => {
    host.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
}

it("uses the stored ID for history and resume and the live ID for the single streamed request", async () => {
  await mount();
  expect(host.textContent).toContain("Previous desktop reply");
  expect(mocks.messages).toHaveBeenCalledWith("stored-1", "");
  await submit();
  expect(mocks.request.mock.calls).toEqual([
    ["session.resume", { session_id: "stored-1", defer_history: true, omit_messages: true }],
    ["prompt.submit", { session_id: "live-1", text: "Hello from the browser" }],
  ]);
  await act(async () => {
    mocks.events.get("message.delta")!({ session_id: "different", payload: { text: "other session" } });
    mocks.events.get("message.delta")!({ session_id: "live-1", payload: { text: "visible delta" } });
  });
  expect(host.textContent).not.toContain("other session");
  expect(host.textContent).toContain("visible delta");
  await act(async () => mocks.events.get("message.complete")!({ session_id: "live-1", payload: {} }));
  expect(host.textContent).toContain("Turn finished.");
  expect(mocks.messages).toHaveBeenCalledTimes(2);
  expect(mocks.close).toHaveBeenCalledTimes(1);
});

it("never retries an ambiguous submission on transport closure", async () => {
  await mount();
  await submit();
  await act(async () => mocks.events.get("state")!("closed"));
  expect(host.textContent).toContain("Check the transcript before sending again.");
  expect(host.querySelector("textarea")?.value).toBe("Hello from the browser");
  expect(mocks.request.mock.calls.filter(([method]) => method === "prompt.submit")).toHaveLength(1);
});

it("does not load an unlisted session or open an RPC socket", async () => {
  await mount("unknown");
  expect(mocks.messages).not.toHaveBeenCalled();
  expect(mocks.connect).not.toHaveBeenCalled();
});

it("does not open a cross-profile session", async () => {
  mocks.profile = "other";
  await mount();
  expect(host.textContent).toContain("Switch to the dashboard’s running profile");
  expect(mocks.sessions).not.toHaveBeenCalled();
  expect(mocks.connect).not.toHaveBeenCalled();
});
