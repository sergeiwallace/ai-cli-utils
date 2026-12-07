import copy
import io
import tarfile

import pytest
from conftest import SESSION_COMMON_WORDS

from ai_cli import name_list, name_registry

WORDS_URL = "https://example.invalid/words.tgz"
DIC = "words/en.dic"


def _archive(text: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = text.encode("utf-8")
        info = tarfile.TarInfo(DIC)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _policy(archive: bytes) -> dict:
    policy = copy.deepcopy(name_list.DEFAULT_POLICY)
    policy["confusable"].update(
        {"words_url": WORDS_URL, "words_digest": name_list.digest_of(archive, "sha512-"), "words_member": DIC}
    )
    return policy


@pytest.fixture
def empty_word_memo(monkeypatch, tmp_path):
    monkeypatch.setattr(name_registry, "_WORDS_CACHE", {})
    monkeypatch.setattr(name_registry, "words_cache_dir", lambda: tmp_path / "session-names")


def test_given_the_test_session_when_a_test_downloads_the_word_list_then_the_test_fails():
    with pytest.raises(pytest.fail.Exception, match="word list"):
        name_list.download(WORDS_URL)


def test_given_no_fetch_when_common_words_are_read_then_the_session_word_set_answers_without_a_download(
    empty_word_memo,
):
    policy = _policy(_archive("1\nsun\n"))

    assert name_registry.common_words(policy) == frozenset(SESSION_COMMON_WORDS)


def test_given_an_explicit_fetch_when_common_words_are_read_then_the_archive_is_verified_parsed_and_cached(
    empty_word_memo,
):
    archive = _archive("3\nart/MS\nmay\tpo:verb\nAda/M\n")
    policy = _policy(archive)
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        return archive

    assert name_registry.common_words(policy, fetch=fetch) == frozenset({"art", "may"})
    assert fetched == [WORDS_URL]
    assert [path.read_bytes() for path in name_registry.words_cache_dir().glob("words-*.tgz")] == [archive]


def test_given_a_fetch_returning_other_bytes_when_common_words_are_read_then_it_refuses_and_caches_nothing(
    empty_word_memo,
):
    policy = _policy(_archive("1\nsun\n"))

    with pytest.raises(name_registry.RegistryError, match="digest mismatch"):
        name_registry.common_words(policy, fetch=lambda url: _archive("1\nmoon\n"))

    assert list(name_registry.words_cache_dir().glob("words-*.tgz")) == []
