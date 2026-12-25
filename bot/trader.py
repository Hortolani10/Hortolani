"""Loop do bot ao vivo/paper: mesmas regras do backtest, decisões só em candle fechado."""
from __future__ import annotations

import copy
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import exploracao, ranking, regime
from . import mensagens
from .padroes import NOMES as PAD_NOMES
from .data import attach_btc_trend, prepare

PAUSE_FILE = Path("PAUSAR")      # crie este arquivo para impedir NOVAS compras (posições seguem protegidas)
from .risk import RiskGuard, position_size, utcnow
from .learn import checar_desvio, ler_diario, registrar
from .notify import ping_health
from .shadow import ShadowRange
from .sleeve import TrendSleeve
from .strategy import Position, Signal, entry_features, entry_signal, lateral_signal, manage_position, motivo_stop, trava_preco, gatilho_preco

log = logging.getLogger("bot")


def dias_em_alta(df) -> float:
    """Há quantos dias (seguidos, até o último candle) a tendência do diário está em ALTA."""
    t = df["trend"].astype(str).to_numpy()
    n = 0
    while n < len(t) and t[len(t) - 1 - n] == "ALTA":
        n += 1
    if n == 0:
        return 0.0
    ts = df["close_ts"].to_numpy()
    barra = float(ts[-1] - ts[-2]) if len(ts) > 1 else 0.0
    return round((float(ts[-1] - ts[len(t) - n]) + barra) / 86_400_000, 1)


