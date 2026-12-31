"""本地 OpenAI 兼容桥：127.0.0.1:8795（只用标准库）。

用法：python main.py serve
"""
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import creds
import upstream

CFG = None
CREDS_PATH = None
LOG_PATH = None

_model_cache = {"ts": 0.0, "ids": [], "meta": {}}
_model_lock = threading.Lock()

NON_CHAT_SUFFIXES = ("-image-alpha", "-image-alpha-edit", "-taco-completion")
NON_CHAT_PREFIXES = ("codewise-", "completion-")
VIRTUAL_ALIASES = {"auto", "default", "default-1.1", "default-1.2", "default-model"}
NON_CHAT_IDS = {"hy-image-3.5", "kling-video-v3"}
MEDIA_TAGS = {"text-to-image", "image-to-image", "text-to-video",
              "image-to-video", "text-to-speech", "speech-to-text"}


def log(message):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    try:
        print(line, flush=True)
    except Exception:
        pass
    if LOG_PATH:
        try:
            os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


def err_body(message, etype="invalid_request_error", code=None):
    return {"error": {"message": message, "type": etype, "param": None, "code": code}}


class CredsMissing(Exception):
    pass


def current_token(force=False, bad_token=None):
    if not os.path.exists(CREDS_PATH):
        raise CredsMissing("还没登录：先运行 python main.py login 完成授权")
    if bad_token:
        return creds.refresh_if_needed_token(CFG, CREDS_PATH, bad_token)
    return creds.ensure_token(CFG, CREDS_PATH, force=force)


def fetch_models():
    """返回 (ids, meta)；带进程内缓存，401 时刷新一次重试。"""
    with _model_lock:
        now = time.time()
        cache_sec = float(CFG.get("model_cache_sec") or 300)
        if _model_cache["ids"] and now - _model_cache["ts"] < cache_sec:
            return _model_cache["ids"], _model_cache["meta"]
        last_error = None
        refreshed = False
        token = None
        payload = None
        for _ in range(3):
            try:
                token, cred = current_token()
            except CredsMissing:
                raise
            except Exception as exc:
                last_error = "凭证不可用：%s" % exc
                break
            try:
                req = urllib.request.Request(
                    CFG["base_url"].rstrip("/") + upstream.CONFIG_PATH,
                    headers=upstream.config_headers(CFG, cred), method="GET")
                with urllib.request.urlopen(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "replace"))
                break
            except urllib.error.HTTPError as exc:
                last_error = "HTTP %s" % exc.code
                if exc.code == 401 and not refreshed:
                    refreshed = True
                    try:
                        creds.refresh_if_needed_token(CFG, CREDS_PATH, token)
                        continue
                    except Exception as rexc:
                        last_error = str(rexc)
                        break
                break
            except Exception as exc:
                last_error = str(exc)
                break
        if payload is None:
            if _model_cache["ids"]:
                log("拉模型目录失败（%s），用旧缓存" % last_error)
                return _model_cache["ids"], _model_cache["meta"]
            raise RuntimeError("拉模型目录失败：%s" % last_error)

        ids = upstream.parse_model_ids(payload)
        meta = {}

        def walk(node):
            if isinstance(node, dict):
                models = node.get("models")
                if isinstance(models, list) and models and isinstance(models[0], dict) and models[0].get("id"):
                    for item in models:
                        meta.setdefault(str(item.get("id")).strip(), item)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(payload)
        filtered = []
        for mid in ids:
            if mid in NON_CHAT_IDS or mid in VIRTUAL_ALIASES:
                continue
            if mid.endswith(NON_CHAT_SUFFIXES) or mid.startswith(NON_CHAT_PREFIXES):
                continue
            tags = {
                str(t).strip().lower()
                for t in ((meta.get(mid) or {}).get("tags") or [])
            }
            if tags & MEDIA_TAGS:
                continue
            filtered.append(mid)
        allow = CFG.get("models_allow")
        if isinstance(allow, list) and allow:
            wanted = [str(x).strip() for x in allow if str(x).strip()]
            filtered = [mid for mid in wanted if mid in filtered] or wanted
        _model_cache.update(ts=time.time(), ids=filtered, meta=meta)
        log("模型目录刷新：%d 个" % len(filtered))
        return filtered, meta


def openai_models_response(ids):
    created = int(time.time())
    return {
        "object": "list",
        "data": [
            {"id": mid, "object": "model", "created": created, "owned_by": "workbuddy"}
            for mid in ids
        ],
    }


