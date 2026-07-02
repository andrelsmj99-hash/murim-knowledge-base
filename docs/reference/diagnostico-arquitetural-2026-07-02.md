# Diagnóstico Arquitetural — Murim Knowledge Base (Análise 1 de 2)

> Data: 2026-07-02. Análise estática do repositório + verificação do CI real no GitHub Actions.
> Escopo: visão macro. O mergulho técnico profundo será feito na Análise 2, guiada pela Seção 4.

---

## Seção 1 — Mapa do Território

### Estrutura real

```
app/
├── core/              # "Domínio": entities (dataclasses), interfaces, 10 use cases, unit_of_work.py
├── repositories/      # 5 repositórios SQLAlchemy (character_repository.py = 494 linhas, o maior)
├── models/            # 8 modelos ORM + 2 association tables + EmbeddingVector TypeDecorator + engine
├── api/               # 7 routers (characters, novels, organizations, locations, search, graph, scrape)
│   ├── schemas/       # TODOS os ~30 schemas Pydantic em um único __init__.py de 445 linhas
│   └── dependencies/  # get_uow + encoder lazy (sentence-transformers) em __init__.py
├── processing/        # 10 módulos NLP: patterns (656 linhas), ner, detectores, alias, coref, spacy_training, schema_version
├── nlp/               # apenas archetype_classifier.py (469 linhas) — separação de processing/ é arbitrária
├── scrapers/          # BaseScraper + 5 scrapers (generic, novelbin, novelfire, novelupdates, wuxiaworld)
├── dashboard/         # Streamlit: main + api_client + 5 páginas (overview, characters, graph, search, novels)
└── utils/             # config (pydantic-settings) + logging
scripts/               # 6 scripts operacionais: batch_ingest, batch_embed, batch_classify,
                       #   production_extract, backfill_entities, migrate_sqlite_to_postgres
tests/                 # 16 arquivos, 189 funções de teste + conftest (fixtures SQLite in-memory, Streamlit E2E)
alembic/               # 5 migrations (inicial + archetype + fix vector + HNSW + novel_id)
config/                # novels_to_ingest.yaml — 5 novels, 1.675 capítulos declarados
```

### Pontos de entrada

1. **API**: `uvicorn app.main:app` — factory `create_app()` com lifespan, CORS, `/health`, `/api/v1/*`.
2. **Dashboard**: `streamlit run app/dashboard/main.py` — consome a API **in-process** via `TestClient(create_app())` (`app/dashboard/api_client.py:40`), ou via HTTP se `API_BASE_URL` setado.
3. **Scripts**: `scripts/batch_ingest.py` é o pipeline de produção real (YAML → scraper → NLP → DB); `batch_embed`/`batch_classify` fazem backfill; `migrate_sqlite_to_postgres` fez a migração da sessão 35.
4. **API de scraping**: `POST /api/v1/scrape` — executa o scrape sincronamente dentro do request HTTP (sem fila, sem background task — um novel de 500 capítulos com delay de 1–3s por request bloqueia o worker por ~20 minutos).

### Fluxo de dados

`BaseScraper.iter_chapters()` (retry/tenacity + rate-limit + resume via JSON em `data/progress/`) → `IngestChapterUseCase` (novel/chapter idempotente) → `ExtractEntitiesUseCase` (spaCy PERSON + regex + detectores por padrões; puro, não toca DB) → `IngestEntitiesUseCase` (dedup rapidfuzz → upsert → links por co-ocorrência → aliases → `uow.commit()`) → PostgreSQL/pgvector → API REST → dashboard/consumidores.

### Documentação vs. realidade — contradições verificadas

