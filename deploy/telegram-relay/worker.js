// Cloudflare Worker in front of api.telegram.org for the panel on the Tehran server.
// Uploads from Iran to foreign datacenter IPs stall after a few dozen KB; uploads to Cloudflare do not.
// The panel sets TELEGRAM_API_URL=https://<host>/<SECRET>; only requests under that secret path are relayed.
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const prefix = `/${env.SECRET}/`;
    if (!env.SECRET || !url.pathname.startsWith(prefix)) return new Response("Not found", { status: 404 });
    const rest = url.pathname.slice(prefix.length);
    if (rest === "__sink") return new Response(String((await request.arrayBuffer()).byteLength));   // upload test
    const headers = new Headers(request.headers);
    for (const h of [...headers.keys()]) if (h.startsWith("cf-") || h.startsWith("x-forwarded")) headers.delete(h);
    return fetch("https://api.telegram.org/" + rest + url.search,
                 { method: request.method, headers, body: request.body, redirect: "manual" });
  },
};
