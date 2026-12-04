// The address of the application under debugging (no vscode import), unit-tested under plain Node.
//
// The browser client attaches to the debug session only when its address names the debug server
// and the session, and which parameters it reads depends on the server version. Newer clients
// read `debug-server-url` (client-debug-address as is) and ignore host and port; older ones read
// `debug-server-host` and `debug-server-port` and know nothing of the url. Both kinds are in use
// at the same time, the cloud and a local server can differ. A client that finds none of its own
// parameters starts without attaching: server breakpoints still stop, client ones never do. The
// address therefore carries both sets; each client skips the other one's.
//
// The sign-in mode is `force_auth`, the query parameter the platform's authentication reads
// (the IDE plugin passes it the same way).

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1"]);

// Which WebSocket the Java adapter should open.
//
// `debug-address` is where the debug server listens on the stand. On a remote stand that is
// the stand's own loopback, and it is the right address only for an adapter running there.
// This adapter runs on the developer machine, so it is given `client-debug-address` — the
// public socket the browser already uses. A routable `debug-address` is left alone: the
// adapter may be on the same host as the debug server.
//
// Netty reads the port from the URL as written. An omitted port becomes -1 and the socket
// is never opened, so 443 or 80 is filled in when the URL does not name one.
export function adapterDebugUri(serverAddress: string, clientAddress: string | undefined): string {
  if (!clientAddress || !isLoopbackDebugAddress(serverAddress) || isLoopbackDebugAddress(clientAddress)) {
    return serverAddress;
  }
  return withExplicitPort(clientAddress);
}

function isLoopbackDebugAddress(address: string): boolean {
  const host = websocketHost(address);
  return host !== undefined && LOOPBACK_HOSTS.has(host);
}

function websocketHost(address: string): string | undefined {
  try {
    const host = new URL(address).hostname.replace(/^\[|\]$/g, "").toLowerCase();
    if (host) {
      return host;
    }
  } catch {
    // `ws://::1:8080/` is not a valid URL: the host stays in the tail after the scheme.
  }
  const tail = address.replace(/^[a-z][a-z0-9+.-]*:\/\//i, "").toLowerCase();
  if (tail.startsWith("[::1]") || tail.startsWith("::1")) {
    return "::1";
  }
  return undefined;
}

function withExplicitPort(address: string): string {
  let url: URL;
  try {
    url = new URL(address);
  } catch {
    return address;
  }
  if (url.port || (url.protocol !== "wss:" && url.protocol !== "ws:")) {
    return address;
  }
  // URL#toString drops the default port, and the adapter then connects with port -1.
  const port = url.protocol === "wss:" ? "443" : "80";
  return `${url.protocol}//${url.host}:${port}${url.pathname}${url.search}${url.hash}`;
}

// Host and port out of client-debug-address (wss://host:port) for the older clients.
function hostPort(address: string): { host: string; port: string } {
  const u = new URL(address);
  return { host: u.hostname, port: u.port || (u.protocol === "wss:" ? "443" : "80") };
}

export function debuggeeUrl(appUrl: string, clientDebugAddress: string, sessionId: string, authMode?: string): string {
  const { host, port } = hostPort(clientDebugAddress);
  const params = [
    `debug-server-url=${encodeURIComponent(clientDebugAddress)}`,
    `debug-server-host=${host}`,
    `debug-server-port=${port}`,
    `debug-session-id=${sessionId}`,
  ];
  if (authMode) {
    params.push(`force_auth=${authMode}`);
  }
  const sep = appUrl.includes("?") ? "&" : "?";
  return `${appUrl}${sep}${params.join("&")}`;
}