| Afirmação | Realidade no repositório |
|---|---|
| "13 novels, ~6.800 capítulos, ~7.000 personagens" (briefing) | `config/novels_to_ingest.yaml` lista **5 novels / 1.675 capítulos**; PROJECT_STATUS sessão 35 registra **5 novels / 1.680 capítulos / 5.401 personagens**. Nada no repo evidencia 13 novels. |
| "CI verde", "169/169 passando, ruff clean" | O run do CI no HEAD de `main` (`9675f71`, o commit da "ativação de produção") **falhou**: job `lint` quebrou em `ruff format --check` e os jobs `test`/`e2e` foram **pulados**. Verificado via GitHub Actions (run 27506963882). |
| PROJECT_STATUS: "CI test com Postgres service container" | `.github/workflows/ci.yml:66` usa `DATABASE_URL: sqlite:///test.db`. **Não há serviço Postgres no CI.** O caminho pgvector/HNSW nunca é exercitado em CI. |
| "12 smoke tests PostgreSQL, 12/12, 0 skips" | `tests/test_postgres_smoke.py` não tem guard de skip. No CI (SQLite) esses testes rodariam contra SQLite e falhariam (`information_schema`, `pg_indexes`, asserts de contagem ≥ 5.000 personagens). Passaram apenas na máquina local com o banco de produção populado. O `test` job do CI nunca chegou a rodá-los. |
| "mypy strict" (briefing) | `pyproject.toml`: `disallow_untyped_defs = false`, `ignore_missing_imports = true` global, e um override que **desabilita 8 categorias de erro para todo `app.repositories.*`**. Além disso o job `typecheck` instala só `mypy pydantic sqlalchemy types-requests` — o resto do app é checado com stubs ausentes. |
| README: "Documentação detalhada do universo Murim disponível em docs/" | `docs/reference/`, `docs/worldbuilding/`, `docs/source_material/` contêm **apenas `.gitkeep`**. |
| "Busca semântica 46ms" | Medição local única via curl, não reproduzível (sem benchmark versionado, sem dataset no repo). |

O PROJECT_STATUS.md (1.615 linhas) é detalhado e honesto em vários pontos (documenta até a divergência de 62 registros na migração), mas as afirmações de "CI verde" e cobertura não sobrevivem à verificação externa.

---

## Seção 2 — Avaliação da Arquitetura Declarada

**Veredito: é uma arquitetura em camadas com Repository Pattern razoavelmente disciplinado na borda HTTP, mas NÃO é Clean Architecture — a regra de dependência é violada no próprio núcleo.**

### Violações de direção de dependência (core → infraestrutura)

1. **`app/core/unit_of_work.py:21-28`** — o "domínio" importa `SessionLocal` de `app.models` e os **5 repositórios concretos** de `app.repositories`. O UoW concreto vive na camada de domínio e conhece SQLAlchemy (`Session`, `sessionmaker`). Em Clean Architecture o core definiria uma interface `IUnitOfWork` e a implementação viveria fora. Consequência prática: qualquer import de `app.core.use_cases` puxa o engine, o ORM e os repositórios — impossível testar um use case sem SQLAlchemy instalado.
2. **`app/core/interfaces/repository.py:16,27`** — a interface genérica `IRepository[T]` recebe `sqlalchemy.orm.Session` no construtor e expõe `commit()`/`rollback()`. O contrato de domínio está acoplado ao detalhe de persistência. As interfaces são, na prática, classes base abstratas do adapter SQLAlchemy, não portas do domínio.
3. **Use cases dependem do UoW concreto**, não de abstração (`semantic_search.py:21`, `ingest_entities.py:26`, etc.). E `IngestEntitiesUseCase._ingest_characters` acessa `self.uow.session.flush()` diretamente (`ingest_entities.py:146`) — o use case manipula a session do ORM.

### O que está bem na separação

- Os **routers não tocam o ORM**: tudo passa por `uow.<repo>` (verificado em `characters.py`, `novels.py`, `search.py`). As correções das sessões 7–12 documentadas no PROJECT_STATUS de fato aconteceram.
- `ExtractEntitiesUseCase` é genuinamente puro (CPU-only, sem DB) — boa decisão de design.
- Entidades de domínio são dataclasses sem dependência de framework.

### Bug arquitetural com perda de dados (o achado mais grave da análise)

`IngestEntitiesUseCase._ingest_characters` (`ingest_entities.py:136-146`): quando o personagem já existe, o código faz

```python
existing.appearance_frequency = (existing.appearance_frequency or 0) + cand.appearance_frequency
existing.titles.append(title_str)
existing.add_alias(a.alias_type, a.value)
self.uow.session.flush()
```

