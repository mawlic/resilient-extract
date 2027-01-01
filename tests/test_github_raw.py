import asyncio
import io
from email.message import Message
import pytest
from provider import ResilientExtractProvider, _github_raw_target, _github_raw_read

URL = 'https://raw.githubusercontent.com/owner/repo/commit/app/AndroidManifest.xml'

class Response(io.BytesIO):
    status = 200
    def __init__(self, content, mime='text/plain; charset=utf-8'):
        super().__init__(content)
        self.headers = Message()
        self.headers['Content-Type'] = mime

@pytest.mark.parametrize('url', [URL+'?token=hidden', URL.replace('https://','http://'), URL.replace('raw.githubusercontent.com','raw.githubusercontent.com.evil.test'), URL.replace('raw.githubusercontent.com','guest@raw.githubusercontent.com'), URL.replace('.com/','.com:443/'), URL.replace('/owner/', '/%2fowner/'), URL+'/../secret'])
def test_scope(url):
    assert not _github_raw_target(url)

@pytest.mark.parametrize('body,mime', [(b'<html>Access denied</html>','text/plain'),(b'payload','text/html'),(b'a\x00b','text/plain'),(b'abc','application/octet-stream')])
def test_shell_and_binary(body, mime):
    row = _github_raw_read(URL, opener=lambda *a, **k: Response(body,mime))
    assert row['error'] and not row['content']

def test_exact_raw_bytes_not_article_conversion(monkeypatch):
    import provider
    content = b'<?xml version="1.0"?>\n<manifest>\n\t<item/>\n</manifest>\n'
    read = provider._github_raw_read
    monkeypatch.setattr(provider, '_github_raw_read', lambda url: read(url, opener=lambda *a, **k: Response(content)))
    p = ResilientExtractProvider()
    async def no_generic(*a, **k):
        pytest.fail('raw file entered generic extractor')
    monkeypatch.setattr(p, '_extract_batch', no_generic)
    row, = asyncio.run(p.extract([URL]))
    assert row['backend_used'] == 'github-raw-direct'
    assert row['coverage'] == 'full'
    assert row['content'].encode() == content
