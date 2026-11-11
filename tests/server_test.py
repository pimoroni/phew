import asyncio
import unittest
from unittest import mock
from unittest.mock import patch

machine_mock = mock.MagicMock()
machine_mock.Pin = mock.MagicMock()
gc_mock = mock.MagicMock()
patch.dict("sys.modules", machine=machine_mock).start()
patch.dict("sys.modules", gc=gc_mock).start()

# server.py grabs the event loop at import time, and calls time.ticks_ms()
patch("asyncio.get_event_loop", mock.MagicMock()).start()
patch("time.ticks_ms", mock.MagicMock(return_value=0), create=True).start()

from phew import server


class Reader:
  def __init__(self, request):
    self.data = request

  async def readline(self):
    end = self.data.find(b"\n") + 1 or len(self.data)
    line, self.data = self.data[:end], self.data[end:]
    return line

  async def read(self, count):
    chunk, self.data = self.data[:count], self.data[count:]
    return chunk

  async def readexactly(self, count):
    return await self.read(count)

  async def readinto(self, buffer):
    count = min(len(buffer), len(self.data))
    buffer[:count] = self.data[:count]
    self.data = self.data[count:]
    return count


class Writer:
  def __init__(self):
    self.written = b""
    self.closed = False

  def write(self, data):
    self.written += data.encode() if isinstance(data, str) else bytes(data)

  async def drain(self):
    pass

  def close(self):
    self.closed = True

  async def wait_closed(self):
    pass


GET = b"GET /thing HTTP/1.1\r\nHost: pico.wireless\r\n\r\n"


class HandleRequestTest(unittest.TestCase):
  """Drives the module-level API, which is what existing applications use."""

  def setUp(self):
    server.default_phew_app = None
    # the real logging module wants a working machine.RTC and writes to log.txt
    logging_patch = patch.object(server, "logging")
    self.logging = logging_patch.start()
    self.addCleanup(logging_patch.stop)

  def handle(self, request=GET):
    writer = Writer()
    asyncio.run(server.default_phew()._handle_request(Reader(request), writer))
    status_line = writer.written.split(b"\r\n")[0].decode()
    return status_line, writer

  def test_no_route_and_no_catchall_is_404(self):
    status_line, writer = self.handle()
    self.assertEqual(status_line, "HTTP/1.1 404 Not Found")
    self.assertTrue(writer.closed)

  def test_handler_returning_nothing_is_500(self):
    server.add_route("/thing", lambda request: None)
    status_line, writer = self.handle()
    self.assertEqual(status_line, "HTTP/1.1 500 Internal Server Error")
    self.assertTrue(writer.closed)
    self.logging.error.assert_called_once()

  def test_catchall_returning_nothing_is_500(self):
    server.set_callback(lambda request: None)
    status_line, writer = self.handle()
    self.assertEqual(status_line, "HTTP/1.1 500 Internal Server Error")
    self.assertTrue(writer.closed)

  def test_handler_returning_a_string_is_200(self):
    server.add_route("/thing", lambda request: "hello")
    status_line, writer = self.handle()
    self.assertEqual(status_line, "HTTP/1.1 200 OK")
    self.assertIn(b"hello", writer.written)
    self.assertTrue(writer.closed)

  def test_handler_status_is_preserved(self):
    server.add_route("/thing", lambda request: ("nope", 404))
    status_line, _ = self.handle()
    self.assertEqual(status_line, "HTTP/1.1 404 Not Found")

  def test_malformed_request_line_closes_the_connection(self):
    _, writer = self.handle(b"\r\n")
    self.assertEqual(writer.written, b"")
    self.assertTrue(writer.closed)


class SessionCookieTest(unittest.TestCase):
  def setUp(self):
    self.app = server.Phew()
    self.session = self.app.create_session()

  def request_with_cookie(self, cookie):
    request = server.Request("GET", "/", "HTTP/1.1")
    request.headers = {"cookie": cookie} if cookie is not None else {}
    return request

  def test_single_session_cookie(self):
    request = self.request_with_cookie(f"sessionid={self.session.session_id}")
    self.assertIs(self.app.get_session(request), self.session)

  def test_session_cookie_among_others(self):
    request = self.request_with_cookie(f"theme=dark; sessionid={self.session.session_id}; lang=en")
    self.assertIs(self.app.get_session(request), self.session)

  def test_no_or_malformed_cookie(self):
    for cookie in (None, "", "theme", "sessionid=nope", "a=b=c"):
      self.assertIsNone(self.app.get_session(self.request_with_cookie(cookie)))


class GeneratorResponseTest(unittest.TestCase):
  def setUp(self):
    server.default_phew_app = None
    logging_patch = patch.object(server, "logging")
    logging_patch.start()
    self.addCleanup(logging_patch.stop)

  def test_mixed_str_and_bytes_chunks_are_written_in_order(self):
    def body():
      yield b"<p>"
      for i in range(300):
        yield f"{i},"
      yield b"</p>"
    server.add_route("/thing", lambda request: body())
    writer = Writer()
    asyncio.run(server.default_phew()._handle_request(Reader(GET), writer))
    expected = b"<p>" + "".join(f"{i}," for i in range(300)).encode() + b"</p>"
    self.assertTrue(writer.written.endswith(b"\r\n\r\n" + expected))


