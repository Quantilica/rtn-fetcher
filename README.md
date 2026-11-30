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

## Licença

MIT — veja [LICENSE](LICENSE).
