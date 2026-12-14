"""
Tests for core `HTTPThrottle`/`WebSocketThrottle` behavior: initialization, enable/disable,
`update_*` methods, and end-to-end throttling across all backend implementations.
"""

import asyncio
import sys
import typing
from itertools import repeat

import anyio
import pytest

if sys.version_info < (3, 11):
    from httpx import Response
else:
    from httpx2 import Response

from starlette.exceptions import HTTPException
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket, WebSocketDisconnect

from tests.conftest import BackendGen
from tests.frameworks import (
    ASGIFramework,
    HTTPRoute,
    WSRoute,
)
from tests.utils import (
    default_client_identifier,
    make_client,
    requires_throttle_type,
    unlimited_identifier,
)
from traffik import strategies
from traffik.backends.inmemory import InMemoryBackend
from traffik.headers import DEFAULT_HEADERS_ALWAYS
from traffik.rates import Rate
from traffik.registry import ThrottleRegistry
from traffik.strategies.sliding_window import SlidingWindowLogStrategy
from traffik.throttles import (
    HTTPThrottle,
    Throttle,
    WebSocketThrottle,
    get_wait,
    is_throttled,
)

pytestmark = [pytest.mark.anyio, pytest.mark.throttle]


@requires_throttle_type
class TestThrottleBasic:
    async def test_throttle_initialization(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        with pytest.raises(ValueError):
            throttle_type(
                "test-init-1", rate=Rate(limit=-1), registry=ThrottleRegistry()
            )

        async def throttled_handler(
            connection: HTTPConnection, wait_ms: float, *args, **kwargs
        ) -> None:
            return

        # Opened inline (not via a fixture) so the ambient backend context and the
        # throttle construction below run in the same task -- see module docstring
        # in test_throttle_cost.py for why that distinction matters here.
        async with inmemory_backend(close_on_exit=True):
            throttle = throttle_type(
                "test-init-2",
                rate=Rate(limit=2, milliseconds=10, seconds=50, minutes=2, hours=1),
                handle_throttled=throttled_handler,
                registry=ThrottleRegistry(),
            )
            time_in_ms = 10 + (50 * 1000) + (2 * 60 * 1000) + (1 * 3600 * 1000)
            assert throttle.rate.expire == time_in_ms  # type: ignore[union-attr]
            assert throttle.backend is inmemory_backend
            assert throttle.identifier is inmemory_backend.identifier
            assert throttle.handle_throttled is not inmemory_backend.handle_throttled

    async def test_throttle_is_disabled_default_false(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="dis-default",
            rate="5/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        assert throttle.is_disabled is False

    async def test_throttle_disable_sets_flag(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="dis-flag",
            rate="5/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        await throttle.disable()
        assert throttle.is_disabled is True

    async def test_throttle_enable_clears_flag(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="dis-enable",
            rate="5/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        await throttle.disable()
        await throttle.enable()
        assert throttle.is_disabled is False

    async def test_update_rate_string(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-rate-str",
            rate="5/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        await throttle.update_rate("100/s")
        assert throttle.rate == Rate.parse("100/s")
        assert throttle._uses_rate_func is False

    async def test_update_rate_rate_object(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-rate-obj",
            rate="5/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        new_rate = Rate.parse("200/h")
        await throttle.update_rate(new_rate)
        assert throttle.rate is new_rate
        assert throttle._uses_rate_func is False

    async def test_update_rate_callable(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-rate-fn",
            rate="5/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )

        async def dynamic_rate(
            connection: HTTPConnection, context: typing.Optional[dict[str, typing.Any]]
        ):
            return Rate.parse("50/min")

        await throttle.update_rate(dynamic_rate)
        assert throttle._uses_rate_func is True

    async def test_update_cost_static(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-cost",
            rate="10/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        await throttle.update_cost(3)
        assert throttle.cost == 3
        assert throttle._uses_cost_func is False

    async def test_update_cost_callable(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-cost-fn",
            rate="10/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )

        async def dynamic_cost(
            connection: HTTPConnection, context: typing.Optional[dict[str, typing.Any]]
        ):
            return 5

        await throttle.update_cost(dynamic_cost)
        assert throttle._uses_cost_func is True

    async def test_update_min_wait_period(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-mwp",
            rate="10/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        await throttle.update_min_wait_period(500)
        assert throttle.min_wait_period == 500
        await throttle.update_min_wait_period(None)
        assert throttle.min_wait_period is None

    async def test_update_identifier(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-ident",
            rate="10/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )

        async def new_identifier(connection: HTTPConnection):
            return "custom-id"

        await throttle.update_identifier(new_identifier)
        assert throttle.identifier is new_identifier

    async def test_update_headers_none_clears(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-hdrs",
            rate="10/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
            headers=DEFAULT_HEADERS_ALWAYS,
        )
        await throttle.update_headers(None)
        assert len(throttle._headers) == 0

    async def test_update_strategy(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-strategy",
            rate="10/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        new_strategy = SlidingWindowLogStrategy()
        await throttle.update_strategy(new_strategy)
        assert throttle.strategy is new_strategy

    async def test_update_backend(
        self,
        inmemory_backend: InMemoryBackend,
        throttle_type: type[Throttle[HTTPConnection]],
    ) -> None:
        throttle = throttle_type(
            uid="upd-backend",
            rate="10/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        new_backend = InMemoryBackend(persistent=False)
        await throttle.update_backend(new_backend)
        assert throttle.backend is new_backend


class TestConnectionIdentifierContext:
    """
    Tests for `ConnectionIdentifier` supporting both the legacy `(connection)`
    form and the new context-aware `(connection, context: typing.Optional[dict[str, typing.Any]])` form.
    """

    async def test_legacy_one_arg_identifier_still_works(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        seen_ids = []

        async def legacy_identifier(connection: HTTPConnection) -> str:
            return "legacy-id"

        throttle = HTTPThrottle(
            uid="ident-legacy",
            rate="10/min",
            identifier=legacy_identifier,
            cache_ids=False,
            registry=ThrottleRegistry(),
        )
        assert throttle._uses_identifier_context is False

        async def endpoint(request: Request) -> JSONResponse:
            backend = throttle.get_backend(request)
            connection_id = await throttle.get_connection_id(request, backend)  # type: ignore[arg-type]
            seen_ids.append(connection_id)
            return JSONResponse({"ok": True})

        app = web_framework.build_app(
            http_routes=[HTTPRoute("/legacy", endpoint)],
            lifespan=inmemory_backend.lifespan,
        )
        async with make_client(app, base_url="http://0.0.0.0") as client:
            response = await client.get("/legacy")
            assert response.status_code == 200

        assert seen_ids == ["legacy-id"]

    async def test_context_aware_identifier_receives_effective_context(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        received_contexts = []

        async def context_identifier(
            connection: HTTPConnection, context: typing.Optional[dict[str, typing.Any]]
        ) -> str:
            received_contexts.append(dict(context) if context else context)
            tenant = context.get("tenant") if context else None
            return f"tenant:{tenant}"

        throttle = HTTPThrottle(
            uid="ident-context",
            rate="10/min",
            identifier=context_identifier,
            cache_ids=False,
            context={"scope": "api"},
            registry=ThrottleRegistry(),
        )
        assert throttle._uses_identifier_context is True

        async def endpoint(request: Request) -> JSONResponse:
            await throttle(request, context={"tenant": "acme"})
            return JSONResponse({"ok": True})

        app = web_framework.build_app(
            http_routes=[HTTPRoute("/ctx", endpoint)],
            lifespan=inmemory_backend.lifespan,
        )
        async with make_client(app, base_url="http://0.0.0.0") as client:
            response = await client.get("/ctx")
            assert response.status_code == 200

        # Effective context should be the throttle's default context merged
        # with the per-call context - same semantics as rate/cost callbacks.
        assert received_contexts == [{"scope": "api", "tenant": "acme"}]

    async def test_default_identifier_unchanged(
        self, inmemory_backend: InMemoryBackend
    ) -> None:
        """The backend's default identifier keeps using the legacy one-arg path."""
        throttle = HTTPThrottle(
            uid="ident-default",
            rate="10/min",
            backend=inmemory_backend,
            registry=ThrottleRegistry(),
        )
        assert throttle._uses_identifier_context is False
        assert throttle.identifier is inmemory_backend.identifier

    async def test_context_merging_matches_rate_cost_semantics(
        self, inmemory_backend: InMemoryBackend
    ) -> None:
        """
        Per-call context should override matching default-context keys and
        leave the rest intact, exactly like the merged context passed to
        rate/cost callbacks.
        """
        seen: dict = {}

        async def context_identifier(
            connection: HTTPConnection, context: typing.Optional[dict[str, typing.Any]]
        ) -> str:
            seen.update(context or {})
            return "x"

        async def rate_func(
            connection: HTTPConnection, context: typing.Optional[dict[str, typing.Any]]
        ) -> Rate:
            seen["rate_saw_scope"] = context.get("scope") if context else None
            return Rate.parse("10/min")

        throttle = HTTPThrottle(
            uid="ident-merge",
            rate=rate_func,
            backend=inmemory_backend,
            identifier=context_identifier,
            context={"scope": "default-scope", "region": "us"},
            cache_ids=False,
            registry=ThrottleRegistry(),
        )

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/merge",
            "client": ("1.2.3.4", 1234),
            "headers": [],
        }
        request = Request(scope)
        async with inmemory_backend(persistent=False, close_on_exit=True):
            await throttle(request, context={"scope": "override-scope"})

        assert seen["scope"] == "override-scope"
        assert seen["region"] == "us"
        assert seen["rate_saw_scope"] == "override-scope"

    async def test_identifier_dispatch_selects_correct_signature(
        self, inmemory_backend: InMemoryBackend
    ) -> None:
        """The initialization-time flag correctly gates which call shape is used."""
        one_arg_calls = []
        two_args_calls = []

        async def one_arg(connection: HTTPConnection) -> str:
            one_arg_calls.append(connection)
            return "one"

        async def two_args(
            connection: HTTPConnection, context: typing.Optional[dict[str, typing.Any]]
        ) -> str:
            two_args_calls.append((connection, context))
            return "two"

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/dispatch",
            "client": ("1.2.3.4", 1234),
            "headers": [],
        }
        request = Request(scope)

        throttle_1 = HTTPThrottle(
            uid="dispatch-one",
            rate="10/min",
            backend=inmemory_backend,
            identifier=one_arg,
            cache_ids=False,
            registry=ThrottleRegistry(),
        )
        await throttle_1.get_connection_id(request, inmemory_backend, {"x": 1})
        assert len(one_arg_calls) == 1
        assert len(two_args_calls) == 0

        throttle_2 = HTTPThrottle(
            uid="dispatch-two",
            rate="10/min",
            backend=inmemory_backend,
            identifier=two_args,
            cache_ids=False,
            registry=ThrottleRegistry(),
        )
        await throttle_2.get_connection_id(request, inmemory_backend, {"x": 1})
        assert len(two_args_calls) == 1

    async def test_signature_detection_happens_at_init_not_per_request(
        self, inmemory_backend: InMemoryBackend, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        `inspect.signature` must not be called on the request/throttle hot
        path - only once, during `Throttle.__init__` (and `update_identifier`).
        """
        import inspect

        async def context_identifier(
            connection: HTTPConnection, context: typing.Optional[dict[str, typing.Any]]
        ) -> str:
            return "x"

        call_count = 0
        real_signature = inspect.signature

        def counting_signature(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return real_signature(*args, **kwargs)

        monkeypatch.setattr(inspect, "signature", counting_signature)

        throttle = HTTPThrottle(
            uid="ident-init-detect",
            rate="10/min",
            backend=inmemory_backend,
            identifier=context_identifier,
            cache_ids=False,
            registry=ThrottleRegistry(),
        )
        calls_after_init = call_count

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/detect",
            "client": ("1.2.3.4", 1234),
            "headers": [],
        }
        request = Request(scope)
        for _ in range(25):
            await throttle.get_connection_id(request, inmemory_backend, {"x": 1})

        assert call_count == calls_after_init, (
            "inspect.signature was called on the hot path - "
            "identifier signature detection must happen only at init time"
        )


async def test_disabled_http_throttle_skips_hit() -> None:
    """A disabled throttle passes all requests through, even past the rate limit.

    No app needed. `.hit()` just needs *some* `HTTPConnection` to key off of.
    """
    throttle = HTTPThrottle(
        uid="dis-skip-hit",
        rate="1/min",
        backend=InMemoryBackend(),
        identifier=default_client_identifier,
    )
    await throttle.disable()

    request = Request(
        scope={
            "type": "http",
            "method": "GET",
            "path": "/test",
            "query_string": b"",
            "headers": [],
        }
    )
    for _ in range(5):
        result = await throttle.hit(request)
        assert result is request


class TestHTTPThrottle:
    async def test_http_throttle_skip_handler_marks_wait_without_handler(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        calls = 0

        async def throttled_handler(
            connection: HTTPConnection, wait_ms: float, *args, **kwargs
        ) -> None:
            nonlocal calls
            calls += 1

        throttle = HTTPThrottle(
            uid="http-skip-handler-basic",
            rate="1/s",
            identifier=default_client_identifier,
            handle_throttled=throttled_handler,
            skip_handler=True,
            registry=ThrottleRegistry(),
        )

        async def endpoint(request: Request) -> JSONResponse:
            await throttle(request, cost=2)
            assert calls == 0
            assert is_throttled(request)
            assert get_wait(request) > 0
            return JSONResponse({"ok": True})

        app = web_framework.build_app(
            http_routes=[HTTPRoute("/skip", endpoint)],
            lifespan=inmemory_backend.lifespan,
        )

        async with make_client(app, base_url="http://0.0.0.0") as client:
            response = await client.get("/skip")
            assert response.status_code == 200
            assert response.json() == {"ok": True}

    async def test_http_throttle_skip_handler_override_on_hit(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        calls = 0

        async def throttled_handler(
            connection: HTTPConnection, wait_ms: float, *args, **kwargs
        ) -> None:
            nonlocal calls
            calls += 1

        throttle = HTTPThrottle(
            uid="http-skip-handler-hit-override",
            rate="1/s",
            identifier=default_client_identifier,
            handle_throttled=throttled_handler,
            registry=ThrottleRegistry(),
        )

        async def endpoint(request: Request) -> JSONResponse:
            await throttle(request)
            await throttle(request, skip_handler=True)
            assert calls == 0
            assert is_throttled(request)
            assert get_wait(request) > 0
            return JSONResponse({"ok": True})

        app = web_framework.build_app(
            http_routes=[HTTPRoute("/skip", endpoint)],
            lifespan=inmemory_backend.lifespan,
        )

        async with make_client(app, base_url="http://0.0.0.0") as client:
            response = await client.get("/skip")
            assert response.status_code == 200
            assert response.json() == {"ok": True}

    async def test_http_throttle(
        self, backends: BackendGen, web_framework: ASGIFramework
    ) -> None:
        for backend in backends(persistent=False, namespace="http_throttle_test"):
            async with backend(close_on_exit=True):
                throttle = HTTPThrottle(
                    f"test-http-throttle-{web_framework.name}",
                    rate="3/3500ms",
                    registry=ThrottleRegistry(),
                )
                sleep_time = 3.5

                async def endpoint(request: Request) -> JSONResponse:
                    await throttle(request)
                    name = request.path_params.get("name", "unknown")
                    return JSONResponse({"message": f"PONG: {name}"})

                app = web_framework.build_app(
                    http_routes=[HTTPRoute("/{name}", endpoint)]
                )

                async with make_client(app, base_url="http://test") as client:
                    for count, name in enumerate(repeat("test-client", 5), start=1):
                        if count == 4:
                            await anyio.sleep(sleep_time)
                        response = await client.get(f"/{name}")
                        assert response.status_code == 200
                        assert response.json() == {"message": f"PONG: {name}"}

                    await backend.reset()
                    await backend.initialize()
                    for count, name in enumerate(repeat("test-client", 5), start=1):
                        response = await client.get(f"/{name}")
                        if count > 3:
                            assert response.status_code == 429
                            assert response.headers["Retry-After"] is not None
                        else:
                            assert response.status_code == 200

    async def test_http_throttle_with_lifespan(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        throttle = HTTPThrottle(
            f"test-throttle-app-lifespan-{web_framework.name}",
            rate="2/min",
            identifier=default_client_identifier,
            registry=ThrottleRegistry(),
        )

        async def endpoint(request: Request) -> JSONResponse:
            await throttle(request)
            return JSONResponse({"message": "PONG"})

        app = web_framework.build_app(
            http_routes=[HTTPRoute("/", endpoint)], lifespan=inmemory_backend.lifespan
        )

        async with make_client(app, base_url="http://0.0.0.0") as client:
            for _ in range(2):
                response = await client.get("/")
                assert response.status_code == 200
                assert response.json() == {"message": "PONG"}

            response = await client.get("/")
            assert response.status_code == 429
            assert response.headers["Retry-After"] is not None

    async def test_http_throttle_exemption_with_unlimited_identifier(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        throttle = HTTPThrottle(
            f"test-throttle-exemption-{web_framework.name}",
            rate="2/s",
            identifier=unlimited_identifier,
            backend=inmemory_backend,
            registry=ThrottleRegistry(),
        )

        async def endpoint(request: Request) -> JSONResponse:
            await throttle(request)
            return JSONResponse({"message": "PONG"})

        app = web_framework.build_app(http_routes=[HTTPRoute("/", endpoint)])

        async with make_client(app, base_url="http://test") as client:
            for _ in range(2):
                response = await client.get("/")
                assert response.status_code == 200
                assert response.json() == {"message": "PONG"}

            # 3rd would normally be throttled, but EXEMPTED identifiers bypass it
            response = await client.get("/")
            assert response.status_code == 200
            assert response.headers.get("Retry-After", None) is None

    @pytest.mark.concurrent
    async def test_http_throttle_concurrent(
        self, backends: BackendGen, web_framework: ASGIFramework
    ) -> None:
        for backend in backends(persistent=False, namespace="http_throttle_concurrent"):
            async with backend(close_on_exit=True):
                throttle = HTTPThrottle(
                    f"http-throttle-concurrent-{web_framework.name}",
                    rate="3/s",
                    strategy=strategies.TokenBucketStrategy(),
                    registry=ThrottleRegistry(),
                )

                async def endpoint(request: Request) -> JSONResponse:
                    await throttle(request)
                    name = request.path_params.get("name", "unknown")
                    return JSONResponse({"message": f"PONG: {name}"})

                app = web_framework.build_app(
                    http_routes=[HTTPRoute("/{name}", endpoint)]
                )

                async with make_client(app, base_url="http://test") as client:

                    async def make_request(name: str) -> Response:
                        return await client.get(f"/{name}")

                    responses = await asyncio.gather(
                        *(make_request(name) for name in repeat("test-client", 5))
                    )
                    status_codes = [r.status_code for r in responses]
                    assert status_codes.count(200) == 3
                    assert status_codes.count(429) == 2


@pytest.mark.websocket
class TestWebSocketThrottle:
    async def test_websocket_throttle_skip_handler_marks_wait_without_handler(
        self,
        inmemory_backend: InMemoryBackend,
        web_framework: ASGIFramework,
    ) -> None:
        calls = 0

        async def throttled_handler(
            connection: HTTPConnection, wait_ms: float, *args, **kwargs
        ) -> None:
            nonlocal calls
            calls += 1

        throttle = WebSocketThrottle(
            uid="ws-skip-handler-basic",
            rate="1/s",
            identifier=default_client_identifier,
            handle_throttled=throttled_handler,
            skip_handler=True,
            registry=ThrottleRegistry(),
        )

        async def ws_endpoint(websocket: WebSocket) -> None:
            await websocket.accept()
            await throttle(websocket, cost=2)
            assert calls == 0
            assert is_throttled(websocket)
            assert get_wait(websocket) > 0
            await websocket.send_json({"ok": True})
            await websocket.close()

        app = web_framework.build_app(
            ws_routes=[WSRoute("/ws/", ws_endpoint)],
            lifespan=inmemory_backend.lifespan,
        )

        async with (
            make_client(
                app, base_url="http://0.0.0.0", loop=asyncio.get_running_loop()
            ) as client,
            client.websocket_connect(url="/ws/") as ws,
        ):
            response = await ws.receive_json()
            assert response == {"ok": True}

    async def test_websocket_throttle_skip_handler_override_on_hit(
        self,
        inmemory_backend: InMemoryBackend,
        web_framework: ASGIFramework,
    ) -> None:
        calls = 0

        async def throttled_handler(
            connection: HTTPConnection, wait_ms: float, *args, **kwargs
        ) -> None:
            nonlocal calls
            calls += 1

        throttle = WebSocketThrottle(
            uid="ws-skip-handler-hit-override",
            rate="1/s",
            identifier=default_client_identifier,
            handle_throttled=throttled_handler,
            registry=ThrottleRegistry(),
        )

        async def ws_endpoint(websocket: WebSocket) -> None:
            await websocket.accept()
            await throttle(websocket)
            await throttle(websocket, skip_handler=True)
            assert calls == 0
            assert is_throttled(websocket)
            assert get_wait(websocket) > 0
            await websocket.send_json({"ok": True})
            await websocket.close()

        app = web_framework.build_app(
            ws_routes=[WSRoute("/ws/", ws_endpoint)],
            lifespan=inmemory_backend.lifespan,
        )

        async with (
            make_client(
                app, base_url="http://0.0.0.0", loop=asyncio.get_running_loop()
            ) as client,
            client.websocket_connect(url="/ws/") as ws,
        ):
            response = await ws.receive_json()
            assert response == {"ok": True}

    async def test_websocket_throttle(
        self, backends: BackendGen, web_framework: ASGIFramework
    ) -> None:
        for backend in backends(persistent=False, namespace="ws_throttle_test"):
            async with backend(close_on_exit=True):
                throttle = WebSocketThrottle(
                    f"test-websocket-throttle-{web_framework.name}",
                    rate="3/5005ms",
                    identifier=default_client_identifier,
                    registry=ThrottleRegistry(),
                )

                async def ws_endpoint(websocket: WebSocket) -> None:
                    await websocket.accept()
                    close_code, close_reason = 1000, "Normal closure"
                    while True:
                        try:
                            data = await websocket.receive_json()
                            await throttle(websocket)
                            await websocket.send_json(
                                {
                                    "status": "success",
                                    "status_code": 200,
                                    "detail": "Request successful",
                                    "data": data,
                                }
                            )
                        except HTTPException as exc:
                            await websocket.send_json(
                                {
                                    "status": "error",
                                    "status_code": exc.status_code,
                                    "detail": exc.detail,
                                    "data": None,
                                }
                            )
                            close_reason = exc.detail
                            break
                        except Exception:
                            await websocket.send_json(
                                {
                                    "status": "error",
                                    "status_code": 500,
                                    "detail": "Operation failed",
                                    "data": None,
                                }
                            )
                            close_code, close_reason = 1011, "Internal error"
                            break

                    # Let the last message flush before closing.
                    await asyncio.sleep(1)
                    await websocket.close(code=close_code, reason=close_reason)

                app = web_framework.build_app(ws_routes=[WSRoute("/ws/", ws_endpoint)])

                base_url = "http://0.0.0.0"
                running_loop = asyncio.get_running_loop()
                async with (
                    make_client(app, base_url=base_url, loop=running_loop) as client,
                    client.websocket_connect(url="/ws/") as ws,
                ):
                    # Connecting already counts as a request so we reset for a clean budget.
                    await backend.reset()
                    await backend.initialize()

                    async def make_ws_request() -> tuple[str, int]:
                        try:
                            await ws.send_json({"message": "ping"})
                            response = await ws.receive_json()
                            return response["status"], response["status_code"]
                        except WebSocketDisconnect:
                            return "disconnected", 1000

                    for count in range(1, 6):
                        result = await make_ws_request()
                        assert result[0] == "success"
                        assert result[1] == 200
                        if count == 3:
                            await asyncio.sleep(5.5)

                    await backend.reset()
                    await backend.initialize()
                    await asyncio.sleep(0.01)

                    for count in range(1, 4):
                        result = await make_ws_request()
                        if count > 3:
                            assert result[0] == "error"
                            assert result[1] == 429
                        else:
                            assert result[0] == "success"
                            assert result[1] == 200

    async def test_websocket_throttle_with_lifespan(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        throttle = WebSocketThrottle(
            f"test-ws-throttle-lifespan-{web_framework.name}",
            rate="2/s",
            identifier=default_client_identifier,
            registry=ThrottleRegistry(),
        )

        async def ws_endpoint(websocket: WebSocket) -> None:
            await websocket.accept()
            await throttle(websocket)
            await websocket.send_json({"message": "PONG"})
            await websocket.close()

        app = web_framework.build_app(
            ws_routes=[WSRoute("/ws/", ws_endpoint)], lifespan=inmemory_backend.lifespan
        )

        async with make_client(
            app, base_url="http://0.0.0.0", loop=asyncio.get_running_loop()
        ) as client:
            for _ in range(2):
                async with client.websocket_connect(url="/ws/") as ws:
                    response = await ws.receive_json()
                    assert response == {"message": "PONG"}

            # 3rd connection is throttled. Sent a `rate_limit` message, not dropped.
            async with client.websocket_connect(url="/ws/") as ws:
                response = await ws.receive_json()
                assert response["type"] == "rate_limit"
                assert "retry_after" in response

    async def test_websocket_throttle_exemption_with_unlimited_identifier(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        throttle = WebSocketThrottle(
            f"test-ws-throttle-exemption-{web_framework.name}",
            rate="2/s",
            identifier=unlimited_identifier,
            backend=inmemory_backend,
            registry=ThrottleRegistry(),
        )

        async def ws_endpoint(websocket: WebSocket) -> None:
            await websocket.accept()
            await throttle(websocket)
            await websocket.send_json({"message": "PONG"})
            await websocket.close()

        app = web_framework.build_app(ws_routes=[WSRoute("/ws/", ws_endpoint)])

        async with make_client(
            app, base_url="http://0.0.0.0", loop=asyncio.get_running_loop()
        ) as client:
            for _ in range(3):
                async with client.websocket_connect(url="/ws/") as ws:
                    response = await ws.receive_json()
                    assert response == {"message": "PONG"}

    async def test_disabled_websocket_throttle_skips_hit(
        self, inmemory_backend: InMemoryBackend, web_framework: ASGIFramework
    ) -> None:
        """A disabled throttle passes all connections through, even past the limit."""
        throttle = WebSocketThrottle(
            uid=f"dis-ws-skip-hit-{web_framework.name}",
            rate="1/min",
            backend=inmemory_backend,
            identifier=default_client_identifier,
        )
        await throttle.disable()

        async def ws_endpoint(websocket: WebSocket) -> None:
            await websocket.accept()
            result = await throttle.hit(websocket)
            assert result is websocket
            await websocket.send_json({"ok": True})
            await websocket.close()

        app = web_framework.build_app(ws_routes=[WSRoute("/ws/", ws_endpoint)])

        async with make_client(
            app, base_url="http://0.0.0.0", loop=asyncio.get_running_loop()
        ) as client:
            for _ in range(5):
                async with client.websocket_connect(url="/ws/") as ws:
                    response = await ws.receive_json()
                    assert response == {"ok": True}

    @pytest.mark.concurrent
    async def test_websocket_throttle_concurrent(
        self, backends: BackendGen, web_framework: ASGIFramework
    ) -> None:
        for backend in backends(persistent=False, namespace="ws_throttle_concurrent"):
            async with backend(close_on_exit=True):
                throttle = WebSocketThrottle(
                    f"ws-throttle-concurrent-{web_framework.name}",
                    rate="3/1050ms",
                    strategy=strategies.TokenBucketStrategy(),
                    registry=ThrottleRegistry(),
                )

                async def ws_endpoint(websocket: WebSocket) -> None:
                    await websocket.accept()
                    await throttle(websocket)
                    await websocket.send_json({"message": "PONG"})
                    await websocket.close()

                app = web_framework.build_app(ws_routes=[WSRoute("/ws/", ws_endpoint)])

                base_url = "http://0.0.0.0"
                running_loop = asyncio.get_running_loop()

                async def make_ws_connection() -> bool:
                    nonlocal app, base_url, running_loop
                    try:
                        async with (
                            make_client(
                                app, base_url=base_url, loop=running_loop
                            ) as client,
                            client.websocket_connect(url="/ws/") as ws,
                        ):
                            response = await ws.receive_json()
                            return response == {"message": "PONG"}
                    except WebSocketDisconnect:
                        return False

                results = await asyncio.gather(
                    *(make_ws_connection() for _ in range(5))
                )
                assert results.count(True) == 3
                assert results.count(False) == 2
