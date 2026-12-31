"""上游请求构造、SSE 解析与聚合（只用标准库）。"""
import gzip
import json
import random
import secrets
import time
import urllib.error
import urllib.request
import uuid

import sanitize

CHAT_PATH = "/v2/chat/completions"
CONFIG_PATH = "/v3/config"

# 客户端专用、上游不需要的字段
_CLIENT_ONLY_FIELDS = (
    "store", "prompt_cache_retention", "metadata", "service_tier",
    "stream_options", "stream", "cache_retention", "safety_identifier",
)

# 请求作用域错误码（hub 里 REQUEST_SCOPED_ERROR_CODES 的近似）
REQUEST_SCOPED_ERROR_CODES = {
    "11-128", "11150", "11158", "11217", "12403", "6004",
    11150, 11158, 11217, 12403, 6004, 11-128,
}
REQUEST_SCOPED_ERROR_CODES = {str(c) for c in REQUEST_SCOPED_ERROR_CODES if isinstance(c, str)} | {
    "11150", "11158", "11217", "12403", "6004"}


def uuid7():
    ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    u = uuid.UUID(int=(ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b)
    return str(u)


def _trace_headers(with_parent=True):
    trace = uuid.uuid4().hex
    span = secrets.token_hex(8)
    headers = {
        "X-Trace-ID": trace,
        "traceparent": "00-%s-%s-01" % (trace, span),
        "b3": "%s-%s-1" % (trace, span),
        "X-B3-TraceId": trace,
        "X-B3-SpanId": span,
        "X-B3-Sampled": "1",
    }
    if with_parent:
        parent = secrets.token_hex(8)
        headers["X-B3-ParentSpanId"] = parent
        headers["b3"] = "%s-%s-1-%s" % (trace, span, parent)
    return headers


def chat_headers(cfg, cred, model=None, session_key=None):
    """CLI 身份的对话请求头（参照 hub wb_identity.build_identity_headers 的 CLI 分支）。"""
    if cred.get("platform") == "ide":
        # Reproduce BuddyAdapter.send() for an IDE-issued grant. The endpoint
        # routes IDE tokens by this identity, so do not mix CLI X-Product=SaaS.
        return {
            "Authorization": "Bearer " + str(cred.get("accessToken") or ""),
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "X-Domain": cfg.get("domain") or "copilot.tencent.com",
            "X-Product-Code": "codebuddy",
            "X-Agent-Purpose": "conversation",
            "X-IDE-Name": "CodeBuddy",
            "X-IDE-Type": "CodeBuddy",
            "X-IDE-Version": cfg.get("ide_client_version") or "1.106.1",
            "X-Product": "CodeBuddy",
            "User-Agent": cfg.get("ide_user_agent") or "CodeBuddyIDE/1.106.1",
        }
    uid = str(cred.get("uid") or "")
    token = str(cred.get("accessToken") or "")
    ver = cfg.get("cli_version") or "2.168.2"
    domain = cred.get("domain") or cfg.get("domain") or "copilot.tencent.com"
    conv = uuid7()
    if session_key:
        # 同一会话稳定派生（和 hub 的 conversation_id_for 思想一致）
        conv = str(uuid.uuid5(uuid.NAMESPACE_URL, "wb2api:%s:%s" % (uid, session_key)))
    req_id = uuid7()
    msg_id = uuid7()
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "CLI/%s CodeBuddy/%s" % (ver, ver),
        "X-Agent-Intent": "craft",
        "X-Agent-Purpose": "conversation",
        "X-Agent-Runtime": "other",
        "X-Agent-Type": "main",
        "X-IDE-Type": "CLI",
        "X-IDE-Name": "CLI",
        "X-IDE-Version": ver,
        "X-Product": "SaaS",
        "X-Domain": domain,
        "X-User-Id": uid,
        "X-Conversation-ID": conv,
        "X-Conversation-Request-ID": req_id,
        "X-Root-Request-ID": req_id,
        "X-Conversation-Message-ID": msg_id,
        "X-Request-ID": msg_id,
        "x-stainless-lang": "js",
        "x-stainless-package-version": cfg.get("sdk_version") or "6.25.0",
        "x-stainless-os": "Windows",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "22.0.0",
        "x-stainless-retry-count": "0",
        "x-stainless-timeout": "1200",
    }
    headers.update(_trace_headers(with_parent=True))
    return headers


