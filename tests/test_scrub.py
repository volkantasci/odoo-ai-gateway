import asyncio
import io
import logging

import pytest

from app import scrub as scrub_module
from app.config import Settings
from app.protocol import ProviderError
from app.registry import RuntimeRegistry
from app.scrub import (
    ScrubbingFilter,
    install_log_filter,
    register_secrets,
    scrub,
    unregister_secrets,
)
from tests.test_ocr import FakeDatalab

SENTINEL = "SENTINEL-KEY-DO-NOT-RENDER"


@pytest.fixture
def owner():
    obj = object()
    register_secrets(obj, {SENTINEL})
    yield obj
    unregister_secrets(obj)


def test_known_secret_is_replaced(owner):
    assert scrub(f"x {SENTINEL} y") == "x *** y"


def test_longer_secret_replaced_first(owner):
    other = object()
    register_secrets(other, {SENTINEL + "-LONGER"})
    try:
        assert scrub(f"a {SENTINEL}-LONGER b") == "a *** b"
    finally:
        unregister_secrets(other)


def test_bearer_and_sk_tokens_are_masked():
    assert scrub("Authorization: Bearer abc.def") == "Authorization: Bearer ***"
    assert "sk-or-v1-0123456789abcdef" not in scrub("key sk-or-v1-0123456789abcdef bad")
    assert scrub("sk-short") == "sk-short"


def test_unregistered_owner_secrets_are_dropped():
    obj = object()
    register_secrets(obj, {SENTINEL})
    assert SENTINEL not in scrub(SENTINEL)
    unregister_secrets(obj)
    assert scrub(f"v {SENTINEL}") == f"v {SENTINEL}"


def test_overlapping_owners_keep_shared_secret_until_both_gone():
    a, b = object(), object()
    register_secrets(a, {SENTINEL})
    register_secrets(b, {SENTINEL})
    unregister_secrets(a)
    assert scrub(SENTINEL) == "***"
    unregister_secrets(b)
    assert scrub(SENTINEL) == SENTINEL


def test_provider_error_message_is_scrubbed(owner):
    exc = ProviderError(f"401: {SENTINEL}")
    assert SENTINEL not in exc.message
    assert SENTINEL not in str(exc)


def _logger_with_stream():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(ScrubbingFilter())
    logger = logging.getLogger("test_scrub_logger")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def test_log_records_and_tracebacks_are_scrubbed(owner):
    logger, stream = _logger_with_stream()
    logger.error("k=%s", SENTINEL)
    logger.error("dict %(k)s", {"k": SENTINEL})
    logger.info(f"fstring {SENTINEL}")
    try:
        raise ValueError(SENTINEL)
    except ValueError:
        logger.exception("failed")
    logger.error("stack", stack_info=True, extra={})
    out = stream.getvalue()
    assert SENTINEL not in out
    assert "ValueError: ***" in out
    assert "k=***" in out


def test_exc_text_cached_by_earlier_handler_is_scrubbed(owner):
    logger, stream = _logger_with_stream()
    try:
        raise ValueError(SENTINEL)
    except ValueError:
        import sys

        record = logger.makeRecord(
            "x", logging.ERROR, __file__, 1, "m", (), sys.exc_info()
        )
    record.exc_text = f"Traceback cached {SENTINEL}"
    logger.handle(record)
    assert SENTINEL not in stream.getvalue()


def test_install_log_filter_is_idempotent_and_adds_handler():
    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers = []
    try:
        install_log_filter()
        install_log_filter()
        assert len(root.handlers) == 1
        assert sum(isinstance(f, ScrubbingFilter) for f in root.handlers[0].filters) == 1
    finally:
        root.handlers = saved


def test_install_log_filter_covers_existing_handlers():
    root = logging.getLogger()
    saved = root.handlers[:]
    h1, h2 = logging.StreamHandler(io.StringIO()), logging.StreamHandler(io.StringIO())
    root.handlers = [h1, h2]
    try:
        install_log_filter()
        install_log_filter()
        for h in (h1, h2):
            assert sum(isinstance(f, ScrubbingFilter) for f in h.filters) == 1
    finally:
        root.handlers = saved


def make_settings():
    return Settings(
        api_key=SENTINEL,
        api_key_file=None,
        datalab_api_key="datalab-test",
        datalab_api_key_file=None,
        ocr_enabled=True,
        odoo_webhook_base_url="http://odoo.test",
    )


