// A fixed address for the portal: https://<name>.<your-subdomain>.workers.dev
// The portal's Cloudflare quick tunnel gets a new random trycloudflare.com address every time it restarts.
// This Worker always forwards to the current one, which scripts\Start-Portal.ps1 sets as ORIGIN when it changes.
export default {
  async fetch(request, env) {
    if (!env.ORIGIN) {
      return page(503, "The portal's address has not been set yet. Try again in a few minutes.");
    }
    const incoming = new URL(request.url);
    const target = new URL(incoming.pathname + incoming.search, env.ORIGIN);
    const forwarded = new Request(target, request);
    forwarded.headers.set("X-Forwarded-Host", incoming.host);
    forwarded.headers.set("X-Forwarded-Proto", "https");
    // The portal only accepts a console connection from its own pages. A page of this fixed address is one of them,
    // so present it under the tunnel's address; a page of any other site keeps its own Origin and is refused.
    if (request.headers.get("Origin") === incoming.origin) {
      forwarded.headers.set("Origin", new URL(env.ORIGIN).origin);
    }

    let response;
    try {
      response = await fetch(forwarded, { redirect: "manual" });
    } catch {
      return page(502, "The portal cannot be reached right now. It may be restarting; try again in a few minutes.");
    }
    if (response.status === 101) return response; // console websocket

    // The quick tunnel answers 530 once its address has expired (the portal restarted and has a new one).
    if (response.status === 530) {
      return page(502, "The portal is restarting and will be back under this address in a few minutes.");
    }
    const location = response.headers.get("Location");
    if (location && location.startsWith(env.ORIGIN)) {
      response = new Response(response.body, response);
      response.headers.set("Location", location.replace(env.ORIGIN, incoming.origin));
    }
    return response;
  },
};

function page(status, text) {
  return new Response(
    `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">` +
      `<title>KVM Virtual Machine Manager</title>` +
      `<p style="font:16px system-ui;margin:3em auto;max-width:32em">${text}</p>`,
    { status, headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "Retry-After": "60" } },
  );
}
