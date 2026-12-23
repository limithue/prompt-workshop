#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提示词工坊 · 本地代理服务（零第三方依赖）

解决两个问题：
1) 页面用 file:// 直接打开时，部分浏览器会限制 fetch 跨域；由本服务托管页面可避免。
2) 在页面「试运行」里直接对接上游接口时，API Key 只能存在浏览器 localStorage；
   改成本服务持有密钥，前端只带本机代理令牌，密钥不下发到浏览器。

用法：
    设置环境变量后启动
        Windows PowerShell:
            $env:PW_API_KEY="sk-xxxx"
            python server.py
        Linux / macOS:
            PW_API_KEY="sk-xxxx" python server.py

    浏览器打开 http://127.0.0.1:8000
    第 2 步点「试运行」：接口选「本地代理」，Base URL 默认已是同源 /v1，Key 无需填写
    （页面由本服务托管时，代理令牌会自动注入页面；双击 index.html 直接打开时，
      请把启动日志里打印的令牌粘到「API Key / 代理令牌」输入框）。

    代理有令牌鉴权：没有令牌的请求一律 401，避免任意网页或局域网设备
    借用本机的上游密钥刷额度。

环境变量（也可写进项目根目录的 .env，已在 .gitignore 中；同名环境变量优先）：
    PW_API_KEY   上游真实密钥（必需，仅在服务端使用，不会返回给前端）
    PW_UPSTREAM  上游 Base URL，默认 https://api.deepseek.com/v1
    PW_MODEL     默认模型名，请求未带 model 时使用，默认 deepseek-chat
    PW_MODELS    允许调用的模型名，逗号分隔，默认只有 PW_MODEL
    PW_TOKEN     代理令牌，不设则自动生成并保存在 .pw_token
    PW_HOST      监听地址，默认 127.0.0.1（只允许本机访问）
    PW_PORT      监听端口，默认 8000
