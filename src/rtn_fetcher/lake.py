"""Convert raw RTN Excel workbooks into the Hive-partitioned lake.

Each statistical sheet from the RTN Série Histórica lands in
``<lake>/rtn/<tabela-id>/<file_key>.parquet`` (unpartitioned historical time series).
Columns are normalized into long format (period, account code, value).

The Parquet is typed (``quantilica.schema_version`` 2). Each dataset has a column
contract, packaged as ``contratos/<dataset_id>.columns.toml`` and read by
:func:`contrato`: it names the lake columns in Portuguese (``ano``, ``mes``,
``trimestre``, ``codigo_conta``, ``valor``), matches them to the long table the reader
builds (``year``, ``month``, ``quarter``, ``account``, ``value``) and says how each
one is typed. A column the contract does not declare is an error; so is a value that
does not fit its type, beyond the contract's tolerance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

try:
    import polars as pl
    from quantilica.analytics.lake import LakeError, LakeWriter
    from quantilica.analytics.schema import DataContract
    from quantilica.core.lake import (
        SCHEMA_VERSION,
        DatasetDescriptor,
        partition_types_for,
    )
except ImportError as exc:
    raise ImportError(
        "rtn_fetcher.lake requer o extra 'analysis': "
        "uv add 'rtn-fetcher[analysis]' "
        "--index https://index.quantilica.com/simple/"
    ) from exc

from rtn_fetcher import __version__
from rtn_fetcher.constants import SHEET_CONFIGS
from rtn_fetcher.dataframe import to_polars
from rtn_fetcher.excel import Workbook, open_workbook
from rtn_fetcher.reader import read_workbook_sheet

if TYPE_CHECKING:  # só tipagem: o core publicado antes do contrato não tem Planned
    from quantilica.core.lake import Planned

SOURCE_ID = "rtn"
CONTRACTS_PACKAGE = "rtn_fetcher"
CONTRACTS_DIR = "contratos"
CONTRACT_SUFFIX = ".columns.toml"


@cache
def contrato(dataset_id: str) -> DataContract:
    """Return the packaged column contract of ``dataset_id`` (cached).

    The contract is ``contratos/<dataset_id>.columns.toml`` inside the package,
    read through :mod:`importlib.resources` so it also works from a wheel.

    Raises:
        FileNotFoundError: The dataset has no packaged contract.
        ContratoInvalido: The contract breaks the rules of a typed contract.
    """
    resource = (
        resources.files(CONTRACTS_PACKAGE)
        / CONTRACTS_DIR
        / f"{dataset_id}{CONTRACT_SUFFIX}"
    )
    if not resource.is_file():
        raise FileNotFoundError(
            f"sem contrato de colunas empacotado para {dataset_id!r}"
        )
    return DataContract.from_toml(resource.read_text(encoding="utf-8"))


# Formatos que o conversor não lê: documentos, imagens e páginas salvas de
# links. O resto é planilha ou outro dado.
_NON_TABULAR_SUFFIXES = frozenset(
    {
        ".pdf",
        ".doc",
        ".docx",
        ".odt",
        ".rtf",
        ".ppt",
        ".pptx",
        ".odp",
        ".gif",
        ".png",
        ".jpg",
        ".jpeg",
        ".bmp",
        ".tif",
        ".tiff",
        ".svg",
        ".html",
        ".htm",
    }
)

_MANIFEST_SUFFIX = ".manifest.json"
_TEMP_SUFFIX = ".tmp"


def _is_sidecar(path: Path) -> bool:
    """Se o arquivo é sidecar de manifest ou resto ``.tmp``, não dado bruto."""
    return path.name.endswith(_MANIFEST_SUFFIX) or path.name.endswith(_TEMP_SUFFIX)


def _is_non_tabular(path: Path) -> bool:
    """Se o conversor não lê o arquivo: documento, imagem, página ou trava do Excel."""
    return (
        path.name.startswith("~$")
        or not path.suffix
        or path.suffix.lower() in _NON_TABULAR_SUFFIXES
    )


def _base_name(path: Path) -> str:
    """Nome sem a extensão final, para achar o mesmo conteúdo em outro formato."""
    return path.stem.casefold()


def _is_twin(path: Path, chosen: Path) -> bool:
    """Se ``path`` é o mesmo conteúdo de ``chosen`` em outro formato."""
    return path.parent == chosen.parent and _base_name(path) == _base_name(chosen)


def sheet_to_dataset_id(sheet_name: str) -> str:
    """Normalize sheet name into dataset id (e.g. '1.1' -> 'tabela-1-1')."""
    return f"tabela-{sheet_name.replace('.', '-').lower()}"


def dataset_id_to_sheet(dataset_id: str) -> str | None:
    """Map dataset id back to sheet name if matched."""
    for s in SHEET_CONFIGS:
        if sheet_to_dataset_id(s) == dataset_id or s == dataset_id:
            return s
    return None


@dataclass
class ConvertResult:
    """Counts of a conversion run; ``errors`` holds one message per failure."""

    converted: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def latest_workbook(input_dir: Path) -> list[Path]:
    """A série histórica mais recente (uma lista vazia ou de um item).

    Cada série histórica mensal traz o histórico inteiro, e cada aba vira um Parquet
    de chave fixa: converter todas as pastas só refazia o trabalho, e os layouts
    antigos (anexos de 1995 a 2022) falhavam. Vale a mais recente pela pasta do
    mês; os arquivos ``serie_historica*`` têm preferência sobre os anexos.
    """
    workbooks = sorted(
        p for p in Path(input_dir).rglob("*.xlsx") if not p.name.startswith("~$")
    )
    series = [
        p
        for p in workbooks
        if p.name.lower().startswith("serie_historica")
        or p.name.lower().startswith("rtn_")
    ]
    chosen = series or workbooks
    return chosen[-1:]


def workbook_sheets(workbook: Workbook) -> list[str]:
    """Abas que ``convert`` lê, na ordem de ``SHEET_CONFIGS``.

    Compartilhada por :meth:`LakeConverter.convert` e
    :meth:`LakeConverter.inventory`, para o inventário refletir exatamente as
    abas que o conversor percorre.
    """
    return [sheet for sheet in SHEET_CONFIGS if sheet in workbook.sheetnames]


def _sheet_key(sheet_name: str) -> str:
    """Chave de arquivo da aba no lake (``1.1`` -> ``1-1``)."""
    return sheet_name.replace(".", "-")


def _sheet_writer(lake_dir: Path, sheet_name: str, *, force: bool) -> LakeWriter:
    """``LakeWriter`` do dataset de uma aba (sem partições)."""
    dataset_id = sheet_to_dataset_id(sheet_name)
    return LakeWriter(
        lake_dir / SOURCE_ID / dataset_id,
        DatasetDescriptor(
            source_id=SOURCE_ID,
            dataset_id=dataset_id,
            alias=sheet_name,
            partition_keys=[],
            partition_types=partition_types_for([]),
            schema_version=SCHEMA_VERSION,
        ),
        force=force,
    )


def _one_line(exc: BaseException, limit: int = 600) -> str:
    """The error message on one line, so a cast failure keeps its column and examples.

    The writer's message for a failed cast lists the columns on the lines after the
    first; keeping only the first would hide which column broke.
    """
    parts = [line.strip() for line in str(exc).splitlines() if line.strip()]
    text = " ".join(parts) if parts else repr(exc)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _all_sheets_current(
    lake_dir: Path, path: Path, sheets: set[str], *, force: bool
) -> bool:
    """Se toda aba alvo já está no lake com o sha256 desta planilha.

    Decide pular a planilha sem abri-la (``openpyxl`` lê o ZIP inteiro, e o
    bruto pode estar numa montagem de rede lenta): só usa o sidecar do bruto e
    os rodapés dos Parquets. Uma aba que está em dia existia na planilha, então
    a contagem de ``skipped`` é a mesma de abrir e conferir aba por aba. Em caso
    de erro na checagem, devolve ``False`` e a conversão segue o caminho normal,
    que reporta o erro.
    """
    if force or not sheets:
        return False
    try:
        return all(
            _sheet_writer(lake_dir, sheet, force=False).is_current(
                path,
                file_key_name=_sheet_key(sheet),
                contract=contrato(sheet_to_dataset_id(sheet)),
            )
            for sheet in sheets
        )
    except Exception:  # noqa: BLE001 - na dúvida, abre a planilha como antes
        return False


class LakeConverter:
    """Converter registered under the ``quantilica.lake`` entry point."""

    source_id = SOURCE_ID

    def datasets(self) -> list[str]:
        """Dataset ids this converter writes to the lake."""
        return [sheet_to_dataset_id(s) for s in SHEET_CONFIGS]

    def convert(
        self,
        input_dir: Path,
        lake_dir: Path,
        *,
        datasets: list[str] | None = None,
        force: bool = False,
    ) -> ConvertResult:
        """Convert raw RTN workbooks into ``lake_dir``.

        Args:
            input_dir: Root directory containing raw files.
            lake_dir: Root of the lake.
            datasets: Optional list of dataset ids or sheet names to convert.
            force: Reconvert even if sha256 already matches in the lake.

        Returns:
            ConvertResult: Files converted, skipped, and error messages.
        """
        input_dir = Path(input_dir)
        lake_dir = Path(lake_dir)
        result = ConvertResult()
        if not input_dir.is_dir():
            result.errors.append(f"diretório '{input_dir}' não existe")
            return result

        allowed_sheets: set[str] | None = None
        if datasets:
            allowed_sheets = set()
            for d in datasets:
                sheet = dataset_id_to_sheet(d)
                if sheet:
                    allowed_sheets.add(sheet)
                else:
                    result.errors.append(f"dataset desconhecido: {d}")
            if result.errors:
                return result

        workbooks = latest_workbook(input_dir)
        if not workbooks:
            return result

        for path in workbooks:
            # Com datasets alvo, as abas são conhecidas sem abrir a planilha: se
            # todas estão em dia no lake, pula sem abri-la.
            if allowed_sheets is not None and _all_sheets_current(
                lake_dir, path, allowed_sheets, force=force
            ):
                result.skipped += len(allowed_sheets)
                continue

            try:
                wb = open_workbook(path)
            except Exception as exc:
                result.errors.append(f"{path.name}: erro ao abrir workbook: {exc}")
                continue

            sheets_to_process = [
                sheet
                for sheet in workbook_sheets(wb)
                if allowed_sheets is None or sheet in allowed_sheets
            ]

            for sheet_name in sheets_to_process:
                writer = _sheet_writer(lake_dir, sheet_name, force=force)

                try:
                    contract = contrato(sheet_to_dataset_id(sheet_name))
                    # Aba em dia: pula antes de ler e converter a planilha.
                    if writer.is_current(
                        path, file_key_name=_sheet_key(sheet_name), contract=contract
                    ):
                        result.skipped += 1
                        continue
                    data, _ = read_workbook_sheet(wb, sheet_name)
                    df = to_polars(data)

                    written = writer.write_polars(
                        df,
                        path,
                        file_key_name=_sheet_key(sheet_name),
                        contract=contract,
                        converter=f"rtn-fetcher {__version__}",
                    )
                    if written.status == "skipped":
                        result.skipped += 1
                    else:
                        result.converted += 1
                except (
                    LakeError,
                    OSError,
                    pl.exceptions.PolarsError,
                    Exception,
                ) as exc:
                    result.errors.append(f"{path.name}:{sheet_name}: {_one_line(exc)}")
                    continue

        return result

    def inventory(self, input_dir: Path) -> list[Planned]:
        """Um ``Planned`` por dataset (ou motivo de ignorar) de cada arquivo.

        Espelha a descoberta de :meth:`convert` (mesma :func:`latest_workbook`
        e mesmas abas de :func:`workbook_sheets`): só a série histórica mais
        recente é aberta, e cada aba dela vira um dataset. Os demais arquivos
        vêm com o motivo de serem ignorados: gêmeo de outro formato da mesma
        base (``"gemeo"``), documento, imagem ou página (``"nao_tabular"``) e
        publicação anterior, como as séries de meses passados e os anexos
        antigos (``"superado"``). Sidecars ``*.manifest.json`` e restos
        ``*.tmp`` não entram no inventário.

        Uma planilha pode alimentar mais de um dataset (uma aba por tabela),
        então ela aparece uma vez por dataset que ``convert`` escreveria.

        Args:
            input_dir: Raiz dos arquivos brutos do RTN (a mesma de ``convert``).

        Returns:
            list[Planned]: Um item por dataset de cada arquivo, ou um item com
            o motivo de ignorá-lo.
        """
        # Import local: o core publicado antes do contrato não tem ``Planned``.
        from quantilica.core.lake import Planned

        input_dir = Path(input_dir)
        if not input_dir.is_dir():
            return []

        planned: list[Planned] = []
        workbooks = latest_workbook(input_dir)
        chosen = workbooks[-1] if workbooks else None

        if chosen is not None:
            try:
                workbook = open_workbook(chosen)
            except Exception:  # o inventário não pode falhar por planilha ilegível
                workbook = None
            if workbook is None:
                # O conversor também não grava nada: fica sem destino para a
                # auditoria apontar a lacuna em vez de supor um Parquet.
                planned.append(Planned(chosen))
            else:
                try:
                    for sheet in workbook_sheets(workbook):
                        planned.append(
                            Planned(chosen, dataset=sheet_to_dataset_id(sheet))
                        )
                finally:
                    workbook.close()

        for path in sorted(input_dir.rglob("*")):
            if not path.is_file() or path == chosen or _is_sidecar(path):
                continue
            if _is_non_tabular(path):
                planned.append(Planned(path, skip_reason="nao_tabular"))
            elif chosen is not None and _is_twin(path, chosen):
                planned.append(Planned(path, skip_reason="gemeo"))
            elif chosen is not None:
                planned.append(Planned(path, skip_reason="superado"))
            else:
                planned.append(Planned(path))
        return planned


converter = LakeConverter()
