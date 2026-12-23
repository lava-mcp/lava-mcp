import logging

from lava_mcp.logredact import RedactSecrets, redact, uvicorn_log_config

SECRET = "s3cr3t-Tok_en.value"


def test_redacts_auth_header_in_a_logged_command():
    line = (
        '[conn=275, chan=0] Command: curl -fsSL -H "Authorization: Bearer '
        + SECRET
        + '" -o x.tar https://lava.example/mcp/artifacts/abc/x.tar'
    )
    out = redact(line)
    assert SECRET not in out
    assert '"Authorization: <redacted>"' in out
    assert "https://lava.example/mcp/artifacts/abc/x.tar" in out


def test_redacts_bearer_lava_token_and_connect_ticket():
    assert SECRET not in redact(f"Bearer {SECRET}")
    assert SECRET not in redact(f"X-Lava-Token: {SECRET}")
    out = redact(f'"GET /mcp/connect/{SECRET} HTTP/1.1" 200')
    assert out == '"GET /mcp/connect/<redacted> HTTP/1.1" 200'
    assert redact(f"/x?ticket={SECRET}&a=1") == "/x?ticket=<redacted>&a=1"


def test_leaves_ordinary_lines_alone():
    line = "gateway WS: bridging 10.0.0.1 to asyncssh"
    assert redact(line) == line


def _record(msg, args):
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, None)


def test_filter_redacts_tuple_args_in_place():
    # uvicorn's access formatter reads record.args itself, so they stay a tuple
    rec = _record(
        '%s - "%s %s HTTP/%s" %d',
        ("172.18.0.6:1", "GET", f"/mcp/connect/{SECRET}", "1.1", 200),
    )
    assert RedactSecrets().filter(rec)
    assert isinstance(rec.args, tuple)
    assert SECRET not in rec.getMessage()
    assert rec.args[4] == 200


def test_filter_redacts_message_and_dict_args():
    rec = _record(f"Command: curl -H 'Authorization: {SECRET}'", None)
    RedactSecrets().filter(rec)
    assert SECRET not in rec.getMessage()
    rec = _record("%(cmd)s", ({"cmd": f"Bearer {SECRET}"},))
    RedactSecrets().filter(rec)
    assert SECRET not in rec.getMessage()


def test_uvicorn_config_redacts_access_lines():
    import logging.config

    logging.config.dictConfig(uvicorn_log_config())
    access = logging.getLogger("uvicorn.access")
    handler = access.handlers[0]
    assert any(isinstance(f, RedactSecrets) for f in handler.filters)
    rec = _record(
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", f"/mcp/connect/{SECRET}", "1.1", 200),
    )
    handler.filter(rec)
    assert SECRET not in handler.format(rec)
