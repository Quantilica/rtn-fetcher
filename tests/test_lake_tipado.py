"""Tests for the typed Parquet of the RTN lake (column contracts)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from importlib import resources
from pathlib import Path

import openpyxl
import pytest

pytest.importorskip("quantilica.analytics.lake")

import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
from quantilica.analytics.lake import check_dataset  # noqa: E402
from quantilica.analytics.lake_nomes import (  # noqa: E402
    nome_conforma,
    tipo_logico_de_arrow,
    tipos_logicos_esperados,
)
from quantilica.analytics.schema import DataContract  # noqa: E402

from rtn_fetcher.constants import SHEET_CONFIGS  # noqa: E402
from rtn_fetcher.lake import (  # noqa: E402
    SOURCE_ID,
    contrato,
    converter,
    sheet_to_dataset_id,
)

ALL_DATASETS = [sheet_to_dataset_id(sheet) for sheet in SHEET_CONFIGS]
ANNUAL_RATIO = {
    sheet_to_dataset_id(s)
    for s, cfg in SHEET_CONFIGS.items()
    if cfg["period"] == "yearly" and s.endswith("-A")
}


def _workbook(path: Path) -> Path:
    """A synthetic series with one sheet of each shape (monthly, yearly, quarterly)."""
    wb = openpyxl.Workbook()
    monthly = wb.active
    monthly.title = "1.2-B"
    monthly.append(["Voltar"])
    monthly.append(["Tabela 1.2-B Resultado Primário - Mensal"])
    monthly.append(["R$ Milhões - Valores de Mai/2026 - IPCA - Acumulado em 12 meses"])
    monthly.append([])
    monthly.append(
        ["Discriminação", date(2020, 1, 1), date(2020, 2, 1), date(2020, 3, 1)]
    )
    monthly.append(["1. RECEITA TOTAL", 900000.123456, 910000.0, "n.a."])
    monthly.append(["1.1 Receita Administrada", -500000.5, 505000.0, 510000.0])

    yearly = wb.create_sheet("2.1")
    yearly.append(["Voltar"])
    yearly.append(["Tabela 2.1 Resultado Primário - Anual"])
    yearly.append(["R$ Milhões"])
    yearly.append([])
    yearly.append(["Discriminação", 2019, 2020, 2021])
    yearly.append(["1. RECEITA TOTAL", 1500000.5, 1600000.0, 1700000.0])
    yearly.append(["1.1 Receita Administrada", 800000.0, "-", 900000.0])

    ratio = wb.create_sheet("2.1-A")
    ratio.append(["Voltar"])
    ratio.append(["Tabela 2.1-A Resultado Primário - Anual - % do PIB"])
    ratio.append(["% do PIB"])
    ratio.append([])
    ratio.append(["Discriminação", 2019, 2020, 2021])
    ratio.append(["1. RECEITA TOTAL", 0.1812345678901234, 0.19, -0.0123])
    ratio.append(["1.1 Receita Administrada", 0.1, 0.11, 0.12])

    quarterly = wb.create_sheet("4.1")
    quarterly.append(["Voltar"])
    quarterly.append(["Tabela 4.1 Demonstrativo - Trimestral"])
    quarterly.append(["R$ Milhões"])
    quarterly.append([])
    quarterly.append(["Código", "Discriminação", "2020-I", "2020-II", "2020-III"])
    quarterly.append(["1", "RECEITA", 100.0, 200.0, 300.0])
    quarterly.append(["1.1", "Impostos", 10.0, 20.0, 30.0])
    wb.save(path)
    return path


CASES = {
    "tabela-1-2-b": {
        "schema": {
            "ano": "int32",
            "mes": "int32",
            "codigo_conta": "string",
            "valor": "decimal128(18, 0)",
        },
        "rows": 6,
    },
    "tabela-2-1": {
        "schema": {
            "ano": "int32",
            "codigo_conta": "string",
            "valor": "decimal128(18, 0)",
        },
        "rows": 6,
    },
    "tabela-2-1-a": {
        "schema": {"ano": "int32", "codigo_conta": "string", "valor": "double"},
        "rows": 6,
    },
    "tabela-4-1": {
        "schema": {
            "ano": "int32",
            "trimestre": "int32",
            "codigo_conta": "string",
            "valor": "decimal128(18, 0)",
        },
        "rows": 6,
    },
}


@pytest.fixture
def lake(tmp_path: Path) -> Path:
    raw, out = tmp_path / "raw", tmp_path / "lake"
    raw.mkdir()
    _workbook(raw / "serie_historica_202610@20261021.xlsx")
    result = converter.convert(raw, out, datasets=list(CASES))
    assert (result.converted, result.skipped, result.errors) == (len(CASES), 0, [])
    return out


def _parquet(lake: Path, dataset_id: str) -> Path:
    [parquet] = (lake / SOURCE_ID / dataset_id).rglob("*.parquet")
    return parquet


# --- contracts packaged with the fetcher ----------------------------------------------


def test_the_converter_has_24_datasets() -> None:
    assert len(ALL_DATASETS) == 24
    assert converter.datasets() == ALL_DATASETS


@pytest.mark.parametrize("dataset_id", ALL_DATASETS)
def test_contract_is_packaged_and_found_by_importlib_resources(
    dataset_id: str,
) -> None:
    resource = (
        resources.files("rtn_fetcher") / "contratos" / f"{dataset_id}.columns.toml"
    )
    assert resource.is_file()

    contract = contrato(dataset_id)

    assert isinstance(contract, DataContract)
    assert contract.dataset_id == dataset_id
    assert contract.version == 2
    assert contract.conformado
    assert contract.colunas_extras == "erro"
    assert contrato(dataset_id) is contract  # cached


def test_every_packaged_contract_belongs_to_a_dataset() -> None:
    folder = resources.files("rtn_fetcher") / "contratos"
    names = {
        item.name.removesuffix(".columns.toml")
        for item in folder.iterdir()
        if item.name.endswith(".columns.toml")
    }
    assert names == set(ALL_DATASETS)


def test_missing_contract_is_an_error() -> None:
    with pytest.raises(FileNotFoundError, match="nao-existe"):
        contrato("nao-existe")


@pytest.mark.parametrize("sheet", list(SHEET_CONFIGS))
def test_contract_columns_follow_the_sheet_period(sheet: str) -> None:
    dataset_id = sheet_to_dataset_id(sheet)
    contract = contrato(dataset_id)
    period = SHEET_CONFIGS[sheet]["period"]

    names = [f.name for f in contract.fields]
    expected = {
        "monthly": ["ano", "mes", "codigo_conta", "valor"],
        "yearly": ["ano", "codigo_conta", "valor"],
        "quarterly": ["ano", "trimestre", "codigo_conta", "valor"],
    }[period]
    assert names == expected
    assert contract.fields[-1].unidade  # unidade declarada em todo dataset
    # Fração do PIB: ponto flutuante; as demais tabelas, reais inteiros exatos.
    kind = "float64" if dataset_id in ANNUAL_RATIO else "decimal(18,0)"
    assert contract.to_toml().count(f'tipo = "{kind}"') == 1


@pytest.mark.parametrize("dataset_id", ALL_DATASETS)
def test_contract_definition_names_and_descriptions(dataset_id: str) -> None:
    contract = contrato(dataset_id)

    contract.check_definition()
    for f in contract.fields:
        assert f.description, f"{dataset_id}.{f.name} sem descricao"
        assert f.nome_na_fonte, f"{dataset_id}.{f.name} sem nome_na_fonte"
        assert nome_conforma(f.name), f"{dataset_id}.{f.name} fora do padrão"
        assert f.description.rstrip().endswith("."), f"{dataset_id}.{f.name}"
        # Só o valor pode faltar (célula vazia); período e conta são obrigatórios.
        assert f.required == (f.name != "valor"), f"{dataset_id}.{f.name}"


@pytest.mark.parametrize("dataset_id", ALL_DATASETS)
def test_contract_survives_a_toml_round_trip(dataset_id: str) -> None:
    contract = contrato(dataset_id)

    again = DataContract.from_toml(contract.to_toml())

    assert again.sha256() == contract.sha256()
    assert [f.name for f in again.fields] == [f.name for f in contract.fields]


# --- conversion -----------------------------------------------------------------------


@pytest.mark.parametrize("dataset_id", list(CASES))
def test_dataset_is_converted_with_names_and_types_of_the_contract(
    dataset_id: str, lake: Path
) -> None:
    parquet = _parquet(lake, dataset_id)
    schema = pq.read_schema(parquet)

    assert {f.name: str(f.type) for f in schema} == CASES[dataset_id]["schema"]
    assert schema.names == [f.name for f in contrato(dataset_id).fields]
    for f in schema:
        assert not pa.types.is_large_string(f.type), f.name
        assert not pa.types.is_null(f.type), f.name
        expected = tipos_logicos_esperados(f.name)
        if expected is not None:
            assert tipo_logico_de_arrow(str(f.type)) in expected, f.name
    assert pq.read_table(parquet).num_rows == CASES[dataset_id]["rows"]
    assert check_dataset(lake / SOURCE_ID / dataset_id) == []


@pytest.mark.parametrize("dataset_id", list(CASES))
def test_footer_records_schema_contract_and_converter(
    dataset_id: str, lake: Path
) -> None:
    meta = {
        k.decode(): v.decode()
        for k, v in (pq.read_schema(_parquet(lake, dataset_id)).metadata or {}).items()
    }

    assert meta["quantilica.schema_version"] == "2"
    assert meta["quantilica.contract.version"] == "2"
    assert meta["quantilica.contract.id"] == dataset_id
    assert meta["quantilica.source_id"] == SOURCE_ID
    assert meta["quantilica.contract.sha256"] == contrato(dataset_id).sha256()
    assert "rtn-fetcher" in meta["quantilica.converter"]
    assert "quantilica.cast_nulls" not in meta or not json.loads(
        meta["quantilica.cast_nulls"]
    )
    descriptor = json.loads(
        (lake / SOURCE_ID / dataset_id / "_dataset.json").read_text()
    )
    assert descriptor["schema_version"] == 2
    assert descriptor["contract_version"] == 2


def test_monthly_values_are_exact_reais(lake: Path) -> None:
    rows = pq.read_table(_parquet(lake, "tabela-1-2-b")).to_pylist()
    by_key = {(r["ano"], r["mes"], r["codigo_conta"]): r["valor"] for r in rows}

    # R$ milhões x 1.000.000, arredondado ao real, sem passar por ponto flutuante.
    assert by_key[(2020, 1, "1")] == Decimal("900000123456")
    assert by_key[(2020, 1, "1.1")] == Decimal("-500000500000")
    assert by_key[(2020, 2, "1")] == Decimal("910000000000")
    assert by_key[(2020, 3, "1")] is None  # "n.a." na planilha
    assert all(isinstance(r["ano"], int) and 1 <= r["mes"] <= 12 for r in rows)


def test_yearly_dash_is_null(lake: Path) -> None:
    rows = pq.read_table(_parquet(lake, "tabela-2-1")).to_pylist()
    by_key = {(r["ano"], r["codigo_conta"]): r["valor"] for r in rows}

    assert by_key[(2019, "1")] == Decimal("1500000500000")
    assert by_key[(2020, "1.1")] is None  # "-" na planilha


def test_gdp_ratio_stays_a_float_as_the_sheet_publishes(lake: Path) -> None:
    rows = pq.read_table(_parquet(lake, "tabela-2-1-a")).to_pylist()
    by_key = {(r["ano"], r["codigo_conta"]): r["valor"] for r in rows}

    assert by_key[(2019, "1")] == 0.1812345678901234
    assert by_key[(2021, "1")] == -0.0123


def test_quarterly_values(lake: Path) -> None:
    rows = pq.read_table(_parquet(lake, "tabela-4-1")).to_pylist()
    by_key = {(r["ano"], r["trimestre"], r["codigo_conta"]): r["valor"] for r in rows}

    assert by_key[(2020, 1, "1")] == Decimal("100000000")
    assert by_key[(2020, 3, "1.1")] == Decimal("30000000")


# --- rigidity -------------------------------------------------------------------------


def test_a_value_that_is_not_a_number_fails_the_sheet(tmp_path: Path) -> None:
    raw, out = tmp_path / "raw", tmp_path / "lake"
    raw.mkdir()
    path = _workbook(raw / "serie_historica_202610@20261021.xlsx")
    wb = openpyxl.load_workbook(path)
    wb["2.1-A"]["C7"] = "texto"
    wb.save(path)

    result = converter.convert(raw, out, datasets=["tabela-2-1-a"])

    assert result.converted == 0
    assert len(result.errors) == 1
    assert "2.1-A" in result.errors[0]
    assert not list((out / SOURCE_ID).rglob("*.parquet"))


# --- reconversion ---------------------------------------------------------------------


def test_second_run_skips_and_edited_contract_reconverts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, out = tmp_path / "raw", tmp_path / "lake"
    raw.mkdir()
    _workbook(raw / "serie_historica_202610@20261021.xlsx")
    assert converter.convert(raw, out, datasets=["tabela-2-1"]).converted == 1

    again = converter.convert(raw, out, datasets=["tabela-2-1"])
    assert (again.converted, again.skipped) == (0, 1)

    edited = DataContract.from_toml(
        contrato("tabela-2-1")
        .to_toml()
        .replace("contract_version = 2", "contract_version = 3")
    )
    monkeypatch.setattr("rtn_fetcher.lake.contrato", lambda _id: edited)
    redone = converter.convert(raw, out, datasets=["tabela-2-1"])
    assert (redone.converted, redone.skipped, redone.errors) == (1, 0, [])
