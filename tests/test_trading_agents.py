"""Unit tests for scripts/TradingAgents (local_bot.py, local_client.py, server_service.py)."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
from pathlib import Path
import sys
import threading
import types

import pytest
from pydantic import ValidationError


def _ensure_optional_shims(monkeypatch):
    """Provides lightweight fpdf / fastapi shims when optional TradingAgents packages
    are not installed in the news-bot / JuniorResearcher test virtualenv."""
    if importlib.util.find_spec("fpdf") is None:
        fpdf_mod = types.ModuleType("fpdf")

        class _FakeFPDF:
            recorded_calls: list[tuple[str, tuple, dict]] = []

            def set_auto_page_break(self, **kwargs):
                pass

            def add_page(self):
                self.header()
                self.footer()

            def set_font(self, *args, **kwargs):
                pass

            def set_y(self, y):
                pass

            def page_no(self):
                return 1

            def ln(self, h=0):
                pass

            def header(self):
                pass

            def footer(self):
                pass

            def cell(self, *args, **kwargs):
                _FakeFPDF.recorded_calls.append(("cell", args, kwargs))

            def multi_cell(self, *args, **kwargs):
                _FakeFPDF.recorded_calls.append(("multi_cell", args, kwargs))

            def output(self, path):
                Path(path).write_bytes(b"%PDF-1.4-fake")

        fpdf_mod.FPDF = _FakeFPDF
        monkeypatch.setitem(sys.modules, "fpdf", fpdf_mod)

    if importlib.util.find_spec("fastapi") is None:
        fa_mod = types.ModuleType("fastapi")

        class _HTTPException(Exception):
            def __init__(self, status_code: int, detail: str = ""):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        class _BackgroundTasks:
            def __init__(self):
                self.tasks: list[tuple] = []

            def add_task(self, fn, *args, **kwargs):
                self.tasks.append((fn, args, kwargs))

        class _FastAPI:
            def __init__(self, **kwargs):
                self.title = kwargs.get("title", "")

            def post(self, path, **kwargs):
                return lambda fn: fn

            def get(self, path, **kwargs):
                return lambda fn: fn

        fa_mod.FastAPI = _FastAPI
        fa_mod.HTTPException = _HTTPException
        fa_mod.BackgroundTasks = _BackgroundTasks
        fa_mod.Depends = lambda dep: dep
        fa_mod.Header = lambda default="", **kw: default
        monkeypatch.setitem(sys.modules, "fastapi", fa_mod)


def _load_trading_module(name: str, monkeypatch):
    _ensure_optional_shims(monkeypatch)
    full_name = f"scripts.TradingAgents.{name}"
    if full_name in sys.modules:
        return importlib.reload(sys.modules[full_name])
    return importlib.import_module(full_name)


def test_local_bot_blocks_path_traversal_uses_tempfiles_and_caps_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    lb = _load_trading_module("local_bot", monkeypatch)

    # Explicit 60s timeout configured on local OpenAI client
    assert lb.ai_client.timeout == 60.0

    class _Ctx:
        def __init__(self, fail_upload: bool = False):
            self.fail_upload = fail_upload
            self.messages: list[dict] = []

        async def send(self, content: str = "", *, file=None, allowed_mentions=None):
            if file is not None and self.fail_upload:
                raise RuntimeError("Discord upload failed Bearer sk-secret-token-123456")
            self.messages.append(
                {"content": content, "file": file, "allowed_mentions": allowed_mentions}
            )

    # 1. Path traversal / mention injection blocked before touching LLM or disk
    llm_called = False

    def _unexpected_llm(**kwargs):
        nonlocal llm_called
        llm_called = True

    monkeypatch.setattr(lb.ai_client.chat.completions, "create", _unexpected_llm)
    for bad in ("../outside", "..\\outside", "<@&12345>", "..", "AAPL/../../x"):
        ctx = _Ctx()
        asyncio.run(lb.analyze.callback(ctx, bad))
        assert llm_called is False
        assert len(ctx.messages) == 1
        assert "Invalid ticker" in ctx.messages[0]["content"]
        assert ctx.messages[0]["allowed_mentions"].everyone is False
    assert list(tmp_path.iterdir()) == []

    # 2. Valid ticker renders to temp file (nothing written in cwd!) and cleans up in finally
    def _ok_llm(**kwargs):
        msg = type("M", (), {"content": "Comprehensive AAPL analysis."})()
        return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()

    monkeypatch.setattr(lb.ai_client.chat.completions, "create", _ok_llm)
    ctx_ok = _Ctx()
    asyncio.run(lb.analyze.callback(ctx_ok, "aapl"))
    assert list(tmp_path.iterdir()) == []
    assert len(ctx_ok.messages) == 2
    assert ctx_ok.messages[1]["file"].filename == "AAPL_Analysis_Report.pdf"

    # Verify modern fpdf2 kwargs (no deprecated ln= or txt=) when fake FPDF recorded calls
    fpdf_cls = sys.modules["fpdf"].FPDF
    if hasattr(fpdf_cls, "recorded_calls") and fpdf_cls.recorded_calls:
        for _kind, _args, kwargs in fpdf_cls.recorded_calls:
            assert "ln" not in kwargs
            assert "txt" not in kwargs

    # 3. Upload exception STILL removes the temp PDF in finally and sends capped non-leaky error
    created_temps: list[Path] = []
    orig_ntf = lb.tempfile.NamedTemporaryFile

    def _spy_ntf(*args, **kwargs):
        fh = orig_ntf(*args, **kwargs)
        created_temps.append(Path(fh.name))
        return fh

    monkeypatch.setattr(lb.tempfile, "NamedTemporaryFile", _spy_ntf)
    ctx_fail = _Ctx(fail_upload=True)
    asyncio.run(lb.analyze.callback(ctx_fail, "MSFT"))
    assert len(created_temps) == 1
    assert not created_temps[0].exists()
    err_reply = ctx_fail.messages[-1]["content"]
    assert len(err_reply) <= 300
    assert "sk-secret-token" not in err_reply


def test_local_client_timeout_empty_response_guard_and_poll_once(monkeypatch):
    lc = _load_trading_module("local_client", monkeypatch)
    assert lc.ai_client.timeout == 60.0

    # Empty choices / None content rejected
    with pytest.raises(ValueError, match="no completion choices"):
        lc._extract_completion_text(type("R", (), {"choices": []})())
    with pytest.raises(ValueError, match="empty completion content"):
        lc._extract_completion_text(
            type("R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": "  "})()})()]})()
        )

    # Full poll_once happy path + empty-LLM recovery without crashing
    monkeypatch.setattr(lc, "SERVER_URL", "https://queue.example.com")
    monkeypatch.setattr(lc, "TRADING_AGENTS_API_KEY", "ta-key")

    submitted = []
    monkeypatch.setattr(
        lc.requests,
        "get",
        lambda url, headers=None, timeout=None: type(
            "Resp", (), {"status_code": 200, "json": staticmethod(lambda: {"ticker": "NVDA"})}
        )(),
    )
    monkeypatch.setattr(
        lc.requests,
        "post",
        lambda url, json=None, headers=None, timeout=None: (
            submitted.append((url, json, headers))
            or type("Resp", (), {"status_code": 200, "text": "ok"})()
        ),
    )

    # Empty choices -> returns False cleanly, nothing submitted
    monkeypatch.setattr(
        lc.ai_client.chat.completions,
        "create",
        lambda **kw: type("R", (), {"choices": []})(),
    )
    assert lc.poll_once() is False
    assert submitted == []

    # Valid response -> uploads report and returns True
    monkeypatch.setattr(
        lc.ai_client.chat.completions,
        "create",
        lambda **kw: type(
            "R",
            (),
            {"choices": [type("C", (), {"message": type("M", (), {"content": "Solid report"})()})()]},
        )(),
    )
    assert lc.poll_once() is True
    assert len(submitted) == 1
    assert submitted[0][1] == {"ticker": "NVDA", "report_text": "Solid report"}
    assert submitted[0][2] == {"X-API-Key": "ta-key"}


def test_server_service_auth_payload_bounds_and_thread_safe_bounded_queue(monkeypatch):
    ss = _load_trading_module("server_service", monkeypatch)
    monkeypatch.setattr(ss, "TRADING_AGENTS_API_KEY", "expected-secret")
    ss.PENDING_TICKERS.clear()

    # Auth guard
    with pytest.raises(ss.HTTPException) as exc_info:
        ss._require_api_key("wrong-key")
    assert exc_info.value.status_code == 401
    ss._require_api_key("expected-secret")

    # Payload bounds on AnalysisSubmission (1..200_000 chars)
    with pytest.raises(ValidationError):
        ss.AnalysisSubmission(ticker="NVDA", report_text="")
    with pytest.raises(ValidationError):
        ss.AnalysisSubmission(ticker="NVDA", report_text="x" * 200_001)
    ok_sub = ss.AnalysisSubmission(ticker="NVDA", report_text="Valid report")
    assert ok_sub.ticker == "NVDA"

    # Bounded queue rejects overflow with 429
    monkeypatch.setattr(ss, "MAX_PENDING_TICKERS", 5)
    for i in range(5):
        res = ss.request_analysis(ss.AnalysisRequest(ticker=f"T{i}"))
        assert res["position"] == i + 1
    with pytest.raises(ss.HTTPException) as full_exc:
        ss.request_analysis(ss.AnalysisRequest(ticker="OVERFLOW"))
    assert full_exc.value.status_code == 429

    # Drain and test concurrent multi-threaded enqueue + dequeue with zero IndexError races
    ss.PENDING_TICKERS.clear()
    monkeypatch.setattr(ss, "MAX_PENDING_TICKERS", 200)
    total_items = 80
    dispatched: list[str] = []
    errors: list[Exception] = []
    out_lock = threading.Lock()

    def _producer(start: int, count: int):
        try:
            for idx in range(start, start + count):
                ss.request_analysis(ss.AnalysisRequest(ticker=f"SYM{idx}"))
        except Exception as err:  # pragma: no cover
            errors.append(err)

    def _consumer(polls: int):
        try:
            for _ in range(polls):
                item = ss.get_pending()["ticker"]
                if item is not None:
                    with out_lock:
                        dispatched.append(item)
        except Exception as err:  # pragma: no cover
            errors.append(err)

    threads = [
        threading.Thread(target=_producer, args=(0, 40)),
        threading.Thread(target=_producer, args=(40, 40)),
        threading.Thread(target=_consumer, args=(60,)),
        threading.Thread(target=_consumer, args=(60,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Drain any remaining items
    while True:
        rem = ss.get_pending()["ticker"]
        if rem is None:
            break
        dispatched.append(rem)

    assert errors == []
    assert sorted(dispatched) == sorted(f"SYM{i}" for i in range(total_items))
