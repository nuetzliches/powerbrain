# Plan: Powerbrain-Cutover auf Sauerkraut-Multivektor (nutsAI#9)

> **Umsetzungsstand 2026-12-04 — Abweichungen vom ursprünglichen Plan:**
> - Umschaltung über **Qdrant-Aliase** statt Env-Suffix: ein Suffix hätte an ~12 Stellen greifen
>   müssen (u. a. Art.-17-Löschpfade in `sync_service`, `retention_cleanup`, `delete_documents`,
>   Snapshots); eine vergessene Stelle hätte gelöschte Daten in der neuen Sammlung gelassen.
>   Mit Alias bleiben alle Namen stabil; Rückweg = atomarer Alias-Wechsel auf `<name>_dense1`.
> - **Kein OPA-Vorfilter im Qdrant-Filter**: wie bisher `top_k × 5` vor dem OPA-Filter
>   (gleiche Semantik wie mit Reranker). Vorfilter bleibt möglicher Folgeschritt.
> - **Kein wählbares Profil mehr** (Entscheidung Tyron, 2026-12-04): Dense-Pfad, Reranker-Dienst,
>   `rerank_provider` und `local-reranker` sind entfernt; Multivektor ist der einzige Weg.
> - **Migration automatisch beim Ingestion-Start** (Entscheidung Tyron): fehlende Sammlungen werden
>   als Alias auf `<name>_mv1` angelegt, Dense-Sammlungen neu embeddet und umgeschaltet. Während der
>   Migration: Schreiben 503, Suche meldet „wird migriert“. Vorab-Build mit
>   `reindex_multivector.py build` verkürzt das Fenster auf den Delta-Lauf.
> - Der A/B-Vergleich lief einmalig mit einem Hilfsskript (dense / dense+Cross-Encoder /
>   multivector auf dem NovaTech-Testkorpus, 26 Anfragen: Hit@1 0,923 / 1,000 / 0,962,
>   p50 0,26 / 1,29 / 0,16 s); das Skript ist mit dem Dense-Code entfernt. `run_eval.py` misst
>   jetzt die Multivektor-Suche.
> - Drift-Baseline wird bei Dimensionswechsel neu gesetzt (sonst dauerhaft „kein Signal“).

Branch: `powerbrain-cutover` (angelegt, von `master` f94e676)

## Context

nutsAI#9: Powerbrain hängt am alten 1024D-Embedding-Dienst (`nutsai-embeddings`, `/v1/embeddings`) und am
Cross-Encoder (`nutsai-reranker`, `/v1/rerank`) auf int-ai. Beide existieren nur noch „bis zum Qdrant-Multivektor-
Cutover“; als sie am 17.11. und 23.11. weg waren, lief keine Suche mehr. Ziel ist, die Altdienste nicht länger zu
brauchen. Dafür übernimmt Powerbrain den Mechanismus, den NEXUS (Belegio, Wissen-ADR 0003) bereits nutzt:

- `POST /v1/embeddings/multivector`, Profil `sauerkraut-128-v1`, Modell `nutsai-sauerkraut-colbert-115m`:
  128D-Tokenvektoren (Dokument ≤512 Tokens, Query 32 Tokens) plus 10240D-MUVERA, `input_type` query/document.
- BM25 rechnet der Client (fastembed `Qdrant/bm25`, german, k=1.2, b=0.75, avg_len=256).
- Qdrant: BM25 + MUVERA holen je ≥200 Kandidaten, ColBERT-MaxSim bewertet exakt. Kein Reranker-Modell.
- Messwert nutsAI (GermanDPR): Hybrid nDCG@10 0,845 bei p95 0,26 s; alt 1024D + Crossencoder 0,838 bei 5,3 s.

Referenzcode: `nexus-belegio/classifier-svc/app/multivector.py` (Schema, `search`, Antwortprüfung, Batches, BM25).

**Hinweis:** Das Repo ist auf `nomic-embed-text`/768D eingestellt; produktiv laufen `nutsai-embeddings-v3` (1024D)
und `RERANKER_BACKEND=tei` gegen ai.nuetzliche.it. Das Repo-Default bleibt Ollama-tauglich (Community-Edition),
deshalb wird Multivektor ein **wählbares Retrieval-Profil**, nicht ein Ersatz des Dense-Pfads.

