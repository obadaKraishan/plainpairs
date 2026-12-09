"""Polite HTTP access to the label source and the pages that describe it.

Every request:
- carries the project's User-Agent, with a contact URL and never an email address;
- waits for the previous request to finish (the client is strictly sequential) and keeps a
  minimum interval between requests;
- backs off on HTTP 429 and 5xx, honoring ``Retry-After``, and gives up after a few tries;
- counts against one call cap and one byte cap for the whole session (retries count too);
- is read as a stream and stopped as soon as it is larger than the per-response limit, so a
  mistaken URL can never pull a bulk file;
- adds one line to the usage log: time, method, host, path, query, status, bytes and seconds.
  The log never holds a response body.

An HTTP 403 means the source has blocked us. The client raises :class:`SourceBlocked` and the
caller stops; it never retries or works around a block.
"""

from __future__ import annotations

import csv
import json
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import requests

from plainpairs import __version__, durable

CONTACT_URL = "https://github.com/obadaKraishan"
LOG_FIELDS = ["time", "method", "host", "path", "query", "status", "bytes", "seconds"]

#: Session limits: at most 300 calls and 300 MB in all, unless a prompt says otherwise.
DEFAULT_MAX_CALLS = 300
DEFAULT_MAX_BYTES = 300_000_000
#: No single answer may be larger than this. A bulk file goes through ``download`` with its
#: own, explicit limit instead.
DEFAULT_MAX_RESPONSE_BYTES = 25_000_000

#: Characters left as they are in a query string, so the log reads like the documentation.
_QUERY_SAFE = "$'(),:+\"[]*"


class SourceBlocked(RuntimeError):
    """The source answered 403, or kept failing after every retry. Stop using it."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class CapReached(RuntimeError):
    """The next request would go over the call cap or the byte cap."""


class RangeNotHonored(RuntimeError):
    """The server answered a byte-range request with the whole file (HTTP 200) or with another
    range than the one asked for. Nothing of the answer was read."""


def _content_range(value: str) -> tuple[int, int, int] | None:
    """``bytes FIRST-LAST/TOTAL`` as three numbers, or None if it is not in that form."""
    unit, _, rest = value.partition(" ")
    span, _, total = rest.partition("/")
    first, _, last = span.partition("-")
    if unit != "bytes" or not (first.isdigit() and last.isdigit() and total.isdigit()):
        return None
    return int(first), int(last), int(total)


class ResponseTooLarge(RuntimeError):
    """An answer was larger than the per-response limit; reading stopped."""

    def __init__(self, message: str, nbytes: int = 0) -> None:
        super().__init__(message)
        self.nbytes = nbytes


def user_agent() -> str:
    """The User-Agent sent with every request."""
    return f"plainpairs/{__version__} ({CONTACT_URL}) python-requests/{requests.__version__}"


def now_utc() -> str:
    """UTC time with milliseconds."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def build_url(url: str, params: Mapping[str, Any] | None = None) -> str:
    """Join ``params`` to ``url`` with spaces as ``%20`` (search expressions contain spaces)."""
    if not params:
        return url
    return f"{url}?{urlencode(dict(params), quote_via=quote, safe=_QUERY_SAFE)}"


