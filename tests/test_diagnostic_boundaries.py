"""Isolated diagnostics and bounded-log regressions, using fake credentials only."""
from io import BytesIO, StringIO
from types import SimpleNamespace
from threading import Event, Thread
from test_workspace import _PACKAGE
import asyncio
import importlib
import logging
import pytest


def module(name):
    return importlib.import_module(f"{_PACKAGE}.src.maimai_drawpic.{name}")


@pytest.mark.parametrize("diagnostic", [
    'HTTPS://example.invalid/object?X-Amz-Signature=FAKE_SIGNATURE',
    r'{"error":{"message":"https:\/\/example.invalid\/object?X-Amz-Signature=FAKE_SIGNATURE"}}',
    r'{"error":{"message":"\u0068ttps:\u002f\u002fexample.invalid/object?sig=FAKE_SIGNATURE"}}',
    {'nested': [r'https:\/\/example.invalid\/object?X-Amz-Signature=FAKE_SIGNATURE']},
])
def test_url_diagnostics_redacted_at_host_log_and_task_disk(tmp_path, diagnostic):
    redactor = module('infrastructure.observability.redaction').SecretRedactor()
    error = module('infrastructure.http').provider_response_error(400, diagnostic, '', 'mock')
    logger = logging.Logger('diagnostic-test')
    logger.addFilter(redactor)
    output = StringIO()
    logger.addHandler(logging.StreamHandler(output))
    logger.error('%s', error)
    store = module('infrastructure.storage.tasks').DrawTaskStore(tmp_path/'tasks.json', sanitize=redactor.redact)
    task = store.create_task(session_key='mock', stream_id='', task_type='draw', prompt='', model='mock', provider='mock', message=str(error))
    for text in [str(error), task.message, store.path.read_text(encoding="utf-8"), output.getvalue()]:
        assert 'FAKE_SIGNATURE' not in text
        assert 'example.invalid/object' in text
        assert 'HTTP 400' in text


@pytest.mark.parametrize('method', ['handle_draw', 'handle_edit_image', 'handle_styled_draw'])
@pytest.mark.parametrize('error_type', [RuntimeError, PermissionError, ValueError])
@pytest.mark.parametrize('notify', [True, False])
def test_pre_admission_errors_are_safe_in_tools_and_chat(method, error_type, notify):
    Drawing = module('interfaces.tools.drawing').DrawingToolMixin
    Replies = module('interfaces.chat.replies').ReplyMixin
    redactor = module('infrastructure.observability.redaction').SecretRedactor()
    key = 'FAKE_CONFIGURED_CREDENTIAL'
    redactor.add([key])
    error = error_type(f'credential {key} HTTPS://example.invalid/x?Signature=FAKE_SIGNATURE')

    Styles = module('interfaces.tools.styles').StyleToolMixin
    class Probe(Drawing, Styles, Replies):
        def __init__(self):
            self._redactor = redactor
            self.ctx = SimpleNamespace(logger=logging.Logger('tool-test'))
            self._closing = False
            self.config = module('domain.configuration.models').DrawpicConfig()
            self.config.general.failure_reason_enabled = notify
            self.sent = []
        def _extract_invocation_context(self, **kwargs):
            return dict(stream_id='mock', user_id='mock', group_id='', platform='mock')
        async def _start_background_image_request(self, **kwargs):
            raise error
        async def resolve_live_stream_context(self, **kwargs):
            return kwargs
        def _merge_resolved_runtime_context(self, context, **kwargs):
            return context
        def _require_style_prompt_resolver(self):
            raise error
        def _require_draw_service(self):
            raise error
        def _require_stream_service(self):
            return self
        async def send_text_with_fallback(self, **kwargs):
            self.sent.append(kwargs['text'])
            return True
    probe = Probe()
    response = asyncio.run(getattr(probe, method)('mock prompt'))
    assert response['success'] is False
    assert len(probe.sent) == int(notify)
    for text in [response['message'], *probe.sent]:
        assert key not in text and 'FAKE_SIGNATURE' not in text
        if error_type is RuntimeError:
            assert '错误 ID' in text and 'credential' not in text


def test_failure_notice_uses_rotated_runtime_secrets():
    Replies = module('interfaces.chat.replies').ReplyMixin
    probe = Replies()
    probe._redactor = module('infrastructure.observability.redaction').SecretRedactor()
    probe._redactor.add(['OLD_FAKE_CREDENTIAL'])
    probe._redactor.add(['NEW_FAKE_CREDENTIAL'])
    result = probe._summarize_failure_reason('OLD_FAKE_CREDENTIAL NEW_FAKE_CREDENTIAL https://example.invalid/a?sig=FAKE_SIGNATURE')
    assert 'FAKE_' not in result
    encoded = r'\u004fLD_FAKE_CREDENTIAL \u004eEW_FAKE_CREDENTIAL'
    assert 'FAKE_' not in probe._summarize_failure_reason(encoded)


