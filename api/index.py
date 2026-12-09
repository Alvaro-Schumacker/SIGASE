"""Entrada da Vercel: o mesmo servidor do SIGASE (server.py) rodando como função Python.

A Vercel encaminha /api/* e /healthz para cá (ver vercel.json). Os arquivos da tela ficam na rede
da Vercel (pasta public/, montada por scripts/build-vercel.mjs) e não passam por esta função.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402

try:
    # Aplica o supabase/schema.sql só quando ele mudou (normalmente é uma consulta rápida).
    server.initialize_db()
except Exception as error:  # o banco fora do ar não pode impedir a função de responder (healthz mostra o erro)
    print(f"[SIGASE] Não foi possível conferir o banco ao iniciar: {error}", flush=True)


class handler(server.SigaseHandler):
    """A Vercel procura uma classe chamada `handler` derivada de BaseHTTPRequestHandler."""
