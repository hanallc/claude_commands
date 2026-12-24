"""Sign S3 object URLs with SigV4; gate and Hana transports share it."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterator
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
from http.client import HTTPSConnection, HTTPResponse
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from functools import partial
from socket import SHUT_RDWR
import time
from urllib.parse import quote
from xml.etree import ElementTree

from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, KEY_REFUSED_CODES
from scripts.lib.cancellation import start_masked_thread

_REFRESH_CODES = KEY_REFUSED_CODES | {'InvalidToken', 'TokenRefreshRequired'}
_S3_CODES = _REFRESH_CODES | {'NoSuchKey', 'NoSuchBucket', 'AccessDenied', 'RequestTimeout',
                              'PermanentRedirect', 'AuthorizationHeaderMalformed', 'RequestTimeTooSkewed'}


@dataclass(frozen=True, repr=False)
class SigningKey:
    access: str
    secret: str
    token: str = ''


EXPORT_CREDENTIALS = ('configure', 'export-credentials', '--format', 'process')


def signing_key(row: dict[str, object]) -> SigningKey:
    """Read the reply of EXPORT_CREDENTIALS."""
    match row:
        case {'AccessKeyId': str(access), 'SecretAccessKey': str(secret)} if access and secret:
            token = row.get('SessionToken', '')
            if isinstance(token, str):
                return SigningKey(access, secret, token)
        case _:
            pass
    raise AwsUnavailable('export-credentials: invalid reply')


def presign(method: str, host: str, key: str, region: str, credentials: SigningKey,
            at: datetime, expires: int, *, query_fields: tuple[tuple[str, str], ...] = ()) -> str:
    """Sign one S3 object URL with the documented SigV4 query algorithm."""
    stamp = at.strftime('%Y%m%dT%H%M%SZ')
    scope = f'{stamp[:8]}/{region}/s3/aws4_request'
    parameters = {'X-Amz-Algorithm': 'AWS4-HMAC-SHA256',
                  'X-Amz-Credential': f'{credentials.access}/{scope}',
                  'X-Amz-Date': stamp, 'X-Amz-Expires': str(expires), 'X-Amz-SignedHeaders': 'host'}
    if credentials.token:
        parameters['X-Amz-Security-Token'] = credentials.token
    parameters.update(query_fields)
    query = '&'.join(sorted(f'{quote(k, safe="")}={quote(v, safe="")}' for k, v in parameters.items()))
    path = '/' + quote(key, safe='/~')
    canonical = f'{method}\n{path}\n{query}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD'
    signing = ('AWS4' + credentials.secret).encode()
    for value in (stamp[:8], region, 's3', 'aws4_request'):
        signing = hmac.digest(signing, value.encode(), 'sha256')
    content = f'AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}'
    signature = hmac.new(signing, content.encode(), hashlib.sha256).hexdigest()
    return f'https://{host}{path}?{query}&X-Amz-Signature={signature}'


class AwsServiceFailure(AwsUnavailable):
    def __init__(self, operation: str, code: str, *, first_attempt: bool) -> None:
        super().__init__(f'{operation}: {code}')
        self.code: str = code
        self.first_attempt: bool = first_attempt


def aws_down(reason: str) -> bool:
    return any(code in reason for code in ('Could not connect to the endpoint', 'EndpointConnectionError',
                                           'ServiceUnavailable', 'InternalError', 'RequestTimeout', 'Connection timed out',
                                           'InternalFailure', 'ServerInternal', '(Unavailable)'))


class GpuAwsTimeout(AwsUnavailable):
    """The AWS command reached its time limit."""


def _before[T](deadline: float, task: Callable[[], T]) -> T:
    """Bound DNS, TLS and all socket reads even when the peer sends one byte at a time."""
    result = Future[T]()

    def run() -> None:
        try:
            result.set_result(task())
        except BaseException as error:
            result.set_exception(error)

    if time.monotonic() >= deadline:
        raise TimeoutError
    start_masked_thread(Thread(target=run, daemon=True))
    return result.result(timeout=deadline - time.monotonic())


def _body(response: HTTPResponse, deadline: float) -> Iterator[bytes]:
    try:
        size = response.getheader('Content-Length')
        if response.status == 200 and size is None and not response.chunked:
            raise AwsUnavailable('Missing S3 response length')
        remaining = int(size) if size is not None else None
        while time.monotonic() < deadline:
            chunk = response.read1(65536)
            if not chunk:
                if remaining:
                    break
                return
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk
        else:
            raise TimeoutError
    except TimeoutError:
        raise
    except Exception:
        pass
    raise AwsUnavailable('EndpointConnectionError')


def _exchange[T](connection: HTTPSConnection, target: str, deadline: float,
                 consume: Callable[[Iterator[bytes]], T]) -> T | _Refusal:
    try:
        connection.request('GET', target)
        response = connection.getresponse()
    except TimeoutError:
        raise
    except Exception:
        pass
    else:
        try:
            if response.status == 200:
                return consume(_body(response, deadline))
            status = response.status
            code = ''
            with suppress(AwsUnavailable, ElementTree.ParseError, ValueError, LookupError):
                xml = ElementTree.fromstring(b''.join(_body(response, deadline)))
                code = xml.findtext('{*}Code') or ''
            return _Refusal(status, code if code in _S3_CODES else str(status))
        finally:
            with suppress(Exception):
                response.close()
    raise ConnectionError


@dataclass(frozen=True)
class _Refusal:
    status: int
    code: str


class Reader:
    """Share one S3 connection between the result and log readers."""

    def __init__(self, api: AwsCli, credentials: Callable[[], SigningKey]) -> None:
        self.api: AwsCli = api
        self.credentials: Callable[[], SigningKey] = credentials
        self.signing: SigningKey | None = None
        self.connection: HTTPSConnection | None = None
        self.lock: Lock = Lock()

    def close(self) -> None:
        connection, self.connection = self.connection, None
        if connection:
            with suppress(Exception):
                if connection.sock:
                    _ = connection.sock.shutdown(SHUT_RDWR)
            with suppress(Exception):
                connection.close()

    def etags(self, bucket: str, prefix: str) -> dict[str, str]:
        fields = (('list-type', '2'), ('prefix', prefix))
        body = self._request('list-objects-v2', bucket, self.api.region, '', fields, b''.join)
        try:
            listing = ElementTree.fromstring(body)
            return {row.findtext('{*}Key') or '': row.findtext('{*}ETag') or ''
                    for row in listing.findall('{*}Contents')}
        except (ElementTree.ParseError, ValueError, LookupError):
            pass
        raise AwsUnavailable('list-objects-v2: invalid reply')

    def download(self, bucket: str, key: str, path: Path, *, region: str = '') -> bool:
        with NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', delete=False) as file:
            pending = Path(file.name)
        try:
            self._download(bucket, key, pending, region or self.api.region)
            _ = pending.replace(path)
            return True
        except AwsServiceFailure as error:
            if error.code in ('404', 'NoSuchKey'):
                return False
            raise
        finally:
            pending.unlink(missing_ok=True)

    def _download(self, bucket: str, key: str, pending: Path, region: str) -> None:
        def write(chunks: Iterator[bytes]) -> None:
            with pending.open('r+b') as output:
                output.writelines(chunks)
                _ = output.truncate()

        self._request('get-object', bucket, region, key, (), write)

    @contextmanager
    def _locked(self, operation: str) -> Generator[float]:
        deadline = time.monotonic() + self.api.timeout_s
        if not self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise subprocess.TimeoutExpired(operation, self.api.timeout_s)
        try:
            yield deadline
        finally:
            self.lock.release()

    def _request[T](self, operation: str, bucket: str, region: str, key: str,
                    fields: tuple[tuple[str, str], ...], consume: Callable[[Iterator[bytes]], T]) -> T:
        host = f'{bucket}.s3.{region}.amazonaws.com'
        with self._locked(operation) as deadline:
            refreshed = reconnected = False
            failures = 0
            while True:
                if self.signing is None:
                    self.signing = self._export(deadline)
                reused = self.connection is not None and self.connection.host == host and self.connection.sock is not None
                failure = 'EndpointConnectionError'
                retry = True
                try:
                    if not reused:
                        self.close()
                        self.connection = HTTPSConnection(host, timeout=self.api.timeout_s)
                    connection = self.connection
                    assert connection is not None
                    url = presign('GET', host, key, region, self.signing, datetime.now(UTC), 60, query_fields=fields)
                    target = url[len('https://') + len(host):]
                    reply = _before(deadline, partial(_exchange, connection, target, deadline, consume))
                except TimeoutError:
                    break
                except ConnectionError:
                    if reused and not reconnected:
                        self.close()
                        reconnected = True
                        continue
                except AwsUnavailable:
                    pass
                except OSError:
                    self.close()
                    raise
                else:
                    if not isinstance(reply, _Refusal):
                        return reply
                    status, code = reply.status, reply.code
                    if status < 500:
                        if not refreshed and code in _REFRESH_CODES:
                            self.signing = None
                            refreshed = True
                            continue
                        raise AwsServiceFailure(operation, code, first_attempt=not (refreshed or reconnected or failures))
                    failure = 'ServiceUnavailable'
                    retry = status in (500, 502, 503, 504)
                self.close()
                failures += 1
                if not retry or failures == 3:
                    raise AwsUnavailable(f'{operation}: {failure}')
                time.sleep(min(.1, max(0, deadline - time.monotonic())))
            self.close()
            raise subprocess.TimeoutExpired(operation, self.api.timeout_s)

    def _export(self, deadline: float) -> SigningKey:
        failure: Exception
        try:
            return _before(deadline, self.credentials)
        except (TimeoutError, subprocess.TimeoutExpired):
            failure = subprocess.TimeoutExpired('export-credentials', self.api.timeout_s)
        except GpuAwsTimeout:
            failure = GpuAwsTimeout('export-credentials: TimeoutExpired')
        except Exception as error:
            failure = AwsUnavailable('export-credentials: EndpointConnectionError' if aws_down(str(error))
                                     else 'export-credentials failed')
        raise failure
