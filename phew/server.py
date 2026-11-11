import binascii
import gc
import random

import asyncio
import os
import time
from . import logging


def file_exists(filename):
  try:
    return (os.stat(filename)[0] & 0x4000) == 0
  except OSError:
    return False


def urldecode(text):
  """Decode url encoding, tolerating malformed input.

  Non-hex characters after a % are passed through literally, and byte sequences
  that are not valid utf-8 become the unicode replacement character."""
  text = text.replace("+", " ")
  result = []
  token_caret = 0
  # decode any % encoded characters
  while True:
    start = text.find("%", token_caret)
    if start == -1:
      result += text[token_caret:]
      break
    result += text[token_caret:start]
    encoded = bytearray()
    # a utf-8 character can span several % escapes, so gather the whole run
    while len(text) > start and text[start] == "%":
      try:
        encoded.append(int(text[start + 1:start + 3], 16))
      except ValueError:
        result += _decode_or_replace(encoded)
        # not an encoded byte, so pass the text through as-is
        result += text[start:start + 3]
        encoded = bytearray()
      token_caret = start + 3
      start = start + 3
    result += _decode_or_replace(encoded)
  return "".join(result)


def _decode_or_replace(encoded):
  try:
    return encoded.decode()
  except (UnicodeError, UnicodeDecodeError):
    return "\ufffd"


def _parse_query_string(query_string):
  result = {}
  for parameter in query_string.split("&"):
    if not parameter:
      continue
    # a parameter with no "=" is a key with an empty value
    key, _, value = parameter.partition("=")
    result[urldecode(key)] = urldecode(value)
  return result


class Request:
  def __init__(self, method, uri, protocol):
    self.method = method
    self.uri = uri
    self.protocol = protocol
    self.form = {}
    self.data = {}
    self.query = {}
    query_string_start = uri.find("?") if uri.find("?") != -1 else len(uri)
    self.path = uri[:query_string_start]
    self.query_string = uri[query_string_start + 1:]
    if self.query_string:
      self.query = _parse_query_string(self.query_string)

  def __str__(self):
    return f"""\
request: {self.method} {self.path} {self.protocol}
headers: {self.headers}
form: {self.form}
data: {self.data}"""


class Response:
  def __init__(self, body, status=200, headers=None):
    self.status = status
    self.headers = headers if headers is not None else {}
    self.body = body

  def add_header(self, name, value):
    self.headers[name] = value

  def __str__(self):
    return f"""\
status: {self.status}
headers: {self.headers}
body: {self.body}"""


content_type_map = {
  "html": "text/html",
  "jpg": "image/jpeg",
  "jpeg": "image/jpeg",
  "svg": "image/svg+xml",
  "json": "application/json",
  "png": "image/png",
  "css": "text/css",
  "js": "text/javascript",
  "csv": "text/csv",
  "txt": "text/plain",
  "bin": "application/octet-stream",
  "xml": "application/xml",
  "gif": "image/gif",
}


class FileResponse(Response):
  def __init__(self, file, status=200, headers=None):
    self.status = 404
    self.headers = headers if headers is not None else {}
    self.file = file

    try:
      if (os.stat(self.file)[0] & 0x4000) == 0:
        self.status = 200

        # auto set content type
        extension = self.file.split(".")[-1].lower()
        if extension in content_type_map:
          self.headers["Content-Type"] = content_type_map[extension]

        self.headers["Content-Length"] = os.stat(self.file)[6]
    except OSError:
      pass


class Route:
  def __init__(self, path, handler, methods=None):
    methods = methods if methods is not None else ["GET"]
    self.path = path
    self.methods = methods
    self.handler = handler
    self.path_parts = path.split("/")

  # returns True if the supplied request matches this route
  def matches(self, request):
    if request.method not in self.methods:
      return False
    compare_parts = request.path.split("/")
    if len(compare_parts) != len(self.path_parts):
      return False
    for part, compare in zip(self.path_parts, compare_parts):
      if not part.startswith("<") and part != compare:
        return False
    return True

  # call the route handler passing any named parameters in the path
  def call_handler(self, request):
    parameters = {}
    for part, compare in zip(self.path_parts, request.path.split("/")):
      if part.startswith("<"):
        name = part[1:-1]
        parameters[name] = compare

    return self.handler(request, **parameters)

  def __str__(self):
    return f"""\
path: {self.path}
methods: {self.methods}
"""

  def __repr__(self):
    return f"<Route object {self.path} ({', '.join(self.methods)})>"


# parses the headers for a http request (or the headers attached to
# each field in a multipart/form-data)
async def _parse_headers(reader):
  headers = {}
  while True:
    header_line = await reader.readline()
    if header_line == b"\r\n": # crlf denotes body start
      break
    name, value = header_line.decode().strip().split(": ", 1)
    headers[name.lower()] = value
  return headers



