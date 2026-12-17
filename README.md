# rtn-fetcher: Download e análise do Resultado do Tesouro Nacional

![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg?style=flat-square) ![Python](https://img.shields.io/badge/python-3.12+-blue.svg?style=flat-square)

**rtn-fetcher** é uma biblioteca Python para download, extração e transformação de dados do Resultado do Tesouro Nacional (RTN).

## Sobre

O Resultado do Tesouro Nacional (RTN) contém informações fiscais consolidadas do Governo Federal brasileiro, incluindo receitas, despesas e resultado primário. Esta biblioteca facilita o acesso programático a esses dados, fazendo parte do ecossistema Quantilica.

## Instalação

```bash
# Via CLI unificada
quantilica install rtn

# Com suporte a Polars e conversão para o Hive Lake
quantilica install rtn --extra analysis

# Ou como biblioteca no seu projeto (uv)
uv add rtn-fetcher --index https://index.quantilica.com/simple/
uv add 'rtn-fetcher[analysis]' --index https://index.quantilica.com/simple/
```

## Documentação

Para instruções completas de instalação, tutoriais de uso, arquitetura e referência da API, consulte a documentação oficial:

**[https://docs.quantilica.com](https://docs.quantilica.com)**

## Contrato de colunas do lake

O Parquet do lake é **tipado** e tem nomes descritivos em português: `ano`, `mes` (tabelas mensais) ou `trimestre` (tabelas trimestrais), `codigo_conta` e `valor` (antes `year`, `month`, `quarter`, `account` e `value`). Cada dataset tem um contrato de colunas, o arquivo `contratos/<dataset_id>.columns.toml` empacotado com o fetcher e lido por `rtn_fetcher.lake.contrato(dataset_id)`. Ele é a fonte única de nomes, tipos, descrições e unidades; o rodapé do Parquet registra `quantilica.schema_version`, `quantilica.contract.version` e a contagem de valores que viraram nulo por falha de conversão (`quantilica.cast_nulls`).

- `ano`, `mes` e `trimestre` são `int32`; `codigo_conta` é texto (o código, como `1.1.01`; o nome da conta não vai para o lake).
- `valor` é `decimal(18,0)` nas tabelas em reais: a planilha traz R$ milhões, o conversor multiplica por 1.000.000 e arredonda ao real, então o valor é sempre inteiro e a soma de contas é exata. Nas tabelas anuais em % do PIB (`2.1-A` a `2.5-A`) `valor` é `float64`, a fração do PIB como a planilha publica.
- Uma coluna que o contrato não declara **faz a conversão da aba falhar**, com o nome da coluna na mensagem; mudar o contrato (versão ou conteúdo) faz o próximo `convert` reconverter, sem `--force`.
- `rtn_fetcher.build_contract` continua exportado e descreve o quadro de leitura (`year`, `month`, `account`, `value`), mas já não é o contrato do lake.

## Licença

MIT — veja [LICENSE](LICENSE).
