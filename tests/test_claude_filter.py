from src.config import LLMConfig
from src.filter.claude_filter import ClaudeFilter
from src.models import NewsItem


class _Msg:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content, finish_reason="stop"):
        self.message = _Msg(content)
        self.finish_reason = finish_reason


class _Resp:
    def __init__(self, text, finish_reason="stop"):
        self.choices = [_Choice(text, finish_reason)]


class _FakeCompletions:
    def __init__(self, text, finish_reason="stop"):
        self._text = text
        self._finish_reason = finish_reason
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return _Resp(self._text, self._finish_reason)


class _FakeClient:
    def __init__(self, text, finish_reason="stop"):
        self.chat = type(
            "_Chat", (), {"completions": _FakeCompletions(text, finish_reason)}
        )()


def _items():
    return [
        NewsItem(id="1", source="finviz_news", headline="NVDA beats earnings", url="u1"),
        NewsItem(id="2", source="finviz_news", headline="Minor insider sale", url="u2"),
    ]


def _cfg(rewrite=True):
    return LLMConfig(model="", batch_size=20, rewrite=rewrite,
                     interest_profile="p", urgency_guidance="g", rewrite_style="s")


def test_parses_keep_urgency_and_rewrite():
    resp = (
        '[{"index": 0, "keep": true, "urgency": "high", "reason": "earnings", '
        '"rewrite": "NVDA tops Q2 estimates."},'
        '{"index": 1, "keep": false, "urgency": "low", "reason": "routine", '
        '"rewrite": ""}]'
    )
    client = _FakeClient(resp)
    f = ClaudeFilter(_cfg(), client=client)
    items = f.process(_items())

    # blank config model -> OpenRouter auto-routing
    assert client.chat.completions.calls[0]["model"] == "openrouter/auto"
    assert items[0].keep is True
    assert items[0].urgency == "high"
    assert items[0].rewritten == "NVDA tops Q2 estimates."
    assert items[1].keep is False
    assert items[1].urgency == "low"
    assert items[1].rewritten is None


def test_strips_markdown_fences():
    resp = '```json\n[{"index": 0, "keep": true, "urgency": "medium", "reason": "x", "rewrite": "y"}, {"index": 1, "keep": false, "urgency": "low", "reason": "z", "rewrite": ""}]\n```'
    f = ClaudeFilter(_cfg(), client=_FakeClient(resp))
    items = f.process(_items())
    assert items[0].urgency == "medium"


def test_invalid_urgency_coerced_to_low():
    resp = ('[{"index": 0, "keep": true, "urgency": "URGENT!!!", "reason": "x", "rewrite": "y"},'
            '{"index": 1, "keep": false, "urgency": "low", "reason": "z", "rewrite": ""}]')
    f = ClaudeFilter(_cfg(), client=_FakeClient(resp))
    items = f.process(_items())
    assert items[0].keep is True
    assert items[0].urgency == "low"  # coerced


def test_malformed_response_defaults_to_drop():
    f = ClaudeFilter(_cfg(), client=_FakeClient("not json at all"))
    items = f.process(_items())
    for item in items:
        assert item.keep is False
        assert item.reason == "filter_parse_error"
        assert item.urgency == "low"


def test_missing_index_defaults_that_item_to_drop():
    resp = '[{"index": 0, "keep": true, "urgency": "high", "reason": "x", "rewrite": "y"}]'
    f = ClaudeFilter(_cfg(), client=_FakeClient(resp))
    items = f.process(_items())
    assert items[0].keep is True
    assert items[1].keep is False
    assert items[1].reason == "filter_parse_error"


def test_rewrite_disabled_leaves_rewritten_none():
    resp = '[{"index": 0, "keep": true, "urgency": "high", "reason": "x", "rewrite": "should be ignored"}, {"index": 1, "keep": false, "urgency": "low", "reason": "z", "rewrite": ""}]'
    f = ClaudeFilter(_cfg(rewrite=False), client=_FakeClient(resp))
    items = f.process(_items())
    assert items[0].rewritten is None


def test_api_exception_never_crashes():
    class _BoomCompletions:
        @staticmethod
        def create(**kwargs):
            raise RuntimeError("api down")

    class Boom:
        chat = type("_Chat", (), {"completions": _BoomCompletions()})()

    f = ClaudeFilter(_cfg(), client=Boom())
    items = f.process(_items())
    for item in items:
        assert item.keep is False
        assert item.reason == "filter_parse_error"


def test_ticker_correction_overrides_source_ticker():
    items = [
        NewsItem(id="1", source="finviz_news", headline="Reddit joins S&P 500",
                 url="u1", ticker="MRVL"),
    ]
    resp = (
        '[{"index": 0, "keep": true, "urgency": "medium", "reason": "x", '
        '"rewrite": "RDDT joins the S&P 500.", "ticker": "RDDT", '
        '"story_key": "rddt-sp500-inclusion"}]'
    )
    f = ClaudeFilter(_cfg(), client=_FakeClient(resp))
    result = f.process(items)
    assert result[0].ticker == "RDDT"
    assert result[0].meta["story_key"] == "rddt-sp500-inclusion"