class Trader:
    def __init__(self, cfg: dict, broker, state: dict, state_path: str = "state.json", tg=None, painel=None):
        self.cfg, self.broker, self.state = cfg, broker, state
        self.tg = tg                                   # Telegram (opcional)
        self.painel = painel                           # painel ao vivo no navegador (opcional)
        self.state_path = Path(state_path)
        self.state.setdefault("positions", {})
        self.state.setdefault("last_bar", {})
        self.guard = RiskGuard(cfg)
        self.guard.load(self.state.get("guard", {}))
        self.positions = {s: Position.from_dict(d) for s, d in self.state["positions"].items()}
        sc = cfg.get("trend_sleeve") or {}
        self.sleeve = TrendSleeve(cfg, broker, state) if sc.get("enabled") else None
        lat_on = bool((cfg.get("lateral") or {}).get("enabled"))
        # se a lateralização opera de verdade, não precisa mais observá-la
        self.shadow = (ShadowRange(state, registrar, cfg.get("mode", "paper"))
                       if cfg.get("observacao", {}).get("lateralizacao", True) and not lat_on else None)

    @property
    def origem(self) -> str:
        """Nome desta instância no diário: 'paper', 'live' ou 'paper-ativo' etc."""
        inst = self.cfg.get("instancia")
        return f"{self.cfg['mode']}-{inst}" if inst else self.cfg["mode"]

    # ---------- persistência ----------
    def save(self) -> None:
        self.state["positions"] = {s: p.to_dict() for s, p in self.positions.items()}
        self.state["guard"] = self.guard.to_dict()
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, default=str))
        tmp.replace(self.state_path)

    def equity(self) -> float:
        """Patrimônio TOTAL (bot + cofre de tendência)."""
        total = self.broker.usdt_free()
        for s, p in self.positions.items():
            try:
                total += p.qty * self.broker.price(s)
            except Exception:
                total += p.qty * p.entry
        if self.sleeve:
            total += self.sleeve.value() - float(self.sleeve.st.get("cash", 0.0))   # caixa do cofre já está no USDT livre
        return total

    def bot_equity(self) -> float:
        """Só a parte do bot: o cofre tem dinheiro próprio e não entra nas travas do bot."""
        return self.equity() - (self.sleeve.value() if self.sleeve else 0.0)

    def bot_free_usdt(self) -> float:
        return self.broker.usdt_free() - (float(self.sleeve.st.get("cash", 0.0)) if self.sleeve else 0.0)

    # ---------- execução ----------
    def _avisar(self, texto: str) -> None:
        """Cartão no Telegram (compra / operação fechada). `telegram.avisos: false` desliga."""
        if self.tg and self.tg.enabled and (self.cfg.get("telegram") or {}).get("avisos", True):
            try:
                self.tg.send(texto, dedupe_s=0, html=True)
            except Exception:
                log.exception("erro enviando aviso ao Telegram")

    def _close(self, sym: str, pos: Position, reason: str) -> None:
        pnl = pos.proceeds - pos.cost
        risk_cash = (pos.cost / pos.entry) * pos.initial_risk if pos.entry else 0
        r_mult = pnl / risk_cash if risk_cash else 0.0
        log.info("FECHOU %s [%s] | motivo: %s | PnL %.2f USDT (%+.2fR)", sym, pos.strategy, reason, pnl, r_mult)
        fee = self.cfg["fees"]["taker"]
        vendido = (pos.cost / pos.entry / (1 + fee)) if pos.entry else 0
        saida = pos.proceeds / (vendido * (1 - fee)) if vendido > 0 and pos.proceeds > 0 else None
        self._avisar(mensagens.fechou(self.cfg, sym, pos.strategy, pos.entry, saida, pnl, r_mult,
                                      ", ".join(pos.reasons) or reason, pos.opened_at, pos.taxas))
        self.guard.register_close(pnl, utcnow())
        del self.positions[sym]
        # diário: memória do bot para aprender com a prática
        registrar({"origem": self.origem, "simbolo": sym, "aberta": pos.opened_at,
                   "fechada": utcnow().isoformat(), "entrada": pos.entry, "saida": pos.features.get("preco_saida"), "pnl": pnl, "r": r_mult,
                   "motivo": ", ".join(pos.reasons), "taxas": round(pos.taxas, 6), "features": pos.features})
        self._check_drift()

    def _check_drift(self) -> None:
        """Alarme de desvio: se a prática estiver muito pior que o histórico, arrisca metade."""
        try:
            hp = Path("logs/historico_r.json")
            hist = json.loads(hp.read_text()) if hp.exists() else []
            d = ler_diario()
            pratica = d[d["origem"] == self.origem]["r"].tolist() if not d.empty else []
        except Exception:
            log.exception("erro lendo o diário")
            return
        res = checar_desvio(pratica, hist)
        self.state["alarme_desvio"] = res
        if res["alarme"]:
            log.warning("ALARME DE DESVIO: %s -> risco reduzido à metade. Revise com 'python -m bot aprender'.",
                        res["motivo"])

    def _cancel_stop(self, sym: str, pos: Position) -> None:
        """Cancela o stop da corretora e contabiliza o que ele já tinha vendido."""
        done, got = self.broker.cancel(sym, pos.stop_order_id)
        pos.stop_order_id = None
        if done > 0:
            log.warning("%s: stop tinha executado parcialmente (%.8f) antes do cancelamento", sym, done)
            pos.qty = max(0.0, pos.qty - done)
            pos.proceeds += got

    def _sell(self, sym: str, pos: Position, qty: float, reason: str) -> None:
        self._cancel_stop(sym, pos)
        qty = min(qty, pos.qty)
        if qty <= 0:
            self._close(sym, pos, reason)
            return
        px, got = self.broker.sell(sym, qty)
        pos.taxas += max(0.0, qty * px - got)
        pos.qty -= qty
        pos.proceeds += got
        pos.reasons.append(reason)
        pos.features["preco_saida"] = px                 # preço da última venda (aparece no gráfico do painel)
        log.info("VENDA %s qty=%.6f @ %.4f (%s)", sym, qty, px, reason)
        if pos.qty * px < self.broker.min_notional(sym):
            if pos.qty > 0:   # sobra pequena demais para ordem: vende junto se possível
                log.info("resto %.8f %s abaixo do mínimo, mantido como poeira", pos.qty, sym)
            self._close(sym, pos, reason)
        else:
            self._protect(sym, pos)

    def _protect(self, sym: str, pos: Position) -> None:
        """Registra o stop. Se o preço já está abaixo dele, vende a mercado."""
        if self.broker.price(sym) <= pos.stop:
            self._sell(sym, pos, pos.qty, motivo_stop(pos, self.cfg, "stop (preço já abaixo do stop)"))
            return
        pos.stop_order_id = self.broker.place_stop(sym, pos.qty, pos.stop)

    def _check_stop(self, sym: str, pos: Position) -> None:
        filled, px, got = self.broker.stop_filled(sym, pos.stop_order_id, pos.stop)
        if not filled:
            # Queda com "gap": o preço passou do limite da ordem stop-limit e ela não executou.
            # Não espera o próximo candle: vende a mercado agora.
            now_px = self.broker.price(sym)
            if now_px <= pos.stop * (1 - 0.006):
                log.warning("%s: preço %.6g abaixo do stop %.6g sem execução (gap) -> venda a mercado",
                            sym, now_px, pos.stop)
                self._sell(sym, pos, pos.qty, "stop (gap)")
                return
            # Trava de lucro na hora (não espera o candle fechar): chegou ao gatilho -> stop sobe para garantir o lucro.
            lock = trava_preco(pos, self.cfg)
            if (lock is not None and now_px >= gatilho_preco(pos, self.cfg)
                    and lock > pos.stop * (1 + 1e-9)):
                pos.stop = lock
                log.info("STOP %s -> %.4f (trava de lucro)", sym, lock)
                self._cancel_stop(sym, pos)
                self._protect(sym, pos)
                return
            # Posição sem stop registrado (falha ao colocar, ou cancelado no app): protege de novo.
            if not self.broker.stop_active(sym, pos.stop_order_id):
                log.warning("%s: posição sem stop ativo na corretora -> registrando de novo", sym)
                pos.stop_order_id = None
                self._protect(sym, pos)
            return
        if got <= 0:      # paper: simula a venda agora, no preço em que a ordem stop executaria
            px, got = self.broker.sell(sym, pos.qty, px)
        pos.taxas += max(0.0, pos.qty * px - got)
        pos.proceeds += got
        pos.qty = 0
        pos.features["preco_saida"] = px
        motivo = motivo_stop(pos, self.cfg)
        pos.reasons.append(motivo)
        log.info("STOP executado %s @ %.4f (%s)", sym, px, motivo)
        self._close(sym, pos, motivo)

    def _on_closed_bar(self, sym: str, df) -> None:
        i = len(df) - 1
        row = df.iloc[i]
        trend = row["trend"]
        if self.shadow:
            try:
                self.shadow.on_bar(sym, df)          # só observa: nunca envia ordem
            except Exception:
                log.exception("erro na observação de %s", sym)

        if sym in self.positions:
            pos = self.positions[sym]
            shadow = copy.deepcopy(pos)            # calcula as ações sem mexer na posição real
            acts = manage_position(shadow, row, trend, self.cfg)
            old_stop = pos.stop
            pos.stop, pos.highest, pos.partial_done = shadow.stop, shadow.highest, shadow.partial_done
            pos.bars = shadow.bars                 # conta os candles (saída por tempo)
            sold = False
            for act in acts:
                if act.kind == "sell" and act.qty > 0:
                    self._sell(sym, pos, act.qty, act.reason)
                    sold = True
                    if sym not in self.positions:
                        return
                elif act.kind == "move_stop":
                    log.info("STOP %s -> %.4f (%s)", sym, act.price, act.reason)
            if not sold and pos.stop != old_stop:
                self._cancel_stop(sym, pos)
                if pos.qty * float(row["close"]) < self.broker.min_notional(sym):
                    self._close(sym, pos, "stop (executado parcialmente)")
                else:
                    self._protect(sym, pos)
            return

        if len(self.positions) >= self.cfg["risk"]["max_open_positions"]:
            return
        if PAUSE_FILE.exists():
            log.info("%s: arquivo PAUSAR presente -> sem novas compras", sym)
            return
        eq = self.bot_equity()
        self.guard.new_bar(utcnow(), eq)
        ok, why = self.guard.can_open(utcnow(), eq)
        if not ok:
            log.info("%s: entrada bloqueada (%s)", sym, why)
            return

        sig = entry_signal(df, i, trend, self.cfg)
        if not self.cfg["strategy"].get("tendencia", True):      # bot só com setups de exploração
            sig = Signal(False, checks={"tendencia": (False, "estratégia de tendência desligada neste bot")})
        strat = "tendencia"
        if not sig.ok and (self.cfg.get("lateral") or {}).get("enabled"):
            lsig = lateral_signal(df, i, self.cfg)
            if lsig.ok:
                sig, strat = lsig, "lateral"
        if not sig.ok and exploracao.ativos(self.cfg):
            esig, nome = exploracao.sinal(df, i, self.cfg)
            if esig.ok:
                sig, strat = esig, nome
        if not sig.ok:
            log.info("%s: sem entrada [tendência %s] falhou: %s", sym, trend, ", ".join(sig.failed))
            return

        px = self.broker.price(sym)
        if px <= sig.stop:
            return
        scale = self.guard.risk_scale(eq)
        if strat == "lateral":
            scale *= float((self.cfg.get("lateral") or {}).get("risk_scale", 1.0))
        if (self.state.get("alarme_desvio") or {}).get("alarme"):
            scale *= 0.5
        scale *= regime.escala(self.cfg, (self.state.get("termometro") or {}).get("nota"))
        qty = self.broker.amount(sym, position_size(eq, px, sig.stop, self.cfg, scale))
        if qty * px < self.broker.min_notional(sym) or qty * px * 1.002 > self.bot_free_usdt():
            log.info("%s: sinal válido mas saldo/tamanho insuficiente", sym)
            return
        filled, avg, cost = self.broker.buy(sym, qty)
        pos = Position(sym, filled, avg, sig.stop, avg - sig.stop, utcnow().isoformat(), highest=avg, cost=cost,
                       taxas=max(0.0, cost - filled * avg),
                       strategy=strat, features={**entry_features(df, i), "risco_escala": scale, "estrategia": strat,
                                                 "termometro": (self.state.get("termometro") or {}).get("nota"),
                                                 "tf": self.cfg["timeframes"]["entry"]})
        self.positions[sym] = pos
        self._protect(sym, pos)
        pads = ", ".join(PAD_NOMES.get(p, p) for p in pos.features.get("padroes", [])) or "nenhum"
        log.info("COMPRA %s [%s] qty=%.6f @ %.4f | stop %.4f (%.2f%%) | risco x%.2f | saída: %s | padrões: %s",
                 sym, strat, filled, avg, sig.stop, (1 - sig.stop / avg) * 100, scale,
                 "volta à média ou 12 velas" if strat == "lateral" else self.cfg["risk"].get("exit_mode", "parcial"), pads)
        r = self.cfg["risk"]
        alvo = (sig.target if strat == "lateral" else
                avg + float(r.get("target_r", 2.0)) * (avg - sig.stop) if r.get("exit_mode") == "alvo" else None)
        self._avisar(mensagens.compra(self.cfg, sym, strat, avg, sig.stop, filled, alvo, pos.features.get("padroes", [])))

    def tick(self) -> None:
        tf_e, tf_t = self.cfg["timeframes"]["entry"], self.cfg["timeframes"]["trend"]
        # 1) PROTEÇÃO PRIMEIRO: confere stops de todas as posições, aconteça o que acontecer depois
        for sym in list(self.positions):
            try:
                self._check_stop(sym, self.positions[sym])
            except Exception:
                log.exception("erro conferindo stop de %s", sym)
            finally:
                self.save()
        # 2) cofre de tendência (decide no fechamento diário; reequilibra uma vez por mês)
        if self.sleeve:
            try:
                self.sleeve.ensure_funded(self.equity())
                daily = {s: self.broker.candles(s, "1d") for s in set(self.sleeve.sc["symbols"]) | {"BTC/USDT"}}
                self.sleeve.on_tick(daily, paused=PAUSE_FILE.exists(), journal=registrar)
                if not PAUSE_FILE.exists():
                    self.sleeve.rebalance(self.equity(), self.bot_free_usdt(), utcnow())
            except Exception:
                log.exception("erro no cofre de tendência")
            finally:
                self.save()
        # 3) filtro de mercado (BTC). Se falhar, não abre nada neste ciclo
        btc = None
        if self.cfg["strategy"].get("btc_filter"):
            try:
                btc = prepare(self.broker.candles("BTC/USDT", tf_e), self.broker.candles("BTC/USDT", tf_t), self.cfg)
                self.state["btc_alta_dias"] = dias_em_alta(btc)
            except Exception:
                log.exception("erro buscando BTC para o filtro de mercado")
                return
        # 4) prepara todos os pares (indicadores + tendência) e mede o termômetro do mercado
        prontos = {}
        for sym in self.cfg["symbols"]:
            try:
                d_raw = self.broker.candles(sym, tf_t)
                df = prepare(self.broker.candles(sym, tf_e), d_raw, self.cfg)
                if btc is not None:
                    df = attach_btc_trend(df, btc)
                prontos[sym] = (df, d_raw)
            except Exception:
                log.exception("erro processando %s", sym)
        try:
            termo = regime.nota_atual({s: d for s, (d, _) in prontos.items()}, btc)
            if termo:
                termo["atualizado"] = utcnow().isoformat()
                self.state["termometro"] = termo
        except Exception:
            log.exception("erro calculando o termômetro do mercado")
        # 5) análise de cada par no candle fechado (com ranking: a moeda de nota maior pega a vaga primeiro)
        fila = list(prontos.items())
        if self.cfg["strategy"].get("ranking"):
            fila.sort(key=lambda kv: -float(ranking.nota(kv[1][0], self.cfg)[-1]) if len(kv[1][0]) else 0.0)
        for sym, (df, d_raw) in fila:
            try:
                self._update_radar(sym, df)
                self._cache_chart(sym, df, d_raw)
                last_ts = int(df["ts"].iloc[-1])
                if last_ts > int(self.state["last_bar"].get(sym, 0)):
                    self._on_closed_bar(sym, df)
                    self.state["last_bar"][sym] = last_ts
            except Exception:
                log.exception("erro processando %s", sym)
            finally:
                self.save()

    def reconcile(self) -> None:
        """Na partida, confere o estado salvo com a corretora (vendas manuais, stop executado
        com o bot desligado, stop cancelado no aplicativo)."""
        for sym, pos in list(self.positions.items()):
            try:
                bal = self.broker.base_balance(sym)
                if bal is not None and self.sleeve:
                    bal -= self.sleeve.qty(sym)          # parte da moeda pertence ao cofre
                if bal is not None and bal < pos.qty * 0.98:
                    filled, px, got = self.broker.stop_filled(sym, pos.stop_order_id, pos.stop)
                    if filled:
                        log.warning("%s: stop executou com o bot desligado", sym)
                        pos.proceeds += got
                        pos.qty = 0
                        pos.reasons.append("stop")
                        self._close(sym, pos, "stop (bot desligado)")
                    else:
                        log.error("%s: saldo na corretora (%.8f) menor que o registrado (%.8f). "
                                  "Venda manual? Posição removida do bot.", sym, bal, pos.qty)
                        self.broker.cancel(sym, pos.stop_order_id)
                        del self.positions[sym]
                    continue
                self._check_stop(sym, pos)
            except Exception:
                log.exception("erro reconciliando %s", sym)
        self.save()

    # ---------- radar: o que o bot está vendo em cada moeda ----------
    def _update_radar(self, sym: str, df) -> None:
        i = len(df) - 1
        row = df.iloc[i]
        sig = entry_signal(df, i, row["trend"], self.cfg)
        checks = {k: bool(v[0]) for k, v in sig.checks.items()}
        lat = None
        if (self.cfg.get("lateral") or {}).get("enabled") or self.shadow:
            lat = bool(lateral_signal(df, i, self.cfg).ok)
        self.state.setdefault("radar", {})[sym] = {
            "preco": float(row["close"]),
            "tendencia": str(row["trend"]),
            "btc": str(row.get("btc_trend", "")),
            "regras_ok": sum(checks.values()),
            "regras_total": len(checks),
            "falhou": [k for k, ok in checks.items() if not ok],
            "regras": checks,
            "rsi": round(float(row["rsi"]), 1),
            "gatilho_lateral": None if row["bbl"] != row["bbl"] else float(row["bbl"]),
            "adx": round(float(row["adx"]), 1),
            "sinal_tendencia": bool(sig.ok),
            "sinal_lateral": lat,
            "candle": int(row["close_ts"]),
            "atualizado": utcnow().isoformat(),
        }

    def _cache_chart(self, sym: str, df, d_raw=None) -> None:
        """Candles para o painel: 300 de 4h (médias, banda, volume) e 300 diários (médias)."""
        def pack(t, keys):
            out = {"t": (t["ts"] // 1000).astype(int).tolist()}
            for k in keys:
                out[k] = [None if v != v else round(float(v), 8) for v in t[k].tolist()]
            return out
        t = df.tail(300)
        cols = pack(t, ("open", "high", "low", "close", "volume", "ema_fast", "ema_mid", "ema_slow", "bbl", "bbm"))
        cols["trend"] = t["trend"].astype(str).tolist()
        if d_raw is not None and len(d_raw):
            from .indicators import add_all
            cols["diario"] = pack(add_all(d_raw, self.cfg).tail(300), ("open", "high", "low", "close", "volume", "ema_fast", "ema_mid", "ema_slow"))
        if not hasattr(self, "charts"):
            self.charts = {}
        self.charts[sym] = cols

    def radar_text(self) -> str:
        rad = self.state.get("radar") or {}
        if not rad:
            return "Radar ainda vazio (aguarde o primeiro ciclo)."
        icon = {"ALTA": "🟢", "BAIXA": "🔴", "LATERAL": "🟡"}
        lines = ["📡 Radar (tendência diária da moeda · regras de entrada)"]
        for s, r in sorted(rad.items(), key=lambda x: -x[1]["regras_ok"]):
            extra = " · ✅ SINAL" if r["sinal_tendencia"] else (" · ↔ sinal lateral" if r.get("sinal_lateral") else "")
            lines.append(f"{icon.get(r['tendencia'], '⚪')} {s.split('/')[0]}: {r['tendencia'].lower()} · "
                         f"{r['regras_ok']}/{r['regras_total']} regras · RSI {r['rsi']}{extra}")
        btc = next(iter(rad.values())).get("btc")
        if btc:
            lines.append(f"Filtro do BTC: {btc.lower()}")
        tt = self.termo_text()
        if tt:
            lines.append(tt)
        return "\n".join(lines)

    def snapshot(self) -> dict:
        """Tudo o que o painel local mostra."""
        total = self.equity()
        hist = self.state.setdefault("equity_hist", [])
        now_s = int(time.time())
        if not hist or now_s - hist[-1][0] >= 300:            # um ponto a cada 5 minutos
            hist.append([now_s, round(total, 4)])
            del hist[:-3000]
        dias = self._registrar_dia(total, hist)
        precos, var24 = {}, {}
        try:
            tk = self.broker.market.fetch_tickers(list(self.cfg["symbols"]))
            precos = {s: float(v["last"]) for s, v in tk.items() if v.get("last")}
            var24 = {s: float(v["percentage"]) for s, v in tk.items() if v.get("percentage") is not None}
        except Exception:
            pass
        sv = self.sleeve.value() if self.sleeve else 0.0
        pos = []
        for s, p in self.positions.items():
            try:
                px = self.broker.price(s)
            except Exception:
                px = p.entry
            r = self.cfg["risk"]
            alvo = (p.entry + float(r.get("target_r", 2.0)) * p.initial_risk
                    if r.get("exit_mode") == "alvo" and p.strategy != "lateral" else None)
            trava = trava_preco(p, self.cfg)                # trava de lucro: aparece no gráfico para conferir
            pos.append({"simbolo": s, "estrategia": p.strategy, "entrada": p.entry, "preco": px, "stop": p.stop, "alvo": alvo,
                        "trava": trava, "trava_gatilho": gatilho_preco(p, self.cfg),
                        "trava_ativa": bool(trava and p.stop >= trava * (1 - 1e-9)),
                        "maxima": p.highest, "candles": p.bars,
                        "qtd": p.qty, "resultado_pct": px / p.entry - 1, "aberta": p.opened_at})
        return {
            "modo": self.origem, "agora": utcnow().isoformat(),
            "nome": (self.cfg.get("painel") or {}).get("nome", "Bot Hortolani"),
            "real": self.cfg.get("mode") == "live" and not self.cfg.get("testnet", True), "pausado": PAUSE_FILE.exists(),
            "carteira": total, "bot": total - sv, "cofre": sv,
            "cofre_moedas": {k: v for k, v in (self.sleeve.st["holdings"].items() if self.sleeve else []) if v > 0},
            "posicoes": pos, "radar": self.state.get("radar") or {}, "precos": precos, "var24": var24, "equity_hist": hist,
            "alarme": (self.state.get("alarme_desvio") or {}).get("alarme", False),
            "timeframes": self.cfg["timeframes"], "lateral_ligada": bool((self.cfg.get("lateral") or {}).get("enabled")),
            "termometro": self._termo_info(), "btc_alta_dias": self.state.get("btc_alta_dias"),
            "inicial": self._inicial(), "aprendiz": bool(exploracao.ativos(self.cfg)),
            "dias": dias, "intradia": [p for p in hist if p[0] >= now_s - 86_400][::3],
            "desempenho": self._desempenho(),
            "regras": self._regras(),
        }

    def _regras(self) -> dict:
        """As regras que este bot está usando agora (o relatório da Nina mostra, para conferir o servidor)."""
        r, lat, ex = self.cfg.get("risk") or {}, self.cfg.get("lateral") or {}, self.cfg.get("exploracao") or {}
        return {"tf": (self.cfg.get("timeframes") or {}).get("entry"), "saida": r.get("exit_mode"), "alvo_r": r.get("target_r"),
                "stop_movel_atr": r.get("trailing_atr"), "trava": r.get("trava_gatilho"), "trava_r": r.get("trava_r"), "stop_min_pct": r.get("stop_min_pct"),
                "max_candles": r.get("max_bars"), "risco": r.get("risk_per_trade"), "max_posicoes": r.get("max_open_positions"),
                "lateral": bool(lat.get("enabled")) and lat.get("risk_scale", 1.0), "setups": exploracao.ativos(self.cfg) or None,
                "moedas": len(self.cfg.get("symbols") or []), "termometro": bool((self.cfg.get("termometro") or {}).get("enabled"))}

    def _registrar_dia(self, total: float, hist: list) -> list:
        """Saldo de ABERTURA de cada dia (horário de Brasília) para o lucro diário. Guarda até 400 dias.
        Na primeira vez, recupera os dias anteriores a partir do histórico de 5 em 5 minutos."""
        br = timezone(timedelta(hours=-3))
        dia = lambda ts: datetime.fromtimestamp(ts, br).strftime("%Y-%m-%d")
        d = self.state.setdefault("equity_dia", {})
        if not d:
            for ts, v in hist:
                d.setdefault(dia(ts), v)
        d.setdefault(dia(time.time()), round(total, 4))
        for k in sorted(d)[:-400]:
            del d[k]
        return sorted(d.items())

    def _inicial(self) -> float:
        """Capital de partida, para medir lucro ou prejuízo."""
        if self.cfg.get("mode") == "live":
            return float((self.cfg.get("live") or {}).get("budget_usdt") or 0) or self.equity()
        return float((self.cfg.get("paper") or {}).get("initial_balance") or 0) or self.equity()

    def _desempenho(self) -> dict:
        """Resultado das operações FECHADAS deste bot (lido do diário; refeito quando ele muda ou a cada 5 min,
        porque "hoje" é uma janela de 24 h que anda mesmo sem operação nova)."""
        from .learn import DIARIO
        try:
            mt = DIARIO.stat().st_mtime
        except OSError:
            return {"ops": 0}
        chave = (mt, int(utcnow().timestamp() // 300))
        cache = getattr(self, "_desemp_cache", None)
        if cache and cache[0] == chave:
            return cache[1]
        ops, cofre_pnl = [], 0.0
        for linha in DIARIO.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                j = json.loads(linha)
            except ValueError:
                continue
            if j.get("origem") == self.origem:
                ops.append(j)
            elif j.get("origem") == self.origem + "-tendencia":        # vendas do cofre: entram só no realizado
                cofre_pnl += float(j.get("pnl") or 0)

        def soma(lista):
            g = [o for o in lista if float(o.get("r") or 0) > 0]
            return {"ops": len(lista), "ganhos": len(g), "soma_r": sum(float(o.get("r") or 0) for o in lista),
                    "pnl": sum(float(o.get("pnl") or 0) for o in lista),
                    "taxas": sum(float(o.get("taxas") or 0) for o in lista)}

        corte = (utcnow() - timedelta(days=1)).isoformat()
        hoje = [o for o in ops if str(o.get("fechada", "")) >= corte]
        por_setup, por_padrao, por_fase = {}, {}, {}
        for o in ops:
            f = o.get("features") or {}
            por_setup.setdefault(f.get("estrategia") or "tendencia", []).append(o)
            fz = regime.fase(f.get("termometro"))
            if fz:
                por_fase.setdefault(fz, []).append(o)
                por_fase.setdefault(f"{f.get('estrategia') or 'tendencia'}|{fz}", []).append(o)
            for pd_ in f.get("padroes") or []:
                por_padrao.setdefault(pd_, []).append(o)
        tot = soma(ops)
        out = {"ops": tot["ops"], "realizado": round(tot["pnl"] + cofre_pnl, 4), "cofre_realizado": round(cofre_pnl, 4),
               "acerto": tot["ganhos"] / tot["ops"] if tot["ops"] else None,
               "media_r": tot["soma_r"] / tot["ops"] if tot["ops"] else None,
               "hoje_ops": len(hoje), "hoje_pnl": round(soma(hoje)["pnl"], 4),
               "taxas": round(tot["taxas"], 4), "hoje_taxas": round(soma(hoje)["taxas"], 4),
               "ops_com_taxa": sum(1 for o in ops if o.get("taxas") is not None),
               "por_setup": {k: soma(v) for k, v in por_setup.items()},
               "por_padrao": {k: soma(v) for k, v in por_padrao.items()},
               "por_fase": {k: soma(v) for k, v in por_fase.items()}}
        self._desemp_cache = (chave, out)
        return out

    def _termo_info(self) -> dict | None:
        t = self.state.get("termometro")
        if not t:
            return None
        tc = self.cfg.get("termometro") or {}
        return {**t, "ligado": bool(tc.get("enabled")), "limite": float(tc.get("limite", 40)),
                "risco": regime.escala(self.cfg, t.get("nota"))}

    def termo_text(self) -> str | None:
        t = self._termo_info()
        if not t:
            return None
        txt = (f"🌡 Termômetro do mercado: {t['nota']}/100 · {t['rotulo']} "
               f"({t['moedas_em_alta']}/{t['moedas']} moedas em alta, BTC {'em alta' if t['btc_alta'] else 'sem alta'})")
        if t["ligado"] and t["risco"] < 1:
            txt += f"\n   ↳ risco por operação reduzido para {t['risco']:.0%} do normal"
        return txt

    # ---------- celular: status, comandos e resumo diário ----------
    def status_text(self) -> str:
        total = self.equity()
        modo = {"paper": "PAPER", "live": "TESTNET" if self.cfg.get("testnet", True) else "REAL"}.get(self.cfg.get("mode"), "")
        if self.cfg.get("instancia"):
            modo += "-" + str(self.cfg["instancia"]).upper()
        lines = [f"📊 [{modo}] Carteira: {total:.2f} USDT"]
        if self.sleeve:
            sv = self.sleeve.value()
            held = [f"{s.split('/')[0]} {q:.6g}" for s, q in self.sleeve.st["holdings"].items() if q > 0]
            lines.append(f"• Bot: {total - sv:.2f} USDT")
            lines.append(f"• Cofre de tendência: {sv:.2f} USDT ({', '.join(held) if held else 'em USDT'})")
        if self.positions:
            for s, p in self.positions.items():
                try:
                    px = self.broker.price(s)
                    lines.append(f"• {s}: entrada {p.entry:.6g} · agora {px:.6g} ({px / p.entry - 1:+.1%}) · stop {p.stop:.6g}")
                except Exception:
                    lines.append(f"• {s}: entrada {p.entry:.6g} · stop {p.stop:.6g}")
        else:
            lines.append("• Bot sem posições abertas (aguardando sinal)")
        tt = self.termo_text()
        if tt:
            lines.append(tt)
        if PAUSE_FILE.exists():
            lines.append("⏸ PAUSADO: sem novas compras")
        if (self.state.get("alarme_desvio") or {}).get("alarme"):
            lines.append("🚨 Alarme de desvio ativo (risco pela metade)")
        if self.guard.paused_until:
            lines.append(f"⏸ Pausa após stops seguidos até {self.guard.paused_until[:16]}")
        return "\n".join(lines)

    def handle_commands(self) -> None:
        if not self.tg or not self.tg.enabled or not (self.cfg.get("telegram") or {}).get("comandos", True):
            return
        cmds, off = self.tg.commands(int(self.state.get("tg_offset", 0)))
        self.state["tg_offset"] = off
        for c in cmds:
            if c == "/status":
                self.tg.send(self.status_text(), dedupe_s=0)
            elif c == "/radar":
                self.tg.send(self.radar_text(), dedupe_s=0)
            elif c == "/central":
                self.tg.send(self.central_text(), dedupe_s=0)
            elif c == "/pausar":
                PAUSE_FILE.write_text("pausado pelo Telegram\n")
                self.tg.send("⏸ Pausado: sem novas compras. Posições abertas continuam protegidas. /retomar para voltar.", dedupe_s=0)
                log.warning("pausado pelo Telegram")
            elif c == "/retomar":
                PAUSE_FILE.unlink(missing_ok=True)
                self.tg.send("▶️ Retomado: o bot volta a abrir posições quando houver sinal.", dedupe_s=0)
                log.warning("retomado pelo Telegram")
            else:
                self.tg.send("Comandos: /central (lucro de todos os bots) · /status · /radar (o que o bot vê em cada moeda) · "
                             "/pausar (sem novas compras) · /retomar", dedupe_s=0)

    def central_text(self) -> str:
        """Resumo de TODOS os bots no celular (os mesmos números da Central do painel)."""
        if not self.painel:
            return self.status_text()
        try:
            self._refresh_painel()
            d = json.loads(self.painel.central())
        except Exception:
            log.exception("erro montando a central")
            return self.status_text()

        def sg(v, suf=""):                                     # número no padrão brasileiro: +1,25
            return "—" if v is None else mensagens.sinal(float(v)) + suf

        linhas = ["🏠 Central dos bots"]
        for b in d.get("bots", []):
            nome = "Principal" if b["id"] == "principal" else (b.get("nome") or b["id"]).replace("Bot ", "")
            if not b.get("online"):
                linhas.append(f"⚪ {nome}: fora do ar")
                continue
            ic = "🟢" if (b.get("lucro") or 0) >= 0 else "🔴"
            ac = "—" if b.get("acerto") is None else f"{b['acerto']:.0%}"
            tx = f" · taxas {mensagens.num(b['taxas'], 2)}" if b.get("taxas") else ""
            linhas.append(f"{ic} {nome}: {sg(b.get('lucro'))} USDT ({sg((b.get('lucro_pct') or 0) * 100, '%')})\n"
                          f"    realizado {sg(b.get('realizado'))} · aberto {sg(b.get('aberto'))} · {b.get('posicoes', 0)} posições\n"
                          f"    {b.get('ops', 0)} ops · acerto {ac} · média {sg(b.get('media_r'), 'R')}{tx} · hoje {b.get('hoje_ops', 0)} ops")
        fz = {x["nome"]: x for x in d.get("fases") or [] if "|" not in x["nome"]}
        if fz:
            from .regime import FASES
            linhas.append("\n🌡 Por fase do mercado:")
            for k, _, nome in FASES:
                if k in fz:
                    x = fz[k]
                    linhas.append(f"  {nome}: {sg(x['media_r'], 'R')} · {x['ops']} ops · acerto {x['acerto']:.0%}")
        st = d.get("setups") or []
        if st:
            linhas.append("\n🏆 Setups (média por operação):")
            for i, x in enumerate(st[:7]):
                aviso = " (poucas ops)" if x["ops"] < 20 else ""
                linhas.append(f"  {i + 1}. {mensagens.SETUPS.get(x['nome'], (x['nome'],))[0]}: {sg(x['media_r'], 'R')} · {x['ops']} ops · acerto {x['acerto']:.0%}{aviso}")
        return "\n".join(linhas)

    def _checar_bnb(self) -> None:
        """Modo live com taxas em BNB: avisa (1 vez por dia) quando o BNB da conta está acabando."""
        f = self.cfg.get("fees") or {}
        if self.cfg.get("mode") != "live" or not f.get("pagar_com_bnb") or not hasattr(self.broker, "bnb_usdt"):
            return
        day = utcnow().strftime("%Y-%m-%d")
        if self.state.get("bnb_check_day") == day:
            return
        self.state["bnb_check_day"] = day
        try:
            v = self.broker.bnb_usdt()
        except Exception:
            log.exception("erro conferindo o saldo de BNB")
            return
        if v < float(f.get("bnb_minimo_usdt", 3)):
            log.warning("BNB para taxas acabando: %.2f USDT em BNB na conta. Compre um pouco de BNB, senão as "
                        "taxas voltam para 0,1%% (sem o desconto de 25%%).", v)

    def daily_summary(self) -> None:
        self._checar_bnb()
        if not self.tg or not self.tg.enabled:
            return
        br = datetime.now(timezone(timedelta(hours=-3)))
        sec = self.cfg.get("secretaria") or {}
        fech = str(sec.get("fechamento", "21:10"))
        if (self.painel and self.painel.outros and sec.get("enabled", True) and br.strftime("%H:%M") >= fech
                and self.state.get("fechamento") != br.strftime("%Y-%m-%d")):
            self.state["fechamento"] = br.strftime("%Y-%m-%d")      # Nina: relatório de fechamento do dia (candle diário fechou às 21h)
            try:
                arq = self.painel.salvar_relatorio()
                self.tg.send(self.fechamento_text(arq), dedupe_s=0)
            except Exception:
                log.exception("erro no fechamento da Nina")
        if self.painel and self.painel.outros and br.hour >= 9 and self.state.get("bom_dia") != br.strftime("%Y-%m-%d"):
            self.state["bom_dia"] = br.strftime("%Y-%m-%d")          # sinal de vida diário (só o bot principal manda)
            self.tg.send(self.bom_dia_text(), dedupe_s=0)
        day = utcnow().strftime("%Y-%m-%d")
        if utcnow().hour >= 1 and self.state.get("summary_day") != day:   # ~22h em Brasília, após o fechamento diário
            self.state["summary_day"] = day
            if utcnow().weekday() == 6 and self.painel and self.painel.outros:   # domingo: semana de todos os bots
                self.tg.send("📅 Resumo da semana\n" + self.central_text(), dedupe_s=0)
            if exploracao.ativos(self.cfg):           # aprendiz: resumo curto do que aprendeu no dia
                self.tg.send("🗓 Resumo do dia\n" + self.status_text() + "\n" + self._resumo_aprendiz(), dedupe_s=0)
            else:
                self.tg.send("🗓 Resumo do dia\n" + self.status_text() + "\n\n" + self.radar_text(), dedupe_s=0)

    def fechamento_text(self, arq) -> str:
        """Aviso da Nina no Telegram: o relatório do dia está pronto (resumo de 3 linhas)."""
        try:
            bots = json.loads(self.painel.central()).get("bots", [])
        except Exception:
            bots = []
        on = [b for b in bots if b.get("online")]
        pr = next((b for b in on if b["id"] == "principal"), {})
        apv = sum(float(b.get("var_hoje") or 0) for b in on if b.get("aprendiz"))
        ops = sum(int(b.get("hoje_ops") or 0) for b in on)
        try:
            pl = json.loads(arq.with_suffix(".json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pl = {}
        verm = [x["txt"] for x in pl.get("achados", []) if x.get("sev") == "vermelho"][:3]
        aud = (f"Auditoria: 🔴 {pl.get('vermelho', 0)} · 🟡 {pl.get('amarelo', 0)} · 🟢 {pl.get('ok', 0)}\n"
               + "".join(f"🔴 {t}\n" for t in verm)) if pl else ""
        return (f"🗂 Nina: fechamento do dia pronto ({arq.stem})\n" + aud +
                f"Principal hoje {mensagens.sinal(float(pr.get('var_hoje') or 0))} USDT · aprendizes {mensagens.sinal(apv)} (fictício) · {ops} operação(ões)\n"
                f"{len(on)}/{len(bots)} bots no ar\n"
                "Abra a Mesa dos Robôs → clique na Nina → \"Chamar o Claude\" para eu analisar e propor ajustes.")

    def bom_dia_text(self) -> str:
        """Mensagem das 9h: todos no ar? como está o mercado? por que ninguém comprou?"""
        try:
            self._refresh_painel()
            bots = json.loads(self.painel.central()).get("bots", [])
        except Exception:
            log.exception("erro montando o bom dia")
            return "☀️ Bom dia! O bot principal está no ar (não consegui consultar os outros agora)."
        nome = lambda b: "Principal" if b["id"] == "principal" else (b.get("nome") or b["id"]).replace("Bot ", "")
        on = [b for b in bots if b.get("online")]
        fora = [nome(b) for b in bots if not b.get("online")]
        linhas = [f"☀️ Bom dia! {len(on)} de {len(bots)} bots no ar." + (f"\n⚠️ Fora do ar: {', '.join(fora)}" if fora else " ✅")]
        t = self._termo_info()
        if t:
            linhas.append(f"🌡 Termômetro {t.get('nota')}/100 ({t.get('rotulo', '')})")
        ops = sum(int(b.get("hoje_ops") or 0) for b in on)
        quem = ", ".join(f"{nome(b)} {b['hoje_ops']}" for b in on if b.get("hoje_ops"))
        pos = sum(int(b.get("posicoes") or 0) for b in on)
        linhas.append(f"📊 Últimas 24 h: {ops} operação(ões){f' ({quem})' if quem else ''} · {pos} posição(ões) aberta(s)")
        btc = (self.state.get("radar") or {}).get("BTC/USDT") or {}
        if ops == 0 and (btc.get("tendencia") == "BAIXA" or (t and (t.get("nota") or 0) < 40)):
            linhas.append("💤 Ninguém comprou porque o mercado está em queda: os robôs esperam de propósito, é o filtro protegendo o dinheiro.")
        return "\n".join(linhas)

    def _resumo_aprendiz(self) -> str:
        from .learn import DIARIO, ler_diario
        df = ler_diario(DIARIO)
        if df.empty:
            return "📚 Ainda sem operações fechadas."
        df = df[df["origem"] == self.origem]
        corte = (utcnow() - timedelta(days=1)).isoformat()
        hoje = df[df["fechada"] >= corte]
        txt = f"📚 Últimas 24 h: {len(hoje)} operações"
        if len(hoje):
            txt += f" · acerto {(hoje.r > 0).mean():.0%} · média {hoje.r.mean():+.2f}R"
        if len(df):
            txt += f"\n📚 Total: {len(df)} operações · acerto {(df.r > 0).mean():.0%} · média {df.r.mean():+.2f}R"
            if "estrategia" in df:
                m = df.groupby("estrategia")["r"].agg(["count", "mean"]).sort_values("mean", ascending=False)
                txt += "\n" + "\n".join(f"  {k}: {int(v['count'])} ops · {v['mean']:+.2f}R" for k, v in m.iterrows())
        return txt

    def run_forever(self) -> None:
        log.info("Bot iniciado | modo=%s | símbolos=%s", self.cfg["mode"], self.cfg["symbols"])
        self.reconcile()
        while True:
            ok = True
            try:
                self.tick()
                self.handle_commands()
                self.daily_summary()
                self.save()
                self._refresh_painel()
            except Exception:
                ok = False
                log.exception("erro no ciclo principal")
            if not self.cfg.get("instancia"):   # só o principal: se os outros também pingassem, um bot parado passaria batido
                ping_health(fail=not ok)          # sinal de vida: se parar de chegar, o healthchecks avisa você
            self._sleep_listening(self.cfg["loop"]["poll_seconds"])

    def _refresh_painel(self) -> None:
        if self.painel:
            try:
                self.painel.update(self.snapshot(), getattr(self, "charts", {}))
            except Exception:
                log.exception("erro atualizando o painel")

    def _sleep_listening(self, seconds: float, step: float = 5.0) -> None:
        """Espera até o próximo ciclo, mas confere os comandos do Telegram a cada `step` segundos
        e atualiza os preços do painel a cada ~15 s."""
        end = time.time() + seconds
        k = 0
        while time.time() < end:
            time.sleep(min(step, max(0.0, end - time.time())))
            k += 1
            try:
                self.handle_commands()
            except Exception:
                log.exception("erro lendo comandos do Telegram")
            if k % 2 == 0 and self.positions:      # stops conferidos a cada ~10 s, não só a cada ciclo
                for sym in list(self.positions):
                    try:
                        self._check_stop(sym, self.positions[sym])
                    except Exception:
                        log.exception("erro conferindo stop de %s", sym)
                self.save()
            if k % 3 == 0:
                self._refresh_painel()
