import pytest

from luracoin.config import Config


def test_private_mempool_never_falls_back_to_tcp(monkeypatch, tmp_path):
    socket = str(tmp_path / "redis.sock")
    monkeypatch.setattr(Config, "REDIS_SOCKET", socket)
    assert Config.redis_options() == {
        "unix_socket_path": socket,
        "db": Config.REDIS_DB,
    }
    for value in ("", "redis.sock"):
        monkeypatch.setattr(Config, "REDIS_SOCKET", value)
        with pytest.raises(ValueError):
            Config.redis_options()


def test_default_mempool_preserves_tcp_options(monkeypatch):
    monkeypatch.setattr(Config, "REDIS_SOCKET", None)
    assert Config.redis_options() == {
        "host": Config.REDIS_HOST,
        "port": Config.REDIS_PORT,
        "db": Config.REDIS_DB,
    }
