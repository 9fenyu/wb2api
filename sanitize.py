"""渠道指纹清洗：避免上游把特定客户端身份句/品牌词组合判成「未批准渠道」(400/11128)。

规则对齐参考实现 wb2api-ref/backend/wb_classic_content.py 中已确认的指纹：
- DSH（DeepSeek Harness）GUI 描述段 A 句 + B 句连续出现 -> 11-128；
  改写 A 句语序，并把散文里的 DeepSeek Harness 缩成 DeepSeek（带连字符的路径/包名不动）。
- 身份自述句（You are ... powered by / built on / built by ...）-> 中性句。
- DSH 文件引用段（paths the user explicitly referenced）-> 插入 that 打断连续匹配。
- Claude Code / Codex / TraeCode / OhMyOpenCode 自述、Anthropic 计费头 -> 清理。
- role=developer -> system（上游不认 developer 角色）。
作用域：system/developer/assistant 才改写身份类指纹；user/tool 是用户数据，原样保留。
"""
import json
import re

BILLING_HDR_NAMES = ("x-anthropic-billing-header", "x-anthropic-billing-hdr")
BILLING_LOWER = tuple(n.lower() for n in BILLING_HDR_NAMES)
BARE_HDR_LOWER = BILLING_HDR_NAMES[0]

SANITIZE_FEATURES = BILLING_HDR_NAMES + (
    "You are Claude Code",
    "Main branch (",
    "You are a coding agent running in the Codex CLI",
    "github.com/anthropics/",
)
SANITIZE_REWRITES = (
    ("Main branch (you will usually use this for PRs)",
     "Default branch (you will usually use this for PRs)"),
    ("To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
     "To provide feedback, users should report the issue at https://github.com/anthropics/claude-code/issues"),
)

CLAUDE_CODE_INTRO_RE = re.compile(
    r"(?i)You are Claude Code,\s*Anthropic['’]s official CLI"
    r"(?: tool)? for Claude(?: Code)?\.?")
CODEX_INTRO_RE = re.compile(
    r"(?i)You are a coding agent running in the Codex CLI(?: tool)?"
    r"[^.\n]*\.")
TRAECODE_RE = re.compile(r"(?i)You are an interactive agent in\s+TraeCode\b")
TRAECODE_LOWER = "interactive agent in traecode"
CLAUDE_CODE_LOWER = "you are claude code,"
OMO_JUNIOR_RE = re.compile(
    r"Sisyphus-Junior - Focused executor from OhMyOpenCode", re.IGNORECASE)
OMO_JUNIOR_LOWER = OMO_JUNIOR_RE.pattern.lower()

IDENTITY_VERBS = ("powered by", "built on", "built by", "created by",
                  "developed by", "made by", "trained by")
IDENTITY_RE = re.compile(
    r"You are\s+"
    r"(?:an?\s+|the\s+)?(?:[\w.-]+\s+){0,3}?"
    r"(?:agent|assistant|model|AI|LLM)?[\s,]*"
    r"(?:powered by|built on|built by|created by|developed by|made by|trained by)"
    r"[^\n]*?(?:\.(?=\s|$)|(?=\n|$))",
    re.IGNORECASE)
NEUTRAL_IDENTITY = "You are a helpful AI assistant."

DSH_GUI_RE = re.compile(
    r"(?i)(You are interacting with the user through the )"
    r"DeepSeek[ \t]+Harness([ \t]+Web[ \t]+GUI)"
    r" whose URL the runtime context names\.")
DSH_GUI_REPL = r"\1DeepSeek\2 whose URL is named in the runtime context."
DSH_GUI_LOWER = "whose url the runtime context names"

DSH_FILEREF_RE = re.compile(
    r"(?i)(Tokens prefixed with @ are paths )(?!that )(the user explicitly referenced\.)")
DSH_FILEREF_REPL = r"\1that \2"
DSH_FILEREF_LOWER = "are paths the user explicitly referenced"

BRAND_RE = re.compile(r"DeepSeek[ \t]+Harness", re.IGNORECASE)
BRAND_REPL = "DeepSeek"

HDR_LINE_RE = re.compile(
    r"(?im)^[ \t]*x-anthropic-billing-(?:header|hdr)[ \t]*:[^\r\n]*(?:\r?\n|$)")
HDR_RE = re.compile(r"(?i)x-anthropic-billing-(?:header|hdr)\s*:\s*[^;\r\n]*(?:;\s*)?")
BARE_HDR_RE = re.compile(r"(?i)x-anthropic-billing-(?:header|hdr)")
KV_RE = re.compile(r"(?i)\bcc_[a-z0-9_]+=[^;\r\n]*;?\s*")

_FOLD = str.maketrans({0x130: "i", 0x131: "i", 0x17F: "s"})


def _low(text):
    return text.translate(_FOLD).lower()


