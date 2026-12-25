"""
Kyro Discord Bot - Hardened Lavalink Node Factory
==================================================

Two problems are solved here.

**1. Unbounded HTTP calls.** Wavelink creates its own ``aiohttp.ClientSession``
with the library default timeout of **300 seconds**. Kyro awaits several
Lavalink REST calls directly (``skip``, ``play``, ``stop``, ``move_to``), so a
single slow or unreachable node used to freeze the whole music subsystem: the
awaiting command never returned and the per-guild locks stayed held for the
entire duration, making every later command wait behind it.

Every node Kyro creates goes through this module, so the transport always fails
fast instead of hanging.

**2. No failover.** A Lavalink node is a single point of failure: when it dies
the bot simply cannot play music. ``connect_lavalink_node`` therefore tries the
primary URI first and then any configured fallbacks.

Also note that ``wavelink.Pool.nodes`` returns a **copy** of the pool's internal
mapping, so ``Pool.nodes.clear()`` is a no-op and dead nodes would pile up in
the pool forever. ``discard_node`` removes them properly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Optional

import aiohttp
import wavelink

if TYPE_CHECKING:
    import discord

logger = logging.getLogger("Kyro.Lavalink")

# Total request budget, TCP connect budget and socket-read budget for every
# call made against the Lavalink REST API.
LAVALINK_HTTP_TIMEOUT = aiohttp.ClientTimeout(
    total=6.0,
    connect=3.0,
    sock_read=4.5,
)

# Budget for a single player operation (skip / stop / move / close).
LAVALINK_OP_TIMEOUT = 5.0

# Budget for starting a track (play does a bit more work than skip).
LAVALINK_PLAY_TIMEOUT = 6.0

# Budget for the node websocket handshake (it shares the same session).
LAVALINK_CONNECT_TIMEOUT = 5.5

# Budget for Discord Voice Gateway + DAVE MLS handshake (channel.connect).
LAVALINK_VOICE_CONNECT_TIMEOUT = 7.0

# Overall budget for resolving a playable (search cascade across several
# strategies). Without this a single unresolvable track could keep the caller
# waiting for well over a minute.
LAVALINK_RESOLVE_TIMEOUT = 8.0


class LavalinkUnavailable(RuntimeError):
    """Raised when no Lavalink node could be reached."""


def err_text(exc: BaseException) -> str:
    """
    Render an exception with a guaranteed non-empty description.

    Many transport exceptions carry an empty message (``TimeoutError``,
    ``ClientOSError``, ``KeyError`` ...), so ``str(exc)`` alone produces a
    completely useless incident report.

    The function is idempotent: an exception whose message already starts with
    its own class name is not prefixed a second time.
    """
    name = type(exc).__name__
    text = str(exc).strip()
    if not text:
        return name
    if text.startswith(name):
        return text
    return f"{name}: {text}"


def is_lavalink_404(exc: BaseException) -> bool:
    """Return True if an exception represents a Lavalink REST HTTP 404 (missing player/session)."""
    if getattr(exc, "status", None) == 404:
        return True
    if not isinstance(exc, wavelink.LavalinkException):
        return False
    low = err_text(exc).lower()
    return "status=404" in low or "not found" in low or "unknown session" in low


def is_session_expired_404(exc: BaseException) -> bool:
    """Return True specifically when Lavalink reports the entire node session ID is missing/expired."""
    if not is_lavalink_404(exc):
        return False
    low = err_text(exc).lower()
    if "unknown session" in low or "session not found" in low:
        return True
    return "session" in low and "player" not in low


# Built-in fallbacks removed for privacy & security: no unconfigured routing to third-party community nodes
BUILTIN_LAVALINK_FALLBACKS: list[tuple[str, str]] = []

# Per-node temporary cooldown after connection/REST failures so rapid failover jumps
# straight to healthy fallback URIs instead of hammering dead nodes on every ?play.
_node_cooldowns: dict[str, float] = {}
_NODE_COOLDOWN_SECONDS: float = 600.0

# Remember the last verified fast node (for auto-discover / reconnect fast path)
_last_working_node: Optional[tuple[str, str]] = None

# Short TTL cache for probe_node(node_obj) so connect_voice() doesn't pay an extra
# remote REST round-trip before every single voice join.
_node_probe_ok_until: dict[str, float] = {}
_NODE_PROBE_CACHE_TTL: float = 25.0

# Track HTTP 429 rate-limited nodes so NativeExtractor stops hammering them on every song
_node_rate_limited_until: dict[str, float] = {}


def mark_node_rate_limited(node_or_uri: Any, cooldown_seconds: float = 60.0) -> None:
    """Temporarily mark a Lavalink node as HTTP 429 rate-limited."""
    uri = node_or_uri if isinstance(node_or_uri, str) else getattr(node_or_uri, "uri", "")
    if uri:
        clean = str(uri).rstrip("/")
        _node_rate_limited_until[clean] = time.monotonic() + cooldown_seconds
        mark_node_unhealthy(clean, cooldown_seconds=cooldown_seconds)


def is_node_rate_limited(node_or_uri: Any) -> bool:
    """Return True if the Lavalink node is currently cooling down from HTTP 429."""
    uri = node_or_uri if isinstance(node_or_uri, str) else getattr(node_or_uri, "uri", "")
    if not uri:
        return False
    clean = str(uri).rstrip("/")
    deadline = _node_rate_limited_until.get(clean, 0.0)
    if deadline <= time.monotonic():
        _node_rate_limited_until.pop(clean, None)
        return False
    return True


def mark_node_unhealthy(uri: str, cooldown_seconds: float = _NODE_COOLDOWN_SECONDS) -> None:
    """Place a failing Lavalink URI into temporary cooldown so failover rotates away from it."""
    if uri:
        clean = uri.rstrip("/")
        _node_cooldowns[clean] = time.monotonic() + cooldown_seconds
        _node_probe_ok_until.pop(clean, None)
        global _last_working_node
        if _last_working_node and _last_working_node[0].rstrip("/") == clean:
            _last_working_node = None


def clear_node_cooldown(uri: str) -> None:
    """Clear cooldown once a Lavalink URI connects cleanly."""
    if uri:
        clean = uri.rstrip("/")
        _node_cooldowns.pop(clean, None)
        _node_probe_ok_until[clean] = time.monotonic() + _NODE_PROBE_CACHE_TTL


def is_node_in_cooldown(uri: str) -> bool:
    """Return True if a Lavalink URI recently failed and is still cooling down."""
    deadline = _node_cooldowns.get(uri.rstrip("/"), 0.0)
    if deadline <= time.monotonic():
        _node_cooldowns.pop(uri.rstrip("/"), None)
        return False
    return True


def report_node_failure(node_or_uri: Any, cooldown_seconds: float = _NODE_COOLDOWN_SECONDS) -> None:
    """Mark an active wavelink.Node or URI string unhealthy after DAVE 4017 or stream failure."""
    uri = node_or_uri if isinstance(node_or_uri, str) else getattr(node_or_uri, "uri", "")
    if uri:
        mark_node_unhealthy(str(uri), cooldown_seconds=cooldown_seconds)


def candidates() -> list[tuple[str, str]]:
    """Return the primary Lavalink URI first, then any configured fallbacks, then built-in resilient nodes."""
    from src.core.config import Config

    result: list[tuple[str, str]] = []
    primary = (Config.LAVALINK_URI or "").strip()
    if primary:
        result.append((primary, Config.LAVALINK_PASSWORD))

    for raw in (Config.LAVALINK_FALLBACK_URIS or "").split(","):
        raw_clean = raw.strip()
        if not raw_clean:
            continue
        if "|" in raw_clean:
            uri, pw = raw_clean.split("|", 1)
            uri, pw = uri.strip(), pw.strip()
        else:
            uri, pw = raw_clean, Config.LAVALINK_PASSWORD
        if uri and all(uri != known for known, _ in result):
            result.append((uri, pw))

    # Append built-in verified fallbacks so Render always has live nodes without manual .env updates
    for uri, pw in BUILTIN_LAVALINK_FALLBACKS:
        if uri and all(uri != known for known, _ in result):
            result.append((uri, pw))

    return result


def create_lavalink_node(
    uri: str,
    password: str,
    *,
    inactive_player_timeout: int = 300,
) -> wavelink.Node:
    """Create a Wavelink node whose HTTP transport can never block for minutes."""
    session = aiohttp.ClientSession(timeout=LAVALINK_HTTP_TIMEOUT)
    return wavelink.Node(
        uri=uri,
        password=password,
        session=session,
        inactive_player_timeout=inactive_player_timeout,
    )


def _pool_nodes_dict() -> Optional[dict]:
    """Return the wavelink pool's real internal node mapping (if it can be found).

    ``Pool.nodes`` returns a *copy*, so ``Pool.nodes.clear()`` is a no-op and dead
    nodes would accumulate in the pool forever.
    """
    pool = wavelink.Pool
    for name in dir(pool):
        if name.endswith("__nodes"):
            value = getattr(pool, name, None)
            if isinstance(value, dict):
                return value
    return None


def discard_node(node: Any) -> None:
    """Remove a node from the wavelink pool (safety net for a failed close)."""
    pool_nodes = _pool_nodes_dict()
    if pool_nodes is not None:
        identifier = getattr(node, "identifier", None)
        if identifier is not None:
            pool_nodes.pop(identifier, None)


async def close_node(node: Any) -> None:
    """Close a node, drop it from the pool and release its HTTP session."""
    try:
        # Safely detach players so closing the node transport does NOT force-disconnect
        # the bot from Discord voice channels on Discord Gateway!
        if hasattr(node, "_players") and isinstance(node._players, dict):
            node._players.clear()
        # `eject=True` makes wavelink remove the node from its pool itself.
        await asyncio.wait_for(node.close(eject=True), timeout=LAVALINK_OP_TIMEOUT)
    except Exception as close_err:
        logger.debug(f"Node close notice: {close_err}")

    # Wavelink only closes the aiohttp session when a websocket was created, so a
    # connection attempt that failed before the handshake would leak its session.
    session = getattr(node, "_session", None)
    if session is not None and not getattr(session, "closed", False):
        try:
            await session.close()
        except Exception as sess_err:
            logger.debug(f"Session close notice: {sess_err}")

    discard_node(node)


async def close_pool_nodes() -> None:
    """Close every node in the pool and drop it from the pool."""
    for node in list(wavelink.Pool.nodes.values()):
        await close_node(node)


# ── Public node discovery ──
#
# Community Lavalink nodes come and go, and most of them have a broken
# websocket (the handshake is rejected with HTTP 400 by a proxy, or the node
# closes the socket before sending its 'ready' op). Because the audio session
# is only created through that websocket, a broken node means the bot cannot
# play anything at all - even though the REST API still answers and song
# searches keep working.
#
# The directory below is refreshed every few minutes by its maintainers and only
# lists nodes that were online at that moment. Kyro probes the entries itself
# and only ever uses a node that passed the full check.

_public_nodes_cache: tuple[float, list[tuple[str, str]]] | None = None
_PUBLIC_NODE_CACHE_TTL = 900.0  # 15 minutes


async def fetch_public_nodes(limit: int = 30) -> list[tuple[str, str]]:
    """
    Fetch the community Lavalink directory and return (uri, password) pairs.

    Results are cached for a while so a failing node does not hammer the
    directory API on every heal attempt.
    """
    global _public_nodes_cache

    from src.core.config import Config

    now = time.time()
    if _public_nodes_cache and now - _public_nodes_cache[0] < _PUBLIC_NODE_CACHE_TTL:
        return _public_nodes_cache[1][:limit]

    url = (Config.LAVALINK_PUBLIC_LIST_URL or "").strip()
    if not url:
        return []

    try:
        timeout_cfg = aiohttp.ClientTimeout(total=5.0, connect=3.0)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    logger.warning(f"Lavalink node directory returned HTTP {resp.status}")
                    return []
                raw = await resp.text()
                entries = json.loads(raw)
    except Exception as e:
        logger.warning(f"Could not fetch the Lavalink node directory: {err_text(e)}")
        return []

    nodes: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        version = entry.get("version") or entry.get("restVersion")
        if version not in ("v4", "4"):
            continue
        host = (entry.get("host") or "").strip()
        if not host:
            continue
        port = entry.get("port") or 2333
        secure = bool(entry.get("secure"))
        scheme = "https" if secure else "http"
        uri = f"{scheme}://{host}:{port}"
        if uri in seen:
            continue
        seen.add(uri)
        nodes.append((uri, entry.get("password") or "youshallnotpass"))

    logger.info(f"Lavalink node directory returned {len(nodes)} v4 node(s).")
    _public_nodes_cache = (now, nodes)
    return nodes[:limit]


async def _race_fastest_nodes(
    node_pairs: list[tuple[str, str]],
    *,
    timeout: float = 4.5,
    grace_seconds: float = 0.5,
) -> tuple[list[tuple[int, float, tuple[str, str]]], list[tuple[tuple[str, str], str]]]:
    """Probe nodes in parallel and stop waiting once fast healthy nodes respond.

    Avoids blocking for the full timeout on dead/slow nodes (previously `asyncio.gather`
    stalled until the slowest 8s dead node timed out before connecting to a 1.8s winner).
    """
    if not node_pairs:
        return [], []

    task_map: dict[asyncio.Task[Any], tuple[str, str]] = {
        asyncio.create_task(_score_node_capabilities(u, pw, timeout=timeout)): (u, pw)
        for u, pw in node_pairs
    }
    pending: set[asyncio.Task[Any]] = set(task_map.keys())
    alive: list[tuple[int, float, tuple[str, str]]] = []
    failed: list[tuple[tuple[str, str], str]] = []
    stop_at: Optional[float] = None

    try:
        while pending:
            wait_budget: Optional[float] = None
            if stop_at is not None:
                wait_budget = max(0.0, stop_at - time.monotonic())
                if wait_budget <= 0.0:
                    break
            done, pending = await asyncio.wait(
                pending,
                timeout=wait_budget,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                break
            for t in done:
                pair = task_map[t]
                try:
                    res = t.result()
                except Exception as exc:
                    failed.append((pair, err_text(exc)))
                    continue
                if isinstance(res, tuple) and res[0]:
                    alive.append((res[1], res[2], pair))
                    if stop_at is None:
                        # Short grace window so a slightly slower higher-scoring node can still win
                        stop_at = time.monotonic() + grace_seconds
                else:
                    reason = res[3] if isinstance(res, tuple) else "probe failed"
                    failed.append((pair, reason))
    finally:
        for p_task in pending:
            p_task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    alive.sort(key=lambda item: (-item[0], item[1]))
    return alive, failed


async def discover_working_node(timeout: float = 4.5) -> Optional[tuple[str, str]]:
    """
    Find the fastest, highest-scoring public Lavalink node that actually works right now.

    Stops waiting shortly after the first healthy node answers instead of stalling
    on dead/overloaded entries in the directory.
    """
    nodes = await fetch_public_nodes()
    if not nodes:
        return None

    alive, _ = await _race_fastest_nodes(nodes, timeout=min(timeout, 4.5), grace_seconds=0.6)
    if alive:
        chosen_uri, chosen_pw = alive[0][2]
        logger.info(
            f"Discovered a working public Lavalink node: {chosen_uri} "
            f"(score={alive[0][0]}, latency={alive[0][1]:.0f}ms)"
        )
        return chosen_uri, chosen_pw

    logger.warning("No public Lavalink node passed the full health check.")
    return None


async def probe_node(
    target: Any,
    password_or_timeout: Any = None,
    timeout: float = 6.0,
    user_id: str = "100000000000000001",
    force_fresh: bool = False,
) -> bool:
    """
    Verify that a node's REST API actually answers.

    Accepts either an active ``wavelink.Node`` instance (or any object exposing
    ``uri`` and ``_session``), or a ``(uri, password)`` string pair.
    Returns True if the node is healthy and responsive, False otherwise.
    Uses a short TTL cache for active node objects unless ``force_fresh=True``.
    """
    if isinstance(target, str):
        password = str(password_or_timeout) if password_or_timeout is not None else ""
        ok, _ = await probe_candidate_node(target, password, timeout=timeout, user_id=user_id)
        return ok

    if isinstance(password_or_timeout, (int, float)):
        timeout = float(password_or_timeout)

    session = getattr(target, "_session", None)
    if session is None or getattr(session, "closed", False):
        return False

    base_uri = str(getattr(target, "uri", "")).rstrip("/")
    if not force_fresh and base_uri:
        cached_until = _node_probe_ok_until.get(base_uri, 0.0)
        if time.monotonic() < cached_until:
            return True

    # Check active session validity when the node exposes a session_id.
    # Lavalink v4 `/v4/info` stays HTTP 200 even after a node restart or session expiry,
    # while `/v4/sessions/{id}/players` immediately reveals 404 Unknown Session.
    session_id = getattr(target, "session_id", None)
    has_live_session = isinstance(session_id, str) and bool(session_id.strip())
    uri = (
        f"{base_uri}/v4/sessions/{session_id.strip()}/players"
        if has_live_session
        else f"{base_uri}/v4/info"
    )

    try:
        headers = target.headers
    except Exception:
        headers = {}

    async def _probe() -> bool:
        async with session.get(uri, headers=headers) as resp:
            await resp.read()
            if has_live_session and resp.status == 404:
                return False
            return resp.status < 500

    try:
        ok = await asyncio.wait_for(_probe(), timeout=timeout)
        if base_uri:
            if ok:
                _node_probe_ok_until[base_uri] = time.monotonic() + _NODE_PROBE_CACHE_TTL
            else:
                _node_probe_ok_until.pop(base_uri, None)
        return ok
    except Exception:
        if base_uri:
            _node_probe_ok_until.pop(base_uri, None)
        return False


def _ws_url(uri: str) -> str:
    """Build the websocket URL for a Lavalink node URI."""
    url = uri.rstrip("/")
    if url.startswith("https://"):
        url = "wss://" + url[len("https://"):]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://"):]
    return url + "/v4/websocket"


async def check_websocket(
    uri: str,
    password: str,
    timeout: float = 8.0,
    user_id: str = "100000000000000001",
) -> tuple[bool, str]:
    """
    Verify that a node accepts a WebSocket upgrade before we rely on it.

    Wavelink swallows the handshake error and leaves the node in CONNECTING
    forever, so without this pre-flight the only symptom is a vague timeout.
    A reverse proxy that does not forward the Upgrade headers answers with
    HTTP 400, a wrong password with 401/403 - both are actionable.

    The ``User-Id`` header is mandatory: some nodes reject the handshake with
    401 when it is missing, even though the password is correct.
    """
    headers = {
        "Authorization": password,
        "User-Id": str(user_id),
        "Client-Name": "Wavelink/3.5.2",
    }
    try:
        timeout_cfg = aiohttp.ClientTimeout(total=timeout, connect=timeout)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            async with session.ws_connect(
                _ws_url(uri),
                headers=headers,
            ):
                return True, "websocket handshake ok"
    except aiohttp.WSServerHandshakeError as e:
        return False, f"websocket rejected with HTTP {e.status}"
    except asyncio.TimeoutError:
        return False, "websocket handshake timed out"
    except Exception as e:
        return False, err_text(e)


async def probe_candidate_node(
    uri: str,
    password: str,
    timeout: float = 8.0,
    user_id: str = "100000000000000001",
) -> tuple[bool, str]:
    """
    Fully verify a Lavalink node: websocket 'ready' + REST + YouTube source.

    The handshake alone is not enough. A Lavalink node closes the connection
    right after the upgrade unless the ``User-Id`` header is present, and the
    session (which holds the players) is only created when the node sends its
    ``ready`` op. A node that answers the handshake but never sends ``ready``
    cannot play anything.
    """
    headers = {
        "Authorization": password,
        # Lavalink closes the socket without this header, and it also rejects
        # non-snowflake values, so a realistic id is used for the probe.
        "User-Id": str(user_id),
        "Client-Name": "Wavelink/3.5.2",
    }
    try:
        timeout_cfg = aiohttp.ClientTimeout(total=timeout, connect=timeout)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            try:
                async with session.ws_connect(_ws_url(uri), headers=headers) as ws:
                    ready_found = False
                    start_t = time.monotonic()
                    while time.monotonic() - start_t < timeout:
                        msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
                        if msg.type is not aiohttp.WSMsgType.TEXT:
                            break
                        try:
                            payload = json.loads(msg.data)
                        except Exception:
                            break
                        op = payload.get("op")
                        if op == "ready":
                            ready_found = True
                            break
                        elif op == "stats":
                            continue
                        else:
                            break
                    if not ready_found:
                        return False, "websocket did not deliver 'ready' op"
            except aiohttp.WSServerHandshakeError as e:
                return False, f"websocket rejected with HTTP {e.status}"
            except asyncio.TimeoutError:
                return False, "websocket handshake timed out"
            except Exception as e:
                return False, err_text(e)

            # The REST API must answer too and expose the YouTube source.
            try:
                async with session.get(
                    f"{uri.rstrip('/')}/v4/info", headers=headers, timeout=timeout
                ) as resp:
                    if resp.status != 200:
                        return False, f"REST /v4/info returned HTTP {resp.status}"
                    info = json.loads(await resp.text())
            except asyncio.TimeoutError:
                return False, "REST API timed out"
            except Exception as e:
                return False, f"REST {err_text(e)}"

            sources = info.get("sourceManagers") or []
            plugins = [p.get("name") for p in (info.get("plugins") or []) if isinstance(p, dict)]
            has_youtube = "youtube" in sources or any("youtube" in str(p).lower() for p in plugins)
            if not has_youtube:
                return False, "node has no YouTube source"

            # Fast test track check: confirm at least one search source answers without error
            try:
                import urllib.parse
                any_source_ok = False
                last_src_err = False
                for probe_id in ("ytmsearch:faded", "dzsearch:faded", "scsearch:faded"):
                    test_url = f"{uri.rstrip('/')}/v4/loadtracks?identifier=" + urllib.parse.quote(probe_id)
                    async with session.get(test_url, headers=headers, timeout=min(timeout, 5.0)) as track_resp:
                        if track_resp.status == 200:
                            track_data = json.loads(await track_resp.text())
                            if track_data.get("loadType") != "error":
                                any_source_ok = True
                                break
                            last_src_err = True
                if last_src_err and not any_source_ok:
                    return False, "node audio sources returned error"
            except Exception as test_err:
                logger.debug(f"Test track check notice: {test_err}")

            return True, "node is fully operational"

    except Exception as e:
        return False, err_text(e)


async def _score_node_capabilities(
    uri: str,
    password: str,
    timeout: float = 8.0,
    user_id: str = "100000000000000001",
) -> tuple[bool, int, float, str]:
    """Quickly verify websocket 'ready' + /v4/info and score node for DAVE + multi-source support."""
    headers = {
        "Authorization": password,
        "User-Id": str(user_id),
        "Client-Name": "Wavelink/3.5.2",
    }
    t0 = time.monotonic()
    try:
        timeout_cfg = aiohttp.ClientTimeout(total=timeout, connect=min(timeout, 3.5))
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            async with session.ws_connect(_ws_url(uri), headers=headers) as ws:
                ready_found = False
                while time.monotonic() - t0 < timeout:
                    msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
                    if msg.type is not aiohttp.WSMsgType.TEXT:
                        break
                    payload = json.loads(msg.data)
                    op = payload.get("op")
                    if op == "ready":
                        ready_found = True
                        break
                    if op != "stats":
                        break
                if not ready_found:
                    return False, 0, 9999.0, "websocket did not deliver 'ready' op"

            async with session.get(f"{uri.rstrip('/')}/v4/info", headers=headers, timeout=timeout) as resp:
                if resp.status != 200:
                    return False, 0, 9999.0, f"REST /v4/info returned HTTP {resp.status}"
                info = json.loads(await resp.text())
    except aiohttp.WSServerHandshakeError as e:
        return False, 0, 9999.0, f"websocket rejected with HTTP {e.status}"
    except asyncio.TimeoutError:
        return False, 0, 9999.0, "node handshake timed out"
    except Exception as e:
        return False, 0, 9999.0, err_text(e)

    latency_ms = (time.monotonic() - t0) * 1000.0
    sources = {str(s).lower() for s in (info.get("sourceManagers") or [])}
    plugins = {
        str(p.get("name") or "").lower()
        for p in (info.get("plugins") or [])
        if isinstance(p, dict)
    }
    semver = str((info.get("version") or {}).get("semver") or "")

    score = 100
    is_dave_ready = ("marian" in plugins) or semver.startswith(("4.2.", "4.3.", "4.4.", "4.5.", "5."))
    if is_dave_ready:
        score += 60
    if "lavasrc-plugin" in plugins or ("deezer" in sources and "spotify" in sources):
        score += 45
    if "youtube" in sources:
        score += 15
    if "soundcloud" in sources:
        score += 10
    if "jiosaavn" in sources or "jiosaavn-plugin" in plugins:
        score += 5
    # Strongly reward genuinely low-latency nodes so a 5s+ overloaded node never beats a <2s node
    score += max(0, 60 - int(latency_ms / 100.0))
    return True, score, latency_ms, "ready"


async def connect_lavalink_node(
    bot: Optional["discord.Client"] = None,
    *,
    inactive_player_timeout: Optional[int] = None,
    allow_discovery: bool = True,
) -> Optional[wavelink.Node]:
    """
    Connect to the healthiest, fastest DAVE-ready Lavalink/NodeLink/Marian node.

    Probes non-cooling configured candidates in parallel so a single dead primary
    never wastes 8-10s sequentially, and ranks alive nodes by DAVE + multi-source support.
    """
    from src.core.config import Config

    effective_timeout = int(
        inactive_player_timeout
        if inactive_player_timeout is not None
        else getattr(Config, "LAVALINK_INACTIVE_PLAYER_TIMEOUT", 1800)
    )
    failures: list[str] = []
    tried: set[str] = set()
    ws_verified: set[str] = set()

    async def _try(uri: str, password: str) -> Optional[wavelink.Node]:
        if uri in tried:
            return None
        tried.add(uri)

        if uri not in ws_verified:
            ws_ok, ws_reason = await check_websocket(uri, password)
            if not ws_ok:
                mark_node_unhealthy(uri)
                failures.append(f"{uri} -> {ws_reason}")
                logger.warning(f"Lavalink node {uri} unusable: {ws_reason}")
                return None

        node = create_lavalink_node(
            uri,
            password,
            inactive_player_timeout=effective_timeout,
        )
        reason: Optional[str] = None
        try:
            await asyncio.wait_for(
                wavelink.Pool.connect(nodes=[node], client=bot),
                timeout=LAVALINK_CONNECT_TIMEOUT,
            )
        except Exception as e:
            reason = err_text(e)
        else:
            for _ in range(25):
                if node.status == wavelink.NodeStatus.CONNECTED:
                    break
                await asyncio.sleep(0.1)

            if node.status == wavelink.NodeStatus.CONNECTED:
                if await probe_node(node, force_fresh=True):
                    clear_node_cooldown(uri)
                    global _last_working_node
                    _last_working_node = (uri, password)
                    logger.info(f"Connected to Lavalink node {uri}")
                    return node
                reason = "REST API unresponsive"
            else:
                reason = f"status={getattr(node.status, 'name', node.status)}"

        await close_node(node)
        mark_node_unhealthy(uri)
        failures.append(f"{uri} -> {reason}")
        logger.warning(f"Lavalink node {uri} could not be used: {reason}")
        return None

    cands = candidates()
    if _last_working_node and not is_node_in_cooldown(_last_working_node[0]):
        if all(_last_working_node[0] != u for u, _ in cands):
            cands = [_last_working_node, *cands]
        else:
            cands = [_last_working_node, *[p for p in cands if p[0] != _last_working_node[0]]]

    if not cands and not (allow_discovery and Config.LAVALINK_AUTO_DISCOVER):
        logger.warning(
            "Lavalink credentials not configured (LAVALINK_URI / LAVALINK_PASSWORD unset) and "
            "LAVALINK_AUTO_DISCOVER is disabled. Audio streaming subsystem is inactive."
        )
        return None

    # Fast path: try the previously verified working node immediately without re-scanning
    if _last_working_node and not is_node_in_cooldown(_last_working_node[0]):
        fast_node = await _try(*_last_working_node)
        if fast_node is not None:
            return fast_node

    healthy_first = [pair for pair in cands if not is_node_in_cooldown(pair[0]) and pair[0] not in tried]
    cooling_pass = [pair for pair in cands if is_node_in_cooldown(pair[0]) and pair[0] not in tried]

    if len(healthy_first) > 1:
        scored_alive, failed_probes = await _race_fastest_nodes(
            healthy_first,
            timeout=5.0,
            grace_seconds=0.6,
        )
        for pair, reason in failed_probes:
            mark_node_unhealthy(pair[0])
            failures.append(f"{pair[0]} -> {reason}")
            logger.warning(f"Lavalink node {pair[0]} skipped during parallel preflight: {reason}")
        for _, _, pair in scored_alive:
            ws_verified.add(pair[0])
        ordered_candidates = [item[2] for item in scored_alive] + cooling_pass
    else:
        ordered_candidates = healthy_first + cooling_pass

    for uri, password in ordered_candidates:
        node = await _try(uri, password)
        if node is not None:
            return node

    if allow_discovery and Config.LAVALINK_AUTO_DISCOVER:
        discovered = await discover_working_node()
        if discovered is not None:
            node = await _try(*discovered)
            if node is not None:
                return node

    detail = "; ".join(failures) if failures else "no URI configured"
    logger.warning(f"No reachable Lavalink node ({detail}). Falling back to direct engine when needed.")
    return None