def test_blank_ticker_clears_item_ticker():
    items = [
        NewsItem(id="1", source="finviz_news", headline="Market roundup",
                 url="u1", ticker="MRVL"),
    ]
    resp = (
        '[{"index": 0, "keep": true, "urgency": "low", "reason": "x", '
        '"rewrite": "y", "ticker": "", "story_key": ""}]'
    )
    f = ClaudeFilter(_cfg(), client=_FakeClient(resp))
    result = f.process(items)
    assert result[0].ticker is None
    assert "story_key" not in result[0].meta


def test_missing_ticker_and_story_key_fields_dont_crash():
    resp = '[{"index": 0, "keep": true, "urgency": "high", "reason": "x", "rewrite": "y"},' \
           '{"index": 1, "keep": false, "urgency": "low", "reason": "z", "rewrite": ""}]'
    f = ClaudeFilter(_cfg(), client=_FakeClient(resp))
    items = f.process(_items())
    assert items[0].ticker is None
    assert "story_key" not in items[0].meta


def test_disable_filtering_forces_keep_true(monkeypatch):
    monkeypatch.setenv("DISABLE_FILTERING", "true")
    resp = (
        '[{"index": 0, "keep": false, "urgency": "high", "reason": "earnings", '
        '"rewrite": "NVDA tops Q2 estimates."},'
        '{"index": 1, "keep": false, "urgency": "low", "reason": "routine", '
        '"rewrite": ""}]'
    )
    f = ClaudeFilter(_cfg(), client=_FakeClient(resp))
    items = f.process(_items())

    assert items[0].keep is True
    assert items[1].keep is True


_OK_RESP = ('[{"index": 0, "keep": true, "urgency": "high", "reason": "x", "rewrite": "y"},'
            '{"index": 1, "keep": false, "urgency": "low", "reason": "z", "rewrite": ""}]')


def test_reasoning_effort_passed_through_when_set():
    cfg = _cfg()
    cfg.reasoning_effort = "minimal"
    client = _FakeClient(_OK_RESP)
    ClaudeFilter(cfg, client=client).process(_items())
    assert client.chat.completions.calls[0]["extra_body"] == {"reasoning": {"effort": "minimal"}}


def test_reasoning_effort_omitted_when_blank():
    client = _FakeClient(_OK_RESP)  # _cfg() leaves reasoning_effort=""
    ClaudeFilter(_cfg(), client=client).process(_items())
    assert "extra_body" not in client.chat.completions.calls[0]


def test_truncated_response_fails_closed_without_crashing(caplog):
    # Non-empty but cut off -> JSON parse fails -> batch fails closed, no crash.
    client = _FakeClient('[{"index": 0, "keep": true, "urgency": "hi', finish_reason="length")
    items = ClaudeFilter(_cfg(), client=client).process(_items())
    assert all(it.keep is False for it in items)


def test_gemini_primary_used_first_and_skips_openrouter():
    cfg = _cfg()
    cfg.gemini_model = "gemini-helium"
    cfg.reasoning_effort = "minimal"
    gemini = _FakeClient(_OK_RESP)
    openrouter = _FakeClient("should not be called")

    items = ClaudeFilter(cfg, client=openrouter, gemini_client=gemini).process(_items())

    assert items[0].keep is True
    assert len(gemini.chat.completions.calls) == 1
    assert gemini.chat.completions.calls[0]["model"] == "gemini-helium"
    assert gemini.chat.completions.calls[0]["reasoning_effort"] == "minimal"
    assert "extra_body" not in gemini.chat.completions.calls[0]
    assert len(openrouter.chat.completions.calls) == 0


def test_gemini_error_falls_back_to_openrouter():
    class _BoomCompletions:
        @staticmethod
        def create(**kwargs):
            raise RuntimeError("gemini 429")

    gemini = type("_Boom", (), {"chat": type("_Chat", (), {"completions": _BoomCompletions()})()})()
    openrouter = _FakeClient(_OK_RESP)
    cfg = _cfg()
    cfg.gemini_model = "gemini-helium"
    cfg.reasoning_effort = "minimal"

    items = ClaudeFilter(cfg, client=openrouter, gemini_client=gemini).process(_items())

    assert items[0].keep is True
    assert len(openrouter.chat.completions.calls) == 1
    assert openrouter.chat.completions.calls[0]["model"] == "openrouter/auto"
    assert openrouter.chat.completions.calls[0]["extra_body"] == {"reasoning": {"effort": "minimal"}}


def test_gemini_bad_json_falls_back_to_openrouter():
    gemini = _FakeClient("not valid json")
    openrouter = _FakeClient(_OK_RESP)
    cfg = _cfg()
    cfg.gemini_model = "gemini-helium"

    items = ClaudeFilter(cfg, client=openrouter, gemini_client=gemini).process(_items())

    assert items[0].keep is True
    assert len(gemini.chat.completions.calls) == 1
    assert len(openrouter.chat.completions.calls) == 1


def test_gemini_env_path_without_injected_clients(monkeypatch):
    # Regression test: production path where neither client is pre-injected
    # reads os.environ['GEMINI_API_KEY'] inside _process_batch.
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    cfg = _cfg()
    cfg.gemini_model = "gemini-helium"
    gemini = _FakeClient(_OK_RESP)
    f = ClaudeFilter(cfg)
    monkeypatch.setattr(f, "_get_gemini_client", lambda: gemini)

    items = f.process(_items())

    assert items[0].keep is True
    assert len(gemini.chat.completions.calls) == 1
    assert gemini.chat.completions.calls[0]["model"] == "gemini-helium"
