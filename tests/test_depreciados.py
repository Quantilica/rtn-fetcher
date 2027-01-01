"""API obsoleta: avisa quando usada, não quando importada."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import warnings
from types import SimpleNamespace

import pytest

from rtn_fetcher import fetcher, reader


def _avisa_aqui(nome, uso):
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        resultado = uso()
    (aviso,) = [a for a in avisos if a.category is DeprecationWarning]
    assert nome in str(aviso.message)
    assert "MAJOR" in str(aviso.message)
    # stacklevel certo: o aviso aponta para quem usou o nome.
    assert aviso.filename == __file__
    return resultado


_RESPOSTA = SimpleNamespace(headers={"Content-Type": "text/plain"}, content=b"x")


def test_download_publication_link_avisa(tmp_path):
    async def get(url):
        return _RESPOSTA

    cliente = SimpleNamespace(get=get)
    alvo = tmp_path / "a.txt"
    with pytest.warns(DeprecationWarning, match="download_publication_link.*MAJOR"):
        asyncio.run(fetcher.download_publication_link(cliente, "u", alvo))
    assert alvo.read_bytes() == b"x"


def test_download_publication_link_sync_avisa(tmp_path):
    cliente = SimpleNamespace(get=lambda url: _RESPOSTA)
    alvo = tmp_path / "a.txt"
    _avisa_aqui(
        "download_publication_link_sync",
        lambda: fetcher.download_publication_link_sync(cliente, "u", alvo),
    )
    assert alvo.read_bytes() == b"x"


def test_resolve_latest_serie_historica_avisa(monkeypatch):
    monkeypatch.setattr(fetcher, "_candidates", lambda *_: iter([("link", "r")]))
    resultado = _avisa_aqui(
        "resolve_latest_serie_historica",
        lambda: fetcher.resolve_latest_serie_historica(None),
    )
    assert resultado == "r"


def test_convert_to_millions_avisa():
    uso = lambda: reader.convert_to_millions(2)  # noqa: E731
    assert _avisa_aqui("convert_to_millions", uso) == 2_000_000


def test_importar_nao_avisa():
    codigo = "import rtn_fetcher, rtn_fetcher.fetcher, rtn_fetcher.reader"
    subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", codigo], check=True
    )
