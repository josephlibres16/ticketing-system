import json
import logging

from app import logctx
from app.config import get_settings
from app.logging_config import JsonFormatter, configure_logging
from tests.conftest import make_ticket


def _fmt(msg="hello", extra=None, exc=False, level=logging.INFO):
    rec = logging.LogRecord("app.test", level, __file__, 1, msg, None, None)
    for k, v in (extra or {}).items():
        setattr(rec, k, v)
    if exc:
        try:
            raise ValueError("kaput")
        except ValueError:
            import sys

            rec.exc_info = sys.exc_info()
    return JsonFormatter().format(rec)


def test_json_is_parseable_with_core_fields():
    d = json.loads(_fmt("hello"))
    assert d["msg"] == "hello" and d["level"] == "INFO" and d["logger"] == "app.test"
    assert d["ts"].endswith("Z")
    assert "ticket" not in d and "request_id" not in d


def test_ticket_context_present_inside_bind_and_absent_after(db):
    t = make_ticket(db, "IT")
    with logctx.bind_ticket(t):
        d = json.loads(_fmt())
        assert d["ticket"] == t.number and d["ticket_id"] == t.id
    d = json.loads(_fmt())
    assert "ticket" not in d and "ticket_id" not in d


def test_bind_resets_on_exception():
    try:
        with logctx.bind(job="poll"):
            raise RuntimeError("x")
    except RuntimeError:
        pass
    assert "job" not in json.loads(_fmt())


def test_unknown_extra_dropped_allowlisted_kept():
    d = json.loads(_fmt(extra={"body": "SECRET BODY", "subject": "s", "event": "x", "count": 3}))
    assert "body" not in d and "subject" not in d
    assert d["event"] == "x" and d["count"] == 3
    assert "SECRET BODY" not in _fmt(extra={"body": "SECRET BODY"})


def test_secret_setting_values_redacted():
    secret = get_settings().SECRET_KEY.get_secret_value()
    out = _fmt(f"leaked {secret} here", extra={"event": secret}, exc=False)
    assert secret not in out and "[redacted]" in out


def test_exception_fields():
    d = json.loads(_fmt("boom", exc=True, level=logging.ERROR))
    assert d["exc_type"] == "ValueError" and "kaput" in d["exc"]


def test_configure_logging_idempotent_and_format_switch():
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        configure_logging(fmt="json")
        configure_logging(fmt="text")
        configure_logging(fmt="json")
        ours = [h for h in root.handlers if getattr(h, "_ticketing_stdout_handler", False)]
        assert len(ours) == 1 and isinstance(ours[0].formatter, JsonFormatter)
    finally:
        root.handlers = before


def test_request_id_header_and_one_log_line(make_client, caplog):
    client = make_client()
    with caplog.at_level(logging.INFO, logger="app.main"):
        r = client.get("/login?secret=abc")
    rid = r.headers["X-Request-ID"]
    assert len(rid) == 8
    rec = [x for x in caplog.records if getattr(x, "event", None) == "request"]
    assert len(rec) == 1
    assert rec[0].path == "/login" and rec[0].status_code == 200 and rec[0].method == "GET"
    assert "abc" not in JsonFormatter().format(rec[0])  # no query string
    # healthz is not logged
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.main"):
        client.get("/healthz")
    assert not [x for x in caplog.records if getattr(x, "event", None) == "request"]