"""

from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """读取项目根目录 .env 里的 KEY=VALUE（已 gitignore），不覆盖已有环境变量。"""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v


_load_dotenv(ROOT / ".env")
UPSTREAM = os.environ.get("PW_UPSTREAM", "https://api.deepseek.com/v1").rstrip("/")
API_KEY = os.environ.get("PW_API_KEY", "").strip()
DEFAULT_MODEL = os.environ.get("PW_MODEL", "deepseek-chat").strip()
HOST = os.environ.get("PW_HOST", "127.0.0.1").strip()
PORT = int(os.environ.get("PW_PORT", "8000"))

# 代理令牌：默认随机生成并落在 .pw_token（已在 .gitignore 中），重启后沿用，
# 免得每次启动都得改前端设置。可用 PW_TOKEN 覆盖。
TOKEN_FILE = ROOT / ".pw_token"


def _load_token() -> str:
    env = os.environ.get("PW_TOKEN", "").strip()
    if env:
        return env
    try:
        saved = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if len(saved) >= 16:
            return saved
    except OSError:
        pass
    new = secrets.token_urlsafe(24)
    try:
        TOKEN_FILE.write_text(new + "\n", encoding="utf-8")
    except OSError as e:
        sys.stderr.write("[token] 无法写入 %s：%s（本次仅存于内存）\n" % (TOKEN_FILE, e))
    return new


TOKEN = _load_token()

# 双击 index.html（file://）时无法注入 meta 令牌：把令牌写到同目录 .pw_local.js（已 gitignore），
# 页面读取后即可直接用本地代理。以点开头的文件不在 HTTP 静态托管范围，不会被网页读走。
LOCAL_JS = ROOT / ".pw_local.js"


def write_local_js() -> None:
    try:
        data = "window.PW_LOCAL = " + json.dumps({
            "token": TOKEN,
            "base": "http://127.0.0.1:%d/v1" % PORT,
        }, ensure_ascii=False) + ";\n"
        LOCAL_JS.write_text(data, encoding="utf-8")
    except OSError as e:
        sys.stderr.write("[local] 无法写入 %s：%s\n" % (LOCAL_JS, e))

# 浏览器来源白名单：只认本机页面。不在名单里的 Origin 直接 403，
# 挡掉「用户访问道恶意站点时，站点偷偷打本机代理」这条链。
ALLOWED_ORIGINS = {
    "http://127.0.0.1:%d" % PORT,
    "http://localhost:%d" % PORT,
}

# 允许转发的请求字段：其余一律丢弃。上游按 token 计费，放开 max_tokens /
# 未审核的 model 等于把「一次请求花多少」的决定权交给调用方。
ALLOWED_FIELDS = {
    "model", "messages", "temperature", "top_p", "max_tokens",
    "presence_penalty", "frequency_penalty", "stop", "seed", "thinking",
}
# 单次回答的 token 上限（含思考模型的思考 tokens）：4096 会被思考过程吃满导致正文为空，放到 8192
MAX_OUT_TOKENS = 8192

# 允许调用的模型名：默认只放开 PW_MODEL，需要多模型时用 PW_MODELS 显式列出。
ALLOWED_MODELS = {
    m.strip() for m in os.environ.get("PW_MODELS", DEFAULT_MODEL).split(",") if m.strip()
}

# 日志目录：每次真实调用写一行 JSONL，作为「确实调用过」的证据
LOG_DIR = ROOT / "logs"
LOG_LOCK = threading.Lock()

# 允许被托管的静态文件扩展名，避免误把 .git / .env 之类暴露出去
ALLOWED_STATIC = {".html", ".css", ".js", ".png", ".jpg", ".svg", ".ico", ".woff2"}

# 请求体上限：本服务只转发一次对话请求，正常请求只有几 KB。
# 不设上限时，一个 Content-Length 极大的请求会被 rfile.read() 整个读进内存，
# 本机随便一个脚本就能把服务打爆（也是对局域网开放时需要防的）。
MAX_BODY = 1 << 20  # 1 MB
# 拒绝请求时最多再丢弃这么多字节，让客户端能把 413 响应读完；超出部分直接关连接。
MAX_DRAIN = 8 << 20  # 8 MB


def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _today_log() -> Path:
    return LOG_DIR / ("api-" + datetime.now().strftime("%Y%m%d") + ".jsonl")


def write_log(entry: dict) -> None:
    """把一次调用追加写入当天的 JSONL 日志文件。失败不阻断主流程。"""
    try:
        LOG_DIR.mkdir(exist_ok=True)
        entry = dict(entry)
        entry["ts"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = json.dumps(entry, ensure_ascii=False)
        with LOG_LOCK:
            with open(_today_log(), "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError as e:
        sys.stderr.write("[log] 写入失败：%s\n" % e)


def read_logs(limit: int = 50) -> list:
    """读取最近 limit 条日志（最新的在前）。跨多天文件合并。"""
    if not LOG_DIR.is_dir():
        return []
    rows = []
    for fp in sorted(LOG_DIR.glob("api-*.jsonl"), reverse=True):
        try:
            with open(fp, encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            for ln in reversed(lines):  # 文件内也是最新在前
                rows.append(json.loads(ln))
        except (OSError, json.JSONDecodeError):
            continue
    return rows[:limit]


class Handler(BaseHTTPRequestHandler):
    server_version = "PromptWorkshop/1.1"
    protocol_version = "HTTP/1.1"

    # ---------- 工具方法 ----------

    def _send(self, status: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 允许的来源带上 ACAO：file:// 页面（Origin: null）与分端口部署时浏览器
        # 才读得到响应体；跨站来源不带，保持同源策略拦截。
        origin = (self.headers.get("Origin") or "").strip()
        if origin and self._origin_ok():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj) -> None:
        self._send(status, _json_bytes(obj))

    def _query(self) -> dict:
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in q.items()}

    def _drain_for_reject(self) -> None:
        """拒绝请求后把已声明的 body 丢掉再关连接。

        直接掐断时客户端还在写 body，只能看到「连接重置」而读不到 401/403 的原因；
        body 超过 MAX_DRAIN 就不再等，直接断开。
        """
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if 0 < length <= MAX_DRAIN:
            self._discard_body(length)

    def _discard_body(self, n: int) -> None:
        """分块丢弃至多 n 字节请求体，内存占用与 body 大小无关。"""
        remaining = n
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    # ---------- 鉴权与来源校验 ----------

    def _request_token(self) -> str:
        """令牌可放 Authorization: Bearer xxx，也可放 X-PW-Token。"""
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (self.headers.get("X-PW-Token") or auth).strip()

    def _authorized(self) -> bool:
        given = self._request_token()
        if not given:
            return False
        # 用字节比较，避免调用方塞非 ASCII 字符串时 compare_digest 抛 TypeError
        return hmac.compare_digest(given.encode("utf-8"), TOKEN.encode("utf-8"))

    def _host_ok(self) -> bool:
        """校验 Host，防 DNS rebinding 把外部域名指到本机回环地址。"""
        # 用户显式监听非回环地址时，Host 校验让位给令牌，否则局域网访问会被误拒
        if HOST not in ("127.0.0.1", "localhost"):
            return True
        raw = (self.headers.get("Host") or "").strip().lower()
        if not raw:
            return False
        try:
            host = urlsplit("//" + raw).hostname
        except ValueError:
            return False
        return host in ("127.0.0.1", "localhost", "::1")

    def _origin_ok(self) -> bool:
        """只拒明显来自其他站点的 Origin；无 Origin / null 的交给令牌把关。"""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin or origin == "null":
            return True
        if origin in ALLOWED_ORIGINS:
            return True
        # 同源即放行：PW_HOST 绑定局域网地址时，页面来源是 LAN IP:PORT，
        # 不在上面的回环白名单里，按 Origin 与 Host 一致放行。
        try:
            o = urlsplit(origin)
        except ValueError:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        return o.scheme in ("http", "https") and bool(host) and o.netloc.lower() == host

    def _guard(self) -> bool:
        """请求准入：Host → Origin → 令牌。不通过时先丢弃 body 再回好响应。"""
        if not self._host_ok():
            self._drain_for_reject()
            self._send_json(403, {"error": {"message": "Host 不被允许（仅限本机访问）"}})
            return False
        if not self._origin_ok():
            self._drain_for_reject()
            self._send_json(403, {"error": {"message": "Origin 不在白名单内，已拒绝跨站调用"}})
            return False
        if not self._authorized():
            self._drain_for_reject()
            self._send_json(401, {"error": {"message": "缺少或错误的本机代理令牌",
                                            "code": "LOCAL_TOKEN"}})
            return False
        return True

    def log_message(self, fmt: str, *args) -> None:  # 覆盖默认日志，去掉时间戳噪音
        sys.stderr.write("[server] %s - %s\n" % (self.address_string(), fmt % args))

    # ---------- GET ----------

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/healthz":
            self._send_json(200, {
                "ok": True,
                "upstream": UPSTREAM,
                "model": DEFAULT_MODEL,
                "models": sorted(ALLOWED_MODELS),
                "key_configured": bool(API_KEY),
            })
            return

        if path == "/v1/models":
            # 只返回白名单模型，供页面「对照测试」每栏选模型；仍需代理令牌
            if not self._authorized():
                self._send_json(401, {"error": {"message": "缺少或错误的本机代理令牌",
                                                "code": "LOCAL_TOKEN"}})
                return
            self._send_json(200, {
                "object": "list",
                "data": [{"id": m, "object": "model", "owned_by": "local-proxy"}
                         for m in sorted(ALLOWED_MODELS)],
            })
            return

        if path == "/api/logs":
            if not self._authorized():
                self._send_json(401, {"error": {"message": "需要本机代理令牌",
                                                "code": "LOCAL_TOKEN"}})
                return
            try:
                limit = int(self._query().get("limit", "50"))
            except ValueError:
                limit = 50
            rows = read_logs(limit)
            self._send_json(200, {"count": len(rows), "logs": rows})
            return

        if path in ("/", "/index.html"):
            self._serve_file(ROOT / "index.html")
            return

        # 其他静态资源（当前项目只有 index.html，保留扩展能力）
        # 以 . 开头的路径（.env / .pw_token / .pw_local.js 等）一律不托管，避免泄露密钥与令牌
        if any(part.startswith(".") for part in Path(path).parts):
            self._send_json(404, {"error": {"message": "not found"}})
            return
        target = (ROOT / path.lstrip("/")).resolve()
        if ROOT in target.parents and target.suffix.lower() in ALLOWED_STATIC and target.is_file():
            self._serve_file(target)
            return

        self._send_json(404, {"error": {"message": "not found"}})

    def _serve_file(self, f: Path) -> None:
        if not f.is_file():
            self._send_json(404, {"error": {"message": "file missing: %s" % f.name}})
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".ico": "image/x-icon",
        }.get(f.suffix.lower(), "application/octet-stream")
        data = f.read_bytes()
        # 托管页面时注入代理令牌：页面同源读取，跨站页面读不到（没有 CORS 放行），
        # 用户因此不用手工把令牌粘进设置里。
        if f.name == "index.html":
            # 本服务已用 meta 注入令牌，去掉只给 file:// 双击用的本地脚本引用，避免一次无谓的 404
            data = data.replace(b'  <script src=".pw_local.js"></script>\n', b"", 1)
            token_attr = html.escape(TOKEN, quote=True).encode("utf-8")
            data = data.replace(
                b"</head>",
                b'<meta name="pw-token" content="' + token_attr + b'">\n</head>',
                1,
            )
        self._send(200, data, ctype)

    # ---------- POST ----------

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "unsupported endpoint: %s" % path}})
            return

        # 准入放在读 body 之前：未授权的请求一个字节都不用读，也不碰上游。
        if not self._guard():
            return

        # 只收 JSON：text/plain 这类「简单请求」不触发预检，等于给跨站调用留后门。
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            self._drain_for_reject()
            self._send_json(415, {"error": {"message": "只接受 application/json"}})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"error": {"message": "Content-Length 不是合法整数"}})
            return

        if length < 0:
            self._send_json(400, {"error": {"message": "Content-Length 非法"}})
            return

        if length > MAX_BODY:
            # 不把整个 body 读进内存；先丢弃有限字节再回 413，让客户端能读到这条错误
            # （若直接关连接，客户端还在写 body 时就被掐断，只能看到「连接重置」）。
            # 置 close_connection：HTTP/1.1 keep-alive 下，没读完的 body 会被当成
            # 下一个请求的开头，后续请求全部错位。
            self.close_connection = True
            self._discard_body(min(length, MAX_DRAIN))
            self._send_json(413, {
                "error": {"message": "请求体过大（上限 %d KB），已拒绝" % (MAX_BODY // 1024)}
            })
            return

        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": {"message": "请求体不是合法 JSON"}})
            return

        if not isinstance(payload, dict) or "messages" not in payload:
            self._send_json(400, {"error": {"message": "缺少 messages 字段"}})
            return

        # 校验 messages 结构：必须是「至少一条、每条都是带非空 role/content 的字典」。
        # 否则脏数据会直透到 _forward 里 m.get("role") 抛 AttributeError，或把空请求发给上游浪费一次调用。
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            self._send_json(400, {"error": {"message": "messages 必须是非空数组"}})
            return
        # role 只允许上游认识的取值，content 只接受字符串：脏数据会在上游
        # 报一个更晦涩的 400，或（content 传列表/数字时）被当作合法请求转发
        # 白花一次调用，还不如在本地一步拦截、指明是第几条消息。
        ALLOWED_ROLES = {"system", "user", "assistant", "tool", "developer"}
        for i, m in enumerate(messages):
            if not isinstance(m, dict):
                self._send_json(400, {
                    "error": {"message": "第 %d 条消息不是对象" % (i + 1)}
                })
                return
            role = m.get("role")
            content = m.get("content")
            if role not in ALLOWED_ROLES:
                self._send_json(400, {
                    "error": {"message": "第 %d 条消息 role 非法：%r" % (i + 1, role)}
                })
                return
            if not isinstance(content, str) or not content:
                self._send_json(400, {
                    "error": {"message": "第 %d 条消息 content 必须是非空字符串" % (i + 1)}
                })
                return

        # 只保留白名单字段：调用方塞进来的 max_tokens、stream、未审核模型一律丢弃，
        # 「一次请求花多少」的决定权留在服务端，而不是交给任意调用方。
        payload = {k: v for k, v in payload.items() if k in ALLOWED_FIELDS}
        payload["stream"] = False  # 本服务按整包读上游响应，不支持流式

        model = payload.get("model") or DEFAULT_MODEL
        if model not in ALLOWED_MODELS:
            self._send_json(400, {
                "error": {"message": "模型 %r 不在允许列表（%s），可用 PW_MODELS 扩充"
                                     % (model, ", ".join(sorted(ALLOWED_MODELS)))}
            })
            return
        payload["model"] = model

        try:
            temp = float(payload.get("temperature", 0.7))
        except (TypeError, ValueError):
            temp = 0.7
        payload["temperature"] = min(2.0, max(0.0, temp))

        if "max_tokens" in payload:
            try:
                cap = int(payload["max_tokens"])
            except (TypeError, ValueError):
                cap = MAX_OUT_TOKENS
            payload["max_tokens"] = max(1, min(cap, MAX_OUT_TOKENS))

        # DeepSeek 思考开关只接受 {"type": "enabled"|"disabled"}；上游不是 DeepSeek 时直接丢弃，避免未知字段报 400
        if "thinking" in payload:
            th = payload.get("thinking")
            if "deepseek" in UPSTREAM.lower() and isinstance(th, dict) and th.get("type") in ("enabled", "disabled") \
                    and set(th.keys()) <= {"type"}:
                payload["thinking"] = {"type": th["type"]}
            else:
                payload.pop("thinking", None)

        if not API_KEY:
            self._send_json(400, {
                "error": {
                    "message": "服务端未配置 PW_API_KEY，无法转发真实请求。"
                               "请在启动前设置环境变量，或改用页面「试运行」里的其他接口。"
                }
            })
            return

        self._forward(payload)

    def _forward(self, payload: dict) -> None:
        url = UPSTREAM + "/chat/completions"
        started = time.time()
        model = payload.get("model", DEFAULT_MODEL)
        # 取最后一条 user 消息的前 60 字做摘要，便于日志里辨认是哪次调用
        excerpt = ""
        for m in reversed(payload.get("messages", [])):
            if m.get("role") == "user":
                excerpt = str(m.get("content", ""))[:60]
                break

        req = urllib.request.Request(
            url,
            data=_json_bytes(payload),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + API_KEY,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = resp.read()
                latency = round((time.time() - started) * 1000)
                usage = {}
                resp_model = model
                try:
                    parsed = json.loads(body)
                    usage = parsed.get("usage", {}) or {}
                    resp_model = parsed.get("model", model)
                except json.JSONDecodeError:
                    pass
                write_log({
                    "model": resp_model, "model_requested": model,
                    "status": resp.status, "ok": True,
                    "latency_ms": latency, "excerpt": excerpt,
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "total_tokens": usage.get("total_tokens"),
                })
                self._send(resp.status, body)
        except urllib.error.HTTPError as e:
            detail = e.read()[:600].decode("utf-8", "replace")
            # 有的网关会在错误体里回显请求附带的密钥，落盘前先抹掉
            if API_KEY and API_KEY in detail:
                detail = detail.replace(API_KEY, "sk-***")
            write_log({
                "model": model, "status": e.code, "ok": False,
                "latency_ms": round((time.time() - started) * 1000),
                "excerpt": excerpt, "error": detail[:200],
            })
            # 上游错误体只落日志，不回给调用方：不少网关会在错误里回显
            # Authorization（如「your api key: sk-xxx」）或内网地址，
            # 而这个接口的调用方未必就是本机用户。
            self._send_json(e.code, {
                "error": {
                    "message": "上游返回 HTTP %d，详细原因见服务端日志" % e.code,
                    "code": "UPSTREAM_ERROR",
                }
            })
        except urllib.error.URLError as e:
            # 超时有时会被 urllib 包成 URLError(reason=socket.timeout)，
            # 这种情况按 504 报，别混进「连不上上游」的 502 里。
            timed_out = isinstance(e.reason, (socket.timeout, TimeoutError))
            write_log({
                "model": model, "status": 504 if timed_out else 502, "ok": False,
                "latency_ms": round((time.time() - started) * 1000),
                "excerpt": excerpt,
                "error": "timeout 120s" if timed_out else str(e.reason),
            })
            if timed_out:
                self._send_json(504, {"error": {"message": "上游响应超时（120s）"}})
            else:
                self._send_json(502, {
                    "error": {"message": "无法连接上游 %s：%s" % (url, e.reason)}
                })
        except (TimeoutError, socket.timeout):
            # Python 3.10 起 socket.timeout 是 TimeoutError 的别名，3.8/3.9 则是
            # OSError 的子类、与 TimeoutError 互不继承。只写 TimeoutError 时，
            # 在 3.8/3.9 上超时会漏到外层，连接被直接掐断、前端只看到「请求超时」。
            write_log({
                "model": model, "status": 504, "ok": False,
                "latency_ms": round((time.time() - started) * 1000),
                "excerpt": excerpt, "error": "timeout 120s",
            })
            self._send_json(504, {"error": {"message": "上游响应超时（120s）"}})

    def do_OPTIONS(self) -> None:  # 便于以后把页面与后端分端口部署
        # 只对白名单/同源来源放行预检，不再回 Access-Control-Allow-Origin: *。
        # Origin 为 null 的是本地 file:// 页面，实际访问还要令牌，故一并放行。
        if not self._host_ok() or not self._origin_ok():
            self._send_json(403, {"error": {"message": "来源不在白名单内"}})
            return
        origin = (self.headers.get("Origin") or "").strip()
        self.send_response(204)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-PW-Token")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()


def main() -> None:
    if not (ROOT / "index.html").is_file():
        sys.exit("找不到 index.html，请把 server.py 放在项目根目录后运行")

    print("提示词工坊本地服务")
    print("  页面地址 : http://%s:%d" % (HOST, PORT))
    print("  上游接口 : %s" % UPSTREAM)
    print("  默认模型 : %s" % DEFAULT_MODEL)
    print("  密钥状态 : %s" % ("已配置" if API_KEY else "未配置（页面仍可离线使用，代理无法转发）"))
    print("  代理令牌 : %s" % TOKEN)
    print("             （由本服务托管的页面会自动带上，无需手工填写；")
    print("               双击 index.html 打开时把它填进「试运行」的 API Key 输入框）")
    if HOST not in ("127.0.0.1", "localhost"):
        print("  注意：当前监听 %s，局域网内其他设备可访问本服务（仍需令牌）" % HOST)

    write_local_js()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