def test_muted_failure_notice_keeps_safe_reason_in_log():
    probe = module('interfaces.chat.replies').ReplyMixin()
    probe.config = SimpleNamespace(general=module('domain.configuration.models').GeneralConfig(failure_reason_enabled=False))
    probe._redactor = module('infrastructure.observability.redaction').SecretRedactor()
    probe._redactor.add(['FAKE_CREDENTIAL'])
    output = StringIO()
    logger = logging.Logger('muted-failure-test', logging.INFO)
    logger.addHandler(logging.StreamHandler(output))
    probe.ctx = SimpleNamespace(logger=logger)
    result = asyncio.run(probe._send_draw_failure_notice(
        reason='mock validation error FAKE_CREDENTIAL', stream_id='mock-stream',
    ))
    assert result is False
    assert 'mock validation error' in output.getvalue()
    assert 'FAKE_CREDENTIAL' not in output.getvalue()


def test_bounded_queue_drops_nonblocking_and_stops_when_full(tmp_path):
    Logs = module('infrastructure.observability.logging').WorkspaceLogStore
    logger = logging.Logger('bounded-test', logging.INFO)
    store = Logs(tmp_path, logger, lambda: ['FAKE_CONFIGURED_CREDENTIAL'], 1)
    started, release, closed = Event(), Event(), Event()
    original = store.file_handler.emit
    def blocked_emit(record):
        started.set()
        assert release.wait(5)
        original(record)
    store.file_handler.emit = blocked_emit
    sentinel_queued = Event()
    enqueue_sentinel = store.listener.enqueue_sentinel
    def observed_sentinel():
        enqueue_sentinel()
        sentinel_queued.set()
    store.listener.enqueue_sentinel = observed_sentinel
    closer = None
    try:
        logger.info('first')
        assert started.wait(2)
        for index in range(300):
            logger.info('event %s FAKE_CONFIGURED_CREDENTIAL %s', index, 'x'*10000)
        assert store.queue_handler.queue.qsize() == 256
        assert store.dropped_records == 44
        # Queued messages themselves are already bounded and redacted.
        record = store.queue_handler.queue.queue[0]
        assert len(record.msg) <= 500
        assert 'FAKE_CONFIGURED_CREDENTIAL' not in record.msg
        def close():
            store.close()
            closed.set()
        closer = Thread(target=close)
        closer.start()
        assert sentinel_queued.wait(2)
        assert store.dropped_records == 45
        release.set()
        assert closed.wait(5)
        closer.join()
        store.close()
        assert store.listener._thread is None
        assert store.dropped_records >= 44
        assert store.query()['dropped_records'] == store.dropped_records
        assert 'FAKE_CONFIGURED_CREDENTIAL' not in store.path.read_text(encoding="utf-8")
        assert '已丢弃' in store.path.read_text(encoding="utf-8")
    finally:
        release.set()
        if closer:
            closer.join(5)
        store.close()


@pytest.mark.parametrize("error_type", [ValueError, PermissionError])
def test_private_api_expected_error_is_redacted(error_type):
    redactor = module('infrastructure.observability.redaction').SecretRedactor()
    redactor.add(['FAKE_CREDENTIAL'])
    owner = SimpleNamespace(_redactor=redactor)
    @module('interfaces.api.base').workspace_endpoint
    async def handler(self):
        raise error_type(r'bad input \u0046AKE_CREDENTIAL HTTPS://example.invalid/a?sig=FAKE_SIGNATURE')
    result = asyncio.run(handler(owner))
    assert '__workspace_error__' in result
    assert 'bad input' in result['__workspace_error__']
    assert 'FAKE_' not in result['__workspace_error__']


@pytest.mark.parametrize("sample", [
    "Cookie: app=FAKE_PRIVATE; name=FAKE_PRIVATE",
    "token=FAKE_PRIVATE",
    "id_token: FAKE_PRIVATE",
    "sk-FAKE_PRIVATE_EXAMPLEVALUE",
    "target_id=FAKE_PRIVATE group_id=FAKE_PRIVATE",
    "stream_id=FAKE_PRIVATE user_id=FAKE_PRIVATE",
    "user_id='FAKE_PRIVATE name' operator_user_id=FAKE_PRIVATE",
    "lookup_stream_ids=['first', 'FAKE_PRIVATE']",
    "session_key=qq:stream:FAKE_PRIVATE quota_key=qq:group:FAKE_PRIVATE",
    "account_id=FAKE_PRIVATE matched_message_id=FAKE_PRIVATE",
    {"raw_message": [{"text": "FAKE_PRIVATE"}]},
    "failed at /home/FAKE_PRIVATE/config.json",
    r"failed at C:\Users\FAKE_PRIVATE\config.json",
    {"error": {"message": "invalid", "prompt": "description including FAKE_PRIVATE"}},
    {"messages": [{"content": "FAKE_PRIVATE"}]},
])
def test_public_diagnostic_privacy_for_unregistered_credentials_and_input(sample):
    text = module("infrastructure.http").sanitize_provider_text(sample)
    assert "FAKE_PRIVATE" not in text


