"""Descoberta alternativa (CKAN + sondagem no serviço de arquivos), sem rede."""

from __future__ import annotations

import logging

import httpx2
import pytest
from quantilica.core.exceptions import FetchError
from quantilica.core.http import HttpClient
from typer.testing import CliRunner

from rtn_fetcher import catalog, discovery
from rtn_fetcher.constants import (
    KNOWN_SERIE_HISTORICA_ANEXOS,
    RTN_THOT_ARQUIVOS_BASE_URL,
)
from rtn_fetcher.plugin import app, fetcher
from tests.test_listing_error import _handler as _handler_reserva

THOT = RTN_THOT_ARQUIVOS_BASE_URL
CDN = (
    "https://cdn.tesouro.gov.br/sistemas-internos/apex/producao/sistemas/thot/"
    "arquivos/publicacoes"
)
CKAN_URL = "https://www.tesourotransparente.gov.br/ckan/dataset/x/resource/y/download/"


def _ckan(nome: str = "seriehistoricaout26.xlsx") -> dict:
    return {
        "result": {
            "resources": [
                {
                    "name": "Resultado do Tesouro Nacional - Série Histórica - Mensal",
                    "format": "XLSX",
                    "last_modified": "2026-12-20T13:50:37.962531",
                    "url": CKAN_URL + nome,
                },
                {
                    "name": "Dicionário de Conceitos e Metodologia de Cálculo",
                    "format": "XLSX",
                    "last_modified": "2024-08-06T12:14:28.056667",
                    "url": CKAN_URL + "metadados---nfgc.xlsx",
                },
            ]
        }
    }


def _viewer(src: str) -> str:
    return (
        "<html><head><title>Visualização de PDF</title></head><body>"
        f"<iframe src='{src}'></iframe></body></html>"
    )


