"""RTN unified dataset catalog.

A página de publicações do RTN lista ~2.000 arquivos desde 1995: a planilha
mensal da série histórica, planilhas de anexos/tabelas antigas (``.xls`` de
1996–2014, "Anexos RTN" ``.xlsx``) e boletins em PDF, GIFs, DOCs etc. O
catálogo separa esses arquivos em grupos para que ``sync``/``check`` sem
argumentos baixem só a série histórica (grupo ``rtn``); os demais exigem
pedido explícito (``rtn-anexos``, ``rtn-publicacoes`` ou os aliases
``planilhas``/``todos``).
"""

import re
import time
import unicodedata
from collections.abc import Callable, Iterable
from typing import Any

from bs4 import BeautifulSoup
from quantilica.core.exceptions import FetchError, ParseError
from quantilica.core.logging import get_logger

from . import discovery
from .constants import (
    KNOWN_SERIE_HISTORICA_ANEXOS,
    RTN_API_BASE_URL,
    RTN_THOT_ARQUIVOS_BASE_URL,
)
from .extract import extract_publication_metadata
from .fetcher import fetch_publications_metadata

logger = get_logger(__name__)

GROUP_SERIE_HISTORICA = "rtn"
GROUP_ANEXOS = "rtn-anexos"
GROUP_PUBLICACOES = "rtn-publicacoes"

GROUPS = {
    GROUP_SERIE_HISTORICA: {
        "name": "Resultado do Tesouro Nacional — série histórica",
        "description": (
            "Planilhas mensais da Série Histórica do RTN "
            "(serie_historica_*.xlsx/.csv). Padrão de sync/check sem grupo."
        ),
    },
    GROUP_ANEXOS: {
        "name": "Resultado do Tesouro Nacional — anexos e tabelas",
        "description": (
            "Demais planilhas publicadas (Anexos RTN, tabelas .xls de 1996 a 2014)."
        ),
    },
    GROUP_PUBLICACOES: {
        "name": "Resultado do Tesouro Nacional — publicações",
        "description": "Boletins e demais arquivos (PDF, GIF, DOC, PPT, links).",
    },
}

GROUP_ALIASES: dict[str, list[str]] = {
    "planilhas": [GROUP_SERIE_HISTORICA, GROUP_ANEXOS],
    "todos": [GROUP_SERIE_HISTORICA, GROUP_ANEXOS, GROUP_PUBLICACOES],
}

# Grupos usados por sync/check quando nenhum grupo é informado.
DEFAULT_GROUPS = [GROUP_SERIE_HISTORICA]

DATA_EXTENSIONS = frozenset({"xlsx", "xls", "csv", "ods"})

# A página de publicações tem ~700 KB e é lida várias vezes por comando
# (``list`` percorre cada grupo e depois soma o total); o cache evita repetir o
# download dentro do mesmo processo sem prender um processo longo a uma lista
# velha.
_CACHE_TTL_SECONDS = 300.0
_cache: tuple[float, list[dict[str, Any]]] | None = None


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


_SERIE_HISTORICA = re.compile(r"serie[\s_-]*historica")


def file_extension(filename: str) -> str:
    """Extensão do arquivo em minúsculas, ou ``""`` para links sem extensão."""
    base = filename.rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return base.rsplit(".", 1)[-1].strip().lower()


def classify_entry(filename: str) -> str:
    """Grupo do catálogo de um arquivo de publicação, pelo nome.

    Args:
        filename: Nome do arquivo (texto do link na página de publicações).

    Returns:
        ``"rtn"`` para as planilhas da série histórica, ``"rtn-anexos"`` para
        as demais planilhas e ``"rtn-publicacoes"`` para todo o resto (PDF,
        GIF, DOC, PPT, links sem extensão).
    """
    ext = file_extension(filename)
    if ext not in DATA_EXTENSIONS:
        return GROUP_PUBLICACOES
    # "serie_historica_...", "serie-historica-...", "Série Histórica ...": o
    # separador entre as duas palavras pode ser "_", "-" ou espaço, em qualquer caixa.
    nome = _normalize(filename).strip()
    if _SERIE_HISTORICA.match(nome):
        return GROUP_SERIE_HISTORICA
    return GROUP_ANEXOS