Mas `existing` é a **dataclass de domínio** retornada por `_to_entity()` — um objeto **desconectado do ORM**. Mutá-la e chamar `flush()` não escreve nada no banco. Resultado: para personagens já cadastrados, incrementos de `appearance_frequency`, novos títulos e aliases de capítulos subsequentes são **silenciosamente descartados**. Isso explica dados de produção suspeitos: **0 títulos** e apenas **135 aliases** para 5.401 personagens em 1.680 capítulos (tabela da sessão 35). O mesmo padrão aparece em `_ingest_relationships:230-232` (mutação de entidade em memória sem efeito). É o exemplo canônico do risco de mapear ORM↔entidade sem identity map: o padrão foi implementado pela metade e o gap virou corrupção de métrica.

### Repository Pattern

- Coerente nas interfaces por agregado, mas `CharacterRepository` (494 linhas) é um **repositório gordo**: CRUD + serialização JSON de embedding e archetype + SQL cru de pgvector + fallback de similaridade em Python + navegação M2M. `search_by_embedding` (`character_repository.py:409-483`) monta entidades a partir de rows crus, **pulando `_to_entity`** — os personagens retornados pela busca vetorial vêm sem aliases/orgs/locations/novel_id, uma segunda forma da mesma entidade.
- Padrão perigoso no mesmo método: o SQL pgvector roda num `try/except Exception` que engole a falha e cai para o fallback Python **na mesma session**. No PostgreSQL/psycopg2, uma query que falha deixa a transação abortada; o `self.list()` do fallback vai levantar `InFailedSqlTransaction`. Esse caminho nunca foi testado (CI não tem Postgres).

### Unit of Work

Usado consistentemente como *provedor de repositórios por request* (`get_uow`), mas **subaproveitado como fronteira transacional**: os commits estão espalhados — cada endpoint chama `uow.commit()` manualmente (11 vezes só em `characters.py`), e `IngestEntitiesUseCase.execute` também commita internamente. Não há dono único da transação; um endpoint que esqueça o commit falha silenciosamente (mudanças descartadas no close). O `get_uow` (`dependencies/__init__.py:40`) chama `uow.__exit__(None, None, None)` mesmo quando uma exceção escapou — o rollback explícito do `__exit__` nunca é acionado pela via da API.

---

## Seção 3 — Qualidade Geral do Código

| Dimensão | Nota | Justificativa |
|---|---|---|
| Nomenclatura | **3/5** | Consistente dentro de cada camada (ORM vs. entity vs. schema bem separados nominalmente), mas: use cases misturam convenções (`IngestEntitiesUseCase` vs. `SemanticSearch` vs. `ClassifyAllCharacters`); `app/nlp/` vs. `app/processing/` é uma divisão sem critério (o classificador de arquétipos é processing); módulos inteiros vivem em `__init__.py` (schemas com 445 linhas, dependencies, registry de scrapers). |
| Tipagem / mypy | **2/5** | A configuração não é strict e o marketing diz que é. `disallow_untyped_defs=false`; `ignore_missing_imports=true` global; `app.repositories.*` com `arg-type, assignment, union-attr, call-arg, attr-defined, valid-type, var-annotated, no-any-return` desabilitados — exatamente o pacote com o código mais delicado. Funções sem anotação em pontos quentes (`_to_read(c)` em `characters.py:38`, `set_archetype(self, character_id, archetype)` no repo). `dict[str, Any]` é a moeda corrente dos 5 scrapers. O CI typecheck roda com 4 pacotes instalados, então a checagem efetiva é rasa. Pontos positivos: `warn_unused_ignores`, poucos `# type: ignore` (≈8 no app). |
| Testes | **3/5** | 189 funções de teste com boa variedade real: unit NLP, integração API via TestClient, E2E de scraper com fixtures HTML realistas (mockado, não bate na rede — bom), Playwright para o dashboard. Mas: (a) tudo roda em SQLite — o caminho de produção (pgvector, HNSW, SQL cru, UUID nativo) tem **zero cobertura em CI**; (b) `test_postgres_smoke.py` afirma dados de produção (`COUNT(*) ≥ 5000`) — é um health check de ambiente disfarçado de teste, quebra em qualquer máquina limpa; (c) fixture `dashboard_base_url` é `autouse=True, scope="session"` (`conftest.py:151`) — **todo** `pytest` sobe um servidor Streamlit, mesmo para rodar um teste unitário de regex; (d) faltam property-based (candidato óbvio: `canonicalize_name`, dedup), performance e qualquer teste que pegaria o bug de score do search ou o detached-entity. Número alto, cobertura do risco real baixa. |
| Duplicação | **2/5** | Similaridade de cosseno implementada **3 vezes** (`semantic_search.py:26`, `routes/search.py:35`, `character_repository.py:468`); a heurística de scoring lexical+semântico duplicada entre o router `/search` e o use case `SemanticSearch` (com o mesmo bug nos dois); os 5 scrapers são ~70% copy-paste estrutural (metadata/chapter_list/content com os mesmos loops); `import json` inline 12 vezes; os dois blocos de montagem de `ArchetypeResponse` em `characters.py:284-317` são idênticos. |
| Tratamento de erros | **2/5** | 60 `except Exception` em `app/` + `scripts/`, a maioria fail-soft com `logger.debug`/`warning` e continue. Filosofia defensível para scraping; perigosa no caminho de dados: embedding corrompido → score inventado `1.0` (`search.py:71-79`); pgvector falhou → fallback silencioso O(n) (e transação abortada no PG); archetype não parseia → `None` sem sinal. Não existe nenhuma métrica/contador de degradação — o sistema não sabe dizer quantas vezes caiu em fallback. |
| Docstrings | **4/5** | Acima da média: praticamente todo módulo tem header explicando intenção e trade-offs (ex.: `ner.py`, `base.py` dos scrapers), use cases documentam contrato. Args/Returns em estilo Google nos módulos novos. Falta docstring em helpers de rota e nos métodos menores dos repositórios. |