class UsageLog:
    """Append-only CSV of request metadata. It never holds response bodies."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def append(
        self, when: str, method: str, url: str, status: int, nbytes: int, seconds: float
    ) -> None:
        parts = urlsplit(url)
        new = not self.path.exists() or self.path.stat().st_size == 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if new:
                writer.writerow(LOG_FIELDS)
            writer.writerow(
                [
                    when,
                    method,
                    parts.netloc,
                    parts.path,
                    parts.query,
                    status,
                    nbytes,
                    f"{seconds:.3f}",
                ]
            )
            durable.flush_file(fh)

    def rows(self) -> list[dict[str, str]]:
        if not self.path.exists():
            return []
        with self.path.open(newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))


@dataclass
class Budget:
    """One call cap and one byte cap for every request in a session."""

    max_calls: int = DEFAULT_MAX_CALLS
    max_bytes: int = DEFAULT_MAX_BYTES
    calls: int = 0
    nbytes: int = 0

    @classmethod
    def from_log(
        cls,
        rows: Iterable[dict[str, str]],
        since: str,
        max_calls: int = DEFAULT_MAX_CALLS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> Budget:
        """Start from the calls already logged since ``since`` (an ISO time in UTC)."""
        budget = cls(max_calls=max_calls, max_bytes=max_bytes)
        for row in rows:
            if row["time"] >= since:
                budget.record(int(row["bytes"] or 0))
        return budget

    @property
    def bytes_left(self) -> int:
        return max(self.max_bytes - self.nbytes, 0)

    def check_call(self) -> None:
        if self.calls >= self.max_calls:
            raise CapReached(
                f"The call cap ({self.max_calls:,}) is reached. Stop here, or ask for a higher cap."
            )
        if self.nbytes >= self.max_bytes:
            raise CapReached(
                f"The byte cap ({self.max_bytes:,}) is reached. Stop here, or ask for a higher cap."
            )

    def record(self, nbytes: int) -> None:
        self.calls += 1
        self.nbytes += nbytes


@dataclass(frozen=True)
class Response:
    """A finished answer: status, headers and the whole body (already size-checked)."""

    url: str
    status: int
    headers: Mapping[str, str]
    content: bytes
    seconds: float

    def json(self) -> Any:
        return json.loads(self.content)


@dataclass
class PoliteClient:
    """A sequential HTTP client. Pass a fake ``session`` in tests."""

    log: UsageLog
    budget: Budget = field(default_factory=Budget)
    session: Any = None
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    clock: Callable[[], str] = now_utc
    max_retries: int = 4
    base_delay: float = 5.0
    timeout: float = 120.0
    min_interval: float = 1.0
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    _last_end: float | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.session is None:
            self.session = requests.Session()

    def _headers(self, method: str) -> dict[str, str]:
        encoding = "identity" if method == "HEAD" else "gzip"
        return {"User-Agent": user_agent(), "Accept-Encoding": encoding}

    def _pace(self) -> None:
        """Keep at least ``min_interval`` seconds between one answer and the next request."""
        if self.min_interval and self._last_end is not None:
            wait = self._last_end + self.min_interval - self.monotonic()
            if wait > 0:
                self.sleep(wait)

    def _delay(self, headers: Mapping[str, str], attempt: int) -> float:
        retry_after = headers.get("Retry-After")
        if retry_after:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                pass
        return self.base_delay * (2**attempt)

    def _read(self, resp: Any, limit: int) -> bytes:
        declared = resp.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > limit:
            raise ResponseTooLarge(f"The server says the answer is {int(declared):,} bytes.")
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            total += len(chunk)
            if total > limit:
                raise ResponseTooLarge(
                    f"The answer passed {limit:,} bytes; reading stopped.", total
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def request(self, method: str, url: str, params: Mapping[str, Any] | None = None) -> Response:
        full = build_url(url, params)
        last_status = 0
        for attempt in range(self.max_retries + 1):
            self.budget.check_call()
            self._pace()
            when = self.clock()
            start = self.monotonic()
            status, body, headers = 0, b"", {}
            try:
                resp = self.session.request(
                    method, full, headers=self._headers(method), timeout=self.timeout, stream=True
                )
            except (requests.ConnectionError, requests.Timeout):
                resp = None
            try:
                if resp is not None:
                    status, headers = resp.status_code, dict(resp.headers)
                    if method != "HEAD":
                        limit = min(self.max_response_bytes, self.budget.bytes_left)
                        body = self._read(resp, limit)
            except ResponseTooLarge as exc:
                self._finish(when, method, full, status, exc.nbytes, start)
                raise ResponseTooLarge(f"{full}: {exc} Nothing was saved.", exc.nbytes) from exc
            finally:
                if resp is not None:
                    resp.close()
            self._finish(when, method, full, status, len(body), start)
            if status == 403:
                raise SourceBlocked(403, f"{full} answered 403 (blocked). Stop using this source.")
            if status == 0 or status == 429 or status >= 500:
                last_status = status
                if attempt < self.max_retries:
                    self.sleep(self._delay(headers, attempt))
                    continue
                break
            return Response(full, status, headers, body, self.monotonic() - start)
        what = "a network error" if last_status == 0 else f"HTTP {last_status}"
        raise SourceBlocked(
            last_status, f"{full} kept failing ({what}) after {self.max_retries + 1} tries."
        )

    def _finish(
        self, when: str, method: str, url: str, status: int, nbytes: int, start: float
    ) -> None:
        end = self.monotonic()
        self._last_end = end
        self.log.append(when, method, url, status, nbytes, end - start)
        self.budget.record(nbytes)

    def get(self, url: str, params: Mapping[str, Any] | None = None) -> Response:
        return self.request("GET", url, params)

    def get_json(self, url: str, params: Mapping[str, Any] | None = None) -> Any:
        resp = self.get(url, params)
        if resp.status != 200:
            raise RuntimeError(f"{resp.url} answered HTTP {resp.status}; expected 200.")
        return resp.json()

    def head(self, url: str) -> Response:
        """A HEAD request: the headers only, never the body."""
        return self.request("HEAD", url)

    def get_range(
        self, url: str, start: int = 0, end: int | None = None, *, suffix: int = 0, max_bytes: int
    ) -> tuple[bytes, int]:
        """One byte range of a file on the server, read into memory: bytes ``start`` to ``end``
        (both counted from 0 and included; ``end=None`` to the file's end), or, with ``suffix``,
        the file's last ``suffix`` bytes. Returns the bytes and the file's whole size.

        Only an HTTP 206 whose ``Content-Range`` is the range asked for is read. A 200 (the
        server ignores ranges and would send the whole file) or another range raises
        :class:`RangeNotHonored` before a byte of the body is read. ``max_bytes`` is this
        answer's own limit, given by the caller on purpose. Every attempt is one logged call
        against the caps; 429, 5xx, a network error and an answer cut short are tried again
        after a wait, and a 403 stops at once, as for any request.
        """
        spec = f"bytes=-{suffix}" if suffix else f"bytes={start}-{'' if end is None else end}"
        last_status = 0
        for attempt in range(self.max_retries + 1):
            self.budget.check_call()
            self._pace()
            when = self.clock()
            begin = self.monotonic()
            status, body, headers, got = 0, b"", {}, None
            failed = False
            ask = self._headers("HEAD")  # identity: the bytes as stored, never re-encoded
            ask["Range"] = spec
            try:
                resp = self.session.request(
                    "GET", url, headers=ask, timeout=self.timeout, stream=True
                )
            except (requests.ConnectionError, requests.Timeout):
                resp = None
            try:
                if resp is None:
                    failed = True
                else:
                    status, headers = resp.status_code, dict(resp.headers)
                    if status == 206:
                        got = _content_range(headers.get("Content-Range", ""))
                        if got is None:
                            raise RangeNotHonored(
                                f"{url} answered 206 without a readable Content-Range; nothing "
                                "was read."
                            )
                        first, last, total = got
                        if suffix:
                            ok = first == max(total - suffix, 0) and last == total - 1
                        else:
                            want_last = total - 1 if end is None else min(end, total - 1)
                            ok = first == start and last == want_last
                        if not ok:
                            raise RangeNotHonored(
                                f"{url} answered bytes {first}-{last} of {total:,}, not the range "
                                f"asked for ({spec}); nothing was read."
                            )
                        limit = min(max_bytes, self.budget.bytes_left)
                        try:
                            body = self._read(resp, limit)
                        except requests.RequestException:
                            failed = True
                        if not failed and len(body) != last - first + 1:
                            failed = True  # the answer ended early without an error
            except ResponseTooLarge as exc:
                self._finish(when, "GET", url, status, exc.nbytes, begin)
                raise ResponseTooLarge(f"{url}: {exc} Nothing was kept.", exc.nbytes) from exc
            except RangeNotHonored:
                self._finish(when, "GET", url, status, 0, begin)
                raise
            finally:
                if resp is not None:
                    resp.close()
            self._finish(when, "GET", url, status, len(body), begin)
            if status == 403:
                raise SourceBlocked(403, f"{url} answered 403 (blocked). Stop using this source.")
            if status == 200:
                raise RangeNotHonored(
                    f"{url} answered 200 (the whole file) to a range request ({spec}); nothing "
                    "was read."
                )
            if failed or status == 429 or status >= 500:
                last_status = status
                if attempt < self.max_retries:
                    self.sleep(self._delay(headers, attempt))
                    continue
                break
            if status != 206:
                raise SourceBlocked(
                    status, f"{url} answered HTTP {status} to {spec}; stop and look."
                )
            assert got is not None
            return body, got[2]
        what = "a network error" if last_status == 0 else f"HTTP {last_status}"
        raise SourceBlocked(
            last_status, f"{url} kept failing ({what}) after {self.max_retries + 1} tries."
        )

    def download(self, url: str, dest: Path | str, max_bytes: int) -> tuple[str, int]:
        """Stream one file to ``dest`` (written once, flushed, checked on disk).

        ``max_bytes`` is this file's own limit, given by the caller on purpose: a declared size
        over it, or over what is left of the byte cap, stops the download before a byte is read,
        and a stream that passes it is cut off and nothing is kept. One attempt only, so a
        failed download is never repeated behind the caller's back. Returns the SHA-256 and the
        size.
        """
        self.budget.check_call()
        self._pace()
        when = self.clock()
        start = self.monotonic()
        limit = min(max_bytes, self.budget.bytes_left)
        status, nbytes = 0, 0
        try:
            resp = self.session.request(
                "GET", url, headers=self._headers("HEAD"), timeout=self.timeout, stream=True
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            self._finish(when, "GET", url, 0, 0, start)
            raise SourceBlocked(
                0, f"{url} could not be reached ({exc}). Nothing was saved."
            ) from exc
        try:
            status = resp.status_code
            if status != 200:
                raise SourceBlocked(status, f"{url} answered HTTP {status}. Nothing was saved.")
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit:
                raise ResponseTooLarge(
                    f"{url} is {int(declared):,} bytes, over the limit of {limit:,}. "
                    "Nothing was downloaded."
                )

            def pieces() -> Iterable[bytes]:
                nonlocal nbytes
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    nbytes += len(chunk)
                    if nbytes > limit:
                        raise ResponseTooLarge(
                            f"{url} passed {limit:,} bytes; the download stopped and nothing "
                            "was kept.",
                            nbytes,
                        )
                    yield chunk

            digest, size = durable.write_chunks_once(dest, pieces())
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise SourceBlocked(0, f"{url} was cut off ({exc}). Nothing was kept.") from exc
        finally:
            resp.close()
            self._finish(when, "GET", url, status, nbytes, start)
        return digest, size

    def download_resumable(
        self,
        url: str,
        dest: Path | str,
        max_bytes: int,
        expected_md5: str = "",
        progress: Callable[[str], None] | None = None,
    ) -> tuple[str, str, int, int]:
        """Stream one large file to ``dest``, picking up a cut-off transfer where it stopped.

        The bytes go to ``.<name>.partial`` in the same folder. After a network error, a 429 or
        a 5xx the client waits (backing off as for any request) and asks for the rest with
        ``Range: bytes=<size on disk>-``. A server that answers 200 instead of 206 sends the
        whole file again, so the partial file is started over. A partial file left by an
        earlier run is resumed the same way. Every attempt is one logged call against the caps;
        a 403, or a declared size over ``max_bytes``, stops at once.

        When the stream is whole, the file is flushed and read back once for its MD5 and
        SHA-256. If ``expected_md5`` (the source's own checksum) is given and differs, the
        partial file is kept for inspection and :class:`durable.WriteCheckFailed` is raised;
        nothing appears under the final name. Otherwise the file is renamed to ``dest``, made
        read-only and its folder flushed: the final file is written once. Returns the MD5, the
        SHA-256, the size and the number of retries.
        """
        dest = Path(dest)
        if dest.exists():
            raise FileExistsError(f"{dest} exists. Raw files are written once and never replaced.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(f".{dest.name}.partial")
        say = progress or (lambda _s: None)
        retries = 0
        total: int | None = None
        for attempt in range(self.max_retries + 1):
            self.budget.check_call()
            self._pace()
            offset = partial.stat().st_size if partial.exists() else 0
            headers = self._headers("HEAD")
            if offset:
                headers["Range"] = f"bytes={offset}-"
            when = self.clock()
            start = self.monotonic()
            status, nbytes, failed = 0, 0, False
            try:
                resp = self.session.request(
                    "GET", url, headers=headers, timeout=self.timeout, stream=True
                )
            except (requests.ConnectionError, requests.Timeout):
                resp = None
            try:
                if resp is None:
                    failed = True
                else:
                    status = resp.status_code
                    if status == 403:
                        raise SourceBlocked(403, f"{url} answered 403 (blocked). Stop here.")
                    if status == 429 or status >= 500:
                        failed = True
                    elif status not in (200, 206):
                        raise SourceBlocked(
                            status, f"{url} answered HTTP {status}. The partial file is kept."
                        )
                    else:
                        if status == 200 and offset:
                            say(f"{url}: the server sent the whole file again; starting over")
                            partial.unlink()
                            offset = 0
                        if status == 206:
                            got = resp.headers.get("Content-Range", "")
                            if not got.startswith(f"bytes {offset}-"):
                                raise SourceBlocked(
                                    206,
                                    f"{url} resumed at {got!r}, not at byte {offset}. "
                                    "The partial file is kept; stop and look.",
                                )
                            whole = got.rsplit("/", 1)[-1]
                            total = int(whole) if whole.isdigit() else total
                        declared = resp.headers.get("Content-Length")
                        if declared and declared.isdigit():
                            if status == 200:
                                total = int(declared)
                            if offset + int(declared) > max_bytes:
                                raise ResponseTooLarge(
                                    f"{url} is {offset + int(declared):,} bytes, over the "
                                    f"limit of {max_bytes:,}. Nothing more was downloaded."
                                )
                        with partial.open("ab") as fh:
                            try:
                                for chunk in resp.iter_content(chunk_size=1 << 20):
                                    nbytes += len(chunk)
                                    if offset + nbytes > max_bytes:
                                        raise ResponseTooLarge(
                                            f"{url} passed {max_bytes:,} bytes; the download "
                                            "stopped.",
                                            nbytes,
                                        )
                                    if nbytes > self.budget.bytes_left:
                                        raise CapReached(
                                            f"The byte cap ({self.budget.max_bytes:,}) was "
                                            f"reached during {url}; the partial file is kept."
                                        )
                                    fh.write(chunk)
                            except requests.RequestException:
                                failed = True
                            finally:
                                durable.flush_file(fh)
                        size = offset + nbytes
                        if not failed and total is not None and size < total:
                            failed = True  # the stream ended early without an error
            finally:
                if resp is not None:
                    resp.close()
                self._finish(when, "GET", url, status, nbytes, start)
            if not failed:
                break
            retries += 1
            if attempt >= self.max_retries:
                raise SourceBlocked(
                    status,
                    f"{url} kept failing after {self.max_retries + 1} tries; the partial file "
                    f"({partial.stat().st_size if partial.exists() else 0:,} bytes) is kept, "
                    "so a later run resumes it.",
                )
            wait = self._delay(dict(resp.headers) if resp is not None else {}, attempt)
            say(f"{url}: attempt {attempt + 1} cut off (HTTP {status}); waiting {wait:.0f} s")
            self.sleep(wait)
        md5, sha = durable.md5_sha256_file(partial)
        if expected_md5 and md5 != expected_md5.lower():
            raise durable.WriteCheckFailed(
                f"{url}: the file on disk has MD5 {md5}, not {expected_md5} as the source lists. "
                f"It is kept as {partial} and nothing was saved under {dest.name}; stop and look."
            )
        size = partial.stat().st_size
        partial.rename(dest)
        dest.chmod(0o444)
        durable.flush_folder(dest.parent)
        return md5, sha, size, retries
