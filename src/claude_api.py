"""Claude API 직접 호출 경로(내장). `claude` CLI(구독 로그인) 없이 API 키만으로 분석·자막·제목이 돈다.

왜 필요한가(2026-12-28 사용자 요청: "클로드 자체 API 탑재, 링크만 있어도 가능하게"):
  지금까지 모든 모델 호출은 `claude -p` 서브프로세스였다. 그래서 이 프로그램을 쓰려면 그 PC에 Claude Code가
  설치·로그인돼 있어야 했고, 구독 세션 한도를 대화와 나눠 썼다. API 키가 있으면 이 모듈이 Anthropic SDK로
  바로 호출하고, 없으면 예전처럼 CLI로 간다(highlights._invoke_claude_json이 분기).

호출 경로 두 가지(직접 키가 있으면 그쪽이 우선):
  1) 직접: 환경변수 ANTHROPIC_API_KEY → secrets/anthropic_api_key.txt → config.local.yaml의 claude.api_key.
  2) 중계: API 키는 Cloudflare Pages secret에만 있고(functions/api/claude), 이 PC에는 '접근 토큰'만 둔다
     (환경변수 SHORTS_PROXY_TOKEN → secrets/claude_proxy_token.txt). 주소는 config.yaml claude.proxy_url.
     토큰은 키가 아니라서 새면 Cloudflare에서 토큰만 바꾸면 된다.
편집기 화면의 입력 칸은 둘 다 받는다(sk-ant-… = 키, 그 밖 = 접근 토큰). secrets/는 git·자동 업데이트 제외 폴더.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Optional

KEY_PATH = Path("secrets") / "anthropic_api_key.txt"
PROXY_TOKEN_PATH = Path("secrets") / "claude_proxy_token.txt"
DEFAULT_PROXY_URL = "https://shorts-6sl.pages.dev/api/claude"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 64000          # 스트리밍이라 넉넉히(생각 토큰 포함). 모자라면 JSON이 중간에 잘린다.
MAX_PAUSE_RESUMES = 4       # 웹 검색(서버 도구)이 pause_turn으로 끊길 때 이어 붙이는 횟수 상한


class ClaudeApiQuotaError(RuntimeError):
    """요청 한도(429) 또는 크레딧 부족 — 호출부가 QuotaExceededError로 바꿔 올린다."""


def api_key() -> str:
    k = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if k:
        return k
    try:
        k = KEY_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        k = ""
    if k:
        return k
    try:
        import yaml
        cfg = yaml.safe_load(Path("config.local.yaml").read_text(encoding="utf-8")) or {}
        return str((cfg.get("claude") or {}).get("api_key") or "").strip()
    except Exception:  # noqa: BLE001 - 설정 파일이 없거나 깨져도 '키 없음'으로 진행
        return ""


def proxy_token() -> str:
    t = (os.environ.get("SHORTS_PROXY_TOKEN") or "").strip()
    if t:
        return t
    try:
        return PROXY_TOKEN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def proxy_url() -> str:
    try:
        import yaml
        cfg = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8")) or {}
        url = str((cfg.get("claude") or {}).get("proxy_url") or "").strip()
    except Exception:  # noqa: BLE001
        url = ""
    return (url or DEFAULT_PROXY_URL).rstrip("/")


def mode() -> str:
    """"direct"(이 PC의 API 키) / "proxy"(Cloudflare 중계 + 접근 토큰) / ""(API 경로 없음 → CLI)."""
    if api_key():
        return "direct"
    if proxy_token():
        return "proxy"
    return ""


def save_api_key(key: str) -> None:
    """편집기 화면에서 입력한 값을 secrets/에 저장한다. sk-ant-… 는 API 키, 그 밖은 중계 접근 토큰.
    빈 문자열이면 둘 다 지운다(CLI 경로로 복귀)."""
    key = (key or "").strip()
    if not key:
        for p in (KEY_PATH, PROXY_TOKEN_PATH):
            try:
                p.unlink()
            except OSError:
                pass
        return
    path = KEY_PATH if key.startswith("sk-ant-") else PROXY_TOKEN_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key, encoding="utf-8")


def masked_key() -> str:
    k = api_key() or proxy_token()
    return (k[:10] + "…" + k[-4:]) if len(k) > 20 else ("설정됨" if k else "")


def _client(timeout_sec: float):
    import anthropic
    if api_key():
        return anthropic.Anthropic(api_key=api_key(), timeout=timeout_sec, max_retries=2)
    # 중계: SDK는 주소만 바꿔 그대로 쓴다. x-api-key 자리에 접근 토큰이 실리고, 중계가 진짜 키로 바꿔 넘긴다.
    return anthropic.Anthropic(api_key=proxy_token(), base_url=proxy_url(), timeout=timeout_sec, max_retries=2)


def available() -> bool:
    """API 경로를 쓸 수 있는가: 키(또는 중계 접근 토큰)가 있고 anthropic 패키지가 깔려 있다."""
    if not mode():
        return False
    try:
        import anthropic  # noqa: F401
    except ImportError:
        print("[claude_api] API 키는 있는데 anthropic 패키지가 없어요 — pip install anthropic (CLI 경로로 진행)",
              flush=True)
        return False
    return True


def _effort(thinking_tokens: int) -> str:
    """예전 CLI 경로의 MAX_THINKING_TOKENS(생각 상한)를 API의 effort로 옮긴다.

    Opus 5.5부터 생각 토큰 예산(budget_tokens)은 400으로 거부되고 깊이는 effort로만 조절한다.
    호출부가 쓰는 값은 1024(자막 줄 묶기 등 가벼운 실행)·2048~4096(채점·제목)·8192(선정)."""
    if thinking_tokens <= 1024:
        return "low"
    if thinking_tokens <= 4096:
        return "medium"
    return "high"


def invoke(
    prompt: str,
    model: str,
    system: str = "",
    thinking_tokens: int = 2048,
    timeout_sec: int = 900,
    on_text: Optional[Callable[[str], None]] = None,
    web_search: bool = False,
) -> str:
    """프롬프트 하나를 보내 응답 텍스트 전체를 돌려준다. on_text는 글자가 올 때마다 조각을 받는다(진행률용)."""
    import anthropic

    client = _client(float(timeout_sec))
    kwargs: dict = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": _effort(int(thinking_tokens))},
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        kwargs["system"] = system
    if web_search:
        kwargs["tools"] = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 6}]

    def _run(use_fallbacks: bool) -> str:
        messages = list(kwargs["messages"])
        parts: list[str] = []
        for _ in range(MAX_PAUSE_RESUMES + 1):
            call = {**kwargs, "messages": messages}
            if use_fallbacks:
                # 안전 분류기가 요청을 거절(stop_reason=refusal)하면 서버가 같은 요청을 대체 모델로 다시 돌린다.
                stream_cm = client.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default", **call)
            else:
                stream_cm = client.messages.stream(**call)
            with stream_cm as stream:
                for text in stream.text_stream:
                    parts.append(text)
                    if on_text is not None:
                        try:
                            on_text(text)
                        except Exception:  # noqa: BLE001 - 진행률 표시 실패가 호출을 죽이면 안 됨
                            pass
                final = stream.get_final_message()
            usage = final.usage
            print(f"[claude_api] 완료: model={final.model} stop={final.stop_reason} "
                  f"in={usage.input_tokens} out={usage.output_tokens}", flush=True)
            if final.stop_reason == "refusal":
                raise RuntimeError("Claude가 이 요청을 거절했어요(안전 분류). 다른 구간으로 다시 시도해 주세요.")
            if final.stop_reason == "pause_turn":
                # 서버 도구(웹 검색)가 도는 중에 턴이 끊긴 것 — 받은 내용을 그대로 붙여 이어서 요청한다.
                messages = messages + [{"role": "assistant", "content": final.content}]
                continue
            if final.stop_reason == "max_tokens":
                print("[claude_api] 출력이 max_tokens에서 잘렸어요 — 결과 JSON이 불완전할 수 있음", flush=True)
            break
        return "".join(parts)

    try:
        try:
            return _run(use_fallbacks=True)
        except anthropic.BadRequestError as e:
            # 대체 모델(fallbacks) 베타를 이 조직·모델이 안 받으면 그 옵션만 빼고 한 번 더.
            if "fallback" not in str(e).lower():
                raise
            print(f"[claude_api] fallbacks 옵션이 거부돼 빼고 다시 시도: {str(e)[:160]}", flush=True)
            return _run(use_fallbacks=False)
    except anthropic.AuthenticationError as e:
        raise RuntimeError("Claude API 키(또는 접근 토큰)가 올바르지 않아요. 편집기 첫 화면 '고급 옵션'에서 다시 입력해 주세요.") from e
    except anthropic.PermissionDeniedError as e:
        raise RuntimeError(f"이 API 키로는 {model} 모델을 쓸 수 없어요: {str(e)[:200]}") from e
    except anthropic.RateLimitError as e:
        raise ClaudeApiQuotaError(f"Claude API 요청 한도에 걸렸어요. 잠시 후 다시 시도해 주세요. ({str(e)[:160]})") from e
    except anthropic.BadRequestError as e:
        if "credit balance" in str(e).lower():
            raise ClaudeApiQuotaError(
                "Claude API 크레딧이 부족해요. platform.claude.com의 Billing에서 충전해 주세요.") from e
        raise RuntimeError(f"Claude API 요청 오류: {str(e)[:300]}") from e
    except anthropic.APITimeoutError as e:
        raise RuntimeError(f"Claude API 응답이 {timeout_sec}초를 넘겨 중단됐어요. 잠시 후 다시 시도해 주세요.") from e
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Claude API 서버 오류({e.status_code}): {str(e)[:200]}") from e
    except anthropic.APIConnectionError as e:
        raise RuntimeError("Claude API에 연결하지 못했어요. 인터넷 연결을 확인해 주세요.") from e
