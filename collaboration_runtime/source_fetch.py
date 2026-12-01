"""Fetch public search results through a bounded, address-pinned HTTPS connection."""
import hashlib
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import re
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from urllib.parse import urldefrag, urljoin, urlsplit

from .pdf_worker import MAX_PDF_BYTES, MAX_TEXT_CHARS
from .search import SearchError


class SourceReadError(SearchError):
    def __init__(self, code, message, next_action, *, fallback_eligible=False):
        self.fallback_eligible = fallback_eligible
        self.code = code
        self.next_action = next_action
        super().__init__(message)


class SourceHTTPError(SearchError):
    def __init__(self, status_code):
        self.status_code = status_code
        super().__init__(f'Source returned HTTP {status_code}')


def extract_pdf(content):
    worker = Path(__file__).with_name('pdf_worker.py')
    env = {name: os.environ[name] for name in ('SYSTEMROOT', 'WINDIR') if name in os.environ}
    try:
        result = subprocess.run([sys.executable, '-I', str(worker)], input=content, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=True)
        payload = json.loads(result.stdout)
        if 'error' in payload:
            raise SearchError(payload['error'])
        return payload['text'], payload['truncated']
    except (subprocess.SubprocessError, OSError, ValueError, KeyError):
        raise SearchError('PDF extraction failed or exceeded time limit') from None


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []
        self.tables = []

    def _close_cell(self, table):
        if table['cell'] is not None:
            table['row'].append(' '.join(table['cell']))
            table['cell'] = None

    def _close_row(self, table):
        self._close_cell(table)
        if table['row'] is not None:
            table['rows'].append(' | '.join(table['row']))
            table['row'] = None

    def _close_table(self):
        table = self.tables.pop()
        self._close_row(table)
        text = '\n'.join(table['rows'])
        if self.tables and self.tables[-1]['cell'] is not None:
            self.tables[-1]['cell'].append('[HTML nested table] ' + text + ' [HTML end nested table]')
        elif text:
            self.parts.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'noscript'}:
            self.hidden += 1
        elif not self.hidden:
            if tag == 'table':
                if len(self.tables) >= 64:
                    raise SearchError('HTML table nesting exceeds extraction limit')
                self.tables.append({'rows': [], 'row': None, 'cell': None})
            elif self.tables and tag == 'tr':
                table = self.tables[-1]
                self._close_row(table)
                table['row'] = []
            elif self.tables and tag in {'th', 'td'}:
                table = self.tables[-1]
                if table['row'] is None:
                    table['row'] = []
                self._close_cell(table)
                table['cell'] = []
                spans = [f'{name}={value}' for name, value in attrs
                         if name in {'rowspan', 'colspan'} and value and value.isdigit() and value != '1']
                if spans:
                    table['cell'].append('[HTML ' + ' '.join(spans) + ']')

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'noscript'} and self.hidden:
            self.hidden -= 1
        elif not self.hidden and self.tables:
            if tag in {'th', 'td'}:
                self._close_cell(self.tables[-1])
            elif tag == 'tr':
                self._close_row(self.tables[-1])
            elif tag == 'table':
                self._close_table()

    def handle_data(self, data):
        if not self.hidden and data.strip():
            if self.tables and self.tables[-1]['cell'] is not None:
                # Escaping makes generated HTML markers and column separators distinguishable from source text.
                data = ' '.join(data.split()).replace('\\', '\\\\').replace('[', '\\[').replace(']', '\\]').replace('|', '\\|')
                self.tables[-1]['cell'].append(data)
            else:
                self.parts.append(data.strip())

    def finish(self):
        self.close()
        while self.tables:
            self._close_table()
        return '\n'.join(self.parts)


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, address):
        super().__init__(host, port, timeout=12, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def cache_fallback_url_allowed(url):
    """Allow only ordinary public DNS names, never IP literals or local names."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        if (len(url) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in url)
                or parts.scheme != 'https' or not host or parts.username is not None
                or parts.password is not None or parts.port not in (None, 443)):
            return False
        try:
            ipaddress.ip_address(host)
            return False
        except ValueError:
            pass
        labels = host.rstrip('.').lower().split('.')
        return (len(labels) >= 2 and labels[-1] not in {'local', 'localhost', 'internal', 'lan', 'home', 'test', 'invalid', 'example'}
                and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)
                and not labels[-1].isdigit())
    except ValueError:
        return False


def fetch_public_source(url):
    """Follow at most five redirects, validating and pinning every destination."""
    try:
        current = urldefrag(url)[0]
        chain = [current]
        for hop in range(6):
            parts = urlsplit(current)
            if (len(current) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in current)
                    or parts.scheme != 'https' or not parts.hostname
                    or parts.username is not None or parts.password is not None
                    or parts.port not in (None, 443)):
                raise SearchError('Source must use public HTTPS on port 443')
            try:
                addresses = {item[4][0] for item in socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)}
            except socket.gaierror:
                raise SourceReadError(
                    'source_dns_failed', 'Source DNS lookup failed',
                    'Choose another public result or ask the operator to check DNS on the runtime host.',
                    fallback_eligible=(hop == 0),
                ) from None
            if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
                raise SourceReadError(
                    'source_non_public_address', 'Source resolves to a non-public address',
                    'Choose another public result. If known public sites also fail, ask the operator to check '
                    'whether host DNS is returning proxy-generated addresses. Search excerpts are not source text.',
                    fallback_eligible=(hop == 0 and bool(addresses) and all(
                        ipaddress.ip_address(a) in ipaddress.ip_network('198.18.0.0/15') for a in addresses)),
                )
            connection = PinnedHTTPS(parts.hostname, 443, sorted(addresses)[0])
            try:
                target = parts.path or '/'
                if parts.query:
                    target += '?' + parts.query
                connection.request('GET', target, headers={'Accept': 'text/html,text/plain,application/pdf', 'User-Agent': 'CourseCollaboration/1.0'})
                response = connection.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader('Location')
                    if not location or len(location) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in location):
                        raise SearchError('Source redirect has an invalid location')
                    if hop == 5:
                        raise SearchError('Source redirect limit exceeded')
                    next_url = urldefrag(urljoin(current, location))[0]
                    if next_url in chain:
                        raise SearchError('Source redirect loop detected')
                    chain.append(next_url)
                    current = next_url
                    continue
                if response.status != 200:
                    raise SourceHTTPError(response.status)
                kind = response.getheader('Content-Type', '').split(';')[0].strip().lower()
                if kind not in {'text/html', 'text/plain', 'application/pdf'}:
                    raise SearchError('Source content type is not supported')
                limit = MAX_PDF_BYTES if kind == 'application/pdf' else 1_000_000
                content = response.read(limit + 1)
                if len(content) > limit:
                    raise SearchError('Source response exceeds size limit')
                if kind == 'application/pdf':
                    text, truncated = extract_pdf(content)
                else:
                    decoded = content.decode('utf-8', errors='replace')
                    if kind == 'text/html':
                        parser = TextParser()
                        parser.feed(decoded)
                        decoded = parser.finish()
                    text = decoded[:MAX_TEXT_CHARS]
                    truncated = len(decoded) > len(text)
                result = {'url': url, 'final_url': current, 'redirect_chain': chain,
                          'content_type': kind, 'text': text, 'truncated': truncated,
                          'sha256': hashlib.sha256(content).hexdigest()}
                if kind == 'text/html':
                    result['text_format'] = ('HTML text extraction: table rows use newlines, cells use |; '
                                             '[HTML ...] marks generated structure or span attributes. '
                                             'Literal table-cell backslashes, brackets and | are backslash-escaped.')
                return result
            finally:
                connection.close()
    except SearchError:
        raise
    except (OSError, ValueError, UnicodeError, http.client.HTTPException):
        raise SearchError('Source retrieval failed') from None
