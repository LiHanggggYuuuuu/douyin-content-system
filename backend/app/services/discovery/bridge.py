"""采集传输层：页内取数桥接（方案 A 桌面桥接模式的落点）。

为什么要有这一层
----------------
真实来源的取数**必须在页面上下文里发起**（cookie + 同源 + UA/指纹共同构成
门禁，V3 的 Q1 实验已证明去掉 uifid 仍得 200）。因此"取数"不是一次普通
HTTP 请求，而是"在已登录的浏览器页面里 eval 一段 fetch，再读回结果"。

把这件事抽象成 :class:`PageBridge` 的目的，是让**同一份 provider 代码**既能
接真实浏览器（:class:`AgentBrowserBridge`），也能接夹具
（:class:`FixtureBridge`）—— 后者让规则层可以离线、可重复地被测试，
前者才是 T10 要求的"真实样本"来源。

⚠️ 夹具只证明内部处理正确，不证明来源可用（P3 关卡原文）。因此
:class:`BridgeRecord` 带 ``is_fixture`` 标记，能力矩阵与"自动发现可用"的
判定会据此拒绝把夹具样本当成真实验证。

实测得到的四条硬约束（写进代码而不是文档）
------------------------------------------
1. **必须有头模式**：无头 Chrome 进 douyin.com 会落在验证码中间页。
2. **上下文不跨 CLI 进程**：所有探针必须在**同一次 batch** 里跑完。
3. **子进程输出不能走管道**：后台 daemon 会继承 stdout 管道并长期持有，
   调用方永远等不到 EOF ⇒ 表现为静默卡死。因此一律**重定向到文件**再读。
4. **eval 的返回值嵌在 ``result.result``**：直接取 ``result`` 会拿到包装层。

第五条（2026-10-01 修复，来自业主原话「我一开始登录，浏览器就被关掉」）
--------------------------------------------------------------------
5. **导航必须由上下文驱动，不能焊进取数批次。** 旧实现的每个批次都是
   ``[open] + [导航回首页] + [fetch...]``，于是**每一次重试都会把用户正在
   验证的页面夺走** —— 用户看到的是"浏览器反复重启"，实际是同一棵 Chrome
   进程树里页面被反复抢走。现在：

   * :meth:`AgentBrowserBridge.prepare_session` 先**只读**上下文
     （:func:`classify_host` / :func:`navigation_plan`）；
   * 只有**空白页**才允许一次性初始化导航；
   * 登录/验证页与未知页一律 ``state=blocked`` 返回，**请求数为 0**；
   * 取数批次里**没有导航命令**；
   * ``location.href`` 的写入点全工程只剩 :meth:`initialize_context` 一处。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Iterable,
    Mapping,
    Protocol,
    Sequence,
    runtime_checkable,
)
from urllib.parse import urlparse

from .contracts import DiscoveryCapability, DiscoveryStatus


def urlparse_host(url: str | None) -> str | None:
    """只取主机名 —— CDN / 带签名的 URL 可能含敏感查询串，不入证据。"""
    if not url:
        return None
    try:
        return urlparse(url).netloc or None
    except ValueError:
        return None

# ------------------------------------------------------------------ 探针与记录

STATE_PENDING = "pending"
STATE_DONE = "done"
STATE_ERROR = "error"
#: **守卫拦下**（页面不在业务主机上，批次根本没有发出去）。
#: 与 ``error`` 的区别是根本性的：``error`` 是"请求失败"，``blocked`` 是
#: "我们**故意没发**请求"。把两者混在一起，会让人去排查网络，而真相是
#: "当时的页面是登录/验证页，按设计就不该发" —— 见 :func:`navigation_plan`。
STATE_BLOCKED = "blocked"

#: 页内 fetch 的返回值位置（V3 实测：热搜/搜索在 ``data``，作者增量在顶层
#: ``aweme_list``，视频详情在顶层 ``aweme_detail``）。只看一处会把成功误判成空。
PAYLOAD_LOCATIONS: tuple[str, ...] = ("data", "aweme_list", "aweme_detail")

#: 页内 fetch 的**等待上限**（毫秒）。
#:
#: ⚠️ 为什么必须有界（2026-10-02 受控检查实测）：两个探针在整个读取窗口
#: （9 次读取 ≈ 22.5s）内始终是 ``pending`` —— 请求既没返回、也没抛错。于是
#: 下"网络不可用"结论时，诊断里的 ``origin_host`` / ``error_name`` **全是 null**
#: （根本没有结果记录可读）⇒ 那句话**无法证伪**：分不清"请求压根没发出去"、
#: "发出去了被挂住"、"跑完了但我们读不到结果"。三种根因的排查方向完全不同。
#: 有界超时把它变成一个**命名的事实**：``AbortError`` + 实际等待毫秒数。
#:
#: 默认 20s（小于读取窗口，保证最后那次读取能看到超时结果）。可用
#: ``DCC_PROBE_TIMEOUT_MS`` 覆盖 —— 离线验收要用小值把这条分支真的走到
#: （见 ``p3_7`` B17），不然它就是一个测不到的常量。
PROBE_TIMEOUT_DEFAULT_MS = 20000


def probe_timeout_ms() -> int:
    """页内 fetch 的等待上限（毫秒）。缺省/非法/非正一律回默认值。"""
    raw = os.environ.get("DCC_PROBE_TIMEOUT_MS")
    if raw is None:
        return PROBE_TIMEOUT_DEFAULT_MS
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return PROBE_TIMEOUT_DEFAULT_MS
    return val if val > 0 else PROBE_TIMEOUT_DEFAULT_MS

#: 端点常量（V3 实测可用）
DOUYIN_ENDPOINTS: dict[str, str] = {
    "health": "/aweme/v1/web/hot/search/list/",
    "search": "/aweme/v1/web/general/search/single/",
    "list_author": "/aweme/v1/web/aweme/post/",
    "fetch_detail": "/aweme/v1/web/aweme/detail/",
}

DOUYIN_BASE_PARAMS: dict[str, str] = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
}


@dataclass
class ProbeSpec:
    """一次取数请求。

    ``mode`` 决定取数方式：

    - ``"json"``（默认）：``fetch(path + '?' + query)``，把响应当 JSON 信封解析。
    - ``"range"``：``fetch(path)`` 并带 ``Range`` 头，``path`` 是**绝对地址**。
      用于媒体能力 —— 只有真的去取一次，才能把"不支持"从**断言**变成**实测**。
    """

    probe_id: str
    path: str
    params: Mapping[str, Any]
    capability: DiscoveryCapability | str
    send_uifid: bool = False
    label: str = ""
    mode: str = "json"

    def as_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "path": self.path if self.mode == "json" else "(绝对地址，不入证据)",
            "param_keys": sorted(self.params),
            "capability": self.capability.value
            if isinstance(self.capability, DiscoveryCapability)
            else str(self.capability),
            "send_uifid": self.send_uifid,
            "label": self.label,
            "mode": self.mode,
        }


@dataclass
class BridgeRecord:
    """一次取数的**传输层事实**（不含平台语义）。

    "传输层事实"与"平台语义"分开是刻意的：状态分类（``classify_record``）
    只依赖这里的事实，因此换一个平台的适配器仍能复用同一套判定。
    """

    probe_id: str
    state: str = STATE_PENDING
    http_status: int | None = None
    content_type: str | None = None
    body_len: int | None = None
    body_kind: str | None = None  # JSON / NON_JSON
    json_status_code: int | None = None
    json_login_tip: bool = False
    payload: Any = None
    payload_which: str | None = None
    payload_nonempty: bool = False
    elapsed_ms: int | None = None
    error: str | None = None
    #: 异常的 ``name``（如 ``TypeError``）。跨域被拦时浏览器抛的是 TypeError，
    #: 只有 message 无法与"网络抖动"区分，所以要单独留 name。
    error_name: str | None = None
    #: 是否来自夹具（决定它能否充当 T10 要求的"真实样本"）
    is_fixture: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def finished(self) -> bool:
        return self.state != STATE_PENDING

    def looks_like_cors_block(self) -> bool:
        """是否像被跨域策略拦住。

        浏览器不暴露原因，只能靠**特征**判断：读取被拦时抛 ``TypeError``，
        且响应侧没有任何可用的 HTTP 状态。这里把判据写下来，是为了让
        "媒体不支持"有具体依据，而不是一句无从证伪的结论。
        """
        if self.finished and self.http_status is not None:
            return False
        if (self.error_name or "") == "TypeError":
            return True
        blob = (self.error or "").lower()
        return "failed to fetch" in blob or "cross" in blob or "opaque" in blob

    def as_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "state": self.state,
            "http_status": self.http_status,
            "content_type": self.content_type,
            "body_len": self.body_len,
            "body_kind": self.body_kind,
            "json_status_code": self.json_status_code,
            "payload_which": self.payload_which,
            "payload_nonempty": self.payload_nonempty,
            "elapsed_ms": self.elapsed_ms,
            "error": self.error,
            "error_name": self.error_name,
            "looks_like_cors_block": self.looks_like_cors_block(),
            "is_fixture": self.is_fixture,
        }


def first_payload(envelope: Mapping[str, Any]) -> tuple[Any, str | None]:
    """从响应信封里取出载荷与它的位置。

    顺序固定为 ``PAYLOAD_LOCATIONS``；都没有时返回 ``(None, None)``，
    由调用方判成"空"而不是"有数据"。
    """
    for where in PAYLOAD_LOCATIONS:
        if where in envelope and envelope[where] is not None:
            return envelope[where], where
    return None, None


def payload_is_nonempty(payload: Any) -> bool:
    """载荷是否"非空"。

    列表看长度，字典看是否**递归**含值 —— 抖音偶尔返回
    ``{"aweme_list": [], "has_more": 1}`` 这种信封，只看顶层键会误判成有数据。
    """
    if payload is None:
        return False
    if isinstance(payload, (list, tuple)):
        return len(payload) > 0
    if isinstance(payload, Mapping):
        return any(payload_is_nonempty(v) for v in payload.values())
    return True


def classify_record(rec: BridgeRecord | None) -> DiscoveryStatus:
    """由传输层事实给出契约状态。

    这是**唯一的**状态判定入口：V3 的实测分类逻辑在这里固化，避免出现
    "探针脚本判 OK、适配器判 UNKNOWN_EMPTY"这种两套口径。
    """
    if rec is None:
        return DiscoveryStatus.NETWORK_ERROR
    if not rec.finished:
        return DiscoveryStatus.NETWORK_ERROR
    if rec.state == STATE_ERROR:
        return DiscoveryStatus.NETWORK_ERROR
    if rec.state == STATE_BLOCKED:
        # 守卫拦下：请求**根本没发出去**（见 navigation_plan）。
        # 对外统一映射到 AUTH_REQUIRED —— 它属于 CHANNEL_HALT_STATUSES，
        # 契约上就是"暂停该通道、等人工处理"，与"页面停在登录/验证页"一致。
        # 真实原因（wait_user 还是 context_mismatch、停在哪个主机）留在
        # ``extra.blocked_reason`` / ``extra.blocked_host``，不被这个映射抹掉。
        return DiscoveryStatus.AUTH_REQUIRED

    status = rec.http_status
    if status in (403, 429):
        return DiscoveryStatus.ACCESS_LIMITED
    if status is not None and status >= 500:
        return DiscoveryStatus.NETWORK_ERROR
    if status is not None and status != 200:
        # 媒体直连用 Range 取数，成功时是 206（部分内容），不能判成受限
        if rec.body_kind == "BINARY" and status == 206:
            return DiscoveryStatus.OK
        return DiscoveryStatus.ACCESS_LIMITED

    if rec.body_kind == "NON_JSON":
        return DiscoveryStatus.SCHEMA_CHANGED
    if rec.json_login_tip or (rec.json_status_code or 0) in (8, 2483):
        return DiscoveryStatus.AUTH_REQUIRED

    if rec.body_kind == "BINARY":
        # 只取到部分字节：能读即说明通路存在，但**不等于**拿到了完整文件
        return DiscoveryStatus.OK if rec.payload_nonempty else DiscoveryStatus.MEDIA_UNAVAILABLE

    if rec.body_kind == "JSON":
        if rec.payload_nonempty:
            return DiscoveryStatus.OK
        # 信封完整但载荷为空：**无法区分**"真无结果"与"通道受限" ⇒ 不得推断
        return DiscoveryStatus.UNKNOWN_EMPTY

    if rec.body_kind is None and rec.http_status is None:
        return DiscoveryStatus.NETWORK_ERROR
    return DiscoveryStatus.SCHEMA_CHANGED


# ------------------------------------------------------------------ 桥接协议


@runtime_checkable
class PageBridge(Protocol):
    """页内取数桥接。"""

    #: 是否夹具实现（夹具样本不能充当真实证据）
    is_fixture: bool

    def run_probes(self, specs: Sequence[ProbeSpec]) -> dict[str, BridgeRecord]:
        """**一次**跑完所有探针，返回 ``probe_id -> BridgeRecord``。

        接口刻意设计成"一批"而不是"一个"：真实桥接的上下文不跨进程，
        逐条调用既慢又会丢上下文。
        """


# ------------------------------------------------------------------ 夹具桥接


@dataclass
class FixtureBridge:
    """夹具桥接：按 ``probe_id`` 或 ``path`` 返回预置响应。

    用于离线测试规则层的**内部处理**正确性 —— 它**不能**用来证明来源可用。
    """

    responses: dict[str, Any] = field(default_factory=dict)
    default: Any = None
    is_fixture: bool = True

    def _lookup(self, spec: ProbeSpec) -> Any:
        if spec.probe_id in self.responses:
            return self.responses[spec.probe_id]
        # 同路径不同查询：允许按 (path, 关键参数) 精确匹配
        key = f"{spec.path}?{spec.params.get('keyword') or spec.params.get('aweme_id') or ''}"
        if key in self.responses:
            return self.responses[key]
        if spec.path in self.responses:
            return self.responses[spec.path]
        return self.default

    def run_probes(self, specs: Sequence[ProbeSpec]) -> dict[str, BridgeRecord]:
        out: dict[str, BridgeRecord] = {}
        for spec in specs:
            raw = self._lookup(spec)
            out[spec.probe_id] = self._to_record(spec, raw)
        return out

    def _to_record(self, spec: ProbeSpec, raw: Any) -> BridgeRecord:
        if raw is None:
            return BridgeRecord(probe_id=spec.probe_id, state=STATE_ERROR,
                                error="fixture-missing", is_fixture=True)
        if isinstance(raw, BridgeRecord):
            rec = raw
            rec.probe_id = spec.probe_id
            rec.is_fixture = True
            return rec
        if isinstance(raw, str):  # 非 JSON 正文
            return BridgeRecord(
                probe_id=spec.probe_id, state=STATE_DONE, http_status=200,
                content_type="text/html", body_len=len(raw),
                body_kind="NON_JSON", is_fixture=True,
            )
        # 字典：可能是信封，也可能是简写 {"http_status":..., "body": {...}}
        http_status = int(raw.get("http_status", 200) or 200)
        content_type = raw.get("content_type", "application/json")
        envelope = raw.get("body", raw)
        if envelope is None or (isinstance(raw, Mapping) and "body" in raw
                                and raw["body"] is None):
            return BridgeRecord(
                probe_id=spec.probe_id, state=STATE_DONE, http_status=http_status,
                content_type=content_type, body_len=0, body_kind="JSON",
                json_status_code=int(raw.get("status_code", 0) or 0),
                payload=None, payload_which=None, payload_nonempty=False,
                is_fixture=True,
            )
        payload, which = first_payload(envelope) if isinstance(envelope, Mapping) else (envelope, "body")
        nonempty = payload_is_nonempty(payload)
        body_text = json.dumps(envelope, ensure_ascii=False)
        return BridgeRecord(
            probe_id=spec.probe_id,
            state=STATE_DONE,
            http_status=http_status,
            content_type=content_type,
            body_len=len(body_text),
            body_kind="JSON",
            json_status_code=int(
                (envelope.get("status_code") if isinstance(envelope, Mapping) else 0) or 0
            ),
            json_login_tip=bool(
                isinstance(envelope, Mapping) and envelope.get("login_tip")
            ),
            payload=payload,
            payload_which=which,
            payload_nonempty=nonempty,
            elapsed_ms=int(raw.get("elapsed_ms", 120) or 120),
            is_fixture=True,
        )


# ------------------------------------------------------------------ 真实桥接

#: 页内标记容器名
_PAGE_STORE = "__dcc"

#: 探针的**旁挂元信息**容器：``{probe_id: {started_at, timeout_ms, fetch_called,
#: states:[...]}}``。
#:
#: ⚠️ 为什么不能只靠 ``__dcc``（2026-10-02 实测教训）：结果记录是**读一次即清**
#: 的（补读轮会反复重读重序列化，见 :func:`_read_js`）。于是"这条探针到底发生过
#: 什么"在多次读取之后就**无处可查**了 —— 一次读取把 ``pending`` 记档清掉，若
#: 之后再没读到，证据里就只剩一句"没有结果"。而"没有结果"同时对应三种根因。
#: 这个容器**只写不删**：留下一条粗粒度时间线（何时发起、fetch 有没有真的调用、
#: 何时落定/被中止）。
_PAGE_META = "__dcc_meta"

_UIFID_JS = """
function __dccUifid(){
  var m = document.cookie.match(/(?:^|; )UIFID=([^;]+)/);
  if (!m) m = document.cookie.match(/(?:^|; )UIFID_TEMP=([^;]+)/);
  if (m) return decodeURIComponent(m[1]);
  try {
    var keys = Object.keys(localStorage);
    for (var i = 0; i < keys.length; i++) {
      if (/uifid/i.test(keys[i])) return localStorage.getItem(keys[i]) || '';
    }
  } catch (e) {}
  return '';
}
"""


def _probe_start_js(spec: ProbeSpec, *, send_uifid: bool) -> str:
    """页内发起 fetch，把传输层事实挂到 ``window.__dcc[probe_id]``。

    ⚠️ 2026-10-02 三处加固（都为了"失败必须可证伪"）：

    1. **有界等待**：fetch 带 ``AbortController.signal``，到点未返回就自己中止，
       把无界的 ``pending`` 变成命名的 ``AbortError``（含实际等待毫秒数）。
    2. **旁挂时间线**：另写一份只增不删的 ``__dcc_meta``（见 :data:`_PAGE_META`），
       记 ``started_at`` / ``timeout_ms`` / ``fetch_called`` / 状态迁移，
       因为结果记录是"读一次即清"的。
    3. ``fetch_called`` 在**调用 fetch 之前**置位：它把"根本没发请求"与
       "发了没回来"分开 —— 这是最要紧的一条，两者排查方向完全相反。
    """
    payload_spec = json.dumps(
        {"path": spec.path, "params": dict(spec.params)}, ensure_ascii=False
    )
    locations = json.dumps(list(PAYLOAD_LOCATIONS))
    timeout_ms = probe_timeout_ms()
    pid_lit = json.dumps(spec.probe_id)
    head = (
        "(function(){"
        f"if(!window.{_PAGE_STORE}) window.{_PAGE_STORE}={{}};"
        f"if(!window.{_PAGE_META}) window.{_PAGE_META}={{}};"
        "var _sa=Date.now();"
        f"window.{_PAGE_META}[{pid_lit}]="
        f"{{started_at:_sa,timeout_ms:{timeout_ms},fetch_called:false,states:[]}};"
        "function _mark(x){"
        f"var m=window.{_PAGE_META}[{pid_lit}];"
        "if(m&&m.states){m.states.push(x+'@'+(Date.now()-_sa));}}"
        "function _called(){"
        f"var m=window.{_PAGE_META}[{pid_lit}];if(m)m.fetch_called=true;"
        f"var r=window.{_PAGE_STORE}[{pid_lit}];if(r)r.fetch_called=true;}}"
        "_mark('started');"
        f"window.{_PAGE_STORE}[{pid_lit}]="
        f"{{state:'{STATE_PENDING}',started_at:_sa,timeout_ms:{timeout_ms},"
        "fetch_called:false};"
        + _UIFID_JS
        + f"var spec={payload_spec};var locs={locations};"
        f"var _ms={timeout_ms};"
        "var _ac=(typeof AbortController!=='undefined')?new AbortController():null;"
        "var _tid=setTimeout(function(){try{_ac.abort();}catch(e){}}, _ms);"
        "function _clear(){try{clearTimeout(_tid);}catch(e){}}"
        "var uf=__dccUifid();"
    )
    store = pid_lit

    if spec.mode == "range":
        # 媒体直连：只取 64KB 探活，**不落盘**。取不到就把真实错误原样带回来。
        return (
            head
            + "var t0=Date.now();"
            "var _oh=location.hostname||'';"  # 记下**请求实际发到了哪个 origin**
            "_called();"
            "fetch(spec.path,{credentials:'include',"
            "signal:_ac?_ac.signal:undefined,"
            "headers:{'Range':'bytes=0-65535'}})"
            ".then(function(r){return r.arrayBuffer().then(function(b){_clear();"
            "var rec={state:'done',http_status:r.status,origin_host:_oh,"
            "content_type:r.headers.get('content-type'),body_len:b.byteLength,"
            "elapsed_ms:Date.now()-t0,body_kind:'BINARY',"
            "started_at:_sa,timeout_ms:_ms,fetch_called:true,aborted:false,"
            "content_range:r.headers.get('content-range'),"
            "accept_ranges:r.headers.get('accept-ranges'),"
            "payload:null,payload_which:null,payload_nonempty:b.byteLength>0};"
            f"window.{_PAGE_STORE}[{store}]=rec;_mark('done');"
            "})}).catch(function(e){_clear();"
            "_mark(String(e&&e.name||'')==='AbortError'?'aborted':'failed');"
            f"window.{_PAGE_STORE}[{store}]="
            "{state:'error',origin_host:_oh,err_name:String(e&&e.name||''),"
            "started_at:_sa,timeout_ms:_ms,fetch_called:true,"
            "aborted:String(e&&e.name||'')==='AbortError',"
            "elapsed_ms:Date.now()-t0,"
            "err:String(e&&e.message||e).slice(0,180)};});"
            "return 'started';})()"
        )

    return (
        head
        + "var p=Object.assign({}, spec.params);"
        f"if({'true' if send_uifid else 'false'} && uf) p.uifid=uf;"
        "var qs=Object.keys(p).map(function(k){"
        "return encodeURIComponent(k)+'='+encodeURIComponent(p[k]);}).join('&');"
        "var t0=Date.now();"
        "var _oh=location.hostname||'';"  # 记下**请求实际发到了哪个 origin**
        "_called();"
        "fetch(spec.path+'?'+qs,{credentials:'include',"
        "signal:_ac?_ac.signal:undefined,"
        "headers:{'accept':'application/json, text/plain, */*'}})"
        ".then(function(r){return r.text().then(function(t){_clear();"
        "var rec={state:'done',http_status:r.status,origin_host:_oh,"
        "content_type:r.headers.get('content-type'),body_len:t.length,"
        "elapsed_ms:Date.now()-t0,uifid_sent:!!("
        f"{'true' if send_uifid else 'false'}&&uf),uifid_len:uf.length,"
        "started_at:_sa,timeout_ms:_ms,fetch_called:true,aborted:false,"
        "json_login_tip:false,payload_nonempty:false,payload:null};"
        "try{"
        "var j=JSON.parse(t);rec.body_kind='JSON';"
        "rec.json_status_code=j.status_code;"
        "if(j.login_tip||j.data&&j.data.login_tip) rec.json_login_tip=true;"
        "for(var i=0;i<locs.length;i++){"
        "  var v=j[locs[i]];"
        "  if(v!==undefined&&v!==null){rec.payload=v;rec.payload_which=locs[i];break;}"
        "}"
        "rec.payload_nonempty=!!(rec.payload&&("
        "  (Array.isArray(rec.payload)&&rec.payload.length>0)||"
        "  (typeof rec.payload==='object'&&Object.keys(rec.payload).length>0)));"
        "}catch(e){rec.body_kind='NON_JSON';rec.json_error=String(e).slice(0,120);}"
        f"window.{_PAGE_STORE}[{store}]=rec;_mark('done');"
        "})}).catch(function(e){_clear();"
        "_mark(String(e&&e.name||'')==='AbortError'?'aborted':'failed');"
        f"window.{_PAGE_STORE}[{store}]="
        "{state:'error',origin_host:_oh,err_name:String(e&&e.name||''),"
        "started_at:_sa,timeout_ms:_ms,fetch_called:true,"
        "aborted:String(e&&e.name||'')==='AbortError',"
        "elapsed_ms:Date.now()-t0,"
        "err:String(e&&e.message||e).slice(0,180)};});"
        "return 'started';})()"
    )


#: **真正承载业务接口**的主机白名单。必须**显式列举**，不得用
#: ``'douyin.com' in host`` 这种子串判定。
#:
#: ⚠️ 实测事故（2026-10-01，P3 复核轮）：风控把页面甩到验证域
#: ``lf-zt.douyin.com`` 之后，旧的子串守卫认为"只要含 douyin.com 就算已在本站"
#: ⇒ **不再导航**；而页内取数用的是**相对路径**（``/aweme/v1/web/…``，见
#: :data:`DOUYIN_ENDPOINTS`），会解析到验证域上并返回非 200；
#: :func:`classify_record` 把 **403/429 与一切非 200 都判为 ``ACCESS_LIMITED``**
#: ⇒ 于是"一次受限"被放大成**永久受限**：窗口再也回不到 ``www.douyin.com``，
#: 而对外表现与"风控未解除"完全一样，极易误判成来源不可用。
#:
#: 注意：本轮最终归因应区分"首次 403 由风控触发"与"此后持续失败由本缺陷维持"。
BUSINESS_HOSTS: frozenset[str] = frozenset({"www.douyin.com", "douyin.com"})

#: **需要人工介入**的抖音域（登录页 / 风控验证中间页）。只用于**识别**，
#: 不用于信任 —— 命中它的唯一后果是"什么都不做，等用户"。
#:
#: 2026-10-01 实况：风控把窗口甩到 ``lf-zt.douyin.com``；业主在 `login.douyin.com`
#: 完成过登录。把这类域当作"要拉走的错误页"，正是"用户一登录就被自动化拉走"
#: 这个循环的一半成因。
USER_WAIT_HOSTS: frozenset[str] = frozenset({
    "lf-zt.douyin.com",        # 风控验证域（实测）
    "login.douyin.com",
    "sso.douyin.com",
    "passport.douyin.com",
})

#: 页面上下文分类（三者互斥，覆盖所有情况）
CONTEXT_BUSINESS = "business"        # 业务站（可以取数）
CONTEXT_USER_WAIT = "user-wait"      # 登录/验证页（等人，绝不动作）
CONTEXT_BLANK = "blank"              # 空白页（只允许一次性初始化）
CONTEXT_UNKNOWN = "unknown"          # 其他（绝不动作）

#: 真空白页。刻意**不含** ``localhost`` 之类：那是"另一个站点"，不是"还没加载"，
#: 把它当空白页会在一个无关站点上发起业务请求。
_BLANK_HOSTS: frozenset[str] = frozenset({"", "about:blank"})


def classify_host(
    hostname: str | None,
    *,
    business_hosts: frozenset[str] | None = None,
    user_wait_hosts: frozenset[str] | None = None,
) -> str:
    """把主机名归到四个上下文桶之一。

    ⚠️ 方向性：**除业务主机以外的一切都归入"不要动"**。
    宁可少取一次数，也不要在用户的验证页上做任何动作 —— 那会让循环继续。

    为什么用 ``.douyin.com`` 后缀兜底而不是逐个列举验证域：验证域是风控临时
    分配的（实测见过 ``lf-zt.douyin.com``），列举永远追不上；但**只要不是业务
    主机，我们的动作就是"什么都不做"**，所以兜底方向是安全的。
    反过来必须显式列举的恰恰是 :data:`BUSINESS_HOSTS`（可信任名单）。

    ``business_hosts`` / ``user_wait_hosts`` 是**测试依赖注入**口：离线验收要用
    ``*.test`` 这类模拟主机跑同一套规则，而不是去改生产枚举（那会把验收变成
    "改到测试通过"）。生产路径不传，行为与本轮修复前一致。
    """
    business = BUSINESS_HOSTS if business_hosts is None else business_hosts
    wait = USER_WAIT_HOSTS if user_wait_hosts is None else user_wait_hosts
    h = (hostname or "").strip().lower()
    if h in business:
        return CONTEXT_BUSINESS
    if not h or h in _BLANK_HOSTS:
        return CONTEXT_BLANK
    if h in wait or h.endswith(".douyin.com"):
        return CONTEXT_USER_WAIT
    return CONTEXT_UNKNOWN


def navigation_plan(
    context: Mapping[str, Any] | None, *, start_url: str,
    business_hosts: frozenset[str] | None = None,
    user_wait_hosts: frozenset[str] | None = None,
) -> dict[str, Any]:
    """由**上下文**决定这次能不能导航、能不能取数（纯函数，可离线断言）。

    这是本次修复的核心：把"页面准备"从"业务取数"里拆出来。旧实现把
    「导航回首页」无条件拼进每一个取数批次，于是**每一次重试都会把用户正在
    验证的页面拉走** —— 用户看到的现象就是"我一开始登录，浏览器就自己跳走/重启"。

    返回 ``{action, context, host, reason, ...}``，``action`` 取值：

    * ``proceed``          —— 已在业务主机，可以取数；
    * ``navigate``         —— 空白页，允许**一次性**初始化到 ``start_url``；
    * ``wait_user``        —— 登录/验证页，等人；不导航、不取数；
    * ``context_mismatch`` —— 其他页面，等人；不导航、不取数。
    """
    if (context or {}).get("tab_gone"):
        # 我们那一页被关掉了（``--pin-tab`` 的 ``tab_gone``）。这**不是**空白页：
        # 空白页允许"一次性初始化"，而这里绝不能顺手去开一个新页 —— 那等于
        # 把人工刚验证好的那一页丢掉，且是**静默**的。交回诊断。
        return {"action": "context_mismatch", "context": CONTEXT_UNKNOWN,
                "host": None, "reason": "tab-gone-binding-lost"}
    kind = classify_host((context or {}).get("hostname"),
                         business_hosts=business_hosts,
                         user_wait_hosts=user_wait_hosts)
    host = (context or {}).get("hostname") or None
    if kind == CONTEXT_BUSINESS:
        return {"action": "proceed", "context": kind, "host": host,
                "reason": "already-on-business-host"}
    if kind == CONTEXT_BLANK:
        return {"action": "navigate", "context": kind, "host": host,
                "reason": "blank-tab-initialize-once", "url": start_url}
    if kind == CONTEXT_USER_WAIT:
        return {"action": "wait_user", "context": kind, "host": host,
                "reason": "page-requires-human-intervention"}
    return {"action": "context_mismatch", "context": kind, "host": host,
            "reason": "unexpected-host"}


#: 页内上下文探针的识别标记（测试与日志据它认出这条命令，不靠"第几条"）
INSPECT_MARKER = "__dcc_inspect"


def _inspect_js() -> str:
    """读取当前标签页的上下文（只读，不改页面）。

    只回主机名与就绪状态，**不回 cookie 值、不回完整 URL 的查询串**
    （证据里不许出现敏感值，这条在 :func:`summarize_records` 里也守着）。
    """
    return (
        "(function(){var d=document;var out={"
        f"marker:{json.dumps(INSPECT_MARKER)},"
        "href:(location.href||'').split('?')[0].slice(0,200),"
        "hostname:location.hostname||'',"
        "origin:location.origin||'',"
        "ready_state:d.readyState||'',"
        "title:(d.title||'').slice(0,120)"
        "};return JSON.stringify(out);})()"
    )


def _navigate_js(
    url: str, *, force: bool = False, business_hosts: frozenset[str] | None = None,
) -> str:
    """初始化导航。**默认只在空白页放行**，非业务主机一律不动。

    ⚠️ 2026-10-01 实测事故（用户原话：「我一开始登录，浏览器就被关掉/跳走」）。
    旧实现在这里做的是"只要不在业务主机上就 ``location.href = 业务站``"，
    而它被拼进了**每一个取数批次**。于是：

    1. 用户点进登录页 / 风控把页面甩到验证域；
    2. 下一次预检重试 → 批次里的这段 JS 把页面**强制拉回首页**；
    3. 用户再登录 → 再被拉走 …… 循环。

    用户看到的是"浏览器反复重启"，实际是**同一棵树里页面被反复夺走**。
    所以现在：**非业务主机默认 refuse**，只有显式 ``force=True``（由人工确认
    后的"检查一次 / 恢复"入口调用）才允许从验证页返回业务站。

    用 ``location.hostname``（不含端口）而不是 ``location.host``：后者带端口时
    匹配会落空，虽然方向安全，但会白白多刷一次页面、徒增人机验证风险。
    """
    return (
        "(function(){var h=(location.hostname||'').toLowerCase();"
        f"var ok={json.dumps(sorted(BUSINESS_HOSTS if business_hosts is None else business_hosts))};"
        "if(ok.indexOf(h)>=0)return 'already-on-business';"
        f"var blank={json.dumps(sorted(_BLANK_HOSTS))};"
        f"if(blank.indexOf(h)>=0){{location.href={json.dumps(url)};"
        "return 'navigating';}"
        f"if({json.dumps(bool(force))}){{location.href={json.dumps(url)};"
        "return 'navigating-forced';}"
        "return 'held-for-user';})()"
    )


def _read_js(probe_id: str) -> str:
    """读取探针结果，**读一次即清**。

    为什么必须清：补读轮是"轮转读取每个探针"，已完成的重探针（搜索一次可
    返回 800KB+）会被反复 ``JSON.stringify``。实测一轮 batch 的输出因此涨到
    16MB、耗时多出数分钟，而这三个回合几乎没有新信息。

    清掉之后语义仍然正确，因为：

    - 结果一旦写入就是**终态**，不需要二次读取；
    - 读到 ``pending`` 时清掉也无害 —— fetch 完成时会把整条记录**重新写回**
      同一个键，下一次读取照样拿得到。

    ⚠️ 2026-10-02 返回体加**判别器**（这是本节最要紧的一处）：旧写法读不到就
    返回 ``null``，于是「页内根本没写上记录」（探针脚本没跑/被 CSP 拦）与
    「记录存在但一直是 ``pending``」（请求发出去被挂住）在证据里**长得一模一样**
    —— 而这两者的排查方向完全相反。现在返回
    ``{dcc_read:'record'|'no-record'|'no-store', record:…}``，
    :meth:`AgentBrowserBridge._collect` 据 ``no-*`` 记 ``never_appeared``。
    """
    key = json.dumps(probe_id)
    store = _PAGE_STORE
    return (
        "(function(){"
        f"var s=window.{store};"
        "if(!s)return JSON.stringify({dcc_read:'no-store'});"
        f"if(!Object.prototype.hasOwnProperty.call(s,{key}))"
        "return JSON.stringify({dcc_read:'no-record'});"
        f"var v=s[{key}];delete s[{key}];"
        "return JSON.stringify({dcc_read:'record',record:v});})()"
    )


def _transport_js(probe_id: str, path: str) -> str:
    """最后读一次**页内传输事实**（不发任何请求，只观察）。

    为什么需要它（2026-10-02 受控检查实测）：那次两个探针的记录在整个读取窗口
    内都是 ``pending``，诊断里 ``origin_host`` / ``error_name`` 全是 ``null``，
    于是"自动发现不可用"这句话**没有可证伪的依据**。这里把只能从**页面内部**
    看到的几件事固定下来：

    - ``fetch_called``：请求到底发出去没有（与"读不到结果"是两件事）；
    - ``pending_ms``：发起至今多久；
    - ``states``：状态迁移时间线（只增不删的旁挂元信息，见 :data:`_PAGE_META`）；
    - ``online`` / ``visibility`` / ``sw``：网络与页面环境。**Service Worker 是
      重点** —— 若它接管了 ``/aweme/v1/`` 且自身卡住，fetch 就会一直不返回，
      表现得和"网络不通"一模一样；
    - ``entries``：``performance`` 里该端点已完成的资源计时（能区分"请求完成过"
      与"从未完成"）。
    """
    key = json.dumps(probe_id)
    return (
        "(function(){"
        "var out={probe_id:" + key + ",path:" + json.dumps(path) + "};"
        "var now=Date.now();"
        f"var m=window.{_PAGE_META}?window.{_PAGE_META}[{key}]:null;"
        "try{out.meta=m?{started_at:m.started_at,timeout_ms:m.timeout_ms,"
        "fetch_called:!!m.fetch_called,states:(m.states||[]).slice(0,12),"
        "pending_ms:now-(m.started_at||now)}:null;}catch(e){out.meta=null;}"
        "try{out.online=(typeof navigator!=='undefined')?navigator.onLine:null;}"
        "catch(e){out.online=null;}"
        "try{out.visibility=(document&&document.visibilityState)||null;}"
        "catch(e){out.visibility=null;}"
        "try{out.ready_state=(document&&document.readyState)||null;}"
        "catch(e){out.ready_state=null;}"
        "try{var sw=navigator.serviceWorker&&navigator.serviceWorker.controller;"
        "out.sw_controlled=!!sw;out.sw_script=sw?(sw.scriptURL||null):null;}"
        "catch(e){out.sw_controlled=null;out.sw_script=null;}"
        "try{var rs=performance.getEntriesByType('resource')||[];var hit=[];"
        "for(var i=0;i<rs.length;i++){var n=String(rs[i].name||'');"
        "if(n.indexOf(out.path)>=0){hit.push({name:n.slice(0,200),"
        "duration_ms:Math.round(rs[i].duration||0),"
        "transfer_size:(rs[i].transferSize===undefined?null:rs[i].transferSize),"
        "initiator:rs[i].initiatorType||null});}}"
        "out.entries=hit.slice(0,4);out.entries_total=hit.length;}"
        "catch(e){out.entries=[];out.entries_total=null;}"
        "return JSON.stringify(out);})()"
    )


def _cookie_header_file(dest: Path, cookies: Mapping[str, str]) -> int:
    """把凭证写进临时文件（**不进 argv**，P1 铁律）。"""
    dest.write_text("; ".join(f"{k}={v}" for k, v in cookies.items()), encoding="utf-8")
    return len(cookies)


#: 判定"固定配置目录里是否已有抖音登录态"时看的关键 cookie。
#: 只认 ``sessionid``：它是服务端签发身份的唯一依据，``sid_tt`` / ``sid_guard``
#: 单独存在都不能证明已登录（实测：两者的值可以是不同来源的）。
PROFILE_SESSION_COOKIE = "sessionid"


def profile_has_douyin_session(profile: str | os.PathLike[str] | None) -> bool | None:
    """固定配置目录里是否已经有抖音登录态。

    返回 ``True`` / ``False`` / ``None``（**读不出来** —— 典型原因是 Chrome 正持有
    Cookies 库）。``None`` 一律按"有"处理：宁可少注入一份外部凭证，也不要用旧会话
    覆盖掉浏览器里那份用户刚建立的登录。

    为什么必须能判这一件事（2026-10-01 实测事故）
    ---------------------------------------------
    ``tools/douyin-downloader/.cookies.json`` 停在 **2026-08-31**，里面那个
    ``sessionid`` 早已失效；而业主当天在固定配置目录里**成功登录过**。
    桥接层每次跑批都把 jar 注入一遍 ⇒ 把刚建立的登录态覆盖成一个月前的死会话
    ⇒ 服务端回 ``login_tip`` ⇒ 症状是"业主反复登录、脚本永远 ``AUTH_REQUIRED``"。

    取证（浏览器快照里存的是明文）：``.douyin.com`` 的 ``sessionid`` /
    ``sessionid_ss`` / ``sid_guard`` / ``uid_tt`` / ``odin_tt`` /
    ``passport_csrf_token`` 与 jar **逐字节相同**，且全部退化成**会话 cookie**；
    profile 库里的 ``sessionid`` 也从"到期 11-30 16:52"变成"会话"。
    """
    if not profile:
        return None
    db = Path(profile) / "Default" / "Network" / "Cookies"
    if not db.exists():
        return False
    tmp = Path(tempfile.mkdtemp(prefix="dcc_profile_ck_"))
    try:
        # 与源库同目录的 -journal / -wal 一起复制，否则热日志会让拷贝不可读
        for name in ("Cookies", "Cookies-journal", "Cookies-wal"):
            src = db.parent / name
            if src.exists():
                shutil.copy2(src, tmp / name)
        con = sqlite3.connect(
            "file:" + str(tmp / "Cookies").replace(os.sep, "/") + "?mode=ro", uri=True)
        try:
            row = con.execute(
                "select count(*) from cookies where name=? and host_key like ?",
                (PROFILE_SESSION_COOKIE, "%douyin%")).fetchone()
        finally:
            con.close()
        return bool(row and row[0])
    except Exception:  # noqa: BLE001  库被占用/损坏都属于"读不出来"，不当作 False
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def profile_cdp_alive(
    profile: str | os.PathLike[str] | None, *, timeout_s: float = 0.5
) -> bool | None:
    """固定配置目录里那个 Chrome 的**调试端口现在还能连上吗**。

    为什么不能只看文件在不在（2026-10-02 实测）
    -----------------------------------------
    ``<profile>/DevToolsActivePort`` 是 **Chrome 自己写的**（第一行端口、第二行
    browser id），浏览器被杀掉之后**这个文件会留在磁盘上**。于是"文件存在"这种
    判据会**稳定地把一个已死的实例判成活的** —— 而这正是本项目最贵的那个故障
    （浏览器被整棵换掉）在证据里长期隐形的成因之一。

    实测现场：旧实例（``douyin-discovery``，端口 50201）已被换掉、进程树全换、
    profile 的 ``exit_type`` 变成 ``Crashed``，而那个端口上已经是
    ``os error 10061``（积极拒绝）；同时 ``~/.agent-browser/dcc-p3.target`` 与
    profile 目录**都还在** —— 只看文件的话，一切"正常"。

    返回 ``True`` / ``False`` / ``None``。``None`` = **读不到端口文件**
    （没有 profile，或该 profile 从未被启动过）⇒ 这是"未知"，**不是"死了"**；
    把未知写成 ``False`` 会造出假警报，写成 ``True`` 会造出假安心，两种都不许。
    """
    if not profile:
        return None
    try:
        raw = (Path(profile) / "DevToolsActivePort").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines or not lines[0].isdigit():
        return None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_s)
        try:
            sock.connect(("127.0.0.1", int(lines[0])))
        except OSError:
            # 积极拒绝 / 超时 / 半开，一律按"这个实例不可用"处理
            return False
    return True


#: 「还是不是上一轮那个实例」的判据表 —— **按能否证伪分两档**。
#:
#: 为什么要分档（2026-10-03 实测的假阳性）
#: ----------------------------------------
#: 原来这四项是**平权**的：任一项变了就判 ``new-instance``。于是 ``launch_hash``
#: 单独变化就把一次**实际没换**的窗口判成了"实例被换掉了"。现场那组数：
#: ``daemon_pid`` 同为 10308、``profile_digest`` 相同、``profile_cdp_alive``
#: 同为 ``true``、``target_host`` 相同，**唯独** ``launch_hash``
#: ``1724831907064833001 → 14778159747551229877``；紧接着的**只读探针**实测页面
#: 就在 ``https://www.douyin.com/jingxuan``、``ready_state=complete`` ⇒ 假阳性。
#:
#: 根因：``launch_hash`` 是"**每次 launch 调用的指纹**"，**不是实例 ID**，两个方向
#: 都不成立（变了≠被换；没变≠没被换）—— 详见 skill
#: ``agent-browser-instance-liveness-audit`` §二。用单一字段下结论，正是那个 skill
#: 开头警告的"单字段撒谎"。
#:
#: * ``hard`` —— 能**证伪**"还是那个实例"的实测判据。任一条成立即足以定论：
#:   - ``profile_digest``：换成别的 profile 目录 ⇒ 登录态根本不是同一份；
#:   - ``daemon_pid``：守护进程换了。本模块自己的文档写着**守护进程拥有它启动的
#:     Chrome 进程树、守护进程一退出那棵树就被终止**（见 :meth:`hold`）⇒ 旧守护
#:     进程已不在 ⇒ 它那棵树也不在了。（注意这是**充分**条件：20:29 实测过
#:     ``daemon_pid`` 没变而树被换，所以它**不是必要条件**，但那不影响这里。）
#:   - ``profile_cdp_alive``：上一轮的端口现在拒连 —— 最硬的一条。
#: * ``soft`` —— 只是**变化信号**，单独出现**不足以**定论 ⇒ 结论是
#:   ``suspect-change``（要求复用前先做只读探针），**不是** ``new-instance``。
_CONTINUITY_CHECKS: tuple[tuple[str, str, str], ...] = (
    ("profile_digest", "hard", "profile 换了（登录态可能没被加载）"),
    ("daemon_pid", "hard", "守护进程换了（它拥有的那棵 Chrome 树随之终止）"),
    ("launch_hash", "soft",
     "launch_hash 变了（它只是每次 launch 调用的指纹，不是实例 ID）"),
)

#: 参与比较的字段**必须齐全**，否则上一轮那份指纹是**半截写入**。
#:
#: 为什么单列一条：半截写入**也能解析成 JSON 对象**，于是 ``prev.get(key)`` 全是
#: ``None``，逐项比下来会**凭空**凑出三条 hard 判据、把结论推到 ``new-instance``。
#: 那是假警报 —— 而假警报与漏报同样有害（会训练人忽略红色）。本方法的 docstring
#: 一直把"缺字段"归在 ``unknown`` 里，这里只是让代码对上它。
_CONTINUITY_KEYS_REQUIRED: tuple[str, ...] = (
    "daemon_pid", "launch_hash", "profile_digest", "profile_cdp_alive",
)


def _unwrap(result_entry: Any) -> Any:
    """取出 eval 的真实返回值。

    实测包装层级：``{"result": {"result": <值>}}``。只剥一层会拿到包装字典，
    再 ``json.loads`` 就抛异常（或更糟：静默返回 None 被当成"没结果"）。
    """
    if not isinstance(result_entry, Mapping):
        return result_entry
    inner = result_entry.get("result")
    if isinstance(inner, Mapping) and "result" in inner:
        return inner["result"]
    return inner


def _maybe_json(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None
    return raw


def _bare_open_commands(batch: Sequence[Sequence[str]] | None) -> list[list[str]]:
    """找出批次里**不带 URL 的** ``open`` 命令（这是禁用命令）。

    实测结论（零抖音流量的对照实验，脚本 ``p3/scripts/_b13_probe_open.sh``）：
    无参 ``open`` **不是无害的空操作**，它会让 agent-browser **重启浏览器** ——
    返回 ``launched:true, relaunchedBrowser:true``，``targetId`` 换新，页面回到
    ``about:blank``。本工程里它**永远不该出现**：出现一次就等于把业主正在验证的
    页面静默换掉一次。所以这里把它变成一条**响亮的失败**，而不是继续静默。
    """
    out: list[list[str]] = []
    for cmd in batch or []:
        try:
            name = str(cmd[0])
            rest = [a for a in list(cmd)[1:] if str(a).strip()]
        except (TypeError, IndexError):
            continue
        if name == "open" and not rest:
            out.append(list(cmd))
    return out


def _launch_evidence(entries: Sequence[Any] | None) -> dict[str, Any]:
    """从 batch 结果里抽出**浏览器是否被重启**的证据。

    为什么必须单独抽这个量：``daemon_pid`` 与 ``config_hash`` **抓不到**它 ——
    浏览器可以被整棵换掉，而守护进程 pid 与配置 hash 都不变。实测 19:16 那一轮
    ``daemon_pids_seen=[18280]``、``config_changed_midway=False``，可页面确实被
    换成了新的空白页（``targetId`` 从 ``8167…`` 换到 ``22F84B…``）。真正的信号在
    每条 batch 结果的 ``result.lifecycle.effectiveLaunch.launchHash`` 与
    ``result.lifecycle.relaunchedBrowser`` 上。
    """
    info: dict[str, Any] = {}
    for entry in entries or []:
        if not isinstance(entry, Mapping):
            continue
        res = entry.get("result")
        if not isinstance(res, Mapping):
            continue
        lc = res.get("lifecycle")
        if not isinstance(lc, Mapping):
            continue
        eff = lc.get("effectiveLaunch")
        if isinstance(eff, Mapping) and eff.get("launchHash") is not None:
            info["launch_hash"] = eff["launchHash"]
        if lc.get("relaunchedBrowser") is True:
            info["relaunched"] = True
    return info


#: 覆盖持久浏览器配置目录的环境变量名（取证脚本/多环境切换时用）。
PROFILE_ENV = "DISCOVERY_BROWSER_PROFILE"


def default_profile_dir() -> str:
    """**专用且固定**的 Chrome 配置目录（登录态落盘的地方）。

    为什么必须是固定路径
    --------------------
    agent-browser 默认给每个守护进程起一个**临时目录**里的全新 Chrome 配置，
    临时目录一没、cookie 一起没 —— 在网站看来永远是"新设备、没登录过"。
    V5 三组对照实验（``p3/scripts/v5_browser_login_persistence.py``，8/8 PASS，
    被测站点是本机自起的 HTTP 服务、零外网）实测：

    | 启动参数 | 浏览器重启后 cookie | localStorage |
    |---|---|---|
    | 默认 | **丢失**（复现业主"总让我登录"的痛点） | 丢失 |
    | ``--restore`` | 存活 | 存活 |
    | ``--profile <固定目录>`` | 存活 | 存活 |

    所以固定目录不是"优化"，是**功能前提**：路径一旦不稳定，登录态就等于没保存。

    为什么放在用户目录而不是仓库里
    ------------------------------
    这是浏览器运行态数据（可达数百 MB，且含登录凭据），不该进任何 Git 仓库，
    也不该混进"数据所有权分离"的两个工程目录。
    """
    override = os.environ.get(PROFILE_ENV)
    if override:
        return override
    return str(Path.home() / ".workbuddy" / "browser-profiles" / "douyin-discovery")


@dataclass
class AgentBrowserBridge:
    """真实桥接：``agent-browser`` 有头浏览器 + 页内 fetch。

    两条实现上的硬约束（踩过坑，见模块 docstring）：
    输出**重定向到文件**而不是管道；所有探针在**一次 batch** 内完成。
    """

    node_bin: str
    agent_browser_js: str
    session: str = "dcc-discovery"
    cookies: Mapping[str, str] = field(default_factory=dict)
    cookie_domain: str = ".douyin.com"
    start_url: str = "https://www.douyin.com/"
    settle_ms: int = 2500
    read_attempts: int = 8
    #: 主读取轮次跑完后的**补读轮数**。见 :meth:`run_probes` 的说明：
    #: 探针是串行发起的，排在前面的重请求可能在本轮读取窗口内没跑完，
    #: 补读一次能把"慢"与"坏"区分开（否则一次慢响应就被记成 NETWORK_ERROR）。
    sweep_rounds: int = 3
    #: 跑完是否关闭浏览器窗口。
    #:
    #: **默认不关**（2026-10-01 三次事故后改成这个默认值，此前是 ``False``）：
    #:
    #: 1. 真实链路里"每次开窗都可能要求人机验证"（业主实测确认），关掉窗口等于
    #:    **把人工验证的成果一起丢掉**，下一次跑批又要人在新窗口里重验；
    #: 2. agent-browser 的守护进程**拥有**它启动的 Chrome 进程树，**守护进程一
    #:    退出，那棵树就被终止**（官方文档 core:428 / 1456）。所以"关窗"不是只
    #:    影响本次脚本，它会带走业主正在这个窗口里做的登录；
    #: 3. 于是"跑完就关"这个默认值在只该跑一次的取证场景是干净的，在**真人正在
    #:    用的窗口**上却是破坏性的，而这两种场景共用同一个默认值 —— 一旦选错，
    #:    代价由人承担。
    #:
    #: 所以反过来：**要关必须显式说 ``keep_open=False``**。
    keep_open: bool = True
    #: 复用**上一次的登录态**（``--restore``：按 ``--session`` 这个稳定键
    #: 自动保存/恢复 cookies 与 localStorage）。
    #:
    #: 为什么默认开：抖音页面**每次新开窗都可能要求扫码/人机验证**（业主实测），
    #: 不复用就等于每次取证都要人重扫一次码 —— 这不是"偶发故障"，是稳定成本。
    #: 会话 id 必须是稳定的（本工程用 ``dcc-p3``），否则存/取不在同一个键上。
    restore: bool = True
    #: 已配置 ``profile`` 时，是否还**回放** ``--restore`` 快照。默认 **False**。
    #:
    #: 2026-10-01 实测事故（第二个污染源）：``--restore`` 的快照在**每次启动时、
    #: 导航之前**被回放（官方文档 core:1971）。而 ``--session dcc-p3`` 那个快照
    #: 一旦被写进了旧会话，就会在下一次启动时**覆盖掉 profile 里更新的登录态** ——
    #: 于是"profile 明明登录过，脚本每次跑还是未登录"。
    #:
    #: 两个持久化机制同时开着，**旧的那份会赢**。固定配置目录本身就持久
    #: （cookies / localStorage / IndexedDB 全在磁盘上），``--restore`` 是多余的，
    #: 且是风险点 ⇒ 有 profile 时默认不回放。无 profile（临时目录）时仍然靠它。
    restore_with_profile: bool = False
    #: 把会话**严格绑定到它自己那个标签页**（``--pin-tab``）。默认开。
    #:
    #: 2026-10-01 实测（B13 真实检查）：agent-browser 默认的标签页绑定是**松的** ——
    #: 绑定页一旦不可用，会话就"回退到相邻标签页"，而相邻的那一个很可能是
    #: **空白页**或别的会话的页。证据是 ``<session>.target`` 里的 ``targetId``
    #: 在同一轮里连换三次（``8167…`` → ``B47690…`` → ``A52E88…`` → ``22F84B…``），
    #: 其中 ``B47690…`` 的主机正是业主刚登录的 ``www.douyin.com``，而后续批次
    #: 读到的却是空白页。官方文档（``--pin-tab`` 节）对此的定性是：
    #: 开启后"绑定页被关掉时命令以 ``tab_gone`` 失败，而不是**静默地在另一个
    #: 标签页上动作**"。静默串页正是"我在登录，脚本却在操作别的页"的成因。
    pin_tab: bool = True
    #: 观测到的**浏览器被重启**次数（来自 batch 结果的 ``relaunchedBrowser``）。
    #: 与 :attr:`_last_launch_hash` 配对使用：这两个量能抓住"页面被换掉"这类
    #: 故障 —— 而 ``daemon_pid`` 与 ``config_hash`` **抓不到**（浏览器可以换一个，
    #: 而守护进程与配置都不变，见 :meth:`lifecycle_summary` 的说明）。
    browser_relaunches: int = 0
    #: 最近一次观测到的 ``effectiveLaunch.launchHash``。变了 = 浏览器换了一棵进程树。
    _last_launch_hash: Any = None
    #: 用**磁盘上的固定 Chrome 配置目录**（``--profile <path>``）。
    #:
    #: 为什么比 ``--restore`` 更值得开：agent-browser 默认给每次守护进程起一个
    #: **临时目录**里的全新配置（``%TEMP%\agent-browser-chrome-<随机>``），
    #: 临时目录一没、cookie 就一起没 —— 在网站看来永远是"新设备、没登录过"。
    #: 这正是业主反馈"网页端频繁让我登录，我都登录好多次了"的根因之一：
    #: 登录成果活不过那个临时目录。
    #:
    #: ``--profile`` 把配置落在固定路径上，配合 ``restore`` 双保险：
    #: 登录一次就长期有效，不必每轮重扫。
    profile: str | None = None
    #: 实例身份指纹的落盘目录。``None`` = ``~/.agent-browser``（与 agent-browser
    #: 自己的会话文件同处）。测试用它覆盖到临时目录，免得污染真实用户目录。
    #:
    #: 为什么必须落盘：既有的稳定性指标（``browser_relaunches`` /
    #: ``launch_hashes_seen``）**只在一次运行内有效**。两次运行之间没有任何一方把
    #: "这个实例是谁"存下来，于是"上一轮跑完窗口还在、可以直接复用"这句结论
    #: **没有任何判据支撑**（2026-10-02 实测：6 小时后实例已换，所有指标都看不出）。
    instance_state_dir: str | None = None
    #: 最近一次 :meth:`check_instance_continuity` 的结论（进证据用）。
    instance_continuity: dict[str, Any] = field(default_factory=dict)
    timeout_s: int = 900
    is_fixture: bool = False
    #: 最近一次 batch 的原始 stdout（诊断用；不进证据）
    last_stderr: str | None = None
    #: 最近一次调用的**凭证决策** —— ``{source, reason, injected, skipped_names}``。
    #:
    #: 为什么必须留痕：这个决策决定"用哪一份登录态"，而两份凭证打架的后果是
    #: **静默地把有效会话覆盖成失效会话**（症状远离原因）。所以它必须能被断言、
    #: 能进证据，而不是藏在某个 ``if`` 里。
    credential_decision: dict[str, Any] = field(default_factory=dict)
    #: 凭证策略。``"profile-only"``（默认）：**只用固定配置目录里的登录态**，
    #: 不因为"profile 里没检出 sessionid"就静默注入外部 jar。
    #:
    #: 为什么默认要这么保守（2026-10-01 事故）：那份 jar 停在一个月前，而业主
    #: 当天在 profile 里成功登录过。桥接层"好心"注入的结果是**把有效会话覆盖成
    #: 失效会话**，且完全静默 —— 症状远离原因。外部导入保留为**显式**操作。
    credential_policy: str = "profile-only"
    #: 最近一次 :meth:`prepare_session` 的上下文计划（进证据用）
    context_plan: dict[str, Any] = field(default_factory=dict)
    #: 脱敏的浏览器操作生命周期（见 :meth:`_record_lifecycle`）
    lifecycle_events: list[dict[str, Any]] = field(default_factory=list)
    operation_seq: int = 0
    #: 业务主机白名单。``None`` = 用模块级 :data:`BUSINESS_HOSTS`（生产规则）。
    #: 离线验收注入 ``*.test`` 模拟主机，走**同一套判定**而不改生产枚举。
    business_hosts: frozenset[str] | None = None
    #: 需要人工介入的主机。``None`` = 用模块级 :data:`USER_WAIT_HOSTS`。
    user_wait_hosts: frozenset[str] | None = None
    #: 浏览器独占锁的命名空间（与 :mod:`browser_lock` 同一套 key）。
    lock_namespace: str = "dcc-discovery"
    #: 是否在每次浏览器操作前后申请/释放独占锁。默认开。
    #:
    #: "持有范围是整次准备/采集操作"：脚本层（``ab_session_lock``）持锁覆盖整轮，
    #: 桥接层在**每批浏览器命令**前后各持一次 —— 两层用**同一把** OS 锁，
    #: 同进程重入放行，跨进程互相挡住。这样"产品任务"与"取证脚本"不会
    #: 同时去踩同一个浏览器身份（那正是抖音持续弹人机验证的成因）。
    hold_lock: bool = True
    #: 业务请求发出后若遇到鉴权失败，这里记下"该停"的事实（调用方据此不再续批）
    halted_reason: str | None = None
    halted_probes: list[str] = field(default_factory=list)
    command_count: int = 0
    elapsed_s: float | None = None

    # ------------------------------------------------------------ 运行时探测

    @classmethod
    def discover(cls, **kwargs: Any) -> AgentBrowserBridge:
        """从运行时环境探测 node 与 agent-browser，省去手工配置。"""
        from .. import runtime_env  # 延迟导入：避免离线测试时强依赖

        node = runtime_env.discover_node_bin()
        ab = runtime_env.discover_agent_browser_js()
        if node is None or ab is None:
            raise RuntimeError(
                f"未找到 node({node}) 或 agent-browser({ab})；请先确认安装（ENV-01）"
            )
        # 默认启用**固定配置目录**：否则每次守护进程重启都是"新设备"，
        # 登录态活不过一轮（V5 实测：默认配置下 cookie 与 localStorage 全丢）。
        # 调用方仍可显式传 profile=None 关掉（离线/夹具场景）。
        kwargs.setdefault("profile", default_profile_dir())
        return cls(node_bin=str(node), agent_browser_js=str(ab), **kwargs)

    # ------------------------------------------------------------ 浏览器独占锁

    def browser_lock(self, *, job_id: str | None = None):
        """同一把浏览器独占锁（与取证脚本共用实现，见 :mod:`browser_lock`）。

        ``hold_lock=False`` 时返回一个空上下文（离线测试/夹具场景不需要锁）。
        """
        if not self.hold_lock:
            return contextlib.nullcontext()
        from .browser_lock import acquire_browser_lock  # 延迟导入，避免循环依赖

        return acquire_browser_lock(
            owner="AgentBrowserBridge", session=self.session,
            namespace=self.lock_namespace, profile=self.profile, job_id=job_id)

    # ------------------------------------------------------------ 页面上下文

    def read_context(self) -> dict[str, Any]:
        """只读当前标签页的上下文（短批次 ①）。

        **不做任何导航、不发任何业务请求**。"读出页面在哪"与"把页面弄到该在的
        地方"是两件事。旧实现把它们焊在同一个批次里，代价是用户每一次登录都会
        被下一次重试打断。

        ⚠️⚠️ **本方法此前带了一句 ``["open"]``（不带 URL），那是会重启浏览器的**
        —— 2026-10-01 用一次零抖音流量的对照实验钉死了这件事（脚本
        ``p3/scripts/_b13_probe_open.sh``，证据 ``p3/evidence/_b13_probe_open.*``）：

        ==================== ================== ====================== ==============
        命令                  launched           relaunchedBrowser      targetId
        ==================== ================== ====================== ==============
        ``open about:blank``  false              false                  不变
        ``open``（无参）      **true**           **true**               **换新**
        仅 ``eval``           —                  —                      不变
        ==================== ================== ====================== ==============

        也就是说：一个自称"只读"的方法，每被调用一次就把**整棵浏览器**换掉一次，
        页面回到 ``about:blank``。而 ``read_context`` 被 ``prepare_session`` 每次
        调用 —— 业主看到的就是"网页在快速地开和关""我一开始登录浏览器就被关掉"。
        现改为**只发一条 eval**；标签页的存在性由 ``--pin-tab`` 保证
        （无绑定时它会开一个新标签页，而不是去蹭别人的）。
        """
        results = self._execute([["eval", _inspect_js()]])
        last = results[-1] if results else None
        # ``--pin-tab`` 下，绑定页被关掉时命令以 ``tab_gone`` 失败（**不静默串页**）。
        # 这不是"读不出来"，而是"我们那一页没了"，必须让上层看见并能分开处理。
        err = last.get("error") if isinstance(last, Mapping) else None
        if err is not None and "tab_gone" in json.dumps(err, ensure_ascii=False):
            return {"hostname": None, "readable": False, "tab_gone": True,
                    "reason": "tab-gone"}
        raw = _maybe_json(_unwrap(last))
        if not isinstance(raw, Mapping):
            # 读不出来 ⇒ 交回调用方按"空白/未知"处理，**不猜**
            return {"hostname": None, "readable": False,
                    "reason": "context-unreadable"}
        return {
            "hostname": (raw.get("hostname") or "") or None,
            "href": raw.get("href"),
            "origin": raw.get("origin"),
            "ready_state": raw.get("ready_state"),
            "title": raw.get("title"),
            "readable": True,
        }

    def initialize_context(self, *, force: bool = False) -> dict[str, Any]:
        """显式初始化页面 —— **整个模块里唯一会写 ``location.href`` 的地方**。

        只在两种调用点里出现：
        ① 上下文确认为**空白页**时（一次性初始化，见 :func:`navigation_plan`）；
        ② 人工确认后的"检查一次 / 恢复"入口（``force=True``）。
        """
        self._execute([
            ["eval", _navigate_js(self.start_url, force=force,
                                  business_hosts=self.business_hosts)],
            ["wait", "--load", "domcontentloaded", "--timeout", "60000"],
        ])
        return self.read_context()

    def prepare_session(self, *, force: bool = False) -> dict[str, Any]:
        """读上下文 → 需要时至多初始化一次 → 给出可执行的计划。

        **绝不发业务请求**。返回 :func:`navigation_plan` 的字典，``action`` 不是
        ``proceed`` 时，调用方必须停下等人，而不是"再试一次"。

        整段在浏览器独占锁内执行（见 :meth:`browser_lock`）。
        """
        with self.browser_lock():
            return self._prepare_session(force=force)

    def _prepare_session(self, *, force: bool = False) -> dict[str, Any]:
        ctx = self.read_context()
        plan = navigation_plan(ctx, start_url=self.start_url,
                               business_hosts=self.business_hosts,
                               user_wait_hosts=self.user_wait_hosts)
        if plan["action"] == "navigate" or (force and plan["action"] != "proceed"):
            ctx = self.initialize_context(force=force)
            plan = navigation_plan(ctx, start_url=self.start_url,
                                   business_hosts=self.business_hosts,
                                   user_wait_hosts=self.user_wait_hosts)
            plan["initialized"] = True
        else:
            plan["initialized"] = False
        # ⚠️ **跨运行**的实例身份复核：在"读出上下文"之后、返回计划之前做。
        # 结论既进 ``context_plan`` 也进生命周期事件 —— 少这一步，"上一轮跑完窗口
        # 还在、可以直接复用"就只是一句话，在证据里没有任何判据（2026-10-02 缺口）。
        # 注意这里**只记录、不抛异常、不改 action**：实例被换掉时窗口开出来是未登录
        # 的，而这正是 ``--mode wait-check`` 要让业主登录的入口，拦下它就等于把
        # 唯一的人工介入通道关掉。
        continuity = self.check_instance_continuity()
        plan["instance_continuity"] = {
            "verdict": continuity["verdict"],
            "needs_relogin": continuity["needs_relogin"],
            # 事实层一并带上：只记 ``verdict`` 会把"哪几项变了"丢掉，而
            # ``suspect-change`` 的正确处置（先做只读探针、别重开窗口）正是
            # 从这些项推出来的 —— 见 :data:`_CONTINUITY_CHECKS`。
            "changed_keys": [it["key"] for it in continuity["changed_items"]],
            "review_required": continuity["review_required"],
            "reasons": continuity["reasons"],
        }
        self.context_plan = dict(plan)
        self._record_lifecycle("prepare-session", plan)
        return plan

    def hold(self, seconds: int) -> None:
        """把窗口**占住** ``seconds`` 秒：期间零导航、零业务请求、零注入、零关闭。

        为什么要这么个函数：agent-browser 的守护进程**拥有**它启动的 Chrome
        进程树，守护进程一退出，那棵树就被终止。所以"开着窗口等用户登录"必须
        有一个调用占着它 —— 否则用户会看到"浏览器又被关掉了"。

        ⚠️ 占窗期间**必须持锁**：否则另一个入口会以为"没人用"，进来把窗口夺走。
        """
        with self.browser_lock():
            self._record_lifecycle(
                "hold", {"action": "hold", "reason": "waiting-for-human",
                         "seconds": int(seconds)})
            self._execute([["wait", str(max(0, int(seconds)) * 1000)]])

    def hold_until(self, ready: Callable[[], bool], *, chunk_seconds: int = 15,
                   max_seconds: int = 1800,
                   reason: str = "waiting-for-human") -> dict[str, Any]:
        """占窗**直到 ``ready()`` 为真**（或超时）。期间零导航/零请求/零注入/零关闭。

        与 :meth:`hold` 的差别 —— 这是 B13 真实检查时实测暴露的**缺陷**：

        * ``hold(n)`` 是**固定时长**：走完才放开锁。于是"人工确认"这一步必须
          等它整段走完，而下一步（受控检查）要**重新**取锁、只能等上一步
          **进程退出**；agent-browser 的守护进程**拥有** Chrome 进程树，上一步
          一退出，守护进程在几十秒内自行退出并**带走整棵浏览器进程树** ⇒
          人工刚验证好的窗口就在"交接空档"里丢掉了（实测 19:07:28 窗口消失、
          `chrome.exe` 计数归零）。两步流程看起来就是"浏览器又被关掉了"。
        * 本方法把**等待与下一步包在同一进程、同一把锁里**：轮询到确认信号就
          **原地**继续，窗口与守护进程全程不中断。

        ⚠️ 整段只取**一次**锁。``hold()`` 每次调用都会重新取锁，两次调用之间
        会留出一小段"没人持锁"的空档 —— 那正是"人工刚验证好的窗口被另一个
        入口夺走"的成因，不能再用它做轮询。

        ⚠️ ``wait`` 的**实际耗时可能显著长于请求值**（实测 ``wait 420000`` 用了
        843.5s ≈ 2.0×），所以 ``chunk_seconds`` 只当**下界**看：确认信号的真实
        响应延迟由返回的 ``tick_seconds`` 给出，别按请求值推算。
        """
        started = time.time()
        ticks = 0
        tick_seconds: list[float] = []
        confirmed = False
        with self.browser_lock():
            self._record_lifecycle("hold-until", {
                "action": "hold", "reason": reason,
                "chunk_seconds": int(chunk_seconds),
                "max_seconds": int(max_seconds)})
            deadline = started + max(0, int(max_seconds))
            while True:
                if ready():
                    confirmed = True
                    break
                if time.time() >= deadline:
                    break
                t0 = time.time()
                self._execute(
                    [["wait", str(max(1, int(chunk_seconds)) * 1000)]])
                tick_seconds.append(round(time.time() - t0, 1))
                ticks += 1
            result = {
                "held_seconds": round(time.time() - started, 1),
                "ticks": ticks,
                "ready": confirmed,
                "timed_out": not confirmed,
                "chunk_seconds": int(chunk_seconds),
                "tick_seconds": tick_seconds,
            }
            self._record_lifecycle("hold-until-result", {
                "action": "hold", "reason": reason,
                "result": "confirmed" if confirmed else "timeout",
                "held_seconds": result["held_seconds"], "ticks": ticks})
        return result

    # ------------------------------------------------------------ 主流程

    def run_probes(self, specs: Sequence[ProbeSpec]) -> dict[str, BridgeRecord]:
        """短批次：上下文检查 → Python 决策 → 取数批次。

        ⚠️ **与旧实现的关键差异**（2026-10-01 修复）：旧版本每个批次都以
        ``[open] + [navigate]`` 开头，于是**每一次重试都会把页面夺走**；
        现在批次里**没有导航**，页面该不该动由 :meth:`prepare_session` 先判，
        判不通过就**一条业务请求都不发**（返回 ``state=blocked`` 的记录）。

        取数批次内部仍是**串行发起 + 各自读自己的窗口 + 末尾补读**：

        - 串行发起：一下并发 6 个请求（其中三个搜索各返回 800KB+）更容易触发
          频控，实测串行是稳的；
        - 各自读自己的窗口：固定时长等待不可靠，改为"多读几次取首个完成"；
        - ⚠️ **末尾必须有补读**：串行意味着排在后面的探针晚开始，而排在前面的
          重请求可能整个读取窗口都没跑完 —— 实测一次真实跑批里
          「男士项链 佩戴」就是这样被判成 ``NETWORK_ERROR``（记录 state 仍是
          ``pending``，即根本没读到结果，不是请求失败）。补读给它第二次窗口，
          把"响应慢"与"能力坏了"分开。
        """
        if not specs:
            return {}
        with self.browser_lock():
            return self._run_probes(specs)

    def _run_probes(self, specs: Sequence[ProbeSpec]) -> dict[str, BridgeRecord]:
        plan = self.prepare_session()
        if plan["action"] != "proceed":
            # **请求数为 0**：不是"失败"，是"按设计没发"。这个区别必须留在记录里，
            # 否则证据上分不清"来源坏了"与"我们当时没在业务页上"。
            self.command_count = 0
            return {spec.probe_id: self._blocked_record(spec, plan) for spec in specs}

        # 每次用**唯一**临时文件名：daemon 会继承句柄并可能长时间持有，
        # 固定文件名会在下一次运行时被"文件被占用"挡住（WinError 32）。
        cookie_path = (Path(tempfile.gettempdir())
                       / f"dcc_disc_cookies_{os.getpid()}_{int(time.time() * 1000)}.header")
        batch: list[list[str]] = []
        inject, decision = self._injection_plan()
        self.credential_decision = decision
        if inject:
            _cookie_header_file(cookie_path, self.cookies)
            batch.append(
                ["cookies", "set", "--curl", str(cookie_path),
                 "--domain", self.cookie_domain]
            )

        read_index: dict[str, list[int]] = {}
        primary_reads: dict[str, int] = {}
        for spec in specs:
            batch.append(["eval", _probe_start_js(spec, send_uifid=spec.send_uifid)])
            idxs: list[int] = []
            for _ in range(max(1, self.read_attempts)):
                batch.append(["wait", str(self.settle_ms)])
                batch.append(["eval", _read_js(spec.probe_id)])
                idxs.append(len(batch) - 1)
            read_index[spec.probe_id] = idxs
            primary_reads[spec.probe_id] = len(idxs)

        # 补读轮（见方法 docstring 的 ⚠️）：只对仍未完成的探针有意义，
        # 读完仍 pending 才允许下"网络不可用"的结论。
        for _ in range(max(0, self.sweep_rounds)):
            batch.append(["wait", str(self.settle_ms)])
            for spec in specs:
                batch.append(["eval", _read_js(spec.probe_id)])
                read_index[spec.probe_id].append(len(batch) - 1)

        # 传输事实观测（2026-10-02）。两件事：
        # ① **再等一个窗口**：页内切在 ``probe_timeout_ms()``，读取窗口必须
        #    盖过它，否则"有界超时"这条分支永远赶不上最后一次读取，等于没做；
        # ② 读只增不删的旁挂元信息 + 页内环境事实（见 ``_transport_js``）。
        # ⚠️ 这两条**都不发业务请求、也不导航**，只是读页面。
        batch.append(["wait", str(self.settle_ms)])
        watch_index: dict[str, int] = {}
        for spec in specs:
            batch.append(["eval", _transport_js(spec.probe_id, spec.path)])
            watch_index[spec.probe_id] = len(batch) - 1

        if not self.keep_open:
            batch.append(["close"])
        self.command_count = len(batch)

        results = self._execute(batch)
        try:
            cookie_path.unlink(missing_ok=True)
        except OSError:
            pass  # 临时凭证文件删不掉不影响结果，但绝不能因此让整轮失败

        out: dict[str, BridgeRecord] = {}
        for spec in specs:
            out[spec.probe_id] = self._collect(
                spec,
                results,
                read_index[spec.probe_id],
                primary_reads=primary_reads[spec.probe_id],
                watch_index=watch_index[spec.probe_id],
            )
        # ⚠️ 业务请求后若出现鉴权/受限，**立即停止尚未发送的后续探针**。
        # 本批次已把 specs 一起发完（这是"一批"接口的定义），所以这里做的是
        # 把结论**固化到 bridge 上**：调用方（DouyinProvider.prefetch）据此
        # 不再继续下一批，而不是"发现被拒了还接着戳"。
        halted = [r.probe_id for r in out.values()
                  if classify_record(r) is DiscoveryStatus.AUTH_REQUIRED]
        if halted:
            self.halted_reason = "auth-required-after-business-request"
            self.halted_probes = halted
        self._record_lifecycle("run-probes", {
            "action": "probe-batch", "reason": "business-requests-sent",
            "probe_count": len(specs), "command_count": len(batch),
            "halted_probes": halted,
            "probe_timeout_ms": probe_timeout_ms(),
            "unresolved": [r.probe_id for r in out.values() if not r.finished],
        })
        return out

    @staticmethod
    def _blocked_record(spec: ProbeSpec, plan: Mapping[str, Any]) -> BridgeRecord:
        """守卫拦下时的记录：``requests_sent=0``，原因与当时的主机都写清楚。"""
        return BridgeRecord(
            probe_id=spec.probe_id,
            state=STATE_BLOCKED,
            http_status=None,
            is_fixture=False,
            error=f"blocked:{plan.get('reason')}",
            extra={
                "blocked": True,
                "blocked_reason": plan.get("reason"),
                "blocked_context": plan.get("context"),
                "blocked_host": plan.get("host"),
                "requests_sent": 0,
                "resolved_by": None,
            },
        )

    # ------------------------------------------------------------ 生命周期取证

    def profile_digest(self) -> str | None:
        """固定配置目录路径的**摘要**（不记完整路径，避免把用户名等带进证据）。"""
        if not self.profile:
            return None
        try:
            norm = os.path.normcase(os.path.abspath(str(self.profile)))
        except (OSError, ValueError):
            return None
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]

    def config_hash(self) -> str:
        """本次**有效启动配置**的摘要（argv 去掉 node/脚本路径后哈希）。

        为什么要哈希而不是只记 `"--restore" in argv`：agent-browser 还可能从
        配置文件/环境变量里读到同名开关，只看 argv 会得出"一定没恢复"这种
        无从证伪的结论。哈希能让"配置在中途被改过"这件事**看得见**。
        """
        tail = [a for a in self._argv()[2:] if not a.endswith((".js", ".exe"))]
        return hashlib.sha256("\x00".join(tail).encode("utf-8")).hexdigest()[:12]

    def _session_runtime(self) -> dict[str, Any]:
        """从 agent-browser 的会话文件读守护进程 pid / target（**只读、可缺**）。"""
        base = Path.home() / ".agent-browser"
        out: dict[str, Any] = {"session": self.session}
        try:
            raw = (base / f"{self.session}.pid").read_text(
                encoding="utf-8", errors="replace").strip()
            out["daemon_pid"] = int(raw) if raw.isdigit() else None
        except OSError:
            out["daemon_pid"] = None
        try:
            tgt = json.loads((base / f"{self.session}.target").read_text(
                encoding="utf-8", errors="replace"))
            url = str(tgt.get("url") or "")
            out["target_id"] = tgt.get("targetId")
            # 只留主机名：完整 URL 可能带签名/查询串，不入证据
            out["target_host"] = urlparse_host(url)
        except (OSError, ValueError):
            out["target_id"] = None
            out["target_host"] = None
        # 浏览器进程树身份：只有它变了才说明"页面被整棵换掉"。daemon_pid 不变也可能换。
        out["launch_hash"] = self._last_launch_hash
        out["browser_relaunches"] = self.browser_relaunches
        return out

    def instance_fingerprint(self) -> dict[str, Any]:
        """当前浏览器实例的**身份指纹**（脱敏、可落盘、可跨运行比对）。

        为什么需要它：**"浏览器被整棵换掉"这件事在跨运行时是隐形的**。
        :meth:`lifecycle_summary` 只能在**一次运行内**看 ``launch_hash`` 变没变；
        两次运行之间没有任何一方把身份存下来。

        2026-10-02 实测：14:29 的收尾记着「窗口与登录态仍在、可直接复用」；
        20:29 复核，同一个 ``dcc-p3`` 会话（**守护进程 pid 都没变**）已被换成
        一棵用空临时配置启动的新浏览器 —— 旧 profile 的调试端口拒连、
        ``exit_type`` 变成 ``Crashed``、chrome 进程树 PID 全换。而既有指标
        （``browser_relaunches`` / ``config_changed_midway`` / ``daemon_pid``）
        **一个都没报异常**。少了这个指纹，"可以复用、不必重新登录"只能靠人记。

        字段全部**脱敏**：不记完整 profile 路径（只记 12 位摘要）、不记 cookie 值、
        业务 URL 只留主机名。
        """
        rt = self._session_runtime()
        return {
            "session": self.session,
            "daemon_pid": rt.get("daemon_pid"),
            "launch_hash": rt.get("launch_hash"),
            "profile_digest": self.profile_digest(),
            # 端口文件在磁盘上 ≠ 浏览器还在（见 :func:`profile_cdp_alive`）
            "profile_cdp_alive": profile_cdp_alive(self.profile),
            "profile_session_present": profile_has_douyin_session(self.profile),
            "target_host": rt.get("target_host"),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    def _instance_state_path(self) -> Path:
        base = (Path(self.instance_state_dir) if self.instance_state_dir
                else Path.home() / ".agent-browser")
        return base / f"{self.session}.dcc-instance.json"

    def check_instance_continuity(self, *, persist: bool = True) -> dict[str, Any]:
        """和**上一轮**的实例指纹比一比：还是那一个浏览器吗？登录态还在吗？

        判定只认**能证伪的量**，并且刻意**不把 ``at`` 纳入比较** —— 时间戳每次都
        变，拿它比会让结论恒为"变了"；恒真的判据查不出缺陷，恒假的判据只会训练人
        忽略红色（这一点由 ``test_browser_instance_continuity.py`` 的负对照钉住）。

        **判定分两层**（``changed_items`` 是事实，``verdict`` 是结论）——
        这是 2026-10-03 那次假阳性换来的：把"哪几项变了"和"最终判定"混成一句，
        一个旁证字段就能冒充结论。

        * ``first-seen``：没有上一轮指纹（第一次跑，或指纹文件被清掉）；
        * ``same``：**所有 hard 判据都真的比过、且一项都没变**。为什么要求"全比过"
          而不是"比过一条就行"：单条硬判据**单独成立也不足以代表"还是同一个"** ——
          2026-10-02 20:29 实测过 `daemon_pid` 没变而进程树被换（铁律 13 的反例）。
          （本条 2026-10-03 被自己踩到一次：先写成"≥1 条硬判据可比"，同一晚的对照 D
          立刻证明它太松 —— `daemon_pid` 可比且相同、另外两条取不到，就给出了 `same`。）
        * ``suspect-change``：**只有 soft 判据变了**（实际上就是 ``launch_hash``
          单独变化）⇒ 有变化信号、但**没有一条能证伪的硬判据**，因此**不足以断定
          实例被换**。此时 ``review_required=True``，正确动作是**复用前先做一次
          只读探针**（一次 ``eval``、不导航、不发业务请求），而不是重开窗口 ——
          重开会把人工验证过的登录态一起丢掉。
        * ``new-instance``：**至少一条 hard 判据成立**（``profile_digest`` /
          ``daemon_pid`` / ``profile_cdp_alive`` 由可连转拒连）；
        * ``unknown``：上一轮指纹读不出来 / 缺字段（半截写入），**或有 hard 判据没能比过**
          （见下一条）。**不抛异常** ——
          "取证辅助文件坏了"不该让整轮跑不动；但必须如实标成未知，不许默认成
          "没变"（那会把一次真实的实例替换静默吞掉），也不许默认成"变了"。

        **三态：取不到值 ≠ 变了**（2026-10-03 真实环境实测）
        ---------------------------------------------------
        任一侧取不到值的判据**不进** ``changed_items``，而是进
        ``uncomparable_items``。最典型的现场是**只读审计**（本进程没有 launch 过
        浏览器）：``launch_hash`` 只在本进程 launch 之后才有值 ⇒ 恒为 ``None``；
        若把 ``None`` 当"变了"，**每一次只读审计都会报变化** ⇒ ``suspect-change``
        成了恒真信号，而恒真的判据查不出缺陷、只会训练人忽略红色。
        实测那一幕：实例明明活着（守护进程 10308 存活、``chrome.exe`` 14 个进程、
        端口 61777 可连、profile 摘要与 target 主机全同），唯一差异就是
        ``launch_hash: 14778159747551229877 → None``。

        ``needs_relogin`` 同样是**三态**（``True`` / ``False`` / ``None``=无法判定）：
        只有"实例已换 **且** profile 里**确认为无**登录态"才为 ``True``。
        ``None``（登录态**读不出来**，例如 Chrome 正持有 Cookies 库）**不折算**成
        ``True`` —— ``profile_has_douyin_session()`` 的文档写的是"``None`` 一律按'有'
        处理"，两处必须用同一个约定。理由永远写在 ``needs_relogin_why`` 里。

        ``needs_relogin`` 只在**换了实例、且当前 profile 里确认为没有抖音登录态**时为
        ``True``：那种情况下窗口开出来就是**未登录**的，后续任何取数失败都不该被
        归因成风控/网络。⚠️ "换了一批进程树"与"要重新登录"是**两件事**：固定
        profile 里的登录态能活过实例更替，所以换树不必然要重扫。
        """
        cur = self.instance_fingerprint()
        path = self._instance_state_path()

        prev: dict[str, Any] | None = None
        broken = False
        broken_detail: str | None = None
        try:
            if path.exists():
                loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    missing = [k for k in _CONTINUITY_KEYS_REQUIRED if k not in loaded]
                    if missing:
                        broken = True
                        broken_detail = (
                            "上一轮指纹**缺字段**（半截写入？）：" + "、".join(missing)
                            + " —— 这是「不知道」，不是「变了」")
                    else:
                        prev = loaded
                else:
                    broken = True
        except (OSError, ValueError):
            broken = True

        reasons: list[str] = []
        # 事实层：**哪几项变了**，逐条带权重。事实与结论分开写，是为了让
        # "一个旁证字段冒充结论"这件事在证据里**看得见**（2026-10-03 假阳性）。
        changed_items: list[dict[str, Any]] = []
        uncomparable_items: list[dict[str, Any]] = []
        if broken:
            verdict = "unknown"
            reasons.append(broken_detail or
                           "上一轮指纹文件读不出来（损坏/半截写入）"
                           "—— 不是「没变」，是「不知道」")
        elif prev is None:
            verdict = "first-seen"
            reasons.append("没有上一轮的实例指纹（首次记录）")
        else:
            # ⚠️ **三态**：任一侧取不到值 ⇒ 这是"**无法比较**"，**不是**"变了"。
            # 最典型的现场是**只读审计**（本轮进程没有 launch 过浏览器）：
            # `launch_hash` 只在本进程 launch 之后才有值（它来自 batch 结果）⇒ 恒为 `None`；
            # 若把 `None` 当"变了"，**每一次只读审计都会报变化** ⇒ `suspect-change`
            # 变成恒真信号 —— 而恒真的判据查不出缺陷，只会训练人忽略红色。
            # 2026-10-03 实测：实例明明活着（守护进程 10308 存活、chrome 14 个进程、
            # 端口 61777 可连、profile 摘要与 target 主机全同），判定却是
            # `suspect-change`，唯一差异就是 `launch_hash: 14778159747551229877 → None`。
            comparable_hard = 0
            for key, weight, label in _CONTINUITY_CHECKS:
                pv, cv = prev.get(key), cur.get(key)
                if pv is None or cv is None:
                    uncomparable_items.append({
                        "key": key, "weight": weight, "previous": pv, "current": cv,
                        "why": "比较双方有一侧取不到值（本进程未 launch / 文件缺失）"
                               "—— 无法比较，不折算成「变了」"})
                    continue
                if weight == "hard":
                    comparable_hard += 1
                if pv != cv:
                    changed_items.append({"key": key, "weight": weight,
                                          "label": label,
                                          "previous": pv, "current": cv})
            # 端口可连性不是简单的不等比较：``None`` 是"读不到"（未知），
            # 只有"上一轮确证可连 → 这一轮确证拒连"才算硬判据。
            p_cdp, c_cdp = (prev.get("profile_cdp_alive"),
                            cur.get("profile_cdp_alive"))
            if p_cdp is True and c_cdp is False:
                comparable_hard += 1
                changed_items.append({
                    "key": "profile_cdp_alive", "weight": "hard",
                    "label": "上一轮那个调试端口现在拒连（实例已不在）",
                    "previous": True, "current": False})
            elif p_cdp is None or c_cdp is None:
                uncomparable_items.append({
                    "key": "profile_cdp_alive", "weight": "hard",
                    "previous": p_cdp, "current": c_cdp,
                    "why": "端口文件读不到（该 profile 从未启动过？）—— 无法比较"})
            else:
                comparable_hard += 1        # 两侧都是确证的布尔值，且不是 True→False

            hard = [it for it in changed_items if it["weight"] == "hard"]
            soft = [it for it in changed_items if it["weight"] == "soft"]
            hard_uncomparable = [it for it in uncomparable_items
                                 if it["weight"] == "hard"]
            for it in changed_items:
                reasons.append(f"{it['label']}：{it['previous']} → {it['current']}")
            for it in uncomparable_items:
                reasons.append(
                    f"⚠️ 无法比较：{it['key']}（{it['previous']} / {it['current']}）"
                    "—— 不折算成变化")

            if hard:
                verdict = "new-instance"
            elif soft:
                verdict = "suspect-change"
                reasons.append(
                    "⚠️ 只有变化信号、没有一条能证伪的硬判据（profile / 守护进程 / "
                    "端口可连性）—— **不足以断定实例被换**；"
                    "复用这个窗口前先做一次只读探针，不要直接重开")
            elif hard_uncomparable or comparable_hard == 0:
                # "一致"这个结论必须建立在**硬判据全都比过**之上。少一条都不行 ——
                # 因为单条硬判据**单独成立也不够**：2026-10-02 20:29 实测过
                # `daemon_pid` 没变而进程树被换，所以"daemon_pid 相同"不能代表"还是同一个"。
                # （2026-10-03 自己踩到：先写成"≥1 条硬判据可比"，对照 D 立刻证明它太松。）
                verdict = "unknown"
                if hard_uncomparable:
                    reasons.append(
                        f"⚠️ 有 {len(hard_uncomparable)} 条**硬判据**没能比过（"
                        + "、".join(it["key"] for it in hard_uncomparable)
                        + "）—— 硬判据没比全，就不许宣布「与上一轮一致」")
                else:
                    reasons.append(
                        "⚠️ 没有任何一条**硬判据**可以比较（profile / 守护进程 / "
                        "端口可连性全缺或读不到）—— 这是「不知道」，不是「一致」")
            else:
                verdict = "same"
                last = f"与上一轮完全一致（可比硬判据 {comparable_hard} 条"
                if uncomparable_items:
                    last += f"，另有 {len(uncomparable_items)} 条无法比较"
                reasons.append(last + "）")

        # ``needs_relogin`` 三态：``True`` / ``False`` / **``None``（无法判定）**。
        # 原来写的是 ``profile_session_present is not True`` ⇒ 把 ``None``（**读不出来**，
        # 典型原因是 Chrome 正持有 Cookies 库）当成了"没有登录态" ⇒ 从**未知**里
        # 挑了一种，而且与 ``profile_has_douyin_session()`` 自己的文档**正好相反**
        # （它写着"``None`` 一律按'有'处理"）。同一字段在两处用相反的 ``None`` 约定，
        # 是本项目最贵的那类错误。
        session_state = cur.get("profile_session_present")
        if verdict != "new-instance":
            needs_relogin: bool | None = False
            relogin_why = ("实例未被判定为已更换 ⇒ 本条不适用"
                           if session_state is not True else
                           "实例未被判定为已更换；profile 里也确认有登录态")
        elif session_state is False:
            needs_relogin = True
            relogin_why = ("实例已换 + profile 里**确认为无**登录态 ⇒ 开出来就是未登录的；"
                           "后续任何取数失败都不该被归因成风控/网络")
        elif session_state is True:
            needs_relogin = False
            relogin_why = "实例已换，但登录态仍在**固定** profile 里 ⇒ 不必重扫"
        else:
            needs_relogin = None
            relogin_why = ("实例已换，但 profile 登录态**读不出来**（`None`，Chrome 可能正"
                           "持有 Cookies 库）⇒ **无法判定**，这里不替它挑一种；"
                           "要确认请等浏览器退出后重读一次")

        out: dict[str, Any] = {
            "verdict": verdict,
            "reasons": reasons,
            "changed_items": changed_items,
            # 记账面：取不到值的判据**单列**，免得"没法比"被读成"没变化"或"变了"
            "uncomparable_items": uncomparable_items,
            "review_required": verdict == "suspect-change",
            "previous": prev,
            "current": cur,
            "needs_relogin": needs_relogin,
            "needs_relogin_why": relogin_why,
        }
        self.instance_continuity = out
        if persist:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(cur, ensure_ascii=False, indent=2),
                                encoding="utf-8")
            except OSError:
                # 落盘失败不影响本轮结论（结论里已如实标注），也不该变成一次失败
                pass
        return out

    def _record_lifecycle(self, operation: str, detail: Mapping[str, Any]) -> None:
        """记一条**脱敏**的浏览器操作生命周期。

        不含 cookie 值、不含完整敏感 URL；只留主机名与摘要。
        """
        self.operation_seq += 1
        entry = {
            "operation_id": f"{self.session}-{os.getpid()}-{self.operation_seq}",
            "operation": operation,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "owner": "AgentBrowserBridge",
            "session": self.session,
            "profile_digest": self.profile_digest(),
            "config_hash": self.config_hash(),
            "restore_active": self._restore_active(),
            **self._session_runtime(),
            **{k: v for k, v in detail.items() if k not in {"url"}},
        }
        self.lifecycle_events.append(entry)
        if len(self.lifecycle_events) > 200:   # 防止长跑时无界增长
            del self.lifecycle_events[:100]

    def lifecycle_summary(self) -> dict[str, Any]:
        """给证据文件用的紧凑摘要 + **配置/守护进程是否变过**的判定。

        "有效配置改变或 browser PID 改变必须留下原因" —— 这里把变化单独列出来，
        让人一眼看到"中途换过配置/重启过"，而不是埋在事件流里。
        """
        hashes = {e.get("config_hash") for e in self.lifecycle_events}
        pids = {e.get("daemon_pid") for e in self.lifecycle_events
                if e.get("daemon_pid")}
        # ⚠️ **必须同时看"浏览器有没有被换掉"**：`daemon_pid` 与 `config_hash`
        # 对"浏览器换了一棵进程树"是**盲的**（实测 19:16 那一轮两者都没变，可页面
        # 确实被换成了新的空白页）。少了这一项，最要命的那个故障反而进不了证据。
        launches = {e.get("launch_hash") for e in self.lifecycle_events
                    if e.get("launch_hash") is not None}
        return {
            "events": list(self.lifecycle_events),
            "config_hashes_seen": sorted(h for h in hashes if h),
            "config_changed_midway": len({h for h in hashes if h}) > 1,
            "daemon_pids_seen": sorted(pids),
            "daemon_restarted_midway": len(pids) > 1,
            "launch_hashes_seen": sorted(str(h) for h in launches),
            "browser_relaunched_midway": len(launches) > 1,
            "browser_relaunches": self.browser_relaunches,
            "operation_count": self.operation_seq,
            # ⚠️ **跨运行**的结论。上面三个 seen/changed 都只覆盖**一次运行内**：
            # ``launch_hashes_seen`` 来自本轮 batch 的结果，运行一结束就没人记得
            # "这个实例是谁"了。2026-10-02 实测正是栽在这：跑完（14:29）一切正常，
            # 6 小时后（20:29）实例已被换成一棵空配置的新浏览器，而所有既有指标
            # 都没报异常 ⇒ 任何"可以复用、不必重新登录"的说法都必须以这里的
            # ``verdict`` 为依据，不能靠上一轮的收尾观测。
            "instance_continuity": self.instance_continuity,
        }

    # ------------------------------------------------------------ 凭证优先级

    def _injection_plan(self) -> tuple[bool, dict[str, Any]]:
        """决定要不要把外部凭证注入浏览器，并给出**能进证据**的理由。

        两条凭证来源会互相覆盖，必须定优先级：

        * **固定配置目录（``profile``）**：真人登录留下的登录态，通常最新；
        * **调用方传入的 ``cookies``**：多半是某个工具导出的 cookie 文件，
          可能很旧（2026-10-01 实测事故里是一个月前的）。

        规则（按顺序）：

        1. 没传外部凭证 ⇒ 不注入（``no-external-credentials``）；
        2. ``credential_policy == "profile-only"``（**业务默认**）⇒ 一律不注入
           （``profile-only-policy``）。**这一条是本轮修复的要点**：旧逻辑在第 5 步
           会"好心"把 jar 注入到一个暂时没读出 sessionid 的 profile 上，而那一刻
           恰恰可能是 Chrome 正在使用它、或用户刚清过缓存准备重新登录 —— 注入的
           后果是**把有效会话静默覆盖成失效会话**。
        3. ``credential_policy == "external"``（**显式**导入）时才有后面的判断：
           没配 profile ⇒ 注入（临时目录模式，外部凭证是唯一来源）；
        4. 有 profile 且已有抖音 ``sessionid`` ⇒ 不注入（``skipped-profile-logged-in``）；
        5. 读不出来（多半 Chrome 正持有 Cookies 库）⇒ **也不注入**，倒向
           "不破坏"（``skipped-profile-unreadable``）；
        6. 其余 ⇒ 注入（``injected-explicit-external``）。

        ⚠️ 这个决策**不是**"静默地什么都不做"：它写进 :attr:`credential_decision`，
        ``source`` 与 ``reason`` 会进证据。
        """
        names = sorted(self.cookies)
        base: dict[str, Any] = {"external_cookie_names": names,
                                "external_cookie_count": len(names),
                                "profile": self.profile,
                                "policy": self.credential_policy}
        if not self.cookies:
            return False, {**base, "source": "profile-only",
                           "reason": "no-external-credentials"}
        if self.credential_policy == "profile-only":
            # 业务默认：外部凭证**不参与**，必须由调用方显式改成 "external"
            return False, {**base, "source": "profile-only",
                           "reason": "profile-only-policy"}
        if not self.profile:
            return True, {**base, "source": "external",
                          "reason": "injected-no-profile"}
        state = profile_has_douyin_session(self.profile)
        if state is True:
            return False, {**base, "source": "profile",
                           "reason": "skipped-profile-logged-in"}
        if state is None:
            return False, {**base, "source": "profile",
                           "reason": "skipped-profile-unreadable"}
        return True, {**base, "source": "external",
                      "reason": "injected-explicit-external"}

    def credential_plan(self) -> dict[str, Any]:
        """本次将采用哪一份凭证（**无副作用**，可单独取证）。

        单独暴露出来，是为了让取证脚本能在**跑批之前**就把"用哪份登录态"
        写进证据 —— 否则这个决定只存在于某个 ``if`` 里，事后无法复核。
        """
        return self._injection_plan()[1]

    def _argv(self) -> list[str]:
        """本次调用的命令行。

        单独抽出来是为了**可断言**：``--restore`` 与 ``--headed`` 这类开关一旦
        漏掉或拼错，症状是"跑得起来但每次都要重新登录"，很难从结果反推。
        """
        argv = [self.node_bin, self.agent_browser_js,
                "--session", self.session, "--headed"]
        if self.pin_tab:
            # ⚠️ 必须**每条命令都带**（官方文档：该标记 sticky per session，
            # 且要求"对每个会话的第一条命令"就带上）。不带的话，绑定页一旦
            # 不可用就会**静默回退到相邻标签页** —— 读到的是别人的页/空白页。
            argv.append("--pin-tab")
        if self.profile:
            # 固定配置目录 ⇒ 登录态落在磁盘上，跨守护进程、跨重启都还在。
            # 默认不设时 agent-browser 用临时目录，登录态随守护进程一起消失。
            argv += ["--profile", self.profile]
        if self._restore_active():
            # 复用同一 session 键下的登录态：避免"每跑一批就要人重扫一次码"
            # （业主实测：抖音每次新开窗都可能要求验证）。
            argv.append("--restore")
        return argv + ["batch", "--json"]

    def _restore_active(self) -> bool:
        """本次是否真的回放 ``--restore`` 快照（见 :attr:`restore_with_profile`）。"""
        return bool(self.restore and (not self.profile or self.restore_with_profile))

    def _execute(self, batch: Sequence[Sequence[str]]) -> list[Any]:
        """跑一次 batch：**先过禁用命令守卫，再观测"浏览器有没有被换掉"**。

        ⚠️ 这两步**不能**被下移进 :meth:`_run_batch`：离线验收替换的是
        :meth:`_run_batch`，如果守卫与观测写在它里面，离线就会把这两步一起
        绕过去 —— 证据里 ``launch_hash`` 变空、断言变成**空跑**
        （本项目老教训：空跑断言会伪装成 PASS）。2026-10-01 实测踩到过一次。
        """
        bad = _bare_open_commands(batch)
        if bad:
            raise RuntimeError(
                "批次里出现了**不带 URL 的 open** —— 实测它会重启浏览器"
                "（launched=true / relaunchedBrowser=true / 页面回到 about:blank），"
                f"等于把人工正在验证的页面静默换掉：{bad}。这条命令在本工程里禁用。"
            )
        items = self._run_batch(batch)
        self._observe_launch(items)
        return items

    def _run_batch(self, batch: Sequence[Sequence[str]]) -> list[Any]:
        """把 batch 真正交给 agent-browser 跑一次 —— **唯一的打桩接缝**。

        离线验收（``p3_7``）只替换本方法（换成模拟浏览器），桥接层的守卫、
        观测、解析、生命周期记录一律**照跑生产逻辑**。接缝开在这里而不是
        ``_execute``，就是为了不制造"空跑断言"。

        **输出重定向到文件**，绝不用管道。⚠️ 两个踩过的坑：

        1. 用管道接收 stdout 会让调用方**静默卡死**：后台 daemon 继承管道并
           长期持有，永不 EOF。所以必须重定向到文件。
        2. 因此**不能**用 ``TemporaryDirectory`` 包住这些文件：daemon 同样会
           继承这些句柄，退出时清理会抛 ``PermissionError``（WinError 32），
           把**已经拿到的结果**一起吞掉（表现为"探针 batch 失败"，但 batch
           其实跑完了）。改为固定路径 + 尽力删除、失败即忽略。
        """
        token = f"{os.getpid()}_{int(time.time() * 1000)}"
        base = Path(tempfile.gettempdir())
        out_path = base / f"dcc_bridge_{token}.out.json"
        err_path = base / f"dcc_bridge_{token}.err.txt"
        argv = self._argv()
        t0 = time.time()
        with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
            subprocess.run(
                argv,
                input=json.dumps(list(batch)).encode("utf-8"),
                stdout=fo, stderr=fe, timeout=self.timeout_s,
            )
        self.elapsed_s = round(time.time() - t0, 1)

        # 先读内容再清理：清理失败绝不能让结果丢失
        raw = out_path.read_text(encoding="utf-8", errors="replace").strip()
        self.last_stderr = err_path.read_text(
            encoding="utf-8", errors="replace"
        )[-1500:]
        for path in (out_path, err_path):
            try:
                path.unlink()
            except OSError:
                pass  # daemon 可能仍持有句柄；残留临时文件无害

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"agent-browser batch 输出不是 JSON（{exc}）："
                f"{raw[-500:]}\n--- stderr ---\n{self.last_stderr}"
            ) from exc
        return parsed if isinstance(parsed, list) else []

    def _observe_launch(self, entries: Sequence[Any] | None) -> None:
        """累计"浏览器重启"证据：换过进程树就记下来，进生命周期证据。"""
        info = _launch_evidence(entries)
        if info.get("launch_hash") is not None:
            self._last_launch_hash = info["launch_hash"]
        if info.get("relaunched"):
            self.browser_relaunches += 1

    @staticmethod
    def _collect(
        spec: ProbeSpec,
        results: Sequence[Any],
        idxs: Sequence[int],
        *,
        primary_reads: int | None = None,
        watch_index: int | None = None,
    ) -> BridgeRecord:
        """在一组读取里取第一个"已完成"的结果。

        固定等待不可靠（实测搜索端点冷启动可超 10s），所以是"多读几次取首个
        完成"，不是"等固定时长"。

        ``primary_reads`` 是主读取轮的长度；若命中位置落在其之后，说明这条
        记录是**补读**才拿到的 —— 记进 ``extra['resolved_by']``，让"响应慢"
        这件事在证据里可见，而不是只表现为一个 NETWORK_ERROR。

        ⚠️ **未落定时必须说清是哪一种未落定**（2026-10-02）：这组读取全部
        ``pending`` 有三种完全不同的成因 —— 记录从未出现 / 存在但一直没落定 /
        我们压根没读到返回体。这里据判别器分别写成 ``never_appeared`` 与
        不同的 ``note``，并附上页内传输事实（``watch_index`` 那一读）。
        """
        rec: Mapping[str, Any] | None = None
        hit_index: int | None = None
        appeared = False
        absent_kind: str | None = None
        for pos, idx in enumerate(idxs):
            cand = _maybe_json(_unwrap(results[idx])) if idx < len(results) else None
            kind, body = _read_payload(cand)
            if kind in ("no-record", "no-store"):
                # 页内**明确**回了"没有这条记录"——留着，用来区分"从没出现过"。
                absent_kind = absent_kind or kind
                continue
            if body is None:
                continue
            appeared = True
            if body.get("state") != STATE_PENDING:
                rec = body
                hit_index = pos
                break

        never_appeared = absent_kind is not None and not appeared

        # 页内传输事实（不发请求、不导航，只观察）。取不到就不编。
        # ⚠️ 必须在**构造结论之前**取：下面「未落定」的文案要用它里面的 ``fetch_called``
        # 来分开两种排查方向相反的成因。
        transport: dict[str, Any] | None = None
        if watch_index is not None and 0 <= watch_index < len(results):
            cand = _maybe_json(_unwrap(results[watch_index]))
            if isinstance(cand, Mapping):
                transport = dict(cand)
        fetch_called = transport_fetch_called(transport)

        note: str | None = None
        if rec is None:
            if appeared:
                # ⚠️ 2026-10-03：「记录存在但未落定」的两种成因**排查方向相反** ——
                # ①请求压根没发出（脚本 / CSP / 页内执行错误）②发出去了被挂住
                # （网络 / 风控 / Service Worker）。旧文案一律写"既无响应"，
                # 在①的情形下**与事实相反**（压根没有请求可响应），把读者指向网络。
                # 判据只能取页内 ``fetch_called``；观测读拿不到就如实说"无法判定"，
                # **绝不替它挑一个**（拿不到 ≠ 没有）。
                if fetch_called is False:
                    note = ("记录未落定：请求从未发出（页内 fetch 未被调用） —— "
                            "方向是探针脚本 / CSP / 页内执行错误，不是网络")
                elif fetch_called is True:
                    note = ("记录未落定：请求已发出但窗口内无响应、无异常 —— "
                            "方向是网络 / 风控 / Service Worker")
                else:
                    note = ("记录未落定：页内观测读不可用，"
                            "无法判定 fetch 是否被调用过（不替它挑一种成因）")
            elif never_appeared:
                note = f"页内从未出现该记录（{absent_kind}）：探针脚本没有写入任何结果"
            else:
                note = "整个读取窗口都没读到返回体，无法判定页内是否写入过记录"
            rec = {"state": STATE_PENDING, "note": note}

        if hit_index is None or primary_reads is None:
            resolved_by = None
        else:
            resolved_by = "primary" if hit_index < primary_reads else "sweep"

        return BridgeRecord(
            probe_id=spec.probe_id,
            state=str(rec.get("state") or STATE_PENDING),
            http_status=rec.get("http_status"),
            content_type=rec.get("content_type"),
            body_len=rec.get("body_len"),
            body_kind=rec.get("body_kind"),
            json_status_code=rec.get("json_status_code"),
            json_login_tip=bool(rec.get("json_login_tip")),
            payload=rec.get("payload"),
            payload_which=rec.get("payload_which"),
            payload_nonempty=bool(rec.get("payload_nonempty")),
            elapsed_ms=rec.get("elapsed_ms"),
            error=rec.get("err") or rec.get("json_error"),
            error_name=rec.get("err_name"),
            is_fixture=False,
            extra={
                "read_attempts_used": len(idxs),
                "resolved_by": resolved_by,
                # 是否**有证据**表明这条记录从没在页内出现过（见 _read_payload）。
                "never_appeared": never_appeared,
                # ⚠️ 请求**实际发到了哪个 origin**。这一个字段就能把
                # "风控真 403" 与 "页面被甩到验证域后相对路径打到了验证域"
                # 分开 —— 两者在 http_status 上长得一模一样（都是非 200），
                # 旧证据里因此把后者误读成"风控未解除"。
                **({"origin_host": rec["origin_host"]}
                   if rec.get("origin_host") else {}),
                **({"content_range": rec["content_range"]}
                   if rec.get("content_range") else {}),
                **({"accept_ranges": rec["accept_ranges"]}
                   if rec.get("accept_ranges") else {}),
                **({"aborted": True} if rec.get("aborted") else {}),
                **({"timeout_ms": rec["timeout_ms"]}
                   if rec.get("timeout_ms") is not None else {}),
                **({"note": rec["note"]} if rec.get("note") else {}),
                **({"transport": transport} if transport else {}),
            },
        )


def _read_payload(payload: Any) -> tuple[str, Mapping[str, Any] | None]:
    """把一次读取的返回体解成 ``(kind, record)``。

    ``kind`` ∈ ``{"record", "no-record", "no-store", "empty"}``。

    - ``no-record``：页内存储存在，但**没有这个键** —— 探针脚本没执行到写记录
      那一步（被 CSP 拦 / eval 没跑 / 键被人清过）。
    - ``no-store``：页内存储容器本身都不存在 —— 探针脚本一行都没跑成。
    - ``empty``：返回体压根不是映射（旧版本返回 ``null``、或结果被截断）。

    兼容**旧形状**（裸记录映射）是刻意的：离线桩与历史夹具仍在用，
    另写一份解析只会制造"两套口径"。
    """
    if not isinstance(payload, Mapping):
        return "empty", None
    kind = payload.get("dcc_read")
    if kind == "record":
        rec = payload.get("record")
        return ("record", rec if isinstance(rec, Mapping) else None)
    if kind in ("no-record", "no-store"):
        return str(kind), None
    return "record", payload


def transport_fetch_called(transport: Any) -> bool | None:
    """从页内传输事实里读 ``fetch_called`` —— 「请求到底发出去没有」。

    - ``True``：``fetch`` 被调用过（记录建了才调；见 :func:`_probe_start_js`）；
    - ``False``：记录建了但 ``fetch`` **没被调用** —— 请求压根没发出；
    - ``None``：观测读拿不到（``watch_index`` 缺失 / 抛错 / 形状不对）⇒ **不编**。

    这三个值必须保持三态：把 ``None`` 并进 ``False`` 会把"我没看到"说成
    "没有发生"，正是本项目明令禁止的那类推断（"看不清" ≠ "没做"）。
    """
    if not isinstance(transport, Mapping):
        return None
    meta = transport.get("meta")
    if not isinstance(meta, Mapping):
        return None
    flag = meta.get("fetch_called")
    return flag if isinstance(flag, bool) else None


def bridge_is_fixture(bridge: PageBridge) -> bool:
    return bool(getattr(bridge, "is_fixture", False))


def summarize_records(records: Iterable[BridgeRecord]) -> list[dict[str, Any]]:
    """给证据文件用的紧凑摘要（不回传任何凭证或页内敏感值）。"""
    out = []
    for r in records:
        d = r.as_dict()
        d["status"] = classify_record(r).value
        out.append(d)
    return out