def config_headers(cfg, cred):
    """拉模型目录用桌面 UA（hub: 未知 UA 会 400/12403，桌面 UA 才给全量）。"""
    if cred.get("platform") == "ide":
        return {
            "Accept": "application/json, text/plain, */*",
            "Authorization": "Bearer " + str(cred.get("accessToken") or ""),
            "X-Domain": cfg.get("domain") or "copilot.tencent.com",
            "X-Product": "SaaS",
            "X-Product-Code": "codebuddy",
            "User-Agent": cfg.get("ide_user_agent") or "CodeBuddyIDE/1.106.1",
        }
    origin = cfg.get("origin") or "https://www.codebuddy.cn"
    return {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": cfg.get("user_agent") or "WorkBuddy/5.11.3",
        "Origin": origin,
        "Referer": origin + "/",
        "Authorization": "Bearer " + str(cred.get("accessToken") or ""),
        "X-User-Id": str(cred.get("uid") or ""),
        "X-Client-Version": "5.11.3",
        "X-Client-Platform": "windows",
        "X-Client-Product": "WorkBuddy",
    }


_THINKING_OFF_VALUES = ("off", "none", "disabled", "disable")
MIN_BUDGET_BY_EFFORT = {
    "minimal": 4096, "low": 4096, "medium": 6144,
    "high": 8192, "xhigh": 12288, "max": 16384,
}
MIN_OUTPUT_BUDGET_PROBE = 16


def _reasoning_meta(meta):
    if not isinstance(meta, dict):
        return {}
    reasoning = meta.get("reasoning")
    return reasoning if isinstance(reasoning, dict) else {}


def _thinking_off(value):
    return str(value or "").strip().lower() in _THINKING_OFF_VALUES


def _fallback_effort(reasoning):
    """目录里的默认档位：defaultEffort → 固定 effort → supportedEfforts[0]。"""
    default = reasoning.get("defaultEffort")
    if isinstance(default, str) and default.strip():
        return default.strip()
    efforts = reasoning.get("supportedEfforts") or []
    if not efforts:
        fixed = reasoning.get("effort")
        if isinstance(fixed, str) and fixed.strip():
            return fixed.strip()
    if efforts:
        first = str(efforts[0]).strip()
        if first:
            return first
    return None


def apply_reasoning(body, model, meta=None):
    """按模型目录的 reasoning 元数据补齐/校正推理档位（对齐 hub wb_classic_prompt 的规则）。

    - 客户端给了档位：目录不认识的就换成目录默认（canDisableThinking=false 时 "none" 也换）；
    - 客户端没给：deepseek 家族默认开思考并带目录档位（没有就 high）；
      其余带 reasoning 的模型补目录默认档——实测 glm-5.1 / glm-5.0-turbo / glm-5v-turbo
      不带档位会回 400/11150。
    """
    if not isinstance(body, dict) or not model:
        return body
    model_name = str(model).strip()
    model_l = model_name.lower()
    reasoning = _reasoning_meta(meta)
    thinking = body.get("thinking")
    disabled = isinstance(thinking, dict) and str(thinking.get("type") or "").strip().lower() == "disabled"
    key = "reasoning_effort"
    if "reasoning_effort" not in body and "reasoningEffort" in body:
        key = "reasoningEffort"
    current = body.get(key)
    requested = current.strip() if isinstance(current, str) else ""

    if requested:
        if reasoning:
            efforts = reasoning.get("supportedEfforts") or []
            fixed = reasoning.get("effort")
            fixed = fixed.strip() if isinstance(fixed, str) and fixed.strip() else ""
            replacement = None
            if _thinking_off(requested):
                if reasoning.get("canDisableThinking") is False:
                    replacement = _fallback_effort(reasoning)
            elif efforts:
                if not any(str(level).strip().lower() == requested.lower() for level in efforts):
                    replacement = _fallback_effort(reasoning)
            elif fixed and fixed.lower() != requested.lower():
                replacement = _fallback_effort(reasoning)
            if replacement and replacement != requested:
                body[key] = replacement
        return body

    if model_l.startswith("deepseek") and not disabled:
        if "thinking" not in body:
            body["thinking"] = {"type": "enabled"}
        chosen = reasoning.get("defaultEffort") or reasoning.get("effort") or "high"
        if isinstance(chosen, str) and chosen.strip():
            body["reasoning_effort"] = chosen.strip()
        return body

    if reasoning and not disabled:
        chosen = _fallback_effort(reasoning)
        if chosen:
            body["reasoning_effort"] = chosen
    return body