class FakeThot:
    """Serviço de arquivos falso: ``anexos`` (id -> resposta) e ``pubs``."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.routes: dict[str, httpx2.Response] = {}
        self.fail_with: int | None = None

    def arquivo(self, ident: int, pub: int, nome: str) -> None:
        """Anexo que não é PDF: 303 para o CDN."""
        self.routes[f"/publicacao-anexo/{ident}"] = httpx2.Response(
            303, headers={"Location": f"{CDN}/{pub}_99/anexos/{ident}_77/{nome}"}
        )

    def pdf_anexo(self, ident: int, pub: int, nome: str) -> None:
        url = f"{CDN}/{pub}_99/anexos/{ident}_77/{nome}"
        self.routes[f"/publicacao-anexo/{ident}"] = httpx2.Response(
            200, content=_viewer(url).encode(), headers={"Content-Type": "text/html"}
        )

    def boletim(self, pub: int, nome: str) -> None:
        url = f"{CDN}/{pub}_99/{nome}"
        self.routes[f"/publicacao/{pub}"] = httpx2.Response(
            200, content=_viewer(url).encode(), headers={"Content-Type": "text/html"}
        )

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "thot-arquivos.tesouro.gov.br", request.url
        assert request.method == "GET"
        path = request.url.path
        self.paths.append(path)
        if self.fail_with:
            return httpx2.Response(self.fail_with)
        if path in self.routes:
            return self.routes[path]
        # buraco: 403 nos pares, 404 nos ímpares
        return httpx2.Response(403 if sum(path.encode()) % 2 == 0 else 404)

    def client(self) -> httpx2.Client:
        return httpx2.Client(
            transport=httpx2.MockTransport(self.handler), follow_redirects=False
        )


def _mundo_nov26(offset: int = -15) -> FakeThot:
    """Nov/26: série em 29770 + 245 + offset, boletim, apresentação e sumário."""
    thot = FakeThot()
    s = 29770 + discovery.ANEXO_ID_STEP_PER_MONTH + offset
    pub = 56600
    thot.pdf_anexo(s - 1, pub, "apresentacao_nov26.pdf")
    thot.arquivo(s, pub, "serie_historica_nov26.xlsx")
    thot.pdf_anexo(s + 1, pub, "sumario_executivo_nov26.pdf")
    thot.boletim(pub, "boletim_nov26.pdf")
    # ruído: outras publicações do Tesouro com nomes parecidos, e a edição antiga
    thot.pdf_anexo(s - 30, 56500, "relatorio_set26.pdf")
    thot.arquivo(s + 9, 56700, "planilha_outra_nov26.xlsx")
    thot.arquivo(29770, 56352, "serie_historica_out26.xlsx")
    return thot


@pytest.fixture
def apiapex_fora(monkeypatch):
    def fora() -> str:
        raise RuntimeError("HTTP 403 apiapex")

    monkeypatch.setattr(catalog, "fetch_publications_metadata", fora)
    catalog.clear_cache()
    yield
    catalog.clear_cache()


def _usa_thot(monkeypatch, thot: FakeThot) -> None:
    monkeypatch.setattr(discovery, "_make_probe_client", thot.client)


# --- nomes ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mes", "numero"),
    [
        ("jan", 1),
        ("fev", 2),
        ("mar", 3),
        ("abr", 4),
        ("mai", 5),
        ("jun", 6),
        ("jul", 7),
        ("ago", 8),
        ("set", 9),
        ("out", 10),
        ("nov", 11),
        ("dez", 12),
    ],
)
def test_nome_do_ckan_para_os_12_meses(mes, numero):
    assert discovery.parse_ckan_filename(f"seriehistorica{mes}26.xlsx") == (
        2026,
        numero,
    )
    assert discovery.parse_ckan_filename(f"SerieHistorica{mes.upper()}19.XLSX") == (
        2019,
        numero,
    )
    nome = discovery.serie_filename((2026, numero))
    assert nome == f"serie_historica_{mes}26.xlsx"
    assert discovery.parse_edition_label(nome) == (2026, numero)


@pytest.mark.parametrize(
    "nome",
    [
        "metadados---nfgc.xlsx",
        "seriehistoricaxxx26.xlsx",
        "seriehistorica26.xlsx",
        "seriehistoricaout2026.xlsx",
        "seriehistoricaout26.csv",
        "seriehistoricaout26.xlsx.bak",
        "RTN_out26.xlsx",
        "",
    ],
)
def test_nome_inesperado_do_ckan_nao_casa(nome):
    assert discovery.parse_ckan_filename(nome) is None


@pytest.mark.parametrize(
    ("nome", "esperado"),
    [
        ("boletim_out26.pdf", (2026, 10)),
        ("sumario_executivo_dez25.pdf", (2025, 12)),
        ("apresentacao_jan26.PDF", (2026, 1)),
        ("serie_historica_ago26.xlsx", (2026, 8)),
        ("relatorio.pdf", None),
        ("relatorio_2026.pdf", None),
        ("nova_xyz26.pdf", None),
    ],
)
def test_edicao_pelo_sufixo_do_nome(nome, esperado):
    assert discovery.parse_edition_label(nome) == esperado


def test_ckan_ilegivel_ou_sem_recurso_reconhecido_levanta():
    with pytest.raises(discovery.DiscoveryError, match="ilegível"):
        discovery.ckan_latest_edition({"result": {}})
    with pytest.raises(discovery.DiscoveryError, match="nome inesperado"):
        discovery.ckan_latest_edition(_ckan("serie-nova-estrutura.xlsx"))


def test_ckan_escolhe_a_edicao_mais_nova_entre_recursos():
    pacote = _ckan("seriehistoricaset26.xlsx")
    pacote["result"]["resources"].append(
        {"url": CKAN_URL + "seriehistoricanov26.xlsx", "last_modified": None}
    )
    pacote["result"]["resources"].append({"url": CKAN_URL + "seriehistoricadez25.xlsx"})
    assert discovery.ckan_latest_edition(pacote).edition == (2026, 11)


# --- catálogo com o apiapex fora ----------------------------------------------------


def test_ckan_sem_edicao_nova_usa_a_lista_fixa_sem_sentinela(
    apiapex_fora, monkeypatch, caplog
):
    monkeypatch.setattr(discovery, "fetch_ckan_package", lambda: _ckan())
    with caplog.at_level(logging.WARNING):
        entradas = catalog.list_datasets()

    assert not [e for e in entradas if e.get("listing_error")]
    assert {e["filename"] for e in entradas} == {
        m["filename"] for m in KNOWN_SERIE_HISTORICA_ANEXOS.values()
    }
    # a lista fixa foi confirmada pelo CKAN: vale como catálogo real
    assert all(e["synthetic"] is False for e in entradas)
    assert any("ckan-sem-edicao-nova" in r.message for r in caplog.records)
    # e o download da mais recente a aceita
    (mais_nova,) = catalog.latest_serie_historica_entries()
    assert mais_nova["filename"] == "serie_historica_out26.xlsx"


def test_ckan_atrasado_em_relacao_a_lista_fixa_mantem_a_lista_sintetica(
    apiapex_fora, monkeypatch
):
    monkeypatch.setattr(
        discovery, "fetch_ckan_package", lambda: _ckan("seriehistoricaset26.xlsx")
    )
    entradas = catalog.list_datasets()
    assert not [e for e in entradas if e.get("listing_error")]
    assert entradas and all(e["synthetic"] is True for e in entradas)
    with pytest.raises(FetchError, match="catálogo real está indisponível"):
        catalog.latest_serie_historica_entries()


@pytest.mark.parametrize("offset", [-15, 0, 40, -60, 70])
def test_edicao_nova_achada_pela_sondagem_com_buracos(
    apiapex_fora, monkeypatch, caplog, offset
):
    thot = _mundo_nov26(offset)
    _usa_thot(monkeypatch, thot)
    monkeypatch.setattr(
        discovery, "fetch_ckan_package", lambda: _ckan("seriehistoricanov26.xlsx")
    )
    with caplog.at_level(logging.WARNING):
        entradas = catalog.list_datasets()

    assert not [e for e in entradas if e.get("listing_error")]
    nova = {e["filename"]: e for e in entradas if e.get("discovery") == "thot-arquivos"}
    assert set(nova) == {
        "serie_historica_nov26.xlsx",
        "apresentacao_nov26.pdf",
        "sumario_executivo_nov26.pdf",
        "boletim_nov26.pdf",
    }
    s = 29770 + discovery.ANEXO_ID_STEP_PER_MONTH + offset
    assert nova["serie_historica_nov26.xlsx"]["url"] == (f"{THOT}/publicacao-anexo/{s}")
    assert nova["apresentacao_nov26.pdf"]["url"] == f"{THOT}/publicacao-anexo/{s - 1}"
    assert nova["sumario_executivo_nov26.pdf"]["url"] == (
        f"{THOT}/publicacao-anexo/{s + 1}"
    )
    assert nova["boletim_nov26.pdf"]["url"] == f"{THOT}/publicacao/56600"
    # mesma forma do caminho principal: texto no ano/mês, id = nome do arquivo
    serie = nova["serie_historica_nov26.xlsx"]
    assert (serie["group"], serie["id"]) == ("rtn", "serie_historica_nov26.xlsx")
    assert (serie["ano_publicacao"], serie["mes_publicacao"]) == ("2026", "11")
    assert nova["boletim_nov26.pdf"]["group"] == "rtn-publicacoes"
    assert all(e["synthetic"] is False for e in nova.values())
    # nada de planilha de outra publicação
    assert "planilha_outra_nov26.xlsx" not in {e["filename"] for e in entradas}
    # a lista fixa segue lá, sintética (não confirmada), e a nova é a mais recente
    fixa = [e for e in entradas if e.get("synthetic")]
    assert len(fixa) == len(KNOWN_SERIE_HISTORICA_ANEXOS)
    (mais_nova,) = catalog.latest_serie_historica_entries()
    assert mais_nova["filename"] == "serie_historica_nov26.xlsx"
    # orçamento rígido e só GET no serviço de arquivos, sem seguir o 303
    assert 0 < len(thot.paths) <= discovery.PROBE_BUDGET
    assert any("thot-arquivos" in r.message for r in caplog.records)


def test_sondagem_roda_uma_vez_por_processo(apiapex_fora, monkeypatch):
    thot = _mundo_nov26()
    _usa_thot(monkeypatch, thot)
    monkeypatch.setattr(
        discovery, "fetch_ckan_package", lambda: _ckan("seriehistoricanov26.xlsx")
    )
    catalog.list_datasets("rtn")
    n = len(thot.paths)
    assert n > 0
    catalog.list_datasets("rtn-publicacoes")
    catalog.list_datasets()
    assert len(thot.paths) == n


def test_sondagem_que_nao_acha_deixa_so_a_serie_pela_url_do_ckan(
    apiapex_fora, monkeypatch, caplog
):
    thot = FakeThot()  # nada da edição nova
    _usa_thot(monkeypatch, thot)
    monkeypatch.setattr(
        discovery, "fetch_ckan_package", lambda: _ckan("seriehistoricanov26.xlsx")
    )
    with caplog.at_level(logging.WARNING):
        entradas = catalog.list_datasets()

    assert not [e for e in entradas if e.get("listing_error")]
    (serie,) = [e for e in entradas if e.get("discovery") == "ckan"]
    assert serie["url"] == CKAN_URL + "seriehistoricanov26.xlsx"
    assert serie["filename"] == "serie_historica_nov26.xlsx"
    assert (serie["ano_publicacao"], serie["mes_publicacao"]) == ("2026", "11")
    assert serie["synthetic"] is False and serie["possibly_stale"] is True
    assert len(thot.paths) == discovery.PROBE_BUDGET - discovery.COMPLETION_RESERVE
    assert any(
        "boletim, apresentação e sumário executivo ficaram sem descoberta" in r.message
        for r in caplog.records
    )
    (mais_nova,) = catalog.latest_serie_historica_entries()
    assert mais_nova["discovery"] == "ckan"


def test_serie_achada_com_orcamento_curto_entrega_o_que_deu(apiapex_fora, monkeypatch):
    thot = _mundo_nov26(offset=-2)
    _usa_thot(monkeypatch, thot)
    # a série está a 2 do centro: com o orçamento mínimo a busca acha a série,
    # mas só sobra a reserva para completar
    orcado = discovery._Prober(thot.client(), 14, 0.0)
    links = discovery.probe_edition((2026, 11), ((2026, 10), 29770), prober=orcado)
    assert links is not None
    assert "serie_historica_nov26.xlsx" in links
    assert orcado.requests <= 14


@pytest.mark.parametrize("status", [429, 500, 503])
def test_servico_com_erro_interrompe_a_sondagem_e_cai_no_ckan(
    apiapex_fora, monkeypatch, status
):
    thot = _mundo_nov26()
    thot.fail_with = status
    _usa_thot(monkeypatch, thot)
    monkeypatch.setattr(
        discovery, "fetch_ckan_package", lambda: _ckan("seriehistoricanov26.xlsx")
    )
    entradas = catalog.list_datasets()
    assert not [e for e in entradas if e.get("listing_error")]
    assert [e["discovery"] for e in entradas if e.get("discovery") == "ckan"]
    assert len(thot.paths) == 1  # parou na primeira resposta ruim


def test_ckan_falha_mantem_lista_fixa_e_sentinela(apiapex_fora):
    entradas = catalog.list_datasets("rtn")
    (sentinela,) = [e for e in entradas if e.get("listing_error")]
    assert "HTTP 403 apiapex" in sentinela["error"]
    assert "CKAN indisponível" in sentinela["error"]
    assert sentinela["error_class"] == "RuntimeError"
    fixas = [e for e in entradas if not e.get("listing_error")]
    assert fixas and all(e["synthetic"] is True for e in fixas)


def test_ckan_ilegivel_tambem_emite_a_sentinela(apiapex_fora, monkeypatch):
    monkeypatch.setattr(discovery, "fetch_ckan_package", lambda: {"result": {}})
    assert [e for e in catalog.list_datasets("rtn") if e.get("listing_error")]


def test_apiapex_ok_nao_chama_nada_da_alternativa(monkeypatch):
    def proibido(*_a, **_k):
        raise AssertionError("descoberta alternativa chamada com o apiapex no ar")

    monkeypatch.setattr(discovery, "fetch_ckan_package", proibido)
    monkeypatch.setattr(discovery, "_make_probe_client", proibido)
    monkeypatch.setattr(discovery, "discover", proibido)
    html = (
        '<div class="card-rtn" data-id-publicacao="1" data-nr-ano="2026" '
        'data-id-periodicidade-periodo="10"><h3>RTN</h3><p>r</p>'
        '<a href="https://x/29770">serie_historica_out26.xlsx</a></div>'
    )
    monkeypatch.setattr(catalog, "fetch_publications_metadata", lambda: html)
    catalog.clear_cache()
    try:
        entradas = catalog.list_datasets("rtn")
    finally:
        catalog.clear_cache()
    assert [e["id"] for e in entradas] == ["serie_historica_out26.xlsx"]
    assert "discovery" not in entradas[0]


# --- peças da sondagem ---------------------------------------------------------------


def test_acha_a_serie_corrigindo_a_estimativa_pela_planilha_de_outra_edicao():
    """A planilha de dez/26 achada no anel corrige a estimativa para jan/27."""
    thot = FakeThot()
    # estimativa inicial (2 meses depois da âncora): 29770 + 490 = 30260
    thot.arquivo(30262, 56500, "serie_historica_dez26.xlsx")
    # a série de jan/27 está longe do anel inicial (260 ids), mas perto de 30262 + 245
    thot.arquivo(30520, 56800, "serie_historica_jan27.xlsx")
    thot.pdf_anexo(30519, 56800, "apresentacao_jan27.pdf")
    thot.boletim(56800, "boletim_jan27.pdf")
    prober = discovery._Prober(thot.client(), discovery.PROBE_BUDGET, 0.0)
    links = discovery.probe_edition((2027, 1), ((2026, 10), 29770), prober=prober)
    assert links is not None
    assert links["serie_historica_jan27.xlsx"] == f"{THOT}/publicacao-anexo/30520"
    assert links["boletim_jan27.pdf"] == f"{THOT}/publicacao/56800"
    assert "apresentacao_jan27.pdf" in links
    assert prober.requests < 60
    assert min(int(p.rsplit("/", 1)[-1]) for p in thot.paths if "anexo" in p) > 29770


def test_learn_move_o_centro_e_os_limites():
    search = discovery._Search(target=(2026, 11), center=30015, lo=29770)
    nome = "serie_historica_dez26.xlsx"
    search.learn(discovery._Probe(30300, nome, 1))
    assert search.hi == 30300 and search.center == 30300 - 245
    search.learn(discovery._Probe(29900, "serie_historica_out26.xlsx", 2))
    assert search.lo == 29900 and search.center == 29900 + 245
    # arquivo de outra publicação com sufixo de mês não mexe em nada
    antes = (search.lo, search.hi, search.center, search.focus)
    search.learn(discovery._Probe(30001, "relatorio_set26.pdf", 3))
    assert (search.lo, search.hi, search.center, search.focus) == antes
    search.learn(discovery._Probe(30002, "apresentacao_nov26.pdf", 4))
    assert search.focus == 30002


def test_intervalo_minimo_entre_requisicoes(monkeypatch):
    relogio = [100.0]
    esperas: list[float] = []

    def dorme(segundos: float) -> None:
        esperas.append(segundos)
        relogio[0] += segundos

    monkeypatch.setattr(discovery.time, "monotonic", lambda: relogio[0])
    monkeypatch.setattr(discovery.time, "sleep", dorme)
    thot = FakeThot()
    prober = discovery._Prober(thot.client(), 5, 1.0)
    for ident in (1, 2, 3):
        prober.get(f"/publicacao-anexo/{ident}")
    assert len(esperas) == 2 and all(abs(e - 1.0) < 1e-9 for e in esperas)


def test_orcamento_e_rigido(monkeypatch):
    prober = discovery._Prober(FakeThot().client(), 2, 0.0)
    prober.get("/a")
    prober.get("/b")
    with pytest.raises(discovery._BudgetExhausted):
        prober.get("/c")
    assert prober.requests == 2


def test_cdn_fora_do_dominio_do_tesouro_nao_identifica_arquivo():
    thot = FakeThot()
    thot.routes["/publicacao-anexo/1"] = httpx2.Response(
        303,
        headers={"Location": "https://evil.example.com/x/serie_historica_nov26.xlsx"},
    )
    prober = discovery._Prober(thot.client(), 5, 0.0)
    assert discovery._probe(prober, "/publicacao-anexo/1", 1).filename is None


def test_sync_sai_0_com_apiapex_fora_e_ckan_sem_edicao_nova(
    apiapex_fora, monkeypatch, tmp_path
):
    """Sem a sentinela, o apiapex fora não faz o ``sync`` sair com erro."""
    monkeypatch.setattr(discovery, "fetch_ckan_package", lambda: _ckan())
    monkeypatch.setattr(
        fetcher,
        "client",
        HttpClient(attempts=1, transport=httpx2.MockTransport(_handler_reserva)),
    )
    result = CliRunner().invoke(app, ["sync", "-o", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "rtn-catalogo" not in result.output
    assert len(list(tmp_path.rglob("*.xlsx"))) == len(KNOWN_SERIE_HISTORICA_ANEXOS)