## Vorgehen

### 1. Endpunkt-Probe (nur lesend)
Mit dem vorhandenen `EMBEDDING_API_KEY` aus `.env` je eine Query und ein Dokument an
`https://ai.nuetzliche.it/v1/embeddings/multivector` schicken; Shape, `profile`, `revision` prüfen. Scheitert Key/URL
(Nova nutzt `llm.nexus.vodka`), Zugangsdaten über laufende Sitzungen klären (Vorgabe Tyron).

### 2. Neues Modul `shared/multivector.py` (Port aus Belegio, schlank)
- `MultivectorProvider.embed(texts, input_type) -> list[MultiVector]`: Batches ≤32 Texte/131072 Zeichen,
  Retry bei 408/429/5xx mit `Retry-After` (vorhandenes tenacity-Muster aus `mcp-server/server.py` `embed_text`),
  Antwortprüfung (Profil/Revision/Anzahl/Shape/finite).
- `bm25(texts, input_type)` via fastembed `SparseTextEmbedding("Qdrant/bm25")` in `asyncio.to_thread`.
- `collection_config()` exakt wie Belegio: `muvera` (10240, DOT, on_disk), `colbert` (128, DOT, MAX_SIM, `m=0`),
  sparse `bm25` (IDF).
- `search(client, collection, mv, filter, limit, candidates=200)`: Prefetch muvera+bm25 mit Filter → `query_points(
  using="colbert")`.
- Konfiguration über Env: `RETRIEVAL_PROFILE=dense|multivector` (Default `dense`), `MULTIVECTOR_URL`,
  `MULTIVECTOR_MODEL`, `MULTIVECTOR_API_KEY` (Fallback auf `EMBEDDING_*`), `MULTIVECTOR_CANDIDATES=200`.
- Abhängigkeit: `fastembed==<exakt>` in ingestion/mcp-server/worker-requirements (Pinning-Regel, Dependabot deckt die
  Verzeichnisse ab); qdrant-client 1.19.0 kann Multivector/Prefetch bereits.

### 3. Ingestion (`ingestion/ingestion_api.py`)
- Im Batch-Pfad (~1103–1151) und für L0/L1 (~1156–1230, `get_embedding`) bei Profil `multivector` `document`-
  Encoding + BM25 erzeugen; `PointStruct(vector={"muvera":…, "colbert":…, "bm25":SparseVector})`.
- Chunking bleibt (`chunk_text`, 1000 Zeichen ≈ 250 Tokens < 512). L1 (~500 Tokens) wird ggf. am Modell gekappt –
  akzeptiert, im Bericht messen.
- Duplikat-Check (`ingestion/quality.py:208`) und Drift (`worker/jobs/accuracy_metrics.py:158`) auf den Named
  Vector `muvera` umstellen; Drift-Baseline nach Re-Index zurücksetzen.

### 4. Suche (`mcp-server/server.py`)
- `search_knowledge` (~2152) und `get_code_context` (~2522): bei Profil `multivector` Query-Encoding + BM25,
  `shared.multivector.search`. Reranker-Aufruf entfällt; `_apply_heuristic_boosts` (608) addiert auf den MaxSim-
  Score (Boosts relativ skalieren, da MaxSim keine 0–1-Skala ist).
- OPA-Reihenfolge: erlaubte Klassifikationen pro Rolle (vorhandenes `check_opa_policy` mit Cache, 4 Stufen) als
  `MatchAny`-Filter **vor** dem Ranking in den Qdrant-Filter (`_build_qdrant_filter`, 451); die bestehende OPA-
  Nachprüfung bleibt als zweite Sperre. Sonst fressen gesperrte Treffer die Top-k.
- Query-Cache: `shared/embedding_cache.py` für Query-MultiVectors mit eigener, kleiner Größe weiterverwenden.
- Reranker: im Profil `multivector` nicht aufgerufen; Code und `local-reranker`-Profil bleiben für die Dense-
  Community-Variante (kleinste Änderung). Health/Transparency melden `reranker: not_used`.