def post(path, content_type, body, content_length=None):
  content_length = len(body) if content_length is None else content_length
  return (
    f"POST {path} HTTP/1.1\r\nHost: pico.wireless\r\n"
    f"Content-Type: {content_type}\r\nContent-Length: {content_length}\r\n\r\n"
  ).encode() + body


class RequestBodyTest(unittest.TestCase):
  boundary = "----phewtestboundary"

  def setUp(self):
    server.default_phew_app = None
    logging_patch = patch.object(server, "logging")
    logging_patch.start()
    self.addCleanup(logging_patch.stop)
    self.form = None

    def handler(request):
      self.form = request.form
      return "ok"
    server.add_route("/thing", handler, methods=["POST"])

  def handle(self, request):
    writer = Writer()
    asyncio.run(asyncio.wait_for(server.default_phew()._handle_request(Reader(request), writer), 1))
    return writer

  def multipart(self, fields, terminate=True):
    body = b"".join(
      f'--{self.boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value.encode() + b"\r\n"
      for name, value in fields
    )
    if terminate:
      body += f"--{self.boundary}--\r\n".encode()
    return post("/thing", f"multipart/form-data; boundary={self.boundary}", body)

  def test_urlencoded_form(self):
    self.handle(post("/thing", "application/x-www-form-urlencoded", b"a=1&b=two+words&c=%E2%9C%93"))
    self.assertEqual(self.form, {"a": "1", "b": "two words", "c": "\u2713"})

  def test_urlencoded_form_shorter_than_content_length(self):
    self.handle(post("/thing", "application/x-www-form-urlencoded", b"a=1&b=2", content_length=100))
    self.assertEqual(self.form, {"a": "1", "b": "2"})

  def test_multipart_preserves_line_breaks_and_whitespace(self):
    self.handle(self.multipart((("name", "Phil"), ("message", "  line one\r\nline two\n\nend  "))))
    self.assertEqual(self.form, {"name": "Phil", "message": "  line one\r\nline two\n\nend  "})

  def test_multipart_empty_value(self):
    self.handle(self.multipart((("empty", ""), ("other", "x"))))
    self.assertEqual(self.form, {"empty": "", "other": "x"})

  def test_truncated_multipart_does_not_hang(self):
    self.handle(self.multipart((("name", "Phil"), ("cut", "short")), terminate=False))
    self.assertEqual(self.form, {"name": "Phil"})


class FileResponseBodyTest(unittest.TestCase):
  def setUp(self):
    server.default_phew_app = None
    logging_patch = patch.object(server, "logging")
    logging_patch.start()
    self.addCleanup(logging_patch.stop)

  def test_file_is_written_in_full(self):
    server.add_route("/thing", lambda request: server.FileResponse("tests/testlog_1.txt"))
    writer = Writer()
    asyncio.run(server.default_phew()._handle_request(Reader(GET), writer))
    with open("tests/testlog_1.txt", "rb") as f:
      expected = f.read()
    self.assertGreater(len(expected), server._write_chunk_size)
    self.assertTrue(writer.written.endswith(b"\r\n\r\n" + expected))


class SessionPurgeTest(unittest.TestCase):
  def test_expired_sessions_are_purged_on_create(self):
    app = server.Phew()
    expired = app.create_session(max_age=-1)
    live = app.create_session()
    self.assertNotIn(expired, app.sessions)
    self.assertIn(live, app.sessions)
    newest = app.create_session()
    self.assertEqual(app.sessions, [live, newest])


class ResponseHeadersTest(unittest.TestCase):
  def test_responses_do_not_share_headers(self):
    first = server.Response("first")
    first.add_header("Content-Length", 5)
    self.assertEqual(server.Response("second").headers, {})

  def test_file_response_does_not_leak_headers(self):
    server.FileResponse("tests/server_test.py")
    self.assertEqual(server.Response("body").headers, {})

  def test_missing_file_is_404(self):
    self.assertEqual(server.FileResponse("no/such/file").status, 404)


class QueryStringTest(unittest.TestCase):
  def test_decodes_keys_and_values(self):
    self.assertEqual(
      server._parse_query_string("nickname=%C2%B0dial&other=1"),
      {"nickname": "\u00b0dial", "other": "1"},
    )

  def test_parameter_without_a_value(self):
    self.assertEqual(server._parse_query_string("flag"), {"flag": ""})
    self.assertEqual(server._parse_query_string("a=1&flag"), {"a": "1", "flag": ""})

  def test_empty_parameters_are_skipped(self):
    self.assertEqual(server._parse_query_string("a=1&&b=2"), {"a": "1", "b": "2"})
    self.assertEqual(server._parse_query_string(""), {})

  def test_malformed_escapes_do_not_raise(self):
    for query in ("a=%FF", "a=%ZZ", "a=%", "a=%C3"):
      self.assertIsInstance(server._parse_query_string(query), dict)


if __name__ == "__main__":
  unittest.main()