def thinking_enabled(body, model, meta=None):
    """当前出站 body 是否开着思考（对齐 hub 的判定，只用于补 reasoning_content）。"""
    if not isinstance(body, dict):
        return False
    thinking = body.get("thinking")
    ttype = str(thinking.get("type") or "").strip().lower() if isinstance(thinking, dict) else ""
    effort = str(body.get("reasoning_effort") or body.get("reasoningEffort") or "").strip().lower()
    if str(model or "").lower().startswith("deepseek"):
        if ttype == "enabled":
            return True
        if ttype != "disabled" and effort != "none":
            return True
    return ttype == "enabled" or bool(effort and not _thinking_off(effort))


def backfill_reasoning_content(messages, model, thinking_on):
    """思考开着（或历史里有推理痕迹）时，上游要求每条 assistant 消息都带 reasoning_content。"""
    if not isinstance(messages, list) or not model or not str(model).lower().startswith("deepseek"):
        return messages
    has_trace = False
    for m in messages:
        if not isinstance(m, dict):
            continue
        reasoning = m.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            has_trace = True
            break
        if "reasoning_content" in m:
            has_trace = True
            break
    if not thinking_on and not has_trace:
        return messages
    out = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant":
            item = dict(m)
            rc = item.get("reasoning_content")
            if not isinstance(rc, str):
                legacy = item.get("reasoning")
                rc = legacy if isinstance(legacy, str) else ""
                item["reasoning_content"] = rc
            existing = item.get("reasoning")
            if not (isinstance(existing, str) and existing):
                item["reasoning"] = rc if rc else " "
            out.append(item)
        else:
            out.append(m)
    return out


def apply_output_budget(body, model=None, meta=None):
    """按档位抬高显式 max_tokens 的下限（只动 >=16 的显式值，上限受目录 maxOutputTokens 约束）。"""
    if not isinstance(body, dict) or "max_tokens" not in body:
        return body
    try:
        current = int(body.get("max_tokens"))
    except (TypeError, ValueError):
        return body
    if current < MIN_OUTPUT_BUDGET_PROBE:
        return body
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and str(thinking.get("type") or "").strip().lower() == "disabled":
        return body
    effort = str(body.get("reasoning_effort") or body.get("reasoningEffort") or "").strip().lower()
    if effort == "none":
        return body
    floor = MIN_BUDGET_BY_EFFORT.get(effort)
    if floor is None:
        return body
    if isinstance(meta, dict):
        try:
            cap = int(meta.get("maxOutputTokens"))
        except (TypeError, ValueError):
            cap = 0
        if cap > 0:
            floor = min(floor, cap)
    if current < floor:
        body["max_tokens"] = floor
    return body


def build_upstream_body(payload, meta=None):
    body = {}
    for key, value in payload.items():
        if key in _CLIENT_ONLY_FIELDS:
            continue
        if str(key).startswith("_"):
            continue
        body[key] = value
    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    body["cache_retention"] = "long"
    # 渠道指纹清洗（上游按正文里的客户端身份句判 400/11128，见 sanitize.py）
    if "messages" in body:
        body["messages"] = sanitize.sanitize_messages(
            sanitize.normalize_roles(body.get("messages")))
    if "tools" in body:
        body["tools"] = sanitize.sanitize_tools(body.get("tools"))
    model = str(body.get("model") or "")
    apply_reasoning(body, model, meta)
    body["messages"] = backfill_reasoning_content(
        body.get("messages"), model, thinking_enabled(body, model, meta))
    apply_output_budget(body, model, meta)
    return body


def encode_body(body):
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return gzip.compress(raw)


def open_chat(cfg, cred, body, session_key=None, timeout=None):
    """发一次上游对话请求，返回可用作上下文管理器的 response（HTTP 200 的 SSE）。"""
    url = cfg["base_url"].rstrip("/") + CHAT_PATH
    headers = chat_headers(cfg, cred, session_key=session_key)
    headers["Content-Encoding"] = "gzip"
    data = encode_body(body)
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    return urllib.request.urlopen(req, timeout=timeout or cfg.get("header_timeout") or 60)