def resolve_groups_with_default(
    resolve: Callable[[Iterable[str] | None], list[str]],
) -> Callable[[Iterable[str] | None], list[str]]:
    """Envolve um resolvedor de grupos do SDK para usar ``DEFAULT_GROUPS``.

    O SDK expande "nenhum grupo" para todos os grupos; no RTN isso baixaria
    ~2.000 arquivos. Sem grupo explícito, usa só a série histórica.
    """

    def resolve_default(keys: Iterable[str] | None = None) -> list[str]:
        keys = list(keys) if keys is not None else []
        return resolve(keys or DEFAULT_GROUPS)

    return resolve_default


LISTING_ERROR_ID = "rtn-catalogo"


def _listing_error_entry(
    exc: BaseException, alternative: BaseException | None = None
) -> dict[str, Any]:
    """Entrada sentinela da falha de descoberta do catálogo.

    O ``check`` a devolve como ``skip-unavailable``/``listing-error`` e o ``download``
    dela levanta ``FetchError``: sem ela, a reserva fixa faria a falha sumir (o
    catálogo nunca sai vazio) e a edição nova da fonte passaria despercebida. Só é
    emitida quando a descoberta alternativa (CKAN) também falha: ``alternative`` é
    a causa dessa segunda falha, anexada à mensagem.
    """
    error = str(exc)
    if alternative is not None:
        error = f"{error}; descoberta alternativa: {alternative}"
    return {
        "group": GROUP_SERIE_HISTORICA,
        "id": LISTING_ERROR_ID,
        "url": RTN_API_BASE_URL,
        "filename": LISTING_ERROR_ID,
        "ext": "html",
        "ano_publicacao": None,
        "mes_publicacao": None,
        "listing_error": True,
        "error": error,
        "error_class": type(exc).__name__,
    }


def _fallback_entries(*, confirmed: bool = False) -> list[dict[str, Any]]:
    """Gera entradas para a série histórica a partir dos anexos conhecidos.

    Utilizado quando a API APEX do Tesouro Nacional está fora do ar (ex.: erro 503),
    assegurando que comandos como ``sync`` e ``check`` não abortem com crash e consigam
    baixar as versões mais recentes.

    Args:
        confirmed: O CKAN mostrou que a edição mais nova da lista fixa é a mais
            recente da fonte; as entradas deixam então de ser ``synthetic``
            (``discovery="lista-fixa-confirmada"``).
    """
    entries = []
    for (ano, mes), meta in sorted(KNOWN_SERIE_HISTORICA_ANEXOS.items(), reverse=True):
        filename = meta["filename"]
        anexo_id = meta["anexo_id"]
        url = f"{RTN_THOT_ARQUIVOS_BASE_URL}/publicacao-anexo/{anexo_id}"
        entries.append(
            {
                "group": classify_entry(filename),
                "id": filename,
                "url": url,
                "ano_publicacao": ano,
                "mes_publicacao": mes,
                "filename": filename,
                "ext": file_extension(filename) or "xlsx",
                # Lista fixa, não o catálogo real: pode estar atrasada em relação
                # à fonte. ``sync``/``check`` a usam como sempre; quem precisa da
                # edição mais recente (``download_latest_file``) a recusa, a não
                # ser que o CKAN a tenha confirmado como em dia.
                "synthetic": not confirmed,
                **({"discovery": "lista-fixa-confirmada"} if confirmed else {}),
            }
        )
    return entries


