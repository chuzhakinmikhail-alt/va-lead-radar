import pytest
from app.runtime import _connect_with_retry, _database_host


class BrokenDB:
    """Raises the exact error an expired Render Postgres produces."""
    async def connect(self):
        raise OSError(-2, "Name or service not known")


class TimeoutDB:
    async def connect(self):
        raise TimeoutError("wake-up")


@pytest.mark.asyncio
async def test_unresolvable_host_explains_the_deleted_instance():
    with pytest.raises(RuntimeError) as exc:
        await _connect_with_retry(
            BrokenDB(), attempts=2, delay_seconds=0, host="dpg-old-a"
        )
    msg = str(exc.value)
    assert "dpg-old-a" in msg
    assert "does not resolve" in msg and "DATABASE_URL" in msg


@pytest.mark.asyncio
async def test_other_errors_keep_a_plain_message():
    with pytest.raises(RuntimeError) as exc:
        await _connect_with_retry(
            TimeoutDB(), attempts=1, delay_seconds=0, host="db.example"
        )
    msg = str(exc.value)
    assert "db.example" in msg
    assert "does not resolve" not in msg


def test_host_extraction_never_leaks_the_password():
    url = "postgresql://user:s3cret@db.example.com:5432/va"
    assert _database_host(url) == "db.example.com"
    assert "s3cret" not in _database_host(url)


def test_host_of_an_empty_url_is_empty():
    assert _database_host("") == ""