def has_fingerprint(text, identity=True, billing=True, brand=None):
    if not isinstance(text, str) or not text:
        return False
    brand = identity if brand is None else bool(brand)
    low = _low(text)
    for feature in SANITIZE_FEATURES:
        if not billing and feature.lower() in BILLING_LOWER:
            continue
        if feature.lower() in low:
            return True
    if ((billing and BARE_HDR_LOWER in low)
            or OMO_JUNIOR_LOWER in low
            or (billing and "cc_" in low)):
        return True
    if not identity:
        return False
    if CLAUDE_CODE_LOWER in low:
        return True
    if TRAECODE_LOWER in low and TRAECODE_RE.search(text) is not None:
        return True
    if brand and "harness" in low and BRAND_RE.search(text) is not None:
        return True
    if DSH_GUI_LOWER in low and DSH_GUI_RE.search(text) is not None:
        return True
    if DSH_FILEREF_LOWER in low and DSH_FILEREF_RE.search(text) is not None:
        return True
    if not any(verb in low for verb in IDENTITY_VERBS):
        return False
    return IDENTITY_RE.search(text) is not None


def sanitize_text(text, identity=True, billing=True, brand=None):
    if not isinstance(text, str) or not text:
        return text
    brand = identity if brand is None else bool(brand)
    if not has_fingerprint(text, identity=identity, billing=billing, brand=brand):
        return text
    text = OMO_JUNIOR_RE.sub("Sisyphus-Junior - Focused executor", text)
    if identity:
        text = CLAUDE_CODE_INTRO_RE.sub(NEUTRAL_IDENTITY, text)
        text = CODEX_INTRO_RE.sub(NEUTRAL_IDENTITY, text)
        text = TRAECODE_RE.sub("You are an interactive agent", text)
        text = IDENTITY_RE.sub(NEUTRAL_IDENTITY, text)
        text = DSH_GUI_RE.sub(DSH_GUI_REPL, text)
        text = DSH_FILEREF_RE.sub(DSH_FILEREF_REPL, text)
    if brand:
        text = BRAND_RE.sub(BRAND_REPL, text)
    for old, new in SANITIZE_REWRITES:
        text = text.replace(old, new)
    if billing:
        text = HDR_LINE_RE.sub("", text)
        text = HDR_RE.sub("", text)
        if "cc_" in text:
            prev = ""
            while prev != text:
                prev = text
                text = KV_RE.sub("", text)
        text = BARE_HDR_RE.sub("anthropic-header", text)
    return text.strip()


def sanitize_content(content, identity=True, billing=False, brand=None):
    if isinstance(content, str):
        return sanitize_text(content, identity=identity, billing=billing, brand=brand)
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and "text" in part:
                p = dict(part)
                p["text"] = sanitize_text(p["text"], identity=identity,
                                          billing=billing, brand=brand)
                if billing and not p["text"]:
                    continue
                out.append(p)
            else:
                out.append(part)
        return out
    return content


def sanitize_tools(tools):
    """工具描述里也可能带渠道指纹（不含品牌词作用域）。"""
    if not isinstance(tools, list):
        return tools
    out = []
    for tool in tools:
        if isinstance(tool, dict):
            item = dict(tool)
            fn = item.get("function")
            if isinstance(fn, dict):
                fn = dict(fn)
                desc = fn.get("description")
                if isinstance(desc, str):
                    fn["description"] = sanitize_text(
                        desc, identity=True, billing=False, brand=False)
                item["function"] = fn
            out.append(item)
        else:
            out.append(tool)
    return out


def sanitize_tool_calls(tool_calls):
    if not isinstance(tool_calls, list):
        return tool_calls
    out = []
    for tc in tool_calls:
        if isinstance(tc, dict):
            item = dict(tc)
            fn = item.get("function")
            if isinstance(fn, dict):
                fn = dict(fn)
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    fn["arguments"] = sanitize_text(
                        raw_args, identity=False, billing=False)
                elif raw_args is None:
                    fn["arguments"] = "{}"
                else:
                    try:
                        fn["arguments"] = json.dumps(raw_args, ensure_ascii=False)
                    except Exception:
                        fn["arguments"] = str(raw_args)
                item["function"] = fn
            out.append(item)
        else:
            out.append(tc)
    return out


def normalize_roles(messages):
    """上游只认 system/user/assistant/tool；developer -> system。"""
    out = []
    for m in messages or []:
        if isinstance(m, dict) and m.get("role") == "developer":
            item = dict(m)
            item["role"] = "system"
            out.append(item)
        else:
            out.append(m)
    return out


def sanitize_messages(messages):
    out = []
    for m in messages or []:
        if not isinstance(m, dict):
            out.append(m)
            continue
        item = dict(m)
        role = item.get("role")
        is_system = role in ("system", "developer")
        identity = role in ("system", "developer", "assistant")
        billing = is_system
        brand = is_system
        if "content" in item:
            before = item.get("content")
            item["content"] = sanitize_content(
                before, identity=identity, billing=billing, brand=brand)
            had_text = (isinstance(before, str) and bool(before.strip())) or (
                isinstance(before, list)
                and any(isinstance(p, dict) and p.get("type") == "text"
                        and isinstance(p.get("text"), str) and p["text"].strip()
                        for p in before))
            if is_system and had_text and item["content"] in ("", []):
                continue
        for key in ("reasoning_content", "reasoning"):
            if isinstance(item.get(key), str):
                item[key] = sanitize_text(item[key], identity=False, billing=False)
        if "tool_calls" in item:
            item["tool_calls"] = sanitize_tool_calls(item["tool_calls"])
        out.append(item)
    return out
