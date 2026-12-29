import { H } from "highlight.run";

const params = new URLSearchParams(window.location.search);
const gaslightOrigin = (
  params.get("gaslight") || "http://127.0.0.1:8082"
).replace(/\/+$/, "");

H.init("test-project", {
  backendUrl: `${gaslightOrigin}/public`,
  otlpEndpoint: `${gaslightOrigin}/otel`,
  serviceName: "gaslight-dummy-webapp",
  environment: "test",
  tracingOrigins: true,
  networkRecording: {
    enabled: true,
    recordHeadersAndBody: true,
  },
});

const status = document.getElementById("status");
const setStatus = (text) => {
  status.textContent = text;
};

document.getElementById("btn-identify").addEventListener("click", () => {
  H.identify("alice@example.com", { role: "observer" });
  setStatus("identified");
});

document.getElementById("btn-track").addEventListener("click", () => {
  H.track("control.clicked", { control: "exposure" });
  H.recordCount({ name: "dummy.count", value: 1 });
  setStatus("tracked");
});

document.getElementById("btn-span").addEventListener("click", async () => {
  await H.startSpan(
    "dummy.fetch",
    { attributes: { "dummy.step": 1 } },
    async () => {
      await fetch("/api/ping");
    },
  );
  setStatus("spanned");
});

document.getElementById("btn-ws").addEventListener("click", () => {
  const ws = new WebSocket(`ws://${window.location.host}/ws`);
  ws.addEventListener("open", () => {
    ws.send("hello-from-ws");
  });
  ws.addEventListener("message", (event) => {
    const reply = String(event.data);
    ws.close(1000, "done");
    setStatus(`ws:${reply}`);
  });
  ws.addEventListener("error", () => {
    setStatus("ws:error");
  });
});

document.getElementById("btn-error").addEventListener("click", () => {
  console.error("dummy console error");
  H.consumeError(new Error("dummy error"), "Action failed");
  setStatus("errored");
});

setStatus("ready");
