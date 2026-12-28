// Claude API 중계(Cloudflare Pages Function).
//
// 왜 있나(2026-12-28): Claude API 키를 Cloudflare Pages 프로젝트 secret에만 넣어 두고, 각 PC의 편집기
// (Flask)는 키 없이 이 주소로 요청한다. 키는 Cloudflare 밖으로 나가지 않는다.
//
// 보호: 이 주소는 공개 인터넷에 열려 있으므로, 요청의 x-api-key가 SHORTS_PROXY_TOKEN secret과 같을 때만
// 통과시킨다(토큰이 설정돼 있지 않으면 전부 거부 — 열린 중계가 되면 남이 이 키로 과금을 일으킬 수 있다).
// Anthropic SDK가 base_url만 바꿔 그대로 쓰도록 /api/claude/v1/messages → api.anthropic.com/v1/messages 로 넘긴다.

const UPSTREAM = "https://api.anthropic.com/";

function json(status, message) {
  return new Response(JSON.stringify({ type: "error", error: { type: "proxy_error", message } }), {
    status, headers: { "content-type": "application/json; charset=utf-8" },
  });
}

async function sameSecret(a, b) {
  // 길이·내용이 드러나지 않게 해시끼리 비교한다.
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)), crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  const x = new Uint8Array(ha), y = new Uint8Array(hb);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}

export async function onRequest({ request, env, params }) {
  const apiKey = env.ANTHROPIC_API_KEY || env["claude api key"];
  const token = env.SHORTS_PROXY_TOKEN;
  if (!apiKey) return json(503, "Cloudflare에 Claude API 키 secret이 없어요.");
  if (!token) return json(503, "SHORTS_PROXY_TOKEN secret이 없어 중계를 닫아 뒀어요.");

  // Anthropic SDK는 sk-ant- 로 시작하지 않는 값을 x-api-key가 아니라 Authorization: Bearer 로 보낸다(실측 2026-12-28).
  const bearer = (request.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
  const given = request.headers.get("x-api-key") || bearer;
  if (!given || !(await sameSecret(given, token))) return json(401, "접근 토큰이 올바르지 않아요.");

  const path = (Array.isArray(params.path) ? params.path : [params.path || ""]).join("/");
  if (request.method !== "POST" || !path.startsWith("v1/messages")) {
    return json(404, "이 중계는 POST /v1/messages 만 받아요.");
  }

  const headers = new Headers();
  for (const [k, v] of request.headers) {
    const name = k.toLowerCase();
    if (name.startsWith("anthropic-") || name === "content-type" || name === "accept") headers.set(k, v);
  }
  headers.set("x-api-key", apiKey);

  const url = UPSTREAM + path + new URL(request.url).search;
  const upstream = await fetch(url, { method: "POST", headers, body: request.body });
  // 스트리밍(SSE) 본문을 그대로 흘려보낸다.
  const out = new Headers();
  for (const name of ["content-type", "request-id", "retry-after", "cache-control"]) {
    const v = upstream.headers.get(name);
    if (v) out.set(name, v);
  }
  return new Response(upstream.body, { status: upstream.status, headers: out });
}
