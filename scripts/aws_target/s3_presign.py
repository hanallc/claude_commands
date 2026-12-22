"""Sign S3 object URLs with SigV4; gate and Hana transports share it."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
from http.client import HTTPSConnection, HTTPResponse
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
from threading import Lock
import time
from urllib.parse import quote
from xml.etree import ElementTree

from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, KEY_REFUSED_CODES


@dataclass(frozen=True, repr=False)
class SigningKey:
    access: str
    secret: str
    token: str = ''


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


class Reader:
    """Share one S3 connection between the result and log readers."""

    def __init__(self, api: AwsCli, credentials: Callable[[], SigningKey]) -> None:
        self.api: AwsCli = api
        self.credentials: Callable[[], SigningKey] = credentials
        self.signing: SigningKey | None = None
        self.connection: HTTPSConnection | None = None
        self.lock: Lock = Lock()

    def close(self) -> None:
        if self.connection:
            with suppress(Exception):
                self.connection.close()
            self.connection = None

    def etags(self, bucket: str, prefix: str) -> dict[str, str]:
        with self.lock:
            body = self._read(bucket, prefix, None)
        try:
            listing = ElementTree.fromstring(body)
            return {row.findtext('{*}Key') or '': row.findtext('{*}ETag') or ''
                    for row in listing.findall('{*}Contents')}
        except (ElementTree.ParseError, ValueError, LookupError):
            raise AwsUnavailable('list-objects-v2: invalid reply') from None

    def download(self, bucket: str, key: str, path: Path) -> bool:
        with NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', delete=False) as file:
            pending = Path(file.name)
        try:
            with self.lock:
                _ = self._read(bucket, key, pending)
            _ = pending.replace(path)
            return True
        except AwsServiceFailure as error:
            if error.code in ('404', 'NoSuchKey'):
                return False
            raise
        finally:
            pending.unlink(missing_ok=True)

    def _read(self, bucket: str, key: str, path: Path | None) -> bytes:
        operation = 'get-object' if path else 'list-objects-v2'
        fields = () if path else (('list-type', '2'), ('prefix', key))
        region = self.api.region
        host = f'{bucket}.s3.{region}.amazonaws.com'
        deadline = time.monotonic() + self.api.timeout_s
        refreshed = reconnected = False
        while True:
            if self.signing is None:
                try:
                    self.signing = self.credentials()
                except (TimeoutError, subprocess.TimeoutExpired):
                    raise subprocess.TimeoutExpired(operation, self.api.timeout_s) from None
                except Exception:
                    raise AwsUnavailable('export-credentials failed') from None
            reused = self.connection is not None and self.connection.host == host
            try:
                if not reused:
                    self.close()
                    self.connection = HTTPSConnection(host, timeout=self.api.timeout_s)
                connection = self.connection
                assert connection is not None
                self._timeout(deadline)
                url = presign('GET', host, key if path else '', region, self.signing, datetime.now(UTC), 60,
                              query_fields=fields)
                connection.request('GET', url[len('https://') + len(host):])
                self._timeout(deadline)
                with connection.getresponse() as response:
                    reused = False
                    status = response.status
                    if status == 200:
                        if path:
                            self._download(response, path, deadline)
                            return b''
                        return response.read()
                    body = response.read()
            except TimeoutError:
                self.close()
                raise subprocess.TimeoutExpired(operation, self.api.timeout_s) from None
            except Exception:
                # HTTP exceptions can include the request target or response headers.
                self.close()
                if reused and not reconnected:
                    reconnected = True
                    continue
                raise AwsUnavailable(f'{operation}: EndpointConnectionError') from None
            try:
                code = ElementTree.fromstring(body).findtext('{*}Code') or ''
            except (ElementTree.ParseError, ValueError, LookupError):
                code = ''
            if (not re.fullmatch('[A-Z][a-z][A-Za-z0-9]{1,63}', code)
                    or code in (self.signing.access, self.signing.secret, self.signing.token)):
                code = str(status)
            if status >= 500:
                raise AwsUnavailable(f'{operation}: ServiceUnavailable')
            if not refreshed and (code in KEY_REFUSED_CODES or code in ('InvalidToken', 'TokenRefreshRequired')):
                self.signing = None
                refreshed = True
                continue
            raise AwsServiceFailure(operation, code, first_attempt=not (refreshed or reconnected))

    def _timeout(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        assert self.connection is not None
        if self.connection.sock:
            _ = self.connection.sock.settimeout(remaining)
        self.connection.timeout = remaining

    def _download(self, response: HTTPResponse, path: Path, deadline: float) -> None:
        remaining = int(response.getheader('Content-Length') or '-1')
        with path.open('wb') as output:
            while remaining > 0:
                self._timeout(deadline)
                chunk = response.read1(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= output.write(chunk)
        if remaining:
            raise OSError('Incomplete S3 body')
