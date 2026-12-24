"""Descoberta alternativa do catálogo de publicações do RTN.

A descoberta normal lê a página de publicações da API de metadados do Tesouro
(``RTN_API_BASE_URL``). Quando ela não responde, este módulo acha a edição nova
por dois outros caminhos, usados só nesse caso:

1. **CKAN** (detector): o pacote do Tesouro Transparente mostra a planilha da
   série histórica da edição mais recente (nome ``seriehistorica<mmm><aa>.xlsx``).
   Se a edição dele não é mais nova que a mais nova da lista fixa
   (``KNOWN_SERIE_HISTORICA_ANEXOS``), não há edição nova e nada é sondado.
2. **Sondagem no serviço de arquivos** (``RTN_THOT_ARQUIVOS_BASE_URL``), só quando
   o CKAN mostra edição mais nova que a conhecida. O serviço não tem listagem, mas
   ``/publicacao-anexo/<id>`` e ``/publicacao/<id>`` respondem por id (os ids
   são globais e crescem com o tempo): 303 com ``Location`` no CDN (arquivo que
   não é PDF), 200 com a página "Visualização de PDF" (PDF) ou 403/404 (id
   inexistente ou ainda não liberado). O nome do arquivo no caminho do CDN diz a
   que edição o id pertence.

A busca da planilha da edição nova parte do último ``anexo_id`` conhecido, estima
a posição pelo salto médio entre edições e varre em anel em volta da estimativa
(estimativa, estimativa+1, estimativa-1, ...), com tolerância a buracos. Cada
planilha da série encontrada com edição diferente da procurada corrige a
estimativa e os limites; cada arquivo da própria edição concentra a busca em
volta dele. Com a planilha achada, os vizinhos imediatos (±3) e o boletim
(``/publicacao/<pub_id>``) completam a edição. O custo é limitado por um
orçamento rígido de requisições e um intervalo mínimo entre elas, e nenhum corpo
de arquivo é baixado.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx2
from quantilica.core.exceptions import FetchError
from quantilica.core.http import DEFAULT_USER_AGENT
from quantilica.core.logging import get_logger

from .constants import (
    KNOWN_SERIE_HISTORICA_ANEXOS,
    RTN_CKAN_PACKAGE_URL,
    RTN_THOT_ARQUIVOS_BASE_URL,
)
from .fetcher import MAX_VIEWER_BYTES, _get_client, extract_pdf_viewer_url
from .fetcher import validate_pdf_url as _validate_cdn_url

logger = get_logger(__name__)

# Orçamento rígido de requisições ao serviço de arquivos por execução (sondagem
# da planilha, dos vizinhos e do boletim) e intervalo mínimo entre elas.
PROBE_BUDGET = 150
PROBE_MIN_INTERVAL = 1.0
PROBE_TIMEOUT = 30.0
# Requisições reservadas para completar a edição (6 vizinhos + o boletim) depois
# de achar a planilha: a busca da planilha para antes de gastá-las.
COMPLETION_RESERVE = 8
# Salto médio do ``anexo_id`` da série entre edições mensais consecutivas (os
# saltos medidos foram 204, 240 e 294).
ANEXO_ID_STEP_PER_MONTH = 245
# Raio da busca em volta de um arquivo da própria edição (a série é vizinha dele).
FOCUS_RADIUS = 6
NEIGHBOR_RADIUS = 3

MONTHS = (
    "jan",
    "fev",
    "mar",
    "abr",
    "mai",
    "jun",
    "jul",
    "ago",
    "set",
    "out",
    "nov",
    "dez",
)
_MONTH_RE = "|".join(MONTHS)
# ``seriehistorica<mmm><aa>.xlsx`` (CKAN)
_CKAN_FILE = re.compile(
    rf"^serie[_-]?historica[_-]?({_MONTH_RE})[_-]?(\d{{2}})\.xlsx$", re.IGNORECASE
)
# ``<algo>_<mmm><aa>.<ext>``: a edição de um arquivo da publicação, pelo nome.
_EDITION_SUFFIX = re.compile(
    rf"(?:^|[_\-\s])({_MONTH_RE})[_\-]?(\d{{2}})\.[a-z0-9]+$", re.IGNORECASE
)
# Arquivos de uma edição do RTN: só estes concentram a busca (outras publicações
# do Tesouro usam o mesmo sufixo ``<mmm><aa>`` com outro referencial de data).
_RTN_FILE = re.compile(
    r"^(apresentacao|sumario[_-]?executivo|serie[_-]?historica|boletim)[_-]",
    re.IGNORECASE,
)
_SERIE_FILE = _CKAN_FILE
_PUB_IN_PATH = re.compile(r"/publicacoes/(\d+)_")

Edition = tuple[int, int]  # (ano, mês)


class DiscoveryError(FetchError):
    """A descoberta alternativa não conseguiu ler nem o CKAN."""


class _ProbeAbort(Exception):
    """A sondagem não pode continuar (erro de rede, 429/5xx)."""


class _BudgetExhausted(Exception):
    """O orçamento de requisições da sondagem acabou."""


@dataclass(frozen=True)
class CkanEdition:
    """Planilha da série histórica mensal mostrada pelo CKAN."""

    ano: int
    mes: int
    url: str
    last_modified: str | None

    @property
    def edition(self) -> Edition:
        return (self.ano, self.mes)


@dataclass
class Discovery:
    """Resultado da descoberta alternativa.

    Attributes:
        outcome: ``"ckan-sem-edicao-nova"`` (nada novo), ``"thot-arquivos"``
            (edição nova achada pela sondagem) ou ``"ckan-apenas"`` (edição nova
            só com a planilha da URL do CKAN).
        ckan: Edição mostrada pelo CKAN.
        confirmed: A edição do CKAN é exatamente a mais nova da lista fixa (a
            lista fixa está em dia).
        pubs: Publicações achadas, na forma de ``extract_publication_metadata``
            (``ano_publicacao``, ``mes_publicacao``, ``links``); vazio quando
            não há edição nova.
        requests: Requisições feitas ao serviço de arquivos.
    """

    outcome: str
    ckan: CkanEdition
    confirmed: bool = False
    pubs: list[dict[str, Any]] = field(default_factory=list)
    requests: int = 0


# --- nomes --------------------------------------------------------------------


def parse_ckan_filename(name: str) -> Edition | None:
    """(ano, mês) de um nome ``seriehistorica<mmm><aa>.xlsx``; ``None`` se não casar."""
    match = _CKAN_FILE.match(name.strip())
    if not match:
        return None
    return 2000 + int(match.group(2)), MONTHS.index(match.group(1).lower()) + 1


def parse_edition_label(filename: str) -> Edition | None:
    """Edição ``(ano, mês)`` pelo sufixo ``<mmm><aa>`` do nome (``boletim_out26.pdf``).

    ``None`` se o nome não termina assim."""
    match = _EDITION_SUFFIX.search(filename.strip())
    if not match:
        return None
    return 2000 + int(match.group(2)), MONTHS.index(match.group(1).lower()) + 1


def serie_filename(edition: Edition) -> str:
    """Nome da planilha da série na fonte: ``serie_historica_<mmm><aa>.xlsx``."""
    ano, mes = edition
    return f"serie_historica_{MONTHS[mes - 1]}{ano % 100:02d}.xlsx"


def _months_between(a: Edition, b: Edition) -> int:
    return (b[0] - a[0]) * 12 + (b[1] - a[1])


# --- CKAN ---------------------------------------------------------------------


def fetch_ckan_package() -> dict[str, Any]:
    """Lê o pacote do CKAN (JSON de ``package_show``)."""
    return _get_client().get_json(RTN_CKAN_PACKAGE_URL)


def ckan_latest_edition(package: dict[str, Any] | None = None) -> CkanEdition:
    """Edição mais recente da série histórica mensal mostrada pelo CKAN.

    Considera os recursos XLSX cujo nome de arquivo (último trecho da URL) casa
    com ``seriehistorica<mmm><aa>.xlsx`` e fica com o de maior (ano, mês).

    Raises:
        DiscoveryError: Se o CKAN não responder, vier ilegível ou não listar
            nenhuma planilha com esse padrão de nome.
    """
    try:
        data = package if package is not None else fetch_ckan_package()
        resources = data["result"]["resources"]
    except Exception as exc:  # noqa: BLE001 - qualquer falha de leitura do CKAN
        raise DiscoveryError(f"CKAN inacessível ou ilegível: {exc}") from exc
    best: CkanEdition | None = None
    for resource in resources:
        url = str(resource.get("url") or "")
        name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        edition = parse_ckan_filename(name)
        if edition is None:
            continue
        found = CkanEdition(*edition, url, resource.get("last_modified"))
        if best is None or found.edition > best.edition:
            best = found
    if best is None:
        raise DiscoveryError(
            "o CKAN não lista nenhuma planilha 'seriehistorica<mmm><aa>.xlsx' "
            "(nome inesperado)"
        )
    return best


# --- sondagem no serviço de arquivos -----------------------------------------------


def _make_probe_client() -> httpx2.Client:
    """Cliente da sondagem: sem seguir redirecionamento (o 303 já diz tudo)."""
    return httpx2.Client(
        timeout=PROBE_TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": DEFAULT_USER_AGENT},
    )


@dataclass(frozen=True)
class _Probe:
    """O que um id respondeu; ``filename`` ``None`` é buraco (403/404/outro)."""

    ident: int
    filename: str | None = None
    pub_id: int | None = None

    @property
    def label(self) -> Edition | None:
        return parse_edition_label(self.filename) if self.filename else None


class _Prober:
    """GET com orçamento e intervalo mínimo; nunca baixa corpo de arquivo."""

    def __init__(self, client: httpx2.Client, budget: int, min_interval: float) -> None:
        self.client = client
        self.budget = budget
        self.min_interval = min_interval
        self.requests = 0
        self._last: float | None = None

    @property
    def remaining(self) -> int:
        return self.budget - self.requests

    def _wait(self) -> None:
        if self._last is not None and self.min_interval > 0:
            delay = self._last + self.min_interval - time.monotonic()
            if delay > 0:
                time.sleep(delay)

    def get(self, path: str) -> tuple[int, str | None, str]:
        """GET de ``path`` no serviço: ``(status, Location, corpo do visualizador)``.

        O corpo só é lido num 200 e é cortado em ``MAX_VIEWER_BYTES``.

        Raises:
            _BudgetExhausted: Sem requisições no orçamento.
            _ProbeAbort: Erro de rede, 429 ou 5xx (o serviço não está bem).
        """
        if self.requests >= self.budget:
            raise _BudgetExhausted
        self._wait()
        self.requests += 1
        url = f"{RTN_THOT_ARQUIVOS_BASE_URL}{path}"
        try:
            with self.client.stream("GET", url) as response:
                status = response.status_code
                location = response.headers.get("location")
                body = b""
                if status == 200:
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > MAX_VIEWER_BYTES or body.startswith(b"%PDF"):
                            break
        except httpx2.HTTPError as exc:
            raise _ProbeAbort(f"{path}: {type(exc).__name__}: {exc}") from exc
        finally:
            self._last = time.monotonic()
        if status == 429 or status >= 500:
            raise _ProbeAbort(f"{path}: HTTP {status}")
        return status, location, body[:MAX_VIEWER_BYTES].decode("utf-8", "replace")


def _cdn_info(url: str) -> tuple[str, int | None] | None:
    """``(nome do arquivo, pub_id)`` de uma URL do CDN; ``None`` se inválida."""
    try:
        _validate_cdn_url(url)
    except FetchError:
        return None
    path = urlsplit(url).path
    filename = unquote(path.rsplit("/", 1)[-1])
    if not filename:
        return None
    match = _PUB_IN_PATH.search(path)
    return filename, int(match.group(1)) if match else None


def _probe(prober: _Prober, path: str, ident: int) -> _Probe:
    """Sonda ``path`` e identifica o arquivo (303 = arquivo, 200 = visualizador)."""
    status, location, body = prober.get(path)
    info = None
    if 300 <= status < 400 and location:
        info = _cdn_info(location)
    elif status == 200:
        try:
            info = _cdn_info(extract_pdf_viewer_url(body))
        except FetchError:
            info = None
    if info is None:
        return _Probe(ident)
    return _Probe(ident, info[0], info[1])


def _nearest(center: int, max_radius: int, ok: Callable[[int], bool]) -> int | None:
    """Primeiro id aceito em anel: centro, +1, -1, +2, -2, ..."""
    for radius in range(max_radius + 1):
        for cand in (center + radius, center - radius) if radius else (center,):
            if ok(cand):
                return cand
    return None


@dataclass
class _Search:
    """Estado da busca da planilha da edição procurada."""

    target: Edition
    center: int
    lo: int  # exclusivo: o último anexo_id conhecido
    hi: int | None = None  # exclusivo
    focus: int | None = None
    seen: dict[int, _Probe] = field(default_factory=dict)

    def accepts(self, ident: int) -> bool:
        return (
            ident > self.lo
            and (self.hi is None or ident < self.hi)
            and ident not in self.seen
        )

    def learn(self, probe: _Probe) -> None:
        """Atualiza limites, centro e foco com o que um id respondeu."""
        label, name = probe.label, probe.filename or ""
        if label is None:
            return
        if label == self.target:
            if _RTN_FILE.match(name):
                self.focus = probe.ident
        elif _SERIE_FILE.match(name):  # planilha da série de OUTRA edição
            gap = _months_between(label, self.target)
            self.center = probe.ident + ANEXO_ID_STEP_PER_MONTH * gap
            if gap > 0:
                self.lo = max(self.lo, probe.ident)
            else:
                self.hi = probe.ident if self.hi is None else min(self.hi, probe.ident)


def _find_serie(prober: _Prober, search: _Search) -> _Probe | None:
    """Varre os anexos até achar a planilha da edição; ``None`` se não achar."""
    wanted = serie_filename(search.target)
    while prober.remaining > COMPLETION_RESERVE:
        ident = None
        if search.focus is not None:
            ident = _nearest(search.focus, FOCUS_RADIUS, search.accepts)
        if ident is None:
            ident = _nearest(search.center, PROBE_BUDGET, search.accepts)
        if ident is None:
            return None
        probe = _probe(prober, f"/publicacao-anexo/{ident}", ident)
        search.seen[ident] = probe
        if probe.filename and probe.filename.lower() == wanted:
            return probe
        search.learn(probe)
    return None


def _same_edition(probe: _Probe, serie: _Probe) -> bool:
    """O arquivo é da mesma publicação da planilha (pub_id no caminho do CDN)."""
    if serie.pub_id is not None:
        return probe.pub_id == serie.pub_id
    return probe.label == serie.label


def _complete_edition(
    prober: _Prober, serie: _Probe, seen: dict[int, _Probe]
) -> dict[str, str]:
    """Links da edição da planilha ``serie``: ela mesma, vizinhos (±3) e boletim."""
    base = RTN_THOT_ARQUIVOS_BASE_URL
    links = {str(serie.filename): f"{base}/publicacao-anexo/{serie.ident}"}
    for offset in range(1, NEIGHBOR_RADIUS + 1):
        for ident in (serie.ident - offset, serie.ident + offset):
            probe = seen.get(ident)
            if probe is None:
                try:
                    probe = _probe(prober, f"/publicacao-anexo/{ident}", ident)
                except _BudgetExhausted:
                    return links
                seen[ident] = probe
            if probe.filename and _same_edition(probe, serie):
                links.setdefault(probe.filename, f"{base}/publicacao-anexo/{ident}")
    if serie.pub_id is not None:
        try:
            boletim = _probe(prober, f"/publicacao/{serie.pub_id}", serie.pub_id)
        except _BudgetExhausted:
            return links
        if boletim.filename:
            links.setdefault(boletim.filename, f"{base}/publicacao/{serie.pub_id}")
    return links


def probe_edition(
    target: Edition,
    anchor: tuple[Edition, int],
    *,
    prober: _Prober | None = None,
) -> dict[str, str] | None:
    """Acha no serviço de arquivos os links da edição ``target``.

    Args:
        target: Edição procurada (a do CKAN).
        anchor: ``(edição, anexo_id da planilha)`` da edição mais nova conhecida.
        prober: Sondador (testes); por padrão, um novo com o orçamento padrão.

    Returns:
        ``{nome do arquivo: URL}`` com a planilha e o que se achou da mesma
        publicação, ou ``None`` se a planilha não foi achada (orçamento, buraco
        grande ou serviço com erro).
    """
    own = prober is None
    prober = prober or _Prober(_make_probe_client(), PROBE_BUDGET, PROBE_MIN_INTERVAL)
    anchor_edition, anchor_id = anchor
    center = anchor_id + ANEXO_ID_STEP_PER_MONTH * _months_between(
        anchor_edition, target
    )
    search = _Search(target=target, center=center, lo=anchor_id)
    try:
        serie = _find_serie(prober, search)
        if serie is None:
            logger.warning(
                "Sondagem: planilha %s não achada em %d requisições",
                serie_filename(target),
                prober.requests,
            )
            return None
        return _complete_edition(prober, serie, search.seen)
    except (_ProbeAbort, _BudgetExhausted) as exc:
        logger.warning("Sondagem interrompida (%s)", exc or "orçamento esgotado")
        return None
    finally:
        if own:
            prober.client.close()
        logger.info("Sondagem: %d requisições ao serviço de arquivos", prober.requests)


# --- orquestração --------------------------------------------------------------


def _newest_known() -> tuple[Edition, int]:
    edition = max(KNOWN_SERIE_HISTORICA_ANEXOS)
    return edition, int(KNOWN_SERIE_HISTORICA_ANEXOS[edition]["anexo_id"])


def _pub(edition: Edition, links: dict[str, str]) -> dict[str, Any]:
    """Publicação na forma de ``extract_publication_metadata`` (campos como texto)."""
    return {
        "ano_publicacao": str(edition[0]),
        "mes_publicacao": str(edition[1]),
        "links": links,
    }


def discover(
    *,
    ckan_package: dict[str, Any] | None = None,
    prober: _Prober | None = None,
) -> Discovery:
    """Descobre a edição mais nova do RTN sem a API de metadados.

    Raises:
        DiscoveryError: Se o CKAN estiver inacessível ou ilegível (a sondagem
            sozinha não decide se há edição nova).
    """
    ckan = ckan_latest_edition(ckan_package)
    known, anchor_id = _newest_known()
    if ckan.edition <= known:
        return Discovery("ckan-sem-edicao-nova", ckan, confirmed=ckan.edition == known)
    gap = _months_between(known, ckan.edition)
    if gap > 1:
        logger.warning(
            "Edições intermediárias (%d) entre a lista fixa e o CKAN não são "
            "descobertas pelo caminho alternativo",
            gap - 1,
        )
    prober = prober or _Prober(_make_probe_client(), PROBE_BUDGET, PROBE_MIN_INTERVAL)
    try:
        links = probe_edition(ckan.edition, (known, anchor_id), prober=prober)
    finally:
        prober.client.close()
    if links:
        return Discovery(
            "thot-arquivos",
            ckan,
            pubs=[_pub(ckan.edition, links)],
            requests=prober.requests,
        )
    logger.warning(
        "Edição %02d/%d só com a planilha da série pela URL do CKAN: boletim, "
        "apresentação e sumário executivo ficaram sem descoberta",
        ckan.mes,
        ckan.ano,
    )
    pubs = [_pub(ckan.edition, {serie_filename(ckan.edition): ckan.url})]
    return Discovery("ckan-apenas", ckan, pubs=pubs, requests=prober.requests)