# if the content type is multipart/form-data then parse the fields
async def _parse_form_data(reader, headers):
  boundary = headers["content-type"].split("boundary=")[1]
  # discard first boundary line
  await reader.readline()

  delimiter = b"--" + boundary.encode()
  terminator = delimiter + b"--"

  form = {}
  while True:
    # get the field name
    field_headers = await _parse_headers(reader)
    if len(field_headers) == 0:
      break
    name = field_headers["content-disposition"].split('name="')[1][:-1]
    # get the field value
    lines = []
    while True:
      line = await reader.readline()
      if not line:
        return form
      boundary_line = line.rstrip(b"\r\n")
      if boundary_line == delimiter or boundary_line == terminator:
        value = b"".join(lines)
        if value.endswith(b"\r\n"):
          value = value[:-2]
        form[name] = value.decode()
        if boundary_line == terminator:
          return form
        break
      lines.append(line)
  return None


# if the content type is application/json then parse the body
async def _parse_json_body(reader, headers):
  import json
  content_length_bytes = int(headers["content-length"])
  body = await reader.readexactly(content_length_bytes)
  return json.loads(body.decode())


_write_chunk_size = 1024

status_message_map = {
  200: "OK", 201: "Created", 202: "Accepted",
  203: "Non-Authoritative Information", 204: "No Content",
  205: "Reset Content", 206: "Partial Content", 300: "Multiple Choices",
  301: "Moved Permanently", 302: "Found", 303: "See Other",
  304: "Not Modified", 305: "Use Proxy", 306: "Switch Proxy",
  307: "Temporary Redirect", 308: "Permanent Redirect",
  400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
  404: "Not Found", 405: "Method Not Allowed", 406: "Not Acceptable",
  408: "Request Timeout", 409: "Conflict", 410: "Gone",
  414: "URI Too Long", 415: "Unsupported Media Type",
  416: "Range Not Satisfiable", 418: "I'm a teapot",
  500: "Internal Server Error", 501: "Not Implemented"
}

class Session:

  """
  Session class used to store all the attributes of a session.
  """

  def __init__(self, max_age=86400):
    # create a 128 bit session id encoded in hex
    n = []
    for _ in range(4):
      n.append(random.getrandbits(32).to_bytes(4, "big"))
    self.session_id = binascii.hexlify(bytearray().join(n)).decode()
    self.expires = time.time() + max_age
    self.max_age = max_age

  def expired(self):
    return self.expires < time.time()