def iter_sse_lines(resp, block_size=65536):
    read1 = getattr(resp, "read1", None)
    if read1 is None:
        for line in resp:
            yield line
        return
    buf = b""
    while True:
        chunk = read1(block_size)
        if not chunk:
            break
        buf += chunk
        if b"\n" not in buf:
            continue
        head, _, buf = buf.rpartition(b"\n")
        for line in head.split(b"\n"):
            yield line + b"\n"
    if buf:
        yield buf


def sse_data(line):
    """把一行 SSE 变成 data 文本；不是 data 行返回 None。"""
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    line = line.strip()
    if not line or line.startswith(":"):
        return None
    if line.startswith("data:"):
        return line[5:].strip()
    return None


def sse_error(chunk):
    """从 chunk 里拆出 (message, code) 或 None。"""
    if not isinstance(chunk, dict):
        return None
    detail = chunk.get("error")
    outer = chunk.get("code")
    if isinstance(detail, dict):
        return (str(detail.get("message") or detail.get("msg") or "upstream stream error"),
                str(detail.get("code") or outer or "upstream_stream_error"))
    if outer is not None and str(outer) not in ("0", "None") and str(outer) in REQUEST_SCOPED_ERROR_CODES:
        return (str(chunk.get("message") or chunk.get("msg") or "upstream stream error"), str(outer))
    if detail and isinstance(detail, str) and not chunk.get("choices"):
        return (detail, str(outer or "upstream_stream_error"))
    return None


def error_status(code):
    return 400 if str(code) in REQUEST_SCOPED_ERROR_CODES else 502


def aggregate_stream(lines, model, fallback_id=None):
    """把上游 SSE 行折成一个 chat.completion 对象。lines 是 data 文本或原始行的迭代器。"""
    content, reasoning = [], []
    finish = None
    tool_calls = {}
    usage = None
    resp_id = fallback_id or ("chatcmpl-" + uuid.uuid4().hex[:24])
    first_seen = time.time()
    for raw in lines:
        data = raw if isinstance(raw, str) else sse_data(raw)
        if data is None or data == "":
            continue
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except Exception:
            continue
        fail = sse_error(chunk)
        if fail:
            raise StreamError(fail[0], fail[1])
        if chunk.get("id"):
            resp_id = chunk["id"]
        u = chunk.get("usage")
        if u:
            usage = u
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content.append(str(delta["content"]))
            if delta.get("reasoning_content"):
                reasoning.append(str(delta["reasoning_content"]))
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index")
                if idx is None:
                    idx = len(tool_calls)
                fn = tc.get("function") or {}
                if idx not in tool_calls:
                    tool_calls[idx] = {
                        "id": tc.get("id") or ("call_" + uuid.uuid4().hex[:16]),
                        "type": tc.get("type") or "function",
                        "function": {"name": fn.get("name") or "", "arguments": fn.get("arguments") or ""},
                    }
                else:
                    entry = tool_calls[idx]
                    if fn.get("name") and not entry["function"]["name"]:
                        entry["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        entry["function"]["arguments"] += str(fn["arguments"])
    message = {"role": "assistant", "content": "".join(content) or ""}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        if not finish:
            finish = "tool_calls"
    if not finish:
        finish = "stop"
    result = {
        "id": resp_id,
        "object": "chat.completion",
        "created": int(first_seen),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage:
        result["usage"] = usage
    return result


class StreamError(RuntimeError):
    def __init__(self, message, code="upstream_stream_error"):
        super().__init__(message)
        self.code = str(code)


def parse_model_ids(payload):
    """从 /v3/config 的 payload 解析模型 id 列表（agents[].models + models[].id）。"""
    ids, seen = [], set()

    def add(mid):
        mid = str(mid or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            ids.append(mid)

    agent_lists = []

    def walk(node):
        if isinstance(node, dict):
            agents = node.get("agents")
            if isinstance(agents, list):
                for agent in agents:
                    if isinstance(agent, dict) and isinstance(agent.get("models"), list):
                        agent_lists.append([m for m in agent["models"] if isinstance(m, str)])
            models = node.get("models")
            if isinstance(models, list) and models and isinstance(models[0], dict) and models[0].get("id"):
                for item in models:
                    add(item.get("id"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    best = max(agent_lists, key=len) if agent_lists else []
    for mid in best:
        add(mid)
    return ids


def sleep_backoff(cfg, attempt):
    waits = cfg.get("backoff") or [0.8, 2.0]
    base = float(waits[min(attempt, len(waits) - 1)])
    return base + random.uniform(0, 0.3)