### 5. Re-Index-Skript `scripts/reindex_multivector.py`
- Scrollt `pb_general|pb_code|pb_rules` (Payload `text` ist bereits pseudonymisiert → kein Re-Ingest, keine PII-
  Umgehung), embeddet neu, schreibt in Schattensammlungen `pb_<typ>_mv1` mit **gleichen Point-IDs und Payload**
  (Verweise `documents_meta.l0_point_id/l1_point_id` bleiben gültig).
- Pausier-/fortsetzbar (Checkpoint per Offset), drosselt bei 429.
- Umschaltung über Env `QDRANT_COLLECTION_SUFFIX=_mv1` + `RETRIEVAL_PROFILE=multivector` (Rückweg: Env zurück,
  Altsammlungen bleiben bis Abnahme).
- Collection-Anlage in `quickstart.sh`, `testdata/seed.py`, `tests/integration/e2e/conftest.py` profilabhängig.

### 6. Vergleich „was für Ergebnisse bekommen wir“
- `evaluation/run_eval.py` um `--profile dense|multivector` erweitern (heute: REST `/points/search` + direkter
  Reranker-Call, 170–206), Testset aus `eval_test_set`.
- Falls `eval_test_set` produktiv leer/dünn: 30–50 echte Anfragen (Zeiterfassung-Stilsuche, Wissenssuche) mit
  erwarteten Dokumenten aus `search_feedback` bzw. von Tyron bestätigt anlegen.
- Bericht: Precision/Recall@k, MRR, p95-Latenz je Profil, plus 10 Anfragen Seite an Seite. Altdienste laufen noch,
  also echter A/B auf denselben Daten.

### 7. Tests, Doku, Issue
- Unit-Tests neu: `shared/tests/test_multivector.py` (Antwortprüfung, Batching, Retry, Collection-Config, Search-
  Prefetch mit Mock-Client), Ingestion/Search-Pfade im Profil `multivector` (vorhandene Mocks in
  `mcp-server/tests/test_rerank.py`, `ingestion/tests/test_layer_generation.py` als Muster). Dense-Tests bleiben grün.
- CI-gleicher Lauf lokal (Docker-Kommando aus CLAUDE.md, Coverage ≥80 %), OPA-Tests.
- Doku: `CLAUDE.md` (Search Pipeline, Env), `.env.example`, `docs/architecture.md`, CHANGELOG; Plan als
  `docs/plans/2026-12-04-multivector-cutover.md`.
- Nach Produktiv-Umschaltung und Abnahme: Kommentar in nutsAI#9 („Powerbrain umgestellt, Altdienste frei nach 7
  Tagen Rückweg“) – **nur nach Tyrons OK**, ebenso PR gegen `development`.

## Offen / Risiken
- Wo die Produktivinstanz (19.423 Punkte) läuft und wer den Re-Index dort startet: über laufende Sitzungen klären.
- Query-Grenze 32 Tokens: lange Anfragen werden im ColBERT-Teil gekappt; BM25-Prefetch nutzt die volle Frage.
- MaxSim-Scores sind unbegrenzt: Alert `RerankerScoreDrift` und Boost-Gewichte passen nicht mehr → im Profil
  `multivector` Alert aus, Boosts relativ.
- Speicher: 10240D-MUVERA on_disk + Token-Matrizen ≈ mehrere GB für ~20k Punkte; Plattenplatz auf dem Powerbrain-Host
  vorher prüfen.

## Verifikation
1. Unit-Tests + Coverage im CI-Docker-Kommando, `opa test`.
2. Lokaler Stack mit `RETRIEVAL_PROFILE=multivector` gegen den echten Endpunkt: `ingest_data` → `search_knowledge`
   (analyst vs. viewer liefert unterschiedliche Treffer, kein gesperrtes Dokument).
3. Re-Index auf Kopie/Snapshot, dann Vergleichsbericht (Schritt 6) Tyron vorlegen, erst danach Produktivumschaltung.
4. Nach Umschaltung: Powerbrain-Log ohne Aufrufe von `/v1/embeddings` und `/v1/rerank`.
