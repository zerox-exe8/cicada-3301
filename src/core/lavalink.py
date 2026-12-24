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
    total=12.0,
    connect=5.0,
    sock_read=8.0,
)

# Budget for a single player operation (skip / stop / move / close).
LAVALINK_OP_TIMEOUT = 8.0

# Budget for starting a track (play does a bit more work than skip).
LAVALINK_PLAY_TIMEOUT = 12.0

# Budget for the node websocket handshake (it shares the same session).
LAVALINK_CONNECT_TIMEOUT = 10.0

# Budget for Discord Voice Gateway + DAVE MLS handshake (channel.connect).
LAVALINK_VOICE_CONNECT_TIMEOUT = 12.0

# Overall budget for resolving a playable (search cascade across several
# strategies). Without this a single unresolvable track could keep the caller
# waiting for well over a minute.
LAVALINK_RESOLVE_TIMEOUT = 25.0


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
# straight to healthy fallback URIs instead of hammering a dead primary node.
_node_cooldowns: dict[str, float] = {}
_NODE_COOLDOWN_SECONDS: float = 90.0


def mark_node_unhealthy(uri: str, cooldown_seconds: float = _NODE_COOLDOWN_SECONDS) -> None:
    """Place a failing Lavalink URI into temporary cooldown so failover rotates away from it."""
    if uri:
        _node_cooldowns[uri.rstrip("/")] = time.monotonic() + cooldown_seconds


def clear_node_cooldown(uri: str) -> None:
    """Clear cooldown once a Lavalink URI connects cleanly."""
    if uri:
        _node_cooldowns.pop(uri.rstrip("/"), None)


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
        timeout_cfg = aiohttp.ClientTimeout(total=15.0, connect=8.0)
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


async def discover_working_node(timeout: float = 20.0) -> Optional[tuple[str, str]]:
    """
    Find the highest-scoring public Lavalink node that actually works right now.

    Every candidate is probed in parallel, so the whole scan costs about as much
    as the slowest single probe instead of the sum of all of them.
    """
    nodes = await fetch_public_nodes()
    if not nodes:
        return None

    results = await asyncio.gather(
        *[_score_node_capabilities(uri, pw, timeout=min(timeout, 8.5)) for uri, pw in nodes],
        return_exceptions=True,
    )

    alive: list[tuple[int, float, tuple[str, str]]] = []
    for pair, res in zip(nodes, results):
        if isinstance(res, tuple) and res[0]:
            alive.append((res[1], res[2], pair))

    if alive:
        alive.sort(key=lambda item: (-item[0], item[1]))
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
) -> bool:
    """
    Verify that a node's REST API actually answers.

    Accepts either an active ``wavelink.Node`` instance (or any object exposing
    ``uri`` and ``_session``), or a ``(uri, password)`` string pair.
    Returns True if the node is healthy and responsive, False otherwise.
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

    # Check active session validity when the node exposes a session_id.
    # Lavalink v4 `/v4/info` stays HTTP 200 even after a node restart or session expiry,
    # while `/v4/sessions/{id}/players` immediately reveals 404 Unknown Session.
    base_uri = str(getattr(target, "uri", "")).rstrip("/")
    session_id = getattr(target, "session_id", None)
    has_live_session = isinstance(session_id, str) and bool(session_id.strip())
    uri = (
        f"{base_uri}/v4/sessions/{session_id.strip()}/players"
        if has_live_session
        else f"{base_uri}/v4/info"
    )

    # `Node.headers` asserts that a client is attached, which is not the case for
    # a node that never finished connecting. Fall back to an empty header set:
    # the node then answers 401 instead of 200, which still proves the REST API
    # is responsive.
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
        return await asyncio.wait_for(_probe(), timeout=timeout)
    except Exception:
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
    score += max(0, 30 - int(latency_ms / 150.0))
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
            for _ in range(50):
                if node.status == wavelink.NodeStatus.CONNECTED:
                    break
                await asyncio.sleep(0.1)

            if node.status == wavelink.NodeStatus.CONNECTED:
                if await probe_node(node):
                    clear_node_cooldown(uri)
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
    if not cands and not (allow_discovery and Config.LAVALINK_AUTO_DISCOVER):
        logger.warning(
            "Lavalink credentials not configured (LAVALINK_URI / LAVALINK_PASSWORD unset) and "
            "LAVALINK_AUTO_DISCOVER is disabled. Audio streaming subsystem is inactive."
        )
        return None

    healthy_first = [pair for pair in cands if not is_node_in_cooldown(pair[0])]
    cooling_pass = [pair for pair in cands if is_node_in_cooldown(pair[0])]

    if len(healthy_first) > 1:
        probe_results = await asyncio.gather(
            *[_score_node_capabilities(u, pw, timeout=8.0) for u, pw in healthy_first],
            return_exceptions=True,
        )
        scored_alive: list[tuple[int, float, tuple[str, str]]] = []
        for pair, res in zip(healthy_first, probe_results):
            if isinstance(res, tuple) and res[0]:
                _, sc, ms, _ = res
                ws_verified.add(pair[0])
                scored_alive.append((sc, ms, pair))
            else:
                reason = res[3] if isinstance(res, tuple) else err_text(res) if isinstance(res, BaseException) else "probe failed"
                mark_node_unhealthy(pair[0])
                failures.append(f"{pair[0]} -> {reason}")
                logger.warning(f"Lavalink node {pair[0]} skipped during parallel preflight: {reason}")
        scored_alive.sort(key=lambda item: (-item[0], item[1]))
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