class Phew:

  def __init__(self):
    self._routes = []
    self._login_required = set()
    self.catchall_handler = None
    self._login_catchall = None
    self.loop = asyncio.get_event_loop()
    self.sessions = []

  # handle an incoming request to the web server
  async def _handle_request(self, reader, writer):

    # Do a GC collect before handling the request
    gc.collect()

    response = None

    request_start_time = time.ticks_ms()

    request_line = await reader.readline()
    try:
      method, uri, protocol = request_line.decode().split()
    except Exception as e:  # noqa: BLE001
      logging.error(e)
      writer.close()
      await writer.wait_closed()
      return

    request = Request(method, uri, protocol)
    request.headers = await _parse_headers(reader)
    if "content-length" in request.headers and "content-type" in request.headers:
      if request.headers["content-type"].startswith("multipart/form-data"):
        request.form = await _parse_form_data(reader, request.headers)
      if request.headers["content-type"].startswith("application/json"):
        request.data = await _parse_json_body(reader, request.headers)
      if request.headers["content-type"].startswith("application/x-www-form-urlencoded"):
        remaining = int(request.headers["content-length"])
        chunks = []
        while remaining > 0:
          data = await reader.read(remaining)
          if not data:
            break
          chunks.append(data)
          remaining -= len(data)
        form_data = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        request.form = _parse_query_string(form_data.decode())

    route = self._match_route(request)
    if route and self._login_catchall and self.is_login_required(route.handler) and not self.active_session(request):
      response = self._login_catchall(request)
    elif route:
      response = route.call_handler(request)
    elif self.catchall_handler:
      if self.is_login_required(self.catchall_handler) and not self.active_session(request):
        # handle the case that the catchall handler is annotated with @login_required()
        response = self._login_catchall(request)
      else:
        response = self.catchall_handler(request)
    else:
      response = ("Not Found", 404, "text/plain")

    # a handler that returns nothing would otherwise take the connection down
    # with it, leaving the socket open and the client waiting
    if response is None:
      logging.error(f"! no response returned for {request.method} {request.path}")
      response = ("Internal Server Error", 500, "text/plain")

    # if shorthand body generator only notation used then convert to tuple
    if type(response).__name__ == "generator":
      response = (response,)

    # if shorthand body text only notation used then convert to tuple
    if isinstance(response, str):
      response = (response,)

    # if shorthand tuple notation used then build full response object
    if isinstance(response, tuple):
      body = response[0]
      status = response[1] if len(response) >= 2 else 200
      content_type = response[2] if len(response) >= 3 else "text/html"
      response = Response(body, status=status)
      response.add_header("Content-Type", content_type)
      if hasattr(body, "__len__"):
        response.add_header("Content-Length", len(body))

    # write status line
    status_message = status_message_map.get(response.status, "Unknown")
    writer.write(f"HTTP/1.1 {response.status} {status_message}\r\n".encode("ascii"))

    # write headers
    for key, value in response.headers.items():
      writer.write(f"{key}: {value}\r\n".encode("ascii"))

    # blank line to denote end of headers
    writer.write("\r\n".encode("ascii"))

    if isinstance(response, FileResponse):
      # file
      buffer = bytearray(_write_chunk_size)
      buffer_view = memoryview(buffer)
      with open(response.file, "rb") as f:
        while True:
          count = f.readinto(buffer)
          if not count:
            break
          writer.write(buffer_view[:count])
          await writer.drain()
    elif type(response.body).__name__ == "generator":
      # generator
      pending = []
      pending_size = 0
      for chunk in response.body:
        if isinstance(chunk, str):
          chunk = chunk.encode()
        pending.append(chunk)
        pending_size += len(chunk)
        if pending_size >= _write_chunk_size:
          writer.write(b"".join(pending))
          await writer.drain()
          pending = []
          pending_size = 0
      if pending:
        writer.write(b"".join(pending))
        await writer.drain()
    else:
      # string/bytes
      writer.write(response.body)
      await writer.drain()

    writer.close()
    await writer.wait_closed()

    processing_time = time.ticks_ms() - request_start_time
    logging.info(f"> {request.method} {request.path} ({response.status} {status_message}) [{processing_time}ms]")


  # adds a new route to the routing table
  def add_route(self, path, handler, methods=None):
    methods = methods if methods is not None else ["GET"]
    self._routes.append(Route(path, handler, methods))
    # descending complexity order so most complex routes matched first
    self._routes = sorted(self._routes, key=lambda route: len(route.path_parts), reverse=True)


  def set_callback(self, handler):
    self.catchall_handler = handler


  # decorator shorthand for adding a route
  def route(self, path, methods=None):
    methods = methods if methods is not None else ["GET"]
    def _route(f):
      self.add_route(path, f, methods=methods)
      return f
    return _route


  # add the handler to the _login_required list
  def add_login_required(self, handler):
    self._login_required.add(handler)


  def is_login_required(self, handler):
    return handler in self._login_required


  # decorator indicating that authentication is required for a handler
  def login_required(self):
    def _login_required(f):
      self.add_login_required(f)
      return f
    return _login_required


  def set_login_catchall(self, handler):
    self._login_catchall = handler


  # decorator for adding login_handler route
  def login_catchall(self):
    def _login_catchall(f):
      self.set_login_catchall(f)
      return f
    return _login_catchall


  # decorator for adding catchall route
  def catchall(self):
    def _catchall(f):
      self.set_callback(f)
      return f
    return _catchall

  def redirect(self, url, status = 301):
    return Response("", status, {"Location": url})

  def serve_file(self, file):
    return FileResponse(file)

  # returns the route matching the supplied path or None
  def _match_route(self, request):
    for route in self._routes:
      if route.matches(request):
        return route
    return None

  def run_as_task(self, loop, host = "0.0.0.0", port = 80, ssl=None):
    loop.create_task(asyncio.start_server(self._handle_request, host, port, ssl=ssl))

  def run(self, host = "0.0.0.0", port = 80, ssl=None):
    logging.info("> starting web server on port {}".format(port))
    self.loop.create_task(asyncio.start_server(self._handle_request, host, port, ssl=ssl))
    self.loop.run_forever()

  def stop(self):
    self.loop.stop()

  def close(self):
    self.loop.close()

  def create_session(self, max_age=86400):
    self.sessions = [s for s in self.sessions if not s.expired()]
    session = Session(max_age=max_age)
    self.sessions.append(session)
    return session

  def get_session(self, request):
    for cookie in request.headers.get("cookie", "").split(";"):
      name, _, value = cookie.strip().partition("=")
      if name == "sessionid":
        for s in self.sessions:
          if s.session_id == value:
            return s
    return None

  def remove_session(self, request):
    session = self.get_session(request)
    if session is not None:
      self.sessions.remove(session)

  def active_session(self, request):
    session = self.get_session(request)
    return session is not None and not session.expired()

# Compatibility methods
default_phew_app = None


def default_phew():
  global default_phew_app
  if not default_phew_app:
    default_phew_app = Phew()
  return default_phew_app


def add_route(path, handler, methods=None):
  default_phew().add_route(path, handler, methods)


def set_callback(handler):
  default_phew().set_callback(handler)


# decorator shorthand for adding a route
def route(path, methods=None):
  methods = methods if methods is not None else ["GET"]
  return default_phew().route(path, methods)


# decorator for adding catchall route
def catchall():
  return default_phew().catchall()


def redirect(url, status=301):
  return default_phew().redirect(url, status)


def serve_file(file):
  return default_phew().serve_file(file)


def run(host="0.0.0.0", port=80):
  default_phew().run(host, port)


def stop():
  default_phew().stop()


def close():
  default_phew().close()