def test_validation_causes_do_not_expose_user_values_or_unknown_dictionary_keys():
    redaction = module("infrastructure.observability.redaction")
    ReferenceOptions = module("domain.references").ReferenceOptions
    logger = logging.Logger("validation")
    logger.addFilter(redaction.SecretRedactor())
    output = StringIO()
    logger.addHandler(logging.StreamHandler(output))
    cases = [
        {"self_reference": "FAKE_PRIVATE_INPUT"},
        {"FAKE_PRIVATE_KEY": "FAKE_PRIVATE_INPUT"},
        {"self_reference_tags": [dict(FAKE_PRIVATE=True)]},
    ]
    for arguments in cases:
        with pytest.raises(ValueError) as caught:
            try:
                ReferenceOptions.model_validate(arguments)
            except ValueError as error:
                logger.error("invalid: %s", error, exc_info=True)
                raise
        short = redaction.outward_error(SimpleNamespace(), caught.value)
        assert "FAKE_PRIVATE" not in short and "errors.pydantic" not in short and len(short) < 120
    assert "FAKE_PRIVATE" not in output.getvalue() and "input_value" not in output.getvalue()


def test_task_ids_survive_redaction_in_both_log_handlers(tmp_path):
    redactor = module("infrastructure.observability.redaction").SecretRedactor()
    logger = logging.Logger("two-sinks", logging.DEBUG)
    logger.addFilter(redactor)
    output = StringIO()
    logger.addHandler(logging.StreamHandler(output))
    store = module("infrastructure.observability.logging").WorkspaceLogStore(tmp_path, logger, lambda: [], 1)
    try:
        logger.info("task_id=abc123456def quota_key=qq:user:FAKE_PRIVATE account_id=FAKE_PRIVATE")
        logger.debug("lookup_stream_ids=%s source_message_id=%s", ["first", "FAKE_PRIVATE"], "FAKE_PRIVATE")
        stream_id = "PRIVATE_EXCEPTION_STREAM"
        try:
            raise ValueError("stream_id=" + stream_id)
        except ValueError:
            logger.exception("test task_id=abc123456def request_id=test-req-123 HTTP 503")
    finally:
        store.close()
    for text in (output.getvalue(), store.path.read_text(encoding="utf-8")):
        assert "FAKE_PRIVATE" not in text and "PRIVATE_EXCEPTION_STREAM" not in text
        assert text.count("task_id=abc123456def") == 2
        assert "request_id=test-req-123" in text and "HTTP 503" in text


def test_workspace_history_redacts_old_records_without_rewriting_or_splitting_lines(tmp_path):
    logs = module("infrastructure.observability.logging")
    raw = (
        b"old | INFO | task_id=abcdef123456 request_id=story-key user_id=FAKE_PRIVATE\r\n"
        b"oversized | INFO | task_id=abcdef123456 " + b"X" * (logs._LOG_BLOCK_BYTES * 4) +
        b" FAKE_PRIVATE\n"
        b"current | INFO | task_id=abcdef123456 old-key https://example.org/item?sig=FAKE_PRIVATE"
    )
    path = tmp_path / "logs" / "drawpic.log"
    path.parent.mkdir()
    path.write_bytes(raw)
    store = logs.WorkspaceLogStore(tmp_path, logging.Logger("sample"), lambda: ["old-key"])
    try:
        result = store.query("abc", "INFO")
        assert result["total"] == 2
        first, last = result["lines"]
        assert "FAKE_PRIVATE" not in str(result) and "old-key" not in last
        assert "request_id=story-key" in first and "https://example.org/item" in last
        assert store.query("abc", "INFO", cursor=result["cursor"])["unchanged"]
        assert not store.query("abc", "WARNING", cursor=result["cursor"])["lines"]
    finally:
        store.close()
    assert path.read_bytes() == raw


@pytest.mark.parametrize("size", [1, 4, 16, 17, 128])
def test_backward_log_reader_matches_whole_lines(monkeypatch, size):
    logs = module("infrastructure.observability.logging")
    monkeypatch.setattr(logs, "_LOG_BLOCK_BYTES", size)
    values = [b"a", b"", b"b" * size, b"c" * (size + 1), b"d", b"e" * (size * 4), b"f"]
    for start in range(size):
        raw = b"\n".join([b"H" * start, *values, b"T" * (size - start)])
        expected = [line for line in reversed(raw.split(b"\n")) if 0 < len(line) <= size]
        assert list(logs._recent_lines(BytesIO(raw), len(raw))) == expected
