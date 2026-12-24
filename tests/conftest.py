"""Isolamento de rede dos testes: a descoberta alternativa nunca toca a internet."""

from __future__ import annotations

import pytest
from quantilica.core.exceptions import FetchError

from rtn_fetcher import discovery


@pytest.fixture(autouse=True)
def _sem_rede_na_descoberta_alternativa(monkeypatch: pytest.MonkeyPatch) -> None:
    """CKAN fora do ar e sem sondagem por padrão; cada teste liga o que precisa.

    Os testes antigos simulam a queda da API de metadados e esperam a lista fixa
    mais a sentinela, que é o que acontece quando a descoberta alternativa também
    falha. Os testes da alternativa (``tests/test_discovery.py``) sobrescrevem
    estas duas funções.
    """

    def ckan_fora() -> dict:
        raise FetchError("CKAN indisponível (stub de teste)")

    def sem_sondagem() -> None:
        raise AssertionError("teste tentou abrir o cliente de sondagem (rede)")

    monkeypatch.setattr(discovery, "fetch_ckan_package", ckan_fora)
    monkeypatch.setattr(discovery, "_make_probe_client", sem_sondagem)
    monkeypatch.setattr(discovery, "PROBE_MIN_INTERVAL", 0.0)
