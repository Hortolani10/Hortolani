"""Painel ao vivo do bot, no navegador: http://localhost:8765

Segurança: por padrão só aceita conexões do PRÓPRIO computador (127.0.0.1) e só mostra
informações — não existe nenhum botão ou rota que compre, venda ou mude configuração.
No VPS, acesse por túnel SSH:  ssh -L 8765:localhost:8765 bot@IP  e abra http://localhost:8765
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlencode, urlparse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("bot")


def _tail(path: Path, n: int) -> list[str]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", errors="replace") as f:
        return [x.rstrip("\n") for x in deque(f, maxlen=n)]


def _get_json(url: str, timeout: float = 4.0) -> dict:
    """Busca o /api/status de outro bot (endereço fixo do config, nunca vindo do navegador)."""
    with urllib.request.urlopen(url, timeout=timeout) as r:  # nosec B310 - só URLs do config.yaml
        return json.loads(r.read().decode("utf-8"))


def resumo_bot(nome: str, d: dict | None, erro: str | None = None) -> dict:
    """Cartão da Central: saldo, lucro/prejuízo (realizado e em aberto) e estatísticas."""
    if not d or d.get("carregando"):
        return {"id": nome, "online": False, "erro": erro or "carregando"}
    dz = d.get("desempenho") or {}
    ini = float(d.get("inicial") or 0) or None
    cart = float(d.get("carteira") or 0)
    lucro = cart - ini if ini else None
    real = float(dz.get("realizado") or 0)
    eh = d.get("equity_hist") or []
    passo = max(1, len(eh) // 120)
    return {"id": nome, "online": True, "nome": d.get("nome"), "modo": d.get("modo"), "real": d.get("real"),
            "tf": (d.get("timeframes") or {}).get("entry"), "aprendiz": bool(d.get("aprendiz")),
            "carteira": cart, "inicial": ini, "lucro": lucro, "lucro_pct": (lucro / ini) if ini else None,
            "realizado": real, "aberto": (lucro - real) if lucro is not None else None,
            "posicoes": len(d.get("posicoes") or []), "ops": dz.get("ops", 0), "acerto": dz.get("acerto"),
            "media_r": dz.get("media_r"), "hoje_pnl": dz.get("hoje_pnl"), "hoje_ops": dz.get("hoje_ops", 0),
            "taxas": dz.get("taxas"), "hoje_taxas": dz.get("hoje_taxas"), "ops_com_taxa": dz.get("ops_com_taxa", 0),
            "pausado": d.get("pausado"), "agora": d.get("agora"), "termometro": d.get("termometro"),
            "equity": [v for _, v in eh[::passo]][-120:], "por_setup": dz.get("por_setup") or {},
            "dias": (d.get("dias") or [])[-400:], "intradia": d.get("intradia") or [],
            **_variacoes(cart, d.get("dias") or []),
            "por_padrao": dz.get("por_padrao") or {}, "por_fase": dz.get("por_fase") or {},
            "ultimas": [{**j, "bot": nome} for j in (d.get("diario") or [])[:10]]}


def sala_bot(nome: str, d: dict | None, erro: str | None = None) -> dict:
    """Resumo enxuto de um bot para a Mesa dos Robôs (todos os bots na mesma sala)."""
    if not d or d.get("carregando"):
        return {"id": nome, "online": False, "erro": erro or "carregando"}
    dz = d.get("desempenho") or {}
    rad = d.get("radar") or {}
    top = sorted(rad.items(), key=lambda x: (bool(x[1].get("sinal_tendencia") or x[1].get("sinal_lateral")), x[1].get("regras_ok", 0)),
                 reverse=True)[:5]
    cart = float(d.get("carteira") or 0)
    return {"id": nome, "online": True, "nome": d.get("nome"), "tf": (d.get("timeframes") or {}).get("entry"),
            "aprendiz": bool(d.get("aprendiz")), "real": d.get("real"), "pausado": d.get("pausado"), "alarme": d.get("alarme"),
            "carteira": cart, "inicial": d.get("inicial"), "cofre": d.get("cofre"), "cofre_moedas": d.get("cofre_moedas") or {},
            "termometro": d.get("termometro"), "precos": {k: v for k, v in (d.get("precos") or {}).items() if k.startswith("BTC/")},
            "var24": {k: v for k, v in (d.get("var24") or {}).items() if k.startswith("BTC/")},
            "posicoes": [{k: p.get(k) for k in ("simbolo", "estrategia", "entrada", "preco", "stop", "resultado_pct", "aberta")}
                         for p in d.get("posicoes") or []],
            "radar": [{"simbolo": s, **{k: r.get(k) for k in ("tendencia", "regras_ok", "regras_total", "falhou", "rsi",
                                                              "sinal_tendencia", "sinal_lateral", "preco")}} for s, r in top],
            "rsi_min": min(({"simbolo": s, "rsi": r.get("rsi")} for s, r in rad.items() if r.get("rsi") is not None),
                           key=lambda x: x["rsi"], default=None),
            "barras": [[r.get("regras_ok", 0), r.get("regras_total", 0), bool(r.get("sinal_tendencia") or r.get("sinal_lateral")),
                        r.get("tendencia")] for r in rad.values()],
            "btc": (rad.get("BTC/USDT") or {}).get("tendencia"), "moedas": len(rad),
            "metodo": d.get("metodo"), "metodo_fala": d.get("metodo_fala"),
            "ops": dz.get("ops", 0), "acerto": dz.get("acerto"), "hoje_ops": dz.get("hoje_ops", 0), "hoje_pnl": dz.get("hoje_pnl"),
            "realizado": dz.get("realizado"), **_variacoes(cart, d.get("dias") or []),
            "equity": [v for _, v in (d.get("equity_hist") or [])][-80:], "log": (d.get("log") or [])[-30:]}


def _variacoes(cart: float, dias: list) -> dict:
    """Lucro de hoje, dos últimos 7 e 30 dias (saldo agora − saldo de abertura daquele dia)."""
    if not dias:
        return {"var_hoje": None, "var_7d": None, "var_30d": None}
    out = {}
    for nome, n in (("var_hoje", 0), ("var_7d", 6), ("var_30d", 29)):
        ref = dias[-1 - n][1] if len(dias) > n else dias[0][1]
        out[nome] = cart - float(ref)
        out[nome + "_pct"] = (cart / float(ref) - 1) if ref else None
    return out


def ranking(bots: list[dict], chave: str) -> list[dict]:
    """Junta as estatísticas de todos os bots por setup (ou padrão) e ordena pela média em R."""
    tot: dict[str, dict] = {}
    for b in bots:
        for k, v in (b.get(chave) or {}).items():
            t = tot.setdefault(k, {"nome": k, "ops": 0, "ganhos": 0, "soma_r": 0.0, "pnl": 0.0, "bots": []})
            t["ops"] += v.get("ops", 0)
            t["ganhos"] += v.get("ganhos", 0)
            t["soma_r"] += v.get("soma_r", 0.0)
            t["pnl"] += v.get("pnl", 0.0)
            t["bots"].append(b.get("tf") or b["id"])
    out = []
    for t in tot.values():
        if t["ops"]:
            out.append({**t, "acerto": t["ganhos"] / t["ops"], "media_r": t["soma_r"] / t["ops"]})
    return sorted(out, key=lambda x: (-x["media_r"], -x["ops"]))


class Painel:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765, nome: str = "principal",
                 outros: dict[str, str] | None = None):
        self.host, self.port = host, port
        self.nome = nome
        self.outros = dict(outros or {})                 # nome -> endereço base (fixos no config)
        self.pasta = Path.cwd()                          # pasta de trabalho deste bot (diário em logs/)
        self.data: dict = {"carregando": True}
        self.charts: dict = {}
        self.lock = threading.Lock()
        self._central: tuple[float, bytes] | None = None
        self._sala: tuple[float, bytes] | None = None

    def update(self, snap: dict, charts: dict | None = None) -> None:
        with self.lock:
            self.data = snap
            if charts is not None:
                self.charts = dict(charts)

    def candles(self, sym: str) -> bytes:
        with self.lock:
            c = self.charts.get(sym)
        trades = []
        for line in _tail(Path("logs/diario.jsonl"), 400):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if j.get("simbolo") == sym:
                trades.append({k: j.get(k) for k in ("aberta", "fechada", "entrada", "saida", "r", "motivo", "origem")})
        return json.dumps({"simbolo": sym, "candles": c, "operacoes": trades}, default=str).encode()

    def diario(self) -> list[dict]:
        """Todas as operações fechadas registradas no diário deste bot."""
        out = []
        p = self.pasta / "logs" / "diario.jsonl"
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                f = j.get("features") or {}
                out.append({"bot": self.nome, "origem": j.get("origem"), "simbolo": j.get("simbolo"),
                            "aberta": j.get("aberta"), "fechada": j.get("fechada"), "entrada": j.get("entrada"),
                            "pnl": j.get("pnl"), "r": j.get("r"), "motivo": j.get("motivo"), "taxas": j.get("taxas"),
                            "setup": f.get("estrategia") or ("cofre" if str(j.get("origem", "")).endswith("-tendencia") else "tendencia"),
                            "tf": f.get("tf"), "termometro": f.get("termometro"), "padroes": f.get("padroes") or []})
        return out

    def historico(self) -> bytes:
        """Diário de todos os bots (este + os da lista fixa), para a tela de histórico."""
        ops = self.diario()

        def busca(item):
            n, url = item
            try:
                with urllib.request.urlopen(url.rstrip("/") + "/api/diario", timeout=8) as r:  # nosec B310
                    return json.loads(r.read().decode("utf-8"))
            except Exception:
                return []

        if self.outros:
            with ThreadPoolExecutor(max_workers=len(self.outros)) as ex:
                for lista in ex.map(busca, self.outros.items()):
                    ops += lista
        ops.sort(key=lambda o: str(o.get("fechada") or ""), reverse=True)
        return json.dumps({"operacoes": ops, "bots": [self.nome] + list(self.outros)}, ensure_ascii=False, default=str).encode()

    def payload(self) -> bytes:
        with self.lock:
            d = dict(self.data)
        d["log"] = _tail(Path("logs/bot.log"), 40)
        diario = []
        for line in _tail(Path("logs/diario.jsonl"), 15):
            try:
                diario.append(json.loads(line))
            except ValueError:
                pass
        d["diario"] = diario[::-1]
        return json.dumps(d, ensure_ascii=False, default=str).encode()

    def proxy(self, nome: str, caminho: str) -> bytes | None:
        """Repassa /api/status ou /api/candles de outro bot (só nomes da lista fixa)."""
        url = self.outros.get(nome)
        if not url:
            return None
        try:
            with urllib.request.urlopen(url.rstrip("/") + caminho, timeout=6) as r:  # nosec B310
                return r.read()
        except Exception as e:
            return json.dumps({"carregando": True, "erro": f"{nome} fora do ar: {type(e).__name__}"}).encode()

    def central(self) -> bytes:
        """Todos os bots numa resposta só (guardada 5 s para não sobrecarregar)."""
        if self._central and time.time() - self._central[0] < 5:
            return self._central[1]
        bots = [resumo_bot(self.nome, json.loads(self.payload()))]

        def busca(item):
            n, url = item
            try:
                return resumo_bot(n, _get_json(url.rstrip("/") + "/api/status"))
            except Exception as e:
                return resumo_bot(n, None, f"fora do ar ({type(e).__name__})")

        if self.outros:
            with ThreadPoolExecutor(max_workers=len(self.outros)) as ex:
                bots += list(ex.map(busca, self.outros.items()))
        on = [b for b in bots if b.get("online")]
        ultimas = sorted((j for b in on for j in b.pop("ultimas", [])), key=lambda j: str(j.get("fechada")), reverse=True)[:20]
        body = json.dumps({"agora": time.time(), "bots": bots, "setups": ranking(on, "por_setup"),
                           "padroes": ranking(on, "por_padrao"), "fases": ranking(on, "por_fase"),
                           "ultimas": ultimas},
                          ensure_ascii=False, default=str).encode()
        self._central = (time.time(), body)
        return body

    def sala(self) -> bytes:
        """Todos os bots para a Mesa dos Robôs, numa resposta só (guardada 5 s)."""
        if self._sala and time.time() - self._sala[0] < 5:
            return self._sala[1]
        bots = [sala_bot(self.nome, json.loads(self.payload()))]

        def busca(item):
            n, url = item
            try:
                return sala_bot(n, _get_json(url.rstrip("/") + "/api/status"))
            except Exception as e:
                return sala_bot(n, None, f"fora do ar ({type(e).__name__})")

        if self.outros:
            with ThreadPoolExecutor(max_workers=len(self.outros)) as ex:
                bots += list(ex.map(busca, self.outros.items()))
        body = json.dumps({"agora": time.time(), "bots": bots}, ensure_ascii=False, default=str).encode()
        self._sala = (time.time(), body)
        return body

    def start(self) -> None:
        painel = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):        # não polui o terminal
                pass

            def _send(self, code, body: bytes, ctype: str):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urlparse(self.path)
                q = parse_qs(u.query)
                bot = (q.get("b") or [""])[0]
                outro = bot and bot != painel.nome
                if outro and bot not in painel.outros:
                    self._send(404, b"bot desconhecido", "text/plain")
                elif u.path in ("/", "/index.html", "/central"):
                    self._send(200, CENTRAL.encode(), "text/html; charset=utf-8")
                elif u.path == "/bot":
                    self._send(200, HTML.encode(), "text/html; charset=utf-8")
                elif u.path == "/historico":
                    self._send(200, HISTORICO.encode(), "text/html; charset=utf-8")
                elif u.path == "/mesa":
                    self._send(200, MESA.encode(), "text/html; charset=utf-8")
                elif u.path == "/api/diario":
                    self._send(200, json.dumps(painel.diario(), ensure_ascii=False, default=str).encode(),
                               "application/json; charset=utf-8")
                elif u.path == "/api/historico":
                    self._send(200, painel.historico(), "application/json; charset=utf-8")
                elif u.path == "/api/sala":
                    self._send(200, painel.sala(), "application/json; charset=utf-8")
                elif u.path == "/api/central":
                    self._send(200, painel.central(), "application/json; charset=utf-8")
                elif u.path == "/api/status":
                    body = painel.proxy(bot, "/api/status") if outro else painel.payload()
                    self._send(200, body, "application/json; charset=utf-8")
                elif u.path == "/api/candles":
                    sym = (q.get("s") or [""])[0]
                    if outro:
                        body = painel.proxy(bot, "/api/candles?" + urlencode({"s": sym}))
                    else:
                        body = painel.candles(sym)
                    self._send(200, body, "application/json; charset=utf-8")
                elif u.path == "/static/lw.js":
                    self._send(200, LW_JS.read_bytes(), "application/javascript")
                elif u.path in TRES_D:                      # Three.js da sala 3D (lista fechada de arquivos)
                    self._send(200, TRES_D[u.path].read_bytes(), "application/javascript; charset=utf-8")
                else:
                    self._send(404, b"nao encontrado", "text/plain")

        try:
            srv = ThreadingHTTPServer((self.host, self.port), H)
        except OSError as e:
            log.warning("painel não iniciou na porta %s: %s", self.port, e)
            return
        threading.Thread(target=srv.serve_forever, daemon=True, name="painel").start()
        log.info("Painel ao vivo: http://localhost:%s (abra no navegador)", self.port)


LW_JS = Path(__file__).with_name("static") / "lightweight-charts.js"   # TradingView Lightweight Charts (Apache 2.0)
TRES_D = {f"/static/3d/{n}": Path(__file__).with_name("static") / "3d" / n      # Three.js r160 (MIT)
          for n in ("three.module.min.js", "RoundedBoxGeometry.js", "CSS2DRenderer.js", "OrbitControls.js")}


def from_config(cfg: dict) -> Painel | None:
    pc = cfg.get("painel") or {}
    if not pc.get("enabled", True):
        return None
    host = os.getenv("PAINEL_HOST", pc.get("host", "127.0.0.1"))
    port = int(pc.get("port", 8765)) + (1 if cfg.get("mode") == "live" else 0)   # paper 8765, testnet/real 8766
    nome = cfg.get("instancia") or "principal"
    return Painel(host, port, nome, pc.get("outros") or {})


HTML = (Path(__file__).with_name("static") / "painel.html").read_text(encoding="utf-8")
CENTRAL = (Path(__file__).with_name("static") / "central.html").read_text(encoding="utf-8")
HISTORICO = (Path(__file__).with_name("static") / "historico.html").read_text(encoding="utf-8")
MESA = (Path(__file__).with_name("static") / "mesa.html").read_text(encoding="utf-8")
