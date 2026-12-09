"""Copia os dados do SIGASE de um banco Supabase (origem) para outro (destino).

Uso (na pasta do projeto):
    python scripts/copiar_banco.py --verificar   # só compara tabelas e quantidades, não grava nada
    python scripts/copiar_banco.py               # copia (apaga e regrava os dados do DESTINO)

Endereços (variáveis de ambiente ou .env):
    ORIGEM_DATABASE_URL   banco atual (ou SUPABASE_DATABASE_ANTIGO_URL; padrão: SUPABASE_DATABASE_URL do .env)
    DESTINO_DATABASE_URL  banco novo  (padrão: SUPABASE_DATABASE_URL_BR; com ORIGEM_DATABASE_URL definida,
                          o SUPABASE_DATABASE_URL do .env é o destino)

Cuidados:
- a origem é aberta SOMENTE LEITURA (o Postgres recusa qualquer gravação nela);
- o destino recebe o schema do projeto (supabase/schema.sql) e depois os dados, numa única transação:
  se algo falhar no meio, nada fica pela metade;
- sessões de login, presença em documentos e tentativas de login não são copiadas (são temporárias);
- os gatilhos de auditoria são recriados no fim, com a definição exata da origem, para a cópia não gerar
  registros falsos no Histórico.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = {"user_sessions", "document_presence", "login_attempts", "sigase_schema_version"}


def load_env() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def host_of(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url).hostname or "?"


def tables(conn) -> list[str]:
    rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename").fetchall()
    return [r["tablename"] for r in rows]


def columns(conn, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position",
        (table,),
    ).fetchall()
    return [r["column_name"] for r in rows]


def count(conn, table: str) -> int:
    return conn.execute(f'SELECT COUNT(*) AS n FROM public."{table}"').fetchone()["n"]


def fk_order(conn, names: list[str]) -> list[str]:
    """Ordena as tabelas para que quem é referenciado venha antes (chaves estrangeiras)."""
    deps = {n: set() for n in names}
    for r in conn.execute(
        "SELECT c.conrelid::regclass::text AS child, c.confrelid::regclass::text AS parent FROM pg_constraint c "
        "JOIN pg_namespace n ON n.oid=c.connamespace WHERE c.contype='f' AND n.nspname='public'"
    ).fetchall():
        child, parent = r["child"].replace("public.", ""), r["parent"].replace("public.", "")
        if child in deps and parent in deps and child != parent:
            deps[child].add(parent)
    order, done = [], set()
    while len(order) < len(names):
        ready = sorted(n for n in names if n not in done and deps[n] <= done)
        if not ready:
            raise SystemExit(f"Dependência circular entre tabelas: {sorted(set(names) - done)}")
        order += ready
        done |= set(ready)
    return order


def main() -> None:
    load_env()
    if not os.environ.get("ORIGEM_DATABASE_URL") and os.environ.get("SUPABASE_DATABASE_ANTIGO_URL"):
        os.environ["ORIGEM_DATABASE_URL"] = os.environ["SUPABASE_DATABASE_ANTIGO_URL"]
    if os.environ.get("ORIGEM_DATABASE_URL"):
        # .env já trocado para o banco novo: SUPABASE_DATABASE_URL é o destino e ORIGEM_DATABASE_URL o antigo.
        origem = os.environ["ORIGEM_DATABASE_URL"]
        destino = os.environ.get("DESTINO_DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL_BR") or os.environ.get("SUPABASE_DATABASE_URL", "")
    else:
        origem = os.environ.get("SUPABASE_DATABASE_URL", "")
        destino = os.environ.get("DESTINO_DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL_BR", "")
    if not origem or not destino:
        raise SystemExit("Defina ORIGEM_DATABASE_URL e DESTINO_DATABASE_URL (ou SUPABASE_DATABASE_URL e SUPABASE_DATABASE_URL_BR no .env).")
    if host_of(origem) == host_of(destino) and origem.split("@")[-1] == destino.split("@")[-1]:
        raise SystemExit("Origem e destino são o mesmo banco.")
    only_check = "--verificar" in sys.argv

    import psycopg
    from psycopg.rows import dict_row

    print(f"Origem : {host_of(origem)} (somente leitura)")
    print(f"Destino: {host_of(destino)}")
    src = psycopg.connect(origem, sslmode="require", row_factory=dict_row, prepare_threshold=None, connect_timeout=15, options="-c default_transaction_read_only=on")

    if not only_check:
        # 1) Schema do projeto no destino (o mesmo código que o servidor usa ao iniciar).
        os.environ["SUPABASE_DATABASE_URL"] = destino
        sys.path.insert(0, str(ROOT))
        import server

        server.initialize_db()

    # autocommit: o bloco "with dst.transaction()" abaixo faz BEGIN/COMMIT (ou ROLLBACK) de verdade.
    dst = psycopg.connect(destino, sslmode="require", row_factory=dict_row, prepare_threshold=None, connect_timeout=15, autocommit=True)
    src_tables = [t for t in tables(src) if t not in SKIP]
    dst_tables = set(tables(dst))
    missing = [t for t in src_tables if t not in dst_tables]
    if missing:
        raise SystemExit(f"Tabelas da origem que não existem no destino: {missing}. Nada foi copiado.")
    problems = []
    for t in src_tables:
        extra = [c for c in columns(src, t) if c not in columns(dst, t)]
        if extra:
            problems.append(f"{t}: {extra}")
    if problems:
        raise SystemExit("Colunas da origem que não existem no destino (falta migração no schema.sql): " + "; ".join(problems))

    order = fk_order(dst, src_tables)
    if only_check:
        print(f"\n{'tabela':32} {'origem':>8} {'destino':>8}")
        for t in order:
            print(f"{t:32} {count(src, t):>8} {count(dst, t):>8}")
        return

    # 2) Dados, numa transação só no destino.
    with dst.transaction():
        audited = [r["relname"] for r in dst.execute(
            "SELECT DISTINCT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND NOT t.tgisinternal"
        ).fetchall()]
        for t in audited:
            for trg in dst.execute(
                "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid WHERE c.relname=%s AND NOT t.tgisinternal", (t,)
            ).fetchall():
                dst.execute(f'DROP TRIGGER IF EXISTS "{trg["tgname"]}" ON public."{t}"')
        wipe = sorted(set(src_tables) | ({"user_sessions", "document_presence", "login_attempts"} & dst_tables))
        dst.execute("TRUNCATE " + ", ".join(f'public."{t}"' for t in wipe) + " RESTART IDENTITY CASCADE")
        for t in order:
            cols = [c for c in columns(src, t) if c in columns(dst, t)]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            with src.cursor().copy(f'COPY (SELECT {col_sql} FROM public."{t}") TO STDOUT') as reader, dst.cursor().copy(f'COPY public."{t}" ({col_sql}) FROM STDIN') as writer:
                for chunk in reader:
                    writer.write(chunk)
            # Contadores de id continuam depois do maior id copiado.
            for r in dst.execute(
                "SELECT a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='public' AND c.relname=%s AND a.attidentity IN ('a','d')", (t,)
            ).fetchall():
                col = r["attname"]
                dst.execute(f"SELECT setval(pg_get_serial_sequence('public.\"{t}\"', '{col}'), COALESCE((SELECT MAX(\"{col}\") FROM public.\"{t}\"), 0) + 1, false)")
            print(f"  {t:32} {count(dst, t):>6} linha(s)")
        # 3) Funções e gatilhos com a definição exata da origem (auditoria do Histórico).
        for r in src.execute(
            "SELECT p.proname, pg_get_functiondef(p.oid) AS def FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
            "WHERE n.nspname='public' AND p.prokind='f'"
        ).fetchall():
            dst.execute(r["def"])
            dst.execute(f'REVOKE ALL ON FUNCTION public."{r["proname"]}" FROM PUBLIC, anon, authenticated')
        for r in src.execute(
            "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) AS def FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal"
        ).fetchall():
            dst.execute(f'DROP TRIGGER IF EXISTS "{r["tgname"]}" ON public."{r["relname"]}"')
            dst.execute(r["def"])

    # 4) Conferência.
    print(f"\n{'tabela':32} {'origem':>8} {'destino':>8}")
    ok = True
    for t in order:
        a, b = count(src, t), count(dst, t)
        ok &= a == b
        print(f"{t:32} {a:>8} {b:>8}{'' if a == b else '   <-- DIFERENTE'}")
    trg_src = src.execute("SELECT COUNT(*) AS n FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal").fetchone()["n"]
    trg_dst = dst.execute("SELECT COUNT(*) AS n FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal").fetchone()["n"]
    print(f"\ngatilhos de auditoria: origem {trg_src}, destino {trg_dst}")
    ok &= trg_src == trg_dst
    print("\nRESULTADO:", "cópia conferida, tudo igual." if ok else "ATENÇÃO: há diferenças acima.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