def _read_http_error(exc):
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:
        raw = ""
    msg = raw[:500]
    code = None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            err = obj.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or msg)
                code = err.get("code")
            elif obj.get("msg"):
                msg = str(obj.get("msg"))
                code = obj.get("code")
    except Exception:
        pass
    return msg, code, raw[:1000]


def _request_meta(body):
    """给上游 4xx 失败日志用的请求摘要，避免把正文/token 写进日志。"""
    if not isinstance(body, dict):
        return ""
    msgs = body.get("messages") or []
    kinds = {}
    for m in msgs if isinstance(msgs, list) else []:
        if isinstance(m, dict):
            for c in m.get("content") or []:
                if isinstance(c, dict) and c.get("type"):
                    kinds[c["type"]] = kinds.get(c["type"], 0) + 1
    return ("keys=%s messages=%d content=%s tools=%d max_tokens=%s effort=%s thinking=%s" % (
        ",".join(sorted(str(k) for k in body.keys())),
        len(msgs) if isinstance(msgs, list) else -1,
        kinds,
        len(body.get("tools") or []) if isinstance(body.get("tools"), list) else 0,
        body.get("max_tokens"), body.get("reasoning_effort") or body.get("reasoningEffort"),
        (body.get("thinking") or {}).get("type") if isinstance(body.get("thinking"), dict) else None,
    ))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "wb2api/0.1"

    def log_message(self, fmt, *args):
        pass

    # ---------- helpers ----------
    def _send_json(self, status, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except Exception:
            pass
        self.close_connection = True

    def _authorized(self):
        key = str(CFG.get("client_key") or "")
        if not key:
            return True
        auth = self.headers.get("Authorization") or ""
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not tok:
            tok = (self.headers.get("x-api-key") or "").strip()
        return tok == key

    def _drain_body(self, total):
        remaining = total
        try:
            while remaining > 0:
                part = self.rfile.read(min(remaining, 1 << 20))
                if not part:
                    break
                remaining -= len(part)
        except Exception:
            pass

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        limit = int(CFG.get("request_max_bytes") or 2097152)
        if length <= 0:
            return None, "请求体为空或缺少 Content-Length"
        if length > limit:
            # 先把请求体读掉再回错误：不读就关连接会触发 TCP RST，客户端可能只看到空 400
            self._drain_body(min(length, 256 * 1024 * 1024))
            return None, "请求体超过上限（%d 字节 > %d 字节）" % (length, limit)
        chunks = []
        remaining = length
        while remaining > 0:
            part = self.rfile.read(min(remaining, 1 << 20))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        raw = b"".join(chunks)
        if len(raw) != length:
            return None, "请求体未接收完整（%d/%d 字节）" % (len(raw), length)
        self._req_len = len(raw)
        return raw, None

    # ---------- GET ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/healthz":
            ok_creds = os.path.exists(CREDS_PATH)
            info = {"ok": True, "service": "wb2api", "port": CFG.get("port"),
                    "credentials": ok_creds,
                    "models_cached": len(_model_cache["ids"])}
            if ok_creds:
                try:
                    cred = creds.load(CREDS_PATH)
                    info["account"] = cred.get("nickname") or ""
                    info["token_expires_at"] = cred.get("expiresAt")
                    info["authorized"] = bool(cred.get("accessToken"))
                except Exception as exc:
                    info["credentials_error"] = str(exc)
            self._send_json(200, info)
            return
        if path in ("/v1/models", "/models"):
            if not self._authorized():
                self._send_json(401, err_body("invalid client key", "authentication_error"))
                return
            try:
                ids, _ = fetch_models()
            except CredsMissing as exc:
                self._send_json(503, err_body(str(exc), "authentication_error", "not_logged_in"))
                return
            except Exception as exc:
                log("GET /v1/models 失败：%s" % exc)
                self._send_json(502, err_body("拉模型目录失败：%s" % exc, "upstream_error"))
                return
            self._send_json(200, openai_models_response(ids))
            return
        self._send_json(404, err_body("not found: %s" % path, "invalid_request_error"))

    # ---------- POST ----------
    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_json(404, err_body("not found: %s" % path, "invalid_request_error"))
            return
        if not self._authorized():
            self._send_json(401, err_body("invalid client key", "authentication_error"))
            return
        raw, problem = self._read_body()
        if problem:
            log("POST 拒绝：%s" % problem)
            self._send_json(400, err_body(problem))
            return
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            log("POST 拒绝：请求体不是合法 JSON（%d 字节）" % len(raw))
            self._send_json(400, err_body("请求体不是合法 JSON"))
            return
        if not isinstance(payload, dict):
            log("POST 拒绝：请求体不是 JSON 对象")
            self._send_json(400, err_body("请求体必须是 JSON 对象"))
            return
        messages = payload.get("messages")
        model = str(payload.get("model") or "").strip()
        if not isinstance(messages, list) or not messages:
            log("POST 拒绝：messages 为空")
            self._send_json(400, err_body("messages 不能为空"))
            return
        if not model:
            log("POST 拒绝：model 为空")
            self._send_json(400, err_body("model 不能为空"))
            return
        session_key = None
        if isinstance(payload.get("user"), str) and payload["user"].strip():
            session_key = payload["user"].strip()[:120]
        stream = bool(payload.get("stream"))
        try:
            _, model_meta = fetch_models()
        except Exception:
            model_meta = {}
        try:
            body = upstream.build_upstream_body(payload, (model_meta or {}).get(model))
        except Exception:
            log("构造上游请求失败：%s" % traceback.format_exc()[-1500:])
            self._send_json(500, err_body("构造上游请求失败", "server_error"))
            return
        if stream:
            self._handle_stream(model, body, session_key)
        else:
            self._handle_nonstream(model, body, session_key)

    # ---------- upstream loop ----------
    def _open_with_retry(self, body, session_key):
        """返回 (resp, None) 或 (None, (status, body_dict))。响应已开始前用。"""
        retries = max(0, int(CFG.get("max_retries") or 0))
        attempt = 0
        auth_retried = False
        param_retried = False
        last_message = ""
        while True:
            try:
                token, cred = current_token()
            except CredsMissing as exc:
                return None, (503, err_body(str(exc), "authentication_error", "not_logged_in"))
            except creds.CredExpired as exc:
                return None, (401, err_body("登录过期：%s" % exc, "authentication_error", "credential_expired"))
            except Exception as exc:
                last_message = "凭证读取失败：%s" % exc
                if attempt < retries:
                    attempt += 1
                    time.sleep(upstream.sleep_backoff(CFG, attempt - 1))
                    continue
                return None, (502, err_body(last_message, "upstream_error"))
            try:
                resp = upstream.open_chat(CFG, cred, body, session_key=session_key,
                                          timeout=CFG.get("header_timeout") or 60)
                return resp, None
            except urllib.error.HTTPError as exc:
                msg, code, raw = _read_http_error(exc)
                if exc.code == 400 and str(code) == "11133" and not param_retried:
                    # 上游偶发参数校验失败（11133）；先记录完整错误与请求摘要，
                    # 再去掉非必需的可选参数重试一次。并非所有模型都接受
                    # stream_options/cache_retention，这些字段只是统计/缓存提示。
                    param_retried = True
                    log("上游 400/11133 详情：%s | 请求：%s" % (raw, _request_meta(body)))
                    slim = dict(body)
                    slim.pop("stream_options", None)
                    slim.pop("cache_retention", None)
                    body = slim
                    continue
                if exc.code == 401 and not auth_retried:
                    auth_retried = True
                    try:
                        creds.refresh_if_needed_token(CFG, CREDS_PATH, token)
                        continue
                    except creds.CredExpired as rexc:
                        return None, (401, err_body("登录过期：%s" % rexc, "authentication_error", "credential_expired"))
                    except Exception as rexc:
                        return None, (502, err_body("刷新令牌失败：%s" % rexc, "upstream_error"))
                retryable = exc.code == 429 or exc.code >= 500
                if retryable and attempt < retries:
                    log("上游 HTTP %s，%.1fs 后重试（%d/%d）：%s" % (exc.code, upstream.sleep_backoff(CFG, attempt), attempt + 1, retries, msg[:120]))
                    time.sleep(upstream.sleep_backoff(CFG, attempt))
                    attempt += 1
                    continue
                status = 504 if exc.code == 504 else (429 if exc.code == 429 else 502)
                log("上游返回 HTTP %s（code=%s）：%s | 详情=%s | 请求=%s" % (
                    exc.code, code, msg[:200], raw, _request_meta(body)))
                return None, (status, err_body("上游返回 HTTP %s：%s" % (exc.code, msg), "upstream_error", code))
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
                last_message = "上游连接失败：%s" % exc
                if attempt < retries:
                    log("%s，%.1fs 后重试（%d/%d）" % (last_message, upstream.sleep_backoff(CFG, attempt), attempt + 1, retries))
                    time.sleep(upstream.sleep_backoff(CFG, attempt))
                    attempt += 1
                    continue
                return None, (502, err_body(last_message, "upstream_error"))

    def _handle_nonstream(self, model, body, session_key):
        resp, failure = self._open_with_retry(body, session_key)
        if failure:
            self._send_json(failure[0], failure[1])
            return
        started = time.time()
        try:
            with resp:
                try:
                    result = upstream.aggregate_stream(
                        upstream.iter_sse_lines(resp), model)
                except upstream.StreamError as exc:
                    self._send_json(upstream.error_status(exc.code),
                                    err_body("上游流内错误：%s" % exc, "upstream_error", exc.code))
                    return
        except Exception as exc:
            log("非流式读取异常：%s" % exc)
            self._send_json(502, err_body("读取上游响应失败：%s" % exc, "upstream_error"))
            return
        self._send_json(200, result)
        usage = result.get("usage") or {}
        log("chat(non-stream) model=%s %.1fs req=%.2fMB prompt=%s completion=%s" % (
            model, time.time() - started, getattr(self, "_req_len", 0) / 1048576.0,
            usage.get("prompt_tokens"), usage.get("completion_tokens")))

    def _handle_stream(self, model, body, session_key):
        retries = max(0, int(CFG.get("max_retries") or 0))
        attempt = 0
        started = time.time()
        while True:
            resp, failure = self._open_with_retry(body, session_key)
            if failure:
                self._send_json(failure[0], failure[1])
                return
            lines = upstream.iter_sse_lines(resp)
            # 先拿第一条有效 data，确认不是流内错误再向客户端发响应头（保留重试机会）
            pending = []
            first_data = None
            for line in lines:
                data = upstream.sse_data(line)
                if data is None or data == "":
                    continue
                pending.append((line, data))
                first_data = data
                break
            if first_data is None:
                resp.close()
                if attempt < retries:
                    attempt += 1
                    time.sleep(upstream.sleep_backoff(CFG, attempt - 1))
                    continue
                self._send_json(502, err_body("上游没有返回任何数据", "upstream_error"))
                return
            if first_data != "[DONE]":
                fail = None
                parsed = None
                try:
                    parsed = json.loads(first_data)
                    fail = upstream.sse_error(parsed)
                except Exception:
                    pass
                if fail:
                    resp.close()
                    if attempt < retries:
                        log("流内错误 %s：%s，重试（%d/%d）" % (fail[1], fail[0][:120], attempt + 1, retries))
                        attempt += 1
                        time.sleep(upstream.sleep_backoff(CFG, attempt - 1))
                        continue
                    self._send_json(upstream.error_status(fail[1]),
                                    err_body("上游错误：%s" % fail[0], "upstream_error", fail[1]))
                    return
            # 开始给客户端发流
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            chunks = 0
            usage = None
            aborted = False
            try:
                with resp:
                    for _line, data in pending:
                        if data == "[DONE]":
                            break
                        self._write_chunk_line(data, model)
                        chunks += 1
                        if '"usage"' in data:
                            try:
                                usage = json.loads(data).get("usage")
                            except Exception:
                                pass
                    else:
                        for raw_line in lines:
                            d = upstream.sse_data(raw_line)
                            if d is None or d == "":
                                continue
                            if d == "[DONE]":
                                break
                            self._write_chunk_line(d, model)
                            chunks += 1
                            if '"usage"' in d:
                                try:
                                    usage = json.loads(d).get("usage")
                                except Exception:
                                    pass
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                log("客户端断开（stream）model=%s chunks=%d req=%.2fMB" % (
                    model, chunks, getattr(self, "_req_len", 0) / 1048576.0))
                return
            except Exception as exc:
                log("流式转发异常：%s" % exc)
                aborted = True
                try:
                    self._write_raw(b"data: " + json.dumps(
                        err_body("上游流中断：%s" % exc, "upstream_error"), ensure_ascii=False).encode("utf-8") + b"\n\n")
                except Exception:
                    pass
            try:
                self._write_raw(b"data: [DONE]\n\n")
            except Exception:
                pass
            if aborted:
                log("chat(stream aborted) model=%s %.1fs chunks=%d" % (model, time.time() - started, chunks))
                return
            log("chat(stream) model=%s %.1fs chunks=%d req=%.2fMB prompt=%s completion=%s" % (
                model, time.time() - started, chunks, getattr(self, "_req_len", 0) / 1048576.0,
                (usage or {}).get("prompt_tokens"), (usage or {}).get("completion_tokens")))
            return

    def _emit(self, data, model, state):
        if data == "[DONE]":
            return True
        if state.get("done"):
            return True
        try:
            chunk = json.loads(data)
        except Exception:
            return False
        if not isinstance(chunk, dict):
            return False
        fail = upstream.sse_error(chunk)
        if fail:
            self._write_raw(b"data: " + json.dumps(
                err_body("上游错误：%s" % fail[0], "upstream_error", fail[1]),
                ensure_ascii=False).encode("utf-8") + b"\n\n")
            return True
        chunk["model"] = model
        chunk.setdefault("object", "chat.completion.chunk")
        chunk.setdefault("created", int(time.time()))
        if "id" not in chunk:
            chunk["id"] = "chatcmpl-" + os.urandom(12).hex()
        for choice in chunk.get("choices") or []:
            if isinstance(choice, dict):
                if "delta" not in choice or not isinstance(choice["delta"], dict):
                    choice["delta"] = {}
                choice.setdefault("index", 0)
                choice.setdefault("finish_reason", None)
        self._write_raw(b"data: " + json.dumps(chunk, ensure_ascii=False).encode("utf-8") + b"\n\n")
        return True

    def _write_chunk_line(self, data, model):
        try:
            chunk = json.loads(data)
        except Exception:
            return
        if not isinstance(chunk, dict):
            return
        chunk["model"] = model
        chunk.setdefault("object", "chat.completion.chunk")
        chunk.setdefault("created", int(time.time()))
        if "id" not in chunk:
            chunk["id"] = "chatcmpl-" + os.urandom(12).hex()
        for choice in chunk.get("choices") or []:
            if isinstance(choice, dict):
                if "delta" not in choice or not isinstance(choice["delta"], dict):
                    choice["delta"] = {}
                choice.setdefault("index", 0)
                choice.setdefault("finish_reason", None)
        # 去掉上游偶尔带的非 OpenAI 字段，避免客户端解析出错
        for extra in ("code", "message", "msg"):
            chunk.pop(extra, None)
        self._write_raw(b"data: " + json.dumps(chunk, ensure_ascii=False).encode("utf-8") + b"\n\n")

    def _write_raw(self, raw):
        self.wfile.write(raw)
        self.wfile.flush()


def load_config():
    global CFG, CREDS_PATH, LOG_PATH
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as fh:
        CFG = json.load(fh)
    CREDS_PATH = CFG.get("credentials") or os.path.join(
        os.path.expanduser("~"), ".wb2api", "credentials.json")
    LOG_PATH = CFG.get("log_file") or os.path.join(
        os.path.expanduser("~"), ".wb2api", "bridge.log")


def _credential_keeper():
    """Refresh the independent credential only when the plugin-style rule says so."""
    interval = float(CFG.get("refresh_interval_sec") or 0)
    lead = float(CFG.get("refresh_lead_sec") or 0)
    if (interval <= 0 and lead <= 0) or CFG.get("desktop_sync", True):
        return
    check = max(10.0, float(CFG.get("refresh_check_sec") or 60))
    last_error = None
    while True:
        try:
            before = os.path.getmtime(CREDS_PATH)
            token, cred = current_token()
            if os.path.getmtime(CREDS_PATH) > before:
                log("凭据已续期（提前到期阈值 %d 秒，固定轮换间隔 %d 秒）" % (
                    int(lead), int(interval)))
                last_error = None
        except Exception as exc:
            msg = "%s: %s" % (type(exc).__name__, exc)
            if msg != last_error:
                log("凭据提前自动续期失败：%s" % msg)
                last_error = msg
        time.sleep(check)


def main():
    load_config()
    host = CFG.get("host") or "127.0.0.1"
    port = int(CFG.get("port") or 8795)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    log("wb2api 已启动 http://%s:%d  credentials=%s" % (host, port, os.path.exists(CREDS_PATH)))
    interval = float(CFG.get("refresh_interval_sec") or 0)
    lead = float(CFG.get("refresh_lead_sec") or 0)
    if (interval > 0 or lead > 0) and not CFG.get("desktop_sync", True):
        threading.Thread(target=_credential_keeper, name="credential-keeper", daemon=True).start()
        log("凭据自动续期已启用：check=%ss interval=%ss lead=%ss" % (
            int(CFG.get("refresh_check_sec") or 60), int(interval), int(lead)))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        log("wb2api 已停止")


if __name__ == "__main__":
    main()
