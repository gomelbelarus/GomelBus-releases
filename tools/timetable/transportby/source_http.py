"""Ordinary verified HTTPS with one reusable connection, bounded reads, no retry.
Honours the environment's normal proxy settings; never rotates proxies/IPs,
changes TLS verification or follows redirects to work around source rejection.
"""
from urllib.error import HTTPError, URLError
import requests
from requests.adapters import HTTPAdapter


class _Response:
    def __init__(self, response):
        self.response = response
        self.status = response.status_code
        self.headers = response.headers

    def read(self, limit):
        try:
            return self.response.raw.read(limit, decode_content=True)
        except Exception as error:
            raise URLError('Source response read failed: ' + type(error).__name__) from error

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.response.close()


class SourceHttpClient:
    def __init__(self):
        self.session = requests.Session()
        adapter = HTTPAdapter(max_retries=0, pool_connections=1, pool_maxsize=1)
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)

    def open(self, request, timeout=25):
        try:
            response = self.session.request(request.get_method(), request.full_url,
                data=request.data, headers=dict(request.header_items()), stream=True,
                timeout=(min(10, timeout), timeout), allow_redirects=False)
        except requests.RequestException as error:
            raise URLError('Source connection failed: ' + type(error).__name__) from error
        if not 200 <= response.status_code < 300:
            error = HTTPError(request.full_url, response.status_code, 'Source HTTP error', response.headers, None)
            response.close()
            raise error
        return _Response(response)

    def close(self):
        self.session.close()
