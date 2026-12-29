import pytest
from django.conf import settings as django_settings

from apps.core.management.commands.preflight import Command
from apps.core.services.llm_client import LLMClient


def _check():
    good, bad = [], []
    Command()._check_openai(good, bad)
    return good, bad


def test_settings_no_longer_define_the_legacy_key():
    assert not hasattr(django_settings, 'OPENAI_API_KEY')


def test_configured_key_passes(settings):
    settings.LLM_API_KEY = 'configured'
    good, bad = _check()
    assert bad == [] and good[0].startswith('LLM configured')


def test_a_leftover_openai_key_is_flagged_with_the_rename(settings, monkeypatch):
    settings.LLM_API_KEY = ''
    monkeypatch.setenv('OPENAI_API_KEY', 'old-value')
    good, bad = _check()
    assert good == []
    assert 'rename it to LLM_API_KEY' in bad[0]


def test_no_key_at_all_is_flagged(settings, monkeypatch):
    settings.LLM_API_KEY = ''
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    _, bad = _check()
    assert 'LLM API key is empty (LLM_API_KEY)' in bad[0]


@pytest.fixture
def fresh_client(monkeypatch):
    monkeypatch.setattr(LLMClient, '_instance', None)
    monkeypatch.setattr(LLMClient, '_llm', None)
    monkeypatch.setattr(LLMClient, '_llm_json', None)
    monkeypatch.setattr(LLMClient, '_llm_json_minimal', None)
    yield
    monkeypatch.setattr(LLMClient, '_instance', None)


def test_the_client_ignores_a_legacy_openai_key(settings, fresh_client):
    settings.LLM_API_KEY = ''
    settings.OPENAI_API_KEY = 'old-value'
    client = LLMClient()
    assert client._llm is None
    with pytest.raises(RuntimeError, match='Check LLM_API_KEY'):
        client.invoke_json('prompt')