### Qualidade dos dados produzidos (dimensão que a documentação não avalia)

- **Arquétipos "100% classificados"** é métrica de vaidade: `ArchetypeClassifier.classify` usa `max()` sobre scores sem threshold mínimo (`archetype_classifier.py:410-424`) — sempre retorna algo. Resultado em produção: **59,6% "protagonist"** e **64% "sword"** (tabela da sessão 35). Como o corpus de cada personagem são os capítulos onde aparece (texto compartilhado por todos os personagens do capítulo), a classificação é quase indistinguível de ruído.
- **Grafo de conhecimento**: 25.445 links personagem↔organização e 13.343 personagem↔local vs. **15 relacionamentos** personagem↔personagem em 1.680 capítulos. Os links vêm de `_link_char_org_cooccurrence` (`ingest_entities.py:236`), que liga **todo personagem a toda organização do capítulo** (produto cartesiano). O grafo é essencialmente co-ocorrência bruta, e o extrator de relacionamentos praticamente não produz sinal.
- **Scoring de busca incoerente**: hit lexical sem embedding recebe score `2.0`, cosseno vive em [-1,1] — um match de substring sempre derrota o melhor resultado semântico (`routes/search.py:81`, `semantic_search.py:124`). E `novel_id` em `SemanticSearch.search_characters` é aceito, **ignorado no filtro** e só ecoado na resposta — `/search/cross-novel` é literalmente o mesmo código de `/search/semantic` (`semantic_search.py:267-283`): a feature "cross-novel" é cosmética.

---

## Seção 4 — Diagnóstico Inicial

### Verdadeiro estado do projeto: **3/5**

É um sistema real e funcional de ponta a ponta — scraping, NLP, persistência, API, dashboard, migração para Postgres executada — com disciplina de engenharia incomum para projeto solo (CI multi-job, Alembic, Docker, pre-commit, 189 testes, changelog de 35 sessões). Mas a nota não passa de 3 porque: (1) o estado declarado é inflado ou falso em pontos verificáveis (CI vermelho no HEAD, 5 novels e não 13, mypy não-strict, docs/ vazio); (2) há um bug de perda de dados no coração do pipeline de ingestão; (3) as métricas de NLP que sustentam o valor do produto (arquétipos, grafo, busca) não resistem a escrutínio; (4) o caminho de produção (Postgres/pgvector) não tem nenhuma verificação automatizada.

### Três forças