async def test_registry_registers_and_unregisters_bundle_secrets():
    registry = RuntimeRegistry(make_settings(), check_interval=0.01)
    await registry.start()
    assert scrub(SENTINEL) == "***"
    await registry.swap(registry.config)
    for _ in range(100):
        if len(registry._live) == 1:
            break
        await asyncio.sleep(0.01)
    assert scrub(SENTINEL) == "***"  # still held by the new bundle
    await registry.close()
    assert scrub(SENTINEL) == SENTINEL


async def test_callback_llm_error_is_scrubbed():
    registry = RuntimeRegistry(make_settings(), check_interval=0.01)
    await registry.start()
    service = registry.current
    sent = {}

    class Callback:
        async def post(self, url, json):
            sent.update(json)
            return type("R", (), {"status_code": 200})()

        async def aclose(self):
            return None

    async def chat(payload, *, timeout):
        raise RuntimeError(f"boom {SENTINEL}")

    service.chat.chat_completion = chat
    service._callback_client = Callback()
    await service.complete_and_callback(
        {
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            "request_uuid": "u",
            "webhook_secret": "s",
        }
    )
    assert sent["llm_error"]
    assert SENTINEL not in str(sent["llm_error"])
    await registry.close()


async def test_ocr_job_error_is_scrubbed():
    registry = RuntimeRegistry(make_settings(), check_interval=0.01)
    await registry.start()
    service = registry.current

    class BoomDatalab(FakeDatalab):
        async def convert(self, *args, **kwargs):
            raise RuntimeError(f"datalab {SENTINEL}")

    service.ocr.datalab = BoomDatalab()
    token = (await service.ocr.parse({"documents": ["JVBERi0xLjQ="]}))["document_token"]
    result = {"status": "processing"}
    for _ in range(100):
        result = await service.ocr.get_result({"document_token": token})
        if result["status"] != "processing":
            break
        await asyncio.sleep(0.01)
    assert result["status"] == "error_internal"
    assert SENTINEL not in str(result)
    assert "***" in result["error"]
    await registry.close()


def test_module_has_no_leftover_state_between_tests():
    assert scrub_module.scrub("plain") == "plain"


def test_uvicorn_loggers_are_scrubbed(owner):
    import copy
    import logging.config

    import uvicorn.config

    names = ["", "uvicorn", "uvicorn.error", "uvicorn.access"]
    saved = {}
    for n in names:
        lg = logging.getLogger(n)
        saved[n] = (lg.handlers[:], lg.propagate, lg.level, lg.disabled)
    root_filters = [(h, h.filters[:]) for h in logging.getLogger().handlers]
    try:
        config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
        config["disable_existing_loggers"] = False
        logging.config.dictConfig(config)
        streams = {}
        for n in ("uvicorn", "uvicorn.access"):
            for h in logging.getLogger(n).handlers:
                streams[n] = io.StringIO()
                h.setStream(streams[n])
        install_log_filter()
        try:
            raise ValueError(SENTINEL)
        except ValueError:
            logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", f"/x?k={SENTINEL}", "1.1", 200
        )
        out = "".join(s.getvalue() for s in streams.values())
        assert "ValueError: ***" in out
        assert "/x?k=***" in out
        assert SENTINEL not in out
    finally:
        for n, (hs, prop, level, dis) in saved.items():
            lg = logging.getLogger(n)
            lg.handlers, lg.propagate, lg.level, lg.disabled = hs, prop, level, dis
        for h, fs in root_filters:
            h.filters = fs


def test_filter_clears_exc_info(owner):
    import sys

    try:
        raise ValueError(SENTINEL)
    except ValueError:
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "m", (), sys.exc_info())
    ScrubbingFilter().filter(record)
    assert record.exc_info is None
    assert SENTINEL not in record.exc_text


@pytest.mark.parametrize("args", [("url", SENTINEL), ()])
def test_mismatched_args_never_reach_stderr(owner, args, capsys):
    logger, stream = _logger_with_stream()
    logging.raiseExceptions = True
    fmt = "failed for %s" if len(args) == 2 else "need %s and %s"
    logger.error(fmt, *args) if args else logger.error(fmt, *[], **{})
    err = capsys.readouterr().err
    assert SENTINEL not in err
    assert SENTINEL not in stream.getvalue()


def test_extra_secret_arg_is_flattened(owner, capsys):
    logger, stream = _logger_with_stream()
    logger.error("failed for %s", "url", SENTINEL)
    assert SENTINEL not in capsys.readouterr().err + stream.getvalue()
