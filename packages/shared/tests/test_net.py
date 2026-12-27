import gzip
import io
import pytest

from newsletter_shared import net


@pytest.mark.parametrize("host", [
    "", "localhost", "LOCALHOST.", "a.localhost", "printer.local", "db.internal",
    "worker", "postgres", "user-ubuntu",
    "127.0.0.1", "127.1", "0177.0.0.1", "2130706433", "0x7f000001",
    "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
    "100.64.0.1", "100.100.100.100",  # RFC 6598 / Tailscale CGNAT
    "::1", "fd00::1", "::ffff:127.0.0.1", "::ffff:100.64.0.1",
])
def test_private_and_noncanonical_hosts_rejected(host):
    assert not net.is_public_host(host)


@pytest.mark.parametrize("host", ["bbc.co.uk", "news.ycombinator.com", "8.8.8.8", "2001:4860:4860::8888"])
def test_public_hosts_allowed(host):
    assert net.is_public_host(host)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://example.com/a",
    "http://127.1/secret",
    "http://100.64.0.1:8080/v1",
    "http://worker:8790/status",
])
def test_url_problem_blocks_unsafe(url):
    assert net.url_problem(url, require_public=True) is not None


def test_read_bounded_caps_raw_and_gzip_bomb():
    class FakeResp(io.BytesIO):
        def __init__(self, data: bytes, encoding: str = "") -> None:
            super().__init__(data)
            self.headers = {"Content-Encoding": encoding} if encoding else {}

    assert net.read_bounded(FakeResp(b"hello"), max_bytes=10) == b"hello"
    with pytest.raises(ValueError, match="超過大小上限"):
        net.read_bounded(FakeResp(b"x" * 20), max_bytes=10)

    bomb = gzip.compress(b"A" * 100_000)
    assert len(bomb) < 1000  # 壓縮後很小，解壓後爆量
    with pytest.raises(ValueError, match="超過大小上限"):
        net.read_bounded(FakeResp(bomb, encoding="gzip"), max_bytes=2048)