1. **Engenharia de resiliência deliberada** — `EmbeddingVector` TypeDecorator que troca pgvector/Text por dialeto (`models/character.py:32`), encoder lazy thread-safe com fail-soft (`dependencies/__init__.py:48`), spaCy com fallback regex (`ner.py:61`), scraper com tenacity + rate-limit randomizado + resume por JSON (`scrapers/base.py`). O sistema degrada em vez de cair.
2. **Higiene de processo** — pipeline CI com lint/typecheck/test/e2e separados, pre-commit, Alembic com 5 migrations que corrigiram bugs reais de `USING ::vector` e SAVEPOINT, PROJECT_STATUS que registra bugs conhecidos e correções com número de sessão. A rastreabilidade é excelente.
3. **Testes de integração com fixtures realistas** — `test_novelfire_e2e.py` testa o pipeline completo com HTML real da estrutura do site (mockado, determinístico, sem rede), e o conftest provê UoW SQLite in-memory limpo por teste. A fundação para uma suíte forte existe.

### Três fraquezas

1. **Clean Architecture só na etiqueta** — `app/core/unit_of_work.py` importa models e repositórios concretos; `IRepository` recebe `Session` do SQLAlchemy; use cases dependem do UoW concreto e tocam `uow.session`. As camadas existem como pastas, não como regra de dependência.
2. **Integridade dos dados de produção comprometida silenciosamente** — o detached-entity bug em `_ingest_characters` descarta frequência/títulos/aliases de personagens recorrentes (corrobora: 0 títulos e 135 aliases no banco); o produto cartesiano de co-ocorrência infla o grafo com dezenas de milhares de arestas sem semântica; o classificador de arquétipos rotula 60% do elenco como protagonista.
3. **A verdade declarada diverge da verificável** — CI vermelho no commit que anuncia "CI verde, 169/169"; smoke tests que só passam na máquina do autor; typecheck de fachada; números de escala (13 novels) sem lastro no repositório. Para um "documento vivo que reflete o estado real do workspace", o desvio é o problema mais corrosivo, porque invalida a confiança no restante.

### Cinco áreas para investigação profunda (input do Prompt 2)

1. **Pipeline de ingestão NLP e integridade de escrita** — auditar `IngestEntitiesUseCase` linha a linha: o detached-entity bug (quantificar o dano no banco atual: `appearance_frequency` subestimado, títulos zerados), a semântica do dedup rapidfuzz intra-capítulo vs. cross-novel, o produto cartesiano de co-ocorrência, e o matching de aliases por `char_index`. É onde mora a correção de dados mais urgente e qualquer re-ingestão futura depende disso.
2. **Caminho pgvector de ponta a ponta** — o SQL cru de `search_by_embedding` com transação abortada + fallback na mesma session; a dupla coluna `embedding`/`embedding_vec` (JSON text sendo gravado na coluna vector via bind param); a escala de scores lexical (2.0) vs. cosseno; `novel_id` ignorado no filtro; e como testar HNSW em CI (service container + fixture de dados). É o diferencial técnico declarado do projeto e hoje é o subsistema menos verificado.
3. **Fronteiras arquiteturais e modelo transacional** — extrair `IUnitOfWork` para o core e mover a implementação; remover `Session` de `IRepository`; definir dono único do commit (use case, não router); corrigir `get_uow` para rollback em exceção. Decidir: comprometer-se com Clean Architecture de verdade ou simplificar honestamente para "layered + repository" e reduzir a cerimônia (6 interfaces que têm exatamente 1 implementação cada).
4. **Estratégia de testes e CI honesto** — separar smoke tests de ambiente da suíte de unidade; adicionar Postgres service ao CI (a doc já afirma que existe); matar o autouse do Streamlit; medir cobertura real (não há `pytest-cov` configurado); avaliar property-based para `canonicalize_name`/dedup; consertar o `ruff format` que está quebrando o HEAD. Meta: fazer "CI verde" voltar a significar algo.
5. **Qualidade do sinal NLP: arquétipos e relacionamentos** — construir um gold dataset pequeno (50–100 personagens anotados), medir precisão/recall do `ArchetypeClassifier` e do `relationship_extractor` (15 relacionamentos em 1.680 capítulos sugere recall próximo de zero), introduzir threshold de confiança com classe "unknown", e decidir se o corpus por personagem deve ser janelas de contexto em vez de capítulos inteiros. Sem isso, a knowledge base é um catálogo de nomes com metadados aleatórios.