def _entries_from_publications(pubs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries = []
    for pub in pubs:
        ano = pub.get("ano_publicacao")
        mes = pub.get("mes_publicacao")
        for filename, url in pub.get("links", {}).items():
            entries.append(
                {
                    "group": classify_entry(filename),
                    "id": filename,
                    "url": url,
                    "ano_publicacao": ano,
                    "mes_publicacao": mes,
                    "filename": filename,
                    "ext": file_extension(filename) or "html",
                }
            )
    return entries


def _alternative_entries() -> list[dict[str, Any]]:
    """Catálogo pela descoberta alternativa (CKAN e, se preciso, sondagem).

    Entradas achadas pela sondagem no serviço de arquivos (``discovery=
    "thot-arquivos"``) são reais e atuais; a planilha só com a URL do CKAN
    (``discovery="ckan"``, ``possibly_stale=True``) é real, mas pode estar alguns
    dias atrás do serviço de arquivos. Nenhuma das duas é ``synthetic``: valem
    para ``download_latest_file``. A lista fixa (``synthetic``, a menos que o CKAN
    a confirme) completa as edições anteriores.

    Raises:
        DiscoveryError: Se o CKAN estiver inacessível ou ilegível.
    """
    found = discovery.discover()
    logger.warning(
        "Catálogo pela descoberta alternativa (%s; CKAN em %02d/%d; %d requisições "
        "ao serviço de arquivos)",
        found.outcome,
        found.ckan.mes,
        found.ckan.ano,
        found.requests,
    )
    new = _entries_from_publications(found.pubs)
    source = "thot-arquivos" if found.outcome == "thot-arquivos" else "ckan"
    for entry in new:
        entry["synthetic"] = False
        entry["discovery"] = source
        if source == "ckan":
            entry["possibly_stale"] = True
    return [*new, *_fallback_entries(confirmed=found.confirmed)]


def _all_entries() -> list[dict[str, Any]]:
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < _CACHE_TTL_SECONDS:
        return _cache[1]

    try:
        html = fetch_publications_metadata()
        soup = BeautifulSoup(html, "html.parser")
        pubs = extract_publication_metadata(soup)
        entries = _entries_from_publications(pubs)
        if not entries:
            # Cards sem nenhum link: catálogo vazio não é "a fonte não publicou".
            raise ParseError("página de publicações do RTN sem nenhum arquivo listado")
    except Exception as exc:
        logger.warning(
            "API de metadados APEX indisponível ou página irreconhecível (%s). "
            "Usando catálogo resiliente.",
            exc,
        )
        try:
            entries = _alternative_entries()
        except Exception as alt_exc:  # noqa: BLE001 - alternativa também falhou
            logger.warning("Descoberta alternativa também falhou: %s", alt_exc)
            # Reserva (lista fixa, possivelmente atrasada) + sentinela da falha: a
            # reserva mantém o ``sync`` baixando o que já se conhece, e a sentinela
            # faz a falha de descoberta aparecer no ``check`` e no código de saída.
            entries = [*_fallback_entries(), _listing_error_entry(exc, alt_exc)]
        _cache = (now, entries)
        return entries

    _cache = (now, entries)
    return entries


def clear_cache() -> None:
    """Descarta o cache da página de publicações (força novo download)."""
    global _cache
    _cache = None


def list_datasets(group: str | None = None) -> list[dict[str, Any]]:
    """Return dataset entries, optionally filtered by group.

    Args:
        group: Grupo do catálogo (``"rtn"``, ``"rtn-anexos"`` ou
            ``"rtn-publicacoes"``). ``None`` devolve todos os arquivos.

    Returns:
        List of dataset entry dictionaries.

    Raises:
        ValueError: If an unknown group is provided.
    """
    if group is not None and group not in GROUPS:
        raise ValueError(f"Unknown group: {group!r}")

    entries = _all_entries()
    if group is None:
        return list(entries)
    return [e for e in entries if e["group"] == group]


def latest_serie_historica_entries() -> list[dict[str, Any]]:
    """Entradas da edição mais recente da série histórica (grupo ``rtn``, XLSX).

    A edição mais recente é a de maior (ano, mês) de publicação; o mês vai de 1
    a 12 (entradas fora disso são ignoradas). Em geral há uma entrada só, mas o
    mesmo (ano, mês) pode ter mais de uma planilha (ex.: jan/2021 tem a original
    e a "nova estrutura"); nesse caso todas as empatadas são devolvidas, para
    quem chama desempatar pela data de modificação na fonte.

    Entradas sintéticas (a lista fixa usada quando a API de metadados está fora
    do ar) são recusadas: ela pode estar atrasada e passaria uma edição velha
    por atual.

    Raises:
        FetchError: Se o catálogo só tiver a lista fixa ou não listar nenhuma
            planilha XLSX da série.
    """
    candidates: list[tuple[tuple[int, int], dict[str, Any]]] = []
    synthetic = 0
    for entry in list_datasets(GROUP_SERIE_HISTORICA):
        if entry.get("listing_error"):
            continue  # sentinela da falha de descoberta: não é arquivo
        if entry.get("ext") != "xlsx":
            continue
        if entry.get("synthetic"):
            synthetic += 1
            continue
        try:
            ano = int(entry["ano_publicacao"])
            mes = int(entry["mes_publicacao"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 1 <= mes <= 12:
            continue
        candidates.append(((ano, mes), entry))
    if not candidates:
        if synthetic:
            raise FetchError(
                "o catálogo real está indisponível (API de metadados fora do ar); "
                "só a lista fixa de anexos conhecidos, possivelmente desatualizada, "
                "foi recusada"
            )
        raise FetchError("o catálogo não lista nenhuma série histórica em XLSX")
    newest = max(key for key, _ in candidates)
    return [entry for key, entry in candidates if key == newest]
