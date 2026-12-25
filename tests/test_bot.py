import pytest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
import pandas as pd

from bot.backtest import run
from bot.data import drop_open_candle, prepare, tf_ms
from bot.indicators import add_all, rsi
from bot.risk import RiskGuard, position_size
from bot.strategy import ALTA, BAIXA, Position, entry_signal, manage_position, trend_series
from bot.trader import Trader

H1, H4 = tf_ms("1h"), tf_ms("4h")


def make(synth, cfg, drift, n=3000, seed=1):
    e = synth(n, H1, drift, seed)
    # TF maior construído agregando o TF de entrada (4 candles de 1h = 1 de 4h)
    g = e.groupby(e.index // 4)
    t = pd.DataFrame({"ts": g["ts"].first(), "open": g["open"].first(), "high": g["high"].max(),
                      "low": g["low"].min(), "close": g["close"].last(), "volume": g["volume"].sum()})
    return prepare(e, t.reset_index(drop=True), cfg), add_all(t.reset_index(drop=True), cfg)


def test_rsi_bounds(synth):
    r = rsi(synth(500, H1, 0.0)["close"]).dropna()
    assert r.between(0, 100).all()


def test_trend_classification(synth, cfg):
    _, up = make(synth, cfg, 0.002)
    _, down = make(synth, cfg, -0.002)
    assert trend_series(up).iloc[-1] == ALTA
    assert trend_series(down).iloc[-1] == BAIXA


def test_no_lookahead_trend(synth, cfg):
    df, t = make(synth, cfg, 0.001, n=1200)
    # a tendência anexada a cada candle de 1h só pode vir de um candle de 4h já FECHADO
    t_close = t["ts"] + H4
    for i in range(300, len(df), 37):
        avail = t[t_close <= df["close_ts"].iloc[i]]
        assert df["trend"].iloc[i] == trend_series(t).loc[avail.index[-1]]


def test_drop_open_candle(synth):
    df = synth(10, H1, 0)
    now = int(df["ts"].iloc[-1]) + H1 // 2      # último candle ainda aberto
    assert len(drop_open_candle(df, "1h", now)) == 9


def test_no_buy_in_downtrend(synth, cfg):
    df, _ = make(synth, cfg, -0.002)
    assert not any(entry_signal(df, i, df["trend"].iloc[i], cfg).ok for i in range(300, len(df)))


def test_signal_has_coherent_stop(synth, cfg):
    df, _ = make(synth, cfg, 0.0008, n=4000)
    sigs = [entry_signal(df, i, df["trend"].iloc[i], cfg) for i in range(300, len(df))]
    oks = [s for s in sigs if s.ok]
    assert oks, "esperava ao menos um sinal em tendência de alta"
    for s, row in ((s, None) for s in oks):
        assert s.stop < s.entry
        assert s.reward_risk >= cfg["risk"]["min_reward_risk"]


def test_position_size_respects_risk(cfg):
    qty = position_size(1000, 100, 95, cfg)
    loss = qty * (100 - 95) + qty * 100 * (2 * cfg["fees"]["taker"] + cfg["fees"]["slippage"])
    assert abs(loss - 10) < 1e-6           # 1% de 1000
    assert qty * 100 <= 250 + 1e-9         # teto de 25%
    assert position_size(1000, 100, 99.9, cfg) * 100 <= 250 + 1e-9


def candle(o, h, l, c, a=1.0, ema_mid=0.0):
    return pd.Series({"open": o, "high": h, "low": l, "close": c, "atr": a, "ema_mid": ema_mid})


def test_manage_stop_hit(cfg):
    p = Position("X", 1, 100, 95, 5, "t", highest=100)
    acts = manage_position(p, candle(99, 100, 94, 96), ALTA, cfg)
    assert acts[0].kind == "sell" and acts[0].price == 95 and p.qty == 0


def test_manage_gap_below_stop_fills_at_open(cfg):
    p = Position("X", 1, 100, 95, 5, "t", highest=100)
    acts = manage_position(p, candle(90, 92, 89, 91), ALTA, cfg)
    assert acts[0].price == 90


def test_manage_partial_breakeven_trailing(cfg):
    p = Position("X", 1, 100, 95, 5, "t", highest=100)
    acts = manage_position(p, candle(101, 108, 100.5, 107, a=1.0), ALTA, cfg)
    kinds = [a.kind for a in acts]
    assert kinds[0] == "sell" and abs(acts[0].qty - 0.5) < 1e-12 and acts[0].price == 107.5
    assert p.partial_done and p.stop > 100            # stop saiu do prejuízo
    assert abs(p.stop - (108 - 3)) < 1e-9             # trailing máxima - 3 ATR
    old = p.stop
    manage_position(p, candle(107, 107.5, 106, 106.5), ALTA, cfg)
    assert p.stop == old                              # trailing nunca desce


def test_manage_trend_exit(cfg):
    p = Position("X", 1, 100, 95, 5, "t", highest=100)
    acts = manage_position(p, candle(100, 101, 99, 99.5, ema_mid=99.8), ALTA, cfg)
    assert acts[-1].kind == "sell" and p.qty == 0
    p = Position("X", 1, 100, 95, 5, "t", highest=100)
    assert manage_position(p, candle(100, 101, 99, 100.5), BAIXA, cfg)[-1].kind == "sell"


def test_risk_guard(cfg):
    from datetime import datetime, timezone
    now = datetime(2024, 1, 1, tzinfo=timezone.utc)
    g = RiskGuard(cfg)
    g.new_bar(now, 1000)
    assert g.can_open(now, 980)[0]
    assert not g.can_open(now, 960)[0]                # -4% no dia
    g2 = RiskGuard(cfg)
    for _ in range(3):
        g2.register_close(-1, now)
    assert not g2.can_open(now, 1000)[0]


def test_backtest_runs(synth, cfg):
    up, _ = make(synth, cfg, 0.0008, n=4000, seed=3)
    down, _ = make(synth, cfg, -0.001, n=4000, seed=4)
    res = run({"UP/USDT": up, "DOWN/USDT": down}, cfg, 1000)
    s = res.summary()
    assert s["operacoes"] > 0
    assert all(t.symbol == "UP/USDT" or t.pnl is not None for t in res.trades)
    # perda por operação nunca muito maior que o risco planejado (1R + gaps/taxas)
    assert min(t.r_multiple for t in res.trades) > -1.6
    assert s["drawdown_max"] < 0.5


class FakeBroker:
    """Corretora falsa que alimenta o Trader com candles sintéticos."""
    def __init__(self, e, t):
        self.e, self.t, self.n, self.cash, self.stops = e, t, 400, 1000.0, {}
    def candles(self, sym, tf, limit=500):
        df = self.e if tf == "1h" else self.t
        end = self.e["ts"].iloc[self.n]
        return df[df["ts"] + tf_ms(tf) <= end].reset_index(drop=True)
    def price(self, sym): return float(self.e["close"].iloc[self.n - 1])
    def amount(self, sym, q): return round(q, 6)
    def min_notional(self, sym): return 10.0
    def usdt_free(self): return self.cash
    def buy(self, sym, q):
        px = self.price(sym); self.cash -= q * px * 1.001; return q, px, q * px * 1.001
    def sell(self, sym, q, px=None):
        px = self.price(sym); self.cash += q * px * 0.999; return px, q * px * 0.999
    def place_stop(self, sym, q, s): self.stops[sym] = s; return "id"
    def cancel(self, sym, oid): self.stops.pop(sym, None); return 0.0, 0.0
    def stop_filled(self, sym, oid, s): return self.price(sym) <= s, 0.0, 0.0
    def stop_active(self, sym, oid): return sym in self.stops
    def base_balance(self, sym): return None


def test_trader_end_to_end(synth, cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)          # o diário (logs/diario.jsonl) vai para a pasta temporária
    e = synth(2500, H1, 0.0008, 3)
    g = e.groupby(e.index // 4)
    t = pd.DataFrame({"ts": g["ts"].first(), "open": g["open"].first(), "high": g["high"].max(),
                      "low": g["low"].min(), "close": g["close"].last(), "volume": g["volume"].sum()}).reset_index(drop=True)
    cfg["symbols"] = ["UP/USDT"]
    br = FakeBroker(e, t)
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"))
    opened = closed = 0
    while br.n < 2400:
        had = "UP/USDT" in tr.positions
        tr.tick()
        has = "UP/USDT" in tr.positions
        opened += (not had and has); closed += (had and not has)
        if has:
            assert br.stops.get("UP/USDT") == tr.positions["UP/USDT"].stop   # sempre protegido
        br.n += 1
    assert opened > 0 and closed > 0
    assert (tmp_path / "s.json").exists()
    from bot.learn import ler_diario
    d = ler_diario(tmp_path / "logs" / "diario.jsonl")
    reais = d[d["origem"] == cfg["mode"]]
    assert len(reais) == closed and {"adx", "sessao", "r"} <= set(d.columns)   # cada operação ficou no diário


def test_prefilter_is_superset_of_entry_signal(synth, cfg):
    from bot.strategy import prefilter
    for drift, seed in [(0.0008, 3), (0.0, 5), (0.0012, 9)]:
        df, _ = make(synth, cfg, drift, n=3000, seed=seed)
        m = prefilter(df, cfg).to_numpy()
        for i in range(len(df)):
            if entry_signal(df, i, df["trend"].iloc[i], cfg).ok:
                assert m[i], f"prefilter perdeu o sinal em {i}"


def test_exit_modes(cfg):
    cfg["risk"]["exit_mode"] = "alvo"; cfg["risk"]["target_r"] = 2.0
    p = Position("X", 1, 100, 95, 5, "t", highest=100)
    acts = manage_position(p, candle(101, 111, 100.5, 108, ema_mid=99), ALTA, cfg)
    assert acts[0].price == 110 and p.qty == 0
    cfg["risk"]["exit_mode"] = "trailing"
    p = Position("X", 1, 100, 95, 5, "t", highest=100)
    manage_position(p, candle(101, 104, 100.5, 103.5, a=1.0, ema_mid=99), ALTA, cfg)
    assert p.stop == 101 and p.qty == 1          # 104 - 3 ATR


def test_btc_filter_blocks_alt_entries_when_btc_not_up(synth, cfg):
    from bot.data import attach_btc_trend
    alt, _ = make(synth, cfg, 0.0008, n=4000, seed=3)
    btc_down, _ = make(synth, cfg, -0.002, n=4000, seed=4)
    cfg["strategy"]["btc_filter"] = True
    alt_f = attach_btc_trend(alt, btc_down)
    assert not any(entry_signal(alt_f, i, alt_f["trend"].iloc[i], cfg).ok for i in range(300, len(alt_f)))
    assert not prefilter_any(alt_f, cfg)
    cfg["strategy"]["btc_filter"] = False
    assert any(entry_signal(alt, i, alt["trend"].iloc[i], cfg).ok for i in range(300, len(alt)))


def prefilter_any(df, cfg):
    from bot.strategy import prefilter
    return bool(prefilter(df, cfg).any())


def test_production_config_is_consistent():
    import yaml
    from pathlib import Path
    c = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text(encoding="utf-8"))
    assert c["risk"]["exit_mode"] in ("trailing", "parcial", "alvo")
    assert "BTC/USDT" in c["symbols"] or not c["strategy"].get("btc_filter")
    assert c["risk"]["risk_per_trade"] <= 0.02


def test_risk_scale_defense(cfg):
    cfg["risk"]["adaptive_risk"] = {"enabled": True, "drawdown_trigger": 0.05, "factor": 0.5}
    g = RiskGuard(cfg)
    assert g.risk_scale(100) == 1.0
    assert g.risk_scale(96) == 1.0            # -4%: normal
    assert g.risk_scale(94) == 0.5            # -6%: defesa
    assert g.risk_scale(101) == 1.0           # novo pico: volta ao normal
    assert position_size(1000, 100, 95, cfg, 0.5) * 2 == position_size(1000, 100, 95, cfg)


def test_drift_alarm():
    from bot.learn import checar_desvio
    import numpy as np
    hist = list(np.random.default_rng(0).normal(0.2, 1.5, 200))     # histórico com média +0,2R
    assert not checar_desvio(hist[-10:], hist)["alarme"]
    assert checar_desvio([-1.0] * 10, hist)["alarme"]
    assert not checar_desvio([-1.0] * 3, hist)["alarme"]        # poucas operações: não conclui


def test_backtest_window_and_close_at_end(synth, cfg):
    up, _ = make(synth, cfg, 0.0008, n=4000, seed=3)
    mid = int(up["close_ts"].iloc[2500])
    r = run({"UP/USDT": up}, cfg, 1000, end_ts=mid, close_at_end=True)
    assert r.equity_ts[-1] < mid
    assert all(t.closed <= pd.Timestamp(mid, unit="ms", tz="UTC").isoformat() for t in r.trades)
    assert all("adx" in t.features for t in r.trades)


def test_journal_report(tmp_path):
    from bot.learn import ler_diario, registrar, relatorio
    p = tmp_path / "d.jsonl"
    for k in range(12):
        registrar({"origem": "paper", "simbolo": "BTC/USDT", "r": (-1.0 if k % 2 else 2.0),
                   "features": {"adx": 20 + k, "atr_pct": 1 + k / 10, "rsi": 50, "volume_rel": 1.2, "sessao": "EUA"}}, p)
    txt = relatorio(ler_diario(p))
    assert "12 operações" in txt and "EUA" in txt



# ---------------- falhas do modo real (corretora simulada que se comporta como a Binance) ----------------
class LiveLikeBroker:
    """Stop-limit que pode NÃO executar (gap), execução parcial e cancelamento no app."""
    def __init__(self, price=100.0):
        self.px, self.cash, self.sold, self.placed, self.active = price, 1000.0, [], [], True
        self.partial = (0.0, 0.0); self.balance = None; self.filled_stop = False
    def price(self, sym): return self.px
    def amount(self, sym, q): return q
    def min_notional(self, sym): return 5.0
    def usdt_free(self): return self.cash
    def sell(self, sym, q, px=None): self.sold.append(q); self.cash += q * self.px; return self.px, q * self.px
    def place_stop(self, sym, q, s): self.placed.append((q, s)); self.active = True; return f"id{len(self.placed)}"
    def cancel(self, sym, oid): self.active = False; r = self.partial; self.partial = (0.0, 0.0); return r
    def stop_filled(self, sym, oid, s): return (self.filled_stop, s, 950.0) if self.filled_stop else (False, 0.0, 0.0)
    def stop_active(self, sym, oid): return self.active
    def base_balance(self, sym): return self.balance


def live_trader(cfg, tmp_path, br):
    cfg["mode"] = "live"
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"))
    tr.positions["X/USDT"] = Position("X/USDT", 10.0, 100.0, 95.0, 5.0, "t", highest=100.0, cost=1001.0, stop_order_id="id0")
    return tr


def test_gap_below_stop_sells_at_market(cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    br = LiveLikeBroker(price=90.0)              # caiu de 100 para 90, stop em 95 não executou
    tr = live_trader(cfg, tmp_path, br)
    tr._check_stop("X/USDT", tr.positions["X/USDT"])
    assert br.sold == [10.0] and "X/USDT" not in tr.positions


def test_reprotects_position_without_active_stop(cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    br = LiveLikeBroker(price=100.0); br.active = False      # stop cancelado no aplicativo
    tr = live_trader(cfg, tmp_path, br)
    tr._check_stop("X/USDT", tr.positions["X/USDT"])
    assert br.placed == [(10.0, 95.0)] and tr.positions["X/USDT"].stop_order_id == "id1"


def test_partial_stop_fill_is_accounted(cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    br = LiveLikeBroker(price=100.0); br.partial = (4.0, 380.0)   # stop vendeu 4 antes de cancelar
    tr = live_trader(cfg, tmp_path, br)
    pos = tr.positions["X/USDT"]
    tr._sell("X/USDT", pos, 10.0, "saída")
    assert br.sold == [6.0]                       # vende só o que sobrou
    assert "X/USDT" not in tr.positions


def test_reconcile_detects_manual_sale_and_offline_stop(cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    br = LiveLikeBroker(); br.balance = 0.0
    tr = live_trader(cfg, tmp_path, br)
    tr.reconcile()
    assert "X/USDT" not in tr.positions           # vendida no app: bot para de gerenciar
    br2 = LiveLikeBroker(); br2.balance = 0.0; br2.filled_stop = True
    tr2 = live_trader(cfg, tmp_path, br2)
    tr2.reconcile()
    from bot.learn import ler_diario
    assert "X/USDT" not in tr2.positions and len(ler_diario()) == 1   # stop offline vai para o diário


def test_pause_file_blocks_new_buys(synth, cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "PAUSAR").write_text("")
    e = synth(2500, H1, 0.0008, 3)
    from bot.demo import resample
    cfg["symbols"] = ["UP/USDT"]
    br = FakeBroker(e, resample(e, 4))
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"))
    while br.n < 2400:
        tr.tick(); br.n += 1
        assert not tr.positions


def test_refuses_key_with_withdrawal_permission(cfg):
    import pytest
    from bot.exchange import LiveBroker
    b = LiveBroker.__new__(LiveBroker)
    b.ex = type("E", (), {"sapi_get_account_apirestrictions": lambda self: {"enableWithdrawals": True, "ipRestrict": True}})()
    with pytest.raises(SystemExit):
        b.check_key_permissions(real_money=True)
    b.ex = type("E", (), {"sapi_get_account_apirestrictions": lambda self: {"enableWithdrawals": False, "ipRestrict": True}})()
    b.check_key_permissions(real_money=True)      # chave correta: passa


def test_single_instance_lock(tmp_path, monkeypatch):
    import pytest
    from bot.__main__ import single_instance
    monkeypatch.chdir(tmp_path)
    first = single_instance("paper")
    with pytest.raises(SystemExit):
        single_instance("paper")
    first.close()


# ---------------- cofre "seguir a tendência" ----------------
D1 = tf_ms("1d")


def _daily(synth, drift, seed, n=700):
    return synth(n, D1, drift, seed)


def test_sleeve_eth_needs_btc_up(synth, cfg):
    from bot import sleeve
    daily = {"BTC/USDT": _daily(synth, -0.004, 1), "ETH/USDT": _daily(synth, 0.004, 2)}
    tr = sleeve.daily_trends(daily, cfg)
    last = int(daily["BTC/USDT"]["ts"].iloc[-1]) + D1
    w = sleeve.wanted(tr, last, ["BTC/USDT", "ETH/USDT"])
    assert w == {"BTC/USDT": False, "ETH/USDT": False}      # ETH em alta, mas BTC em baixa: fica fora
    daily["BTC/USDT"] = _daily(synth, 0.004, 3)
    w = sleeve.wanted(sleeve.daily_trends(daily, cfg), last, ["BTC/USDT", "ETH/USDT"])
    assert w == {"BTC/USDT": True, "ETH/USDT": True}


def test_sleeve_backtest_cash_in_downtrend(synth, cfg):
    cfg["trend_sleeve"]["symbols"] = ["BTC/USDT", "ETH/USDT"]   # dados de exemplo só têm BTC e ETH
    from bot import sleeve
    daily = {"BTC/USDT": _daily(synth, -0.004, 1), "ETH/USDT": _daily(synth, -0.004, 2)}
    start = int(daily["BTC/USDT"]["ts"].iloc[300])
    r = sleeve.backtest(daily, cfg, 25, start)
    assert r["trades"] == [] and abs(r["equity"].iloc[-1] - 25) < 1e-9
    daily = {"BTC/USDT": _daily(synth, 0.004, 3), "ETH/USDT": _daily(synth, 0.004, 4)}
    r = sleeve.backtest(daily, cfg, 25, start)
    assert r["trades"] and r["equity"].iloc[-1] > 25


class SleeveBroker(LiveLikeBroker):
    def __init__(self, price=100.0):
        super().__init__(price); self.bought = []
    def buy(self, sym, q): self.bought.append((sym, q)); self.cash -= q * self.px; return q, self.px, q * self.px
    def candles(self, sym, tf, limit=500): return self.daily[sym]


def test_buckets_are_separate_and_rebalance_monthly(cfg, tmp_path, monkeypatch):
    cfg["trend_sleeve"]["fraction"] = 0.25                 # números do teste foram feitos com 25%
    from datetime import datetime, timezone
    from bot.sleeve import TrendSleeve
    monkeypatch.chdir(tmp_path)
    cfg["mode"] = "paper"
    br = SleeveBroker()
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"))
    tr.sleeve.ensure_funded(tr.equity())
    assert tr.sleeve.st["cash"] == 250.0                     # 25% de 1000
    assert abs(tr.bot_equity() - 750.0) < 1e-9 and abs(tr.bot_free_usdt() - 750.0) < 1e-9
    sl = tr.sleeve
    sl.rebalance(1000, 750, datetime(2026, 1, 15, tzinfo=timezone.utc))   # primeiro mês: só marca
    sl.st["cash"] = 400.0                                    # cofre ficou grande (40%)
    sl.rebalance(1000, 600, datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert sl.st["cash"] == 250.0                            # devolveu 150 ao bot
    sl.st["cash"], sl.st["holdings"]["BTC/USDT"] = 0.0, 1.0  # cofre pequeno (100 de 1000) e com BTC
    sl.rebalance(1000, 900, datetime(2026, 3, 1, tzinfo=timezone.utc))
    assert br.bought and br.bought[-1][0] == "BTC/USDT"     # recebeu caixa do bot e comprou mais BTC
    sl.rebalance(1000, 900, datetime(2026, 3, 20, tzinfo=timezone.utc))
    assert len(br.bought) == 1                               # só uma vez por mês


def test_portfolio_backtest(synth, cfg):
    cfg["trend_sleeve"]["symbols"] = ["BTC/USDT", "ETH/USDT"]   # dados de exemplo só têm BTC e ETH
    from bot import sleeve
    from bot.data import prepare
    up, _ = make(synth, cfg, 0.0008, n=9000, seed=3)        # ~375 dias de 1h
    daily = {"BTC/USDT": _daily(synth, 0.003, 3), "ETH/USDT": _daily(synth, 0.003, 4)}
    t0 = int(daily["BTC/USDT"]["ts"].iloc[230])              # após aquecer a EMA200 diária
    r = sleeve.portfolio_backtest({"UP/USDT": up}, daily, cfg, 100, t0)
    assert len(r["equity"]) > 10 and r["queda_max"] < 0.6


# ---------------- Telegram e sinal de vida ----------------
class FakeTelegramAPI:
    def __init__(self, updates=()):
        self.sent, self.updates = [], list(updates)
    def __call__(self, url, data):
        if url.endswith("/sendMessage"):
            self.sent.append(data["text"]); return {"ok": True}
        if url.endswith("/getUpdates"):
            r = [u for u in self.updates if u["update_id"] >= int(data["offset"])]
            return {"ok": True, "result": r}
        raise AssertionError(url)


def _upd(i, chat, text):
    return {"update_id": i, "message": {"chat": {"id": chat}, "text": text}}


def test_telegram_only_accepts_owner_commands():
    from bot.notify import Telegram
    api = FakeTelegramAPI([_upd(1, 111, "/status"), _upd(2, 999, "/pausar"), _upd(3, 111, "/retomar@meubot")])
    tg = Telegram("tok", "111", post=api)
    cmds, off = tg.commands(0)
    assert cmds == ["/status", "/retomar"] and off == 4      # estranho (999) ignorado
    assert tg.commands(off) == ([], 4)


def test_telegram_disabled_and_failures_never_crash():
    from bot.notify import Telegram
    Telegram("", "").send("x")                                # sem configuração: não faz nada
    def boom(url, data): raise OSError("sem rede")
    tg = Telegram("tok", "1", post=boom)
    tg.send("x"); assert tg.commands(5) == ([], 5)


def test_log_handler_forwards_only_important_events():
    import logging as lg
    from bot.notify import Telegram, TelegramLogHandler
    api = FakeTelegramAPI(); h = TelegramLogHandler(Telegram("t", "1", post=api), "[PAPER] ")
    lgr = lg.getLogger("bot.teste_handler"); lgr.addHandler(h); lgr.setLevel(lg.INFO)
    lgr.info("BTC/USDT: sem entrada [tendência LATERAL]")     # rotina: não avisa
    lgr.info("COMPRA BTC/USDT qty=0.001 @ 70000")            # compra vira cartão próprio, não texto do log
    lgr.info("COFRE COMPRA BTC/USDT")
    lgr.error("falha ao buscar candles")
    lgr.removeHandler(h)
    assert api.sent[0].startswith("[PAPER] COFRE COMPRA") and "ERRO" in api.sent[1] and len(api.sent) == 2


def test_trader_telegram_commands_and_status(cfg, tmp_path, monkeypatch):
    cfg["trend_sleeve"]["fraction"] = 0.25                 # números do teste foram feitos com 25%
    from bot.notify import Telegram
    monkeypatch.chdir(tmp_path)
    cfg["mode"] = "paper"
    api = FakeTelegramAPI([_upd(1, 7, "/pausar")])
    br = SleeveBroker()
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"), tg=Telegram("t", "7", post=api))
    tr.sleeve.ensure_funded(tr.equity())
    tr.handle_commands()
    assert (tmp_path / "PAUSAR").exists() and "Pausado" in api.sent[-1]
    api.updates.append(_upd(2, 7, "/status")); tr.handle_commands()
    assert "Carteira: 1000.00 USDT" in api.sent[-1] and "Cofre de tendência: 250.00" in api.sent[-1] and "PAUSADO" in api.sent[-1]
    api.updates.append(_upd(3, 7, "/retomar")); tr.handle_commands()
    assert not (tmp_path / "PAUSAR").exists()


# ---------------- observação (sem operar) ----------------
def test_shadow_range_records_without_trading(tmp_path, monkeypatch):
    import numpy as np
    from bot.shadow import ShadowRange
    monkeypatch.chdir(tmp_path)
    n = 60
    close = np.r_[np.full(40, 100.0), np.linspace(99, 90, 10), np.linspace(91, 101, 10)]   # cai e volta
    df = pd.DataFrame({"open": close, "high": close + 0.5, "low": close - 0.5, "close": close,
                       "atr": np.full(n, 1.0), "rsi": np.r_[np.full(40, 50.0), np.full(10, 20.0), np.full(10, 55.0)],
                       "trend": ["LATERAL"] * n, "close_ts": np.arange(n) * 14_400_000 + 1_700_000_000_000})
    rows = []
    sh = ShadowRange({}, rows.append)
    for k in range(31, n + 1):
        sh.on_bar("X/USDT", df.iloc[:k].reset_index(drop=True))
    assert rows and rows[0]["origem"] == "observacao-lateral"
    df["trend"] = "ALTA"                                    # fora de lateralização: não observa nada
    rows2 = []; sh2 = ShadowRange({}, rows2.append)
    for k in range(31, n + 1):
        sh2.on_bar("X/USDT", df.iloc[:k].reset_index(drop=True))
    assert rows2 == []


def test_sleep_listening_answers_commands_quickly(cfg, tmp_path, monkeypatch):
    from bot.notify import Telegram
    monkeypatch.chdir(tmp_path)
    cfg["mode"] = "paper"
    api = FakeTelegramAPI([_upd(1, 7, "/status")])
    tr = Trader(cfg, SleeveBroker(), {}, str(tmp_path / "s.json"), tg=Telegram("t", "7", post=api))
    tr._sleep_listening(0.3, step=0.1)
    assert api.sent and "Carteira" in api.sent[-1]


# ---------------- estratégia de lateralização no motor ----------------
def test_lateral_position_exits_at_mean_or_time(cfg):
    cfg["lateral"] = {"enabled": True, "max_bars": 3}
    p = Position("X", 1, 100, 96, 4, "t", highest=100, strategy="lateral")
    c = pd.Series({"open": 100, "high": 101, "low": 99.5, "close": 100.5, "atr": 1.0, "ema_mid": 0, "bbm": 102})
    assert manage_position(p, c, "LATERAL", cfg) == [] and p.bars == 1          # ainda abaixo da média
    c2 = c.copy(); c2["close"] = 102.5
    acts = manage_position(p, c2, "LATERAL", cfg)
    assert acts[0].reason == "voltou à média" and acts[0].price == 102.5
    p = Position("X", 1, 100, 96, 4, "t", highest=100, strategy="lateral")
    for _ in range(2): manage_position(p, c, "LATERAL", cfg)
    assert manage_position(p, c, "LATERAL", cfg)[0].reason == "tempo esgotado"
    p = Position("X", 1, 100, 96, 4, "t", highest=100, strategy="lateral")
    c3 = c.copy(); c3["low"] = 95
    assert manage_position(p, c3, "LATERAL", cfg)[0].reason == "stop"


def test_backtest_runs_lateral_strategy_only_in_sideways(synth, cfg):
    from bot.strategy import lateral_prefilter
    cfg["lateral"] = {"enabled": True}
    flat, _ = make(synth, cfg, 0.0, n=4000, seed=11)
    flat["trend"] = "LATERAL"
    r = run({"F/USDT": flat}, cfg, 1000)
    lat = [t for t in r.trades if t.features.get("estrategia") == "lateral"]
    assert lat, "esperava operações de lateralização em mercado lateral"
    up = flat.copy(); up["trend"] = "ALTA"
    assert not lateral_prefilter(up, cfg).any()                                   # nunca em tendência de alta


def test_trader_opens_lateral_position_when_enabled(synth, cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from bot.demo import resample
    cfg["lateral"] = {"enabled": True}
    cfg["symbols"] = ["F/USDT"]
    cfg["trend_sleeve"]["enabled"] = False
    e = synth(3000, H1, 0.0, 11)
    br = FakeBroker(e, resample(e, 4))
    import bot.trader as T
    real_prepare = T.prepare
    def lateral_prepare(a, b, c):
        df = real_prepare(a, b, c); df["trend"] = "LATERAL"; return df
    monkeypatch.setattr(T, "prepare", lateral_prepare)
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"))
    assert tr.shadow is None                       # operando de verdade: sem observação duplicada
    seen = set()
    while br.n < 2900:
        tr.tick(); br.n += 1
        seen |= {p.strategy for p in tr.positions.values()}
        for p in tr.positions.values():
            assert br.stops.get(p.symbol) == p.stop   # sempre protegida
    assert "lateral" in seen


# ---------------- painel ao vivo e radar ----------------
def test_painel_serves_status_and_is_local_only(cfg, tmp_path, monkeypatch):
    import json as _j, urllib.request
    from bot.painel import Painel
    monkeypatch.chdir(tmp_path)
    p = Painel("127.0.0.1", 0)
    from http.server import ThreadingHTTPServer
    p.update({"modo": "paper", "carteira": 100.0})
    # porta 0 = livre; descobre a porta real
    import bot.painel as P
    srv_holder = {}
    orig = P.ThreadingHTTPServer
    class Cap(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k); srv_holder["s"] = self
    monkeypatch.setattr(P, "ThreadingHTTPServer", Cap)
    p.start()
    host, port = srv_holder["s"].server_address
    assert host == "127.0.0.1"
    d = _j.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5).read())
    assert d["carteira"] == 100.0 and "log" in d and "diario" in d
    assert "Central dos bots".encode() in urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read()
    assert b"Bot Hortolani" in urllib.request.urlopen(f"http://127.0.0.1:{port}/bot", timeout=5).read()
    srv_holder["s"].shutdown()


def test_radar_and_snapshot(synth, cfg, tmp_path, monkeypatch):
    from bot.demo import resample
    from bot.notify import Telegram
    monkeypatch.chdir(tmp_path)
    cfg["symbols"] = ["UP/USDT"]; cfg["trend_sleeve"]["enabled"] = False
    e = synth(2500, H1, 0.0008, 3)
    br = FakeBroker(e, resample(e, 4)); br.n = 1500
    api = FakeTelegramAPI([_upd(1, 7, "/radar")])
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"), tg=Telegram("t", "7", post=api))
    tr.tick()
    r = tr.state["radar"]["UP/USDT"]
    assert r["regras_total"] >= 10 and 0 <= r["regras_ok"] <= r["regras_total"] and r["tendencia"] in ("ALTA", "BAIXA", "LATERAL")
    tr.handle_commands()
    assert "Radar" in api.sent[-1] and "UP" in api.sent[-1]
    snap = tr.snapshot()
    assert snap["radar"] and snap["carteira"] > 0


# ---------------- orçamento no modo live ----------------
class FakeCCXT:
    def __init__(self, free=10_000.0):
        self.free, self.orders, self.n = free, {}, 0
    def load_markets(self): pass
    def market(self, s): return {"limits": {"cost": {"min": 5}}}
    def amount_to_precision(self, s, q): return q
    def price_to_precision(self, s, p): return p
    def fetch_balance(self): return {"free": {"USDT": self.free}, "total": {}}
    def create_order(self, sym, typ, side, qty, price=None, params=None):
        self.n += 1; oid = str(self.n); cost = qty * 100.0
        st = "open" if typ == "STOP_LOSS_LIMIT" else "closed"
        self.orders[oid] = {"id": oid, "status": st, "filled": qty if st == "closed" else 0, "average": 100.0,
                            "price": 100.0, "cost": cost if st == "closed" else 0, "fees": []}
        return {"id": oid}
    def fetch_order(self, oid, sym): return self.orders[oid]
    def cancel_order(self, oid, sym): self.orders[oid]["status"] = "canceled"


def test_live_budget_limits_money_used(cfg):
    from bot.exchange import LiveBroker
    cfg["live"] = {"budget_usdt": 100}
    st = {}
    ex = FakeCCXT(free=10_000)
    b = LiveBroker(cfg, ex, ex, st)
    assert b.usdt_free() == 100.0                     # conta tem 10 mil, bot enxerga só 100
    b.buy("BTC/USDT", 0.3)                            # gasta 30
    assert abs(b.usdt_free() - 70.0) < 1e-9
    b.sell("BTC/USDT", 0.1)                           # recebe 10
    assert abs(b.usdt_free() - 80.0) < 1e-9
    oid = b.place_stop("BTC/USDT", 0.2, 95.0)
    ex.orders[oid].update(status="closed", filled=0.2, cost=19.0)   # stop executou na corretora
    assert b.stop_filled("BTC/USDT", oid, 95.0)[0] and abs(b.usdt_free() - 99.0) < 1e-9
    ex.free = 50.0
    assert b.usdt_free() == 50.0                      # nunca mais do que existe de verdade
    b2 = LiveBroker({**cfg, "live": {}}, ex, ex, {})
    assert b2.usdt_free() == 50.0                     # sem orçamento: usa a conta


def test_short_history_never_trades(synth, cfg):
    from bot.strategy import SEM_DADOS, lateral_prefilter, prefilter
    cfg["lateral"] = {"enabled": True}
    e = synth(260, H1, 0.0, 5)                        # pouco histórico (como a testnet)
    from bot.demo import resample
    df = prepare(e, resample(e, 4), cfg)
    assert (df["trend"] == SEM_DADOS).all()           # sem EMA200 diária: não é "lateral", é "sem dados"
    assert not lateral_prefilter(df, cfg).any() and not prefilter(df, cfg).any()


def test_config_ativo_inherits_and_separates(cfg, tmp_path, monkeypatch):
    from pathlib import Path
    from bot.__main__ import load_config
    from bot.notify import Telegram
    root = Path(__file__).resolve().parents[1]
    a = load_config(str(root / "config_ativo.yaml"))
    base = load_config(str(root / "config.yaml"))
    assert a["instancia"] == "ativo" and len(a["symbols"]) == 16 and a["lateral"]["enabled"]
    assert a["risk"]["risk_per_trade"] == base["risk"]["risk_per_trade"]      # herdado
    assert a["fees"] == base["fees"] and a["painel"]["port"] != base["painel"]["port"]
    monkeypatch.chdir(tmp_path)
    a["mode"] = "paper"
    api = FakeTelegramAPI([_upd(1, 7, "/status")])
    tr = Trader(a, SleeveBroker(), {}, str(tmp_path / "s.json"), tg=Telegram("t", "7", post=api))
    assert tr.origem == "paper-ativo"
    tr.handle_commands()
    assert api.sent == []                                                      # não disputa os comandos


# ---------------- termômetro do mercado ----------------
def _tdf(trends, close=100.0, ema_mid=90.0):
    import pandas as pd
    n = len(trends)
    return pd.DataFrame({"trend": trends, "close": [close] * n, "ema_mid": [ema_mid] * n,
                         "close_ts": [1000 * (i + 1) for i in range(n)]})


def test_termometro_nota_e_escala(cfg):
    from bot import regime
    dfs = {"BTC/USDT": _tdf(["ALTA"]), "ETH/USDT": _tdf(["BAIXA"]), "SOL/USDT": _tdf(["SEM_DADOS"])}
    t = regime.nota_atual(dfs, None)
    # amplitude 1/2 (SEM_DADOS não conta) -> 25 + BTC em alta 30 + BTC > EMA50 20 = 75
    assert t["nota"] == 75 and t["moedas"] == 2 and t["rotulo"].startswith("favorável")
    low = regime.nota_atual({"BTC/USDT": _tdf(["BAIXA"], 80), "ETH/USDT": _tdf(["BAIXA"])}, None)
    assert low["nota"] == 0 and "risk-off" in low["rotulo"]
    cfg["termometro"] = {"enabled": True, "limite": 40, "fator": 0.5}
    assert regime.escala(cfg, 10) == 0.5 and regime.escala(cfg, 40) == 1.0 and regime.escala(cfg, None) == 1.0
    cfg["termometro"]["enabled"] = False
    assert regime.escala(cfg, 10) == 1.0


def test_termometro_serie_igual_a_nota_atual():
    from bot import regime
    dfs = {"BTC/USDT": _tdf(["BAIXA", "ALTA"]), "ETH/USDT": _tdf(["ALTA", "ALTA"])}
    s = regime.serie(dfs)
    assert round(s.iloc[-1]) == regime.nota_atual(dfs, None)["nota"] == 100
    assert round(s.iloc[0]) == 45      # 50%*0,5 + 0 + 20


def test_termometro_reduz_risco_no_backtest(synth, cfg):
    from bot.backtest import run
    from bot.data import prepare
    from bot.demo import resample
    e = synth(3000, H1, 0.0008, 3)
    data = {"UP/USDT": prepare(e, resample(e, 4), cfg)}
    cfg["termometro"] = {"enabled": False}
    a = run(data, cfg, 1000.0)
    cfg["termometro"] = {"enabled": True, "limite": 101, "fator": 0.5}     # sempre "defensivo"
    b = run(data, cfg, 1000.0)
    assert a.trades and len(a.trades) == len(b.trades)
    assert sum(t.qty for t in b.trades) < sum(t.qty for t in a.trades)


def test_termometro_no_status_e_painel(synth, cfg, tmp_path, monkeypatch):
    from bot.demo import resample
    monkeypatch.chdir(tmp_path)
    cfg["symbols"] = ["UP/USDT"]; cfg["trend_sleeve"]["enabled"] = False
    cfg["termometro"] = {"enabled": True, "limite": 101, "fator": 0.5}
    e = synth(2500, H1, 0.0008, 3)
    br = FakeBroker(e, resample(e, 4)); br.n = 1500
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"))
    tr.tick()
    assert 0 <= tr.state["termometro"]["nota"] <= 100
    assert "Termômetro" in tr.status_text() and "50%" in tr.status_text()
    assert tr.snapshot()["termometro"]["risco"] == 0.5


# ---------------- padrões de gráfico e bot aprendiz ----------------
def _velas(rows):
    import pandas as pd
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    df["volume"] = 1.0; df["vol_ma"] = 1.0; df["atr"] = 1.0; df["rsi"] = 50.0; df["ema_slow"] = 0.0
    return df


def test_padroes_de_candle():
    from bot.padroes import add_padroes, presentes
    df = add_padroes(_velas([[10, 10.2, 8.8, 9.0], [8.9, 10.6, 8.8, 10.5]]))      # vermelho e verde que engole
    assert "engolfo_alta" in presentes(df, 1)
    df = add_padroes(_velas([[10, 10.1, 7.0, 9.9]]))                                # sombra inferior longa
    assert "martelo" in presentes(df, 0) and "estrela_cadente" not in presentes(df, 0)
    df = add_padroes(_velas([[10, 11, 9, 10.01]]))
    assert "doji" in presentes(df, 0)


def test_padroes_sem_olhar_o_futuro(synth, cfg):
    from bot.data import prepare
    from bot.demo import resample
    e = synth(1500, H1, 0.0005, 5)
    full = prepare(e, resample(e, 4), cfg)
    cut = prepare(e.iloc[:1000].reset_index(drop=True), resample(e.iloc[:1000].reset_index(drop=True), 4), cfg)
    cols = [c for c in full.columns if c.startswith("pad_")]
    assert len(cols) == 17
    assert (full[cols].iloc[:990].to_numpy() == cut[cols].iloc[:990].to_numpy()).all()


def test_aprendiz_opera_mais_e_grava_setup_padroes_e_tf(synth, cfg):
    from bot.backtest import run
    from bot.data import prepare
    from bot.demo import resample
    e = synth(3000, H1, 0.0003, 7)
    data = {"UP/USDT": prepare(e, resample(e, 4), cfg)}
    base = run(data, cfg, 1000.0)
    cfg["exploracao"] = {"enabled": True}
    cfg["risk"].update({"exit_mode": "alvo", "target_r": 2.0, "max_bars": 18, "trend_exit": False})
    ap = run(data, cfg, 1000.0)
    assert len(ap.trades) > len(base.trades) * 3
    setups = {t.features.get("estrategia") for t in ap.trades}
    assert setups & {"rompimento", "reversao_rsi", "padrao_suporte", "divergencia", "pullback_livre"}
    t = next(t for t in ap.trades if t.features.get("estrategia") not in ("tendencia", "lateral"))
    assert isinstance(t.features["padroes"], list) and t.features["tf"] == "1h"
    assert all(("tempo" in x.reasons) or ("alvo" in x.reasons) or ("stop" in x.reasons) or ("média" in x.reasons)
               or ("fim" in x.reasons) for x in ap.trades)


def test_aprendiz_nunca_roda_em_live(cfg, monkeypatch, tmp_path):
    import bot.__main__ as m
    monkeypatch.chdir(tmp_path)
    cfg["exploracao"] = {"enabled": True}
    monkeypatch.setattr(m, "single_instance", lambda *_: None)
    monkeypatch.setattr(m, "check_env_file", lambda: None)
    with pytest.raises(SystemExit) as e:
        m.cmd_run(cfg, "live")
    assert "PAPER" in str(e.value)


def test_configs_aprendiz_herdam_e_separam():
    from bot.__main__ import load_config
    vistos = set()
    for f, tf in (("config_aprendiz.yaml", "4h"), ("config_aprendiz_2h.yaml", "2h"),
                  ("config_aprendiz_1h.yaml", "1h"), ("config_aprendiz_15m.yaml", "15m")):
        c = load_config(str(ROOT / f))
        assert c["timeframes"]["entry"] == tf and c["exploracao"]["enabled"] and not c["trend_sleeve"]["enabled"]
        assert c["risk"]["risk_per_trade"] == 0.005 and c["telegram"]["comandos"] is False
        vistos.add((c["instancia"], c["painel"]["port"]))
    assert len({i for i, _ in vistos}) == 4 and len({p for _, p in vistos}) == 4


def test_telegram_so_erros():
    import logging
    from bot.notify import Telegram, TelegramLogHandler
    api = FakeTelegramAPI([])
    h = TelegramLogHandler(Telegram("t", "7", post=api), "[X] ", so_erros=True)
    h.emit(logging.LogRecord("bot", logging.INFO, "", 0, "COMPRA BTC/USDT", None, None))
    assert not [m for m in api.sent if "COMPRA" in m]
    h.emit(logging.LogRecord("bot", logging.ERROR, "", 0, "falhou", None, None))
    assert any("ERRO" in m for m in api.sent)


def test_capital_fixo_nao_encolhe(cfg):
    cfg["risk"]["capital_fixo"] = 1000
    a = position_size(500, 100, 95, cfg)
    b = position_size(5000, 100, 95, cfg)
    assert a == b > 0



# ---------------- Central (todos os bots numa tela) ----------------
def _servir(monkeypatch, painel):
    import bot.painel as P
    holder = {}
    orig = P.ThreadingHTTPServer
    class Cap(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k); holder["s"] = self
    monkeypatch.setattr(P, "ThreadingHTTPServer", Cap)
    painel.start()
    monkeypatch.setattr(P, "ThreadingHTTPServer", orig)
    return holder["s"]


def _snap(carteira, inicial, ops, setups, aprendiz=False):
    return {"modo": "paper", "carteira": carteira, "inicial": inicial, "aprendiz": aprendiz, "posicoes": [],
            "timeframes": {"entry": "4h", "trend": "1d"}, "equity_hist": [[1, inicial], [2, carteira]],
            "desempenho": {"ops": ops, "realizado": carteira - inicial - 1, "acerto": 0.5, "media_r": 0.1,
                           "hoje_ops": 1, "hoje_pnl": 0.5, "por_setup": setups, "por_padrao": {}}}


def test_central_junta_bots_lucro_e_ranking(monkeypatch, tmp_path):
    import json as _j, urllib.request, urllib.error
    from bot.painel import Painel
    monkeypatch.chdir(tmp_path)
    ap = Painel("127.0.0.1", 0, "aprendiz-4h")
    ap.update(_snap(9950.0, 10000.0, 40, {"rompimento": {"ops": 30, "ganhos": 15, "soma_r": 6.0, "pnl": 30.0},
                                           "padrao_suporte": {"ops": 10, "ganhos": 2, "soma_r": -5.0, "pnl": -25.0}}, True))
    s_ap = _servir(monkeypatch, ap)
    url_ap = "http://127.0.0.1:%d" % s_ap.server_address[1]
    main = Painel("127.0.0.1", 0, "principal", {"aprendiz-4h": url_ap, "aprendiz-1h": "http://127.0.0.1:9"})
    main.update(_snap(112.0, 100.0, 5, {"tendencia": {"ops": 5, "ganhos": 3, "soma_r": 2.0, "pnl": 12.0}}))
    s_m = _servir(monkeypatch, main)
    base = "http://127.0.0.1:%d" % s_m.server_address[1]
    c = _j.loads(urllib.request.urlopen(base + "/api/central", timeout=15).read())
    bots = {b["id"]: b for b in c["bots"]}
    assert bots["principal"]["lucro"] == 12.0 and abs(bots["principal"]["lucro_pct"] - 0.12) < 1e-9
    assert bots["principal"]["aberto"] == 1.0 and bots["aprendiz-4h"]["lucro"] == -50.0
    assert bots["aprendiz-1h"]["online"] is False                      # fora do ar não derruba a Central
    assert [x["nome"] for x in c["setups"]][:2] == ["tendencia", "rompimento"]
    assert c["setups"][-1]["nome"] == "padrao_suporte"
    # detalhes de outro bot passam pelo principal (um túnel só)
    d = _j.loads(urllib.request.urlopen(base + "/api/status?b=aprendiz-4h", timeout=10).read())
    assert d["carteira"] == 9950.0
    # só bots da lista: nada de buscar endereços vindos do navegador
    try:
        urllib.request.urlopen(base + "/api/status?b=http://exemplo.com", timeout=5)
        assert False
    except urllib.error.HTTPError as e:
        assert e.code == 404
    s_ap.shutdown(); s_m.shutdown()


def test_snapshot_tem_lucro_e_desempenho(synth, cfg, tmp_path, monkeypatch):
    from bot.demo import resample
    from bot.learn import registrar
    monkeypatch.chdir(tmp_path)
    cfg["symbols"] = ["UP/USDT"]; cfg["trend_sleeve"]["enabled"] = False
    e = synth(2500, H1, 0.0008, 3)
    br = FakeBroker(e, resample(e, 4)); br.n = 1500
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"))
    registrar({"origem": "paper", "simbolo": "UP/USDT", "fechada": "2099-01-01T00:00:00", "pnl": 2.0, "r": 1.0,
               "features": {"estrategia": "rompimento", "padroes": ["rompimento_20"]}})
    registrar({"origem": "paper", "simbolo": "UP/USDT", "fechada": "2099-01-01T00:00:00", "pnl": -1.0, "r": -0.5,
               "features": {"estrategia": "rompimento", "padroes": []}})
    registrar({"origem": "outro-bot", "simbolo": "UP/USDT", "pnl": 99.0, "r": 9.0, "features": {}})
    snap = tr.snapshot()
    dz = snap["desempenho"]
    assert snap["inicial"] == cfg["paper"]["initial_balance"]
    assert dz["ops"] == 2 and dz["realizado"] == 1.0 and dz["acerto"] == 0.5 and dz["media_r"] == 0.25
    assert dz["por_setup"]["rompimento"]["ops"] == 2 and dz["por_padrao"]["rompimento_20"]["ganhos"] == 1


def test_paper_stop_executa_no_preco_do_stop(cfg):
    from bot.exchange import PaperBroker
    class M:
        p = 99.8
        def load_markets(self): pass
        def fetch_ticker(self, s): return {"last": self.p}
    m = M(); b = PaperBroker(cfg, m, {})
    assert b.stop_filled("X/USDT", "id", 100.0)[:2] == (True, 100.0)      # passou um pouco: sai no stop
    m.p = 98.0
    assert b.stop_filled("X/USDT", "id", 100.0)[:2] == (True, 98.0)       # gap além do limite: sai pior
    m.p = 101.0
    assert b.stop_filled("X/USDT", "id", 100.0)[0] is False


def test_comando_central_no_telegram(synth, cfg, tmp_path, monkeypatch):
    from bot.demo import resample
    from bot.notify import Telegram
    from bot.painel import Painel
    monkeypatch.chdir(tmp_path)
    cfg["symbols"] = ["UP/USDT"]; cfg["trend_sleeve"]["enabled"] = False
    e = synth(2500, H1, 0.0008, 3)
    br = FakeBroker(e, resample(e, 4)); br.n = 1500
    api = FakeTelegramAPI([_upd(1, 7, "/central")])
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"), tg=Telegram("t", "7", post=api),
                painel=Painel("127.0.0.1", 0, "principal", {"aprendiz-1h": "http://127.0.0.1:9"}))
    tr.tick()
    tr.handle_commands()
    txt = api.sent[-1]
    assert "Central dos bots" in txt and "Principal" in txt and "USDT" in txt and "fora do ar" in txt


def test_cartoes_do_telegram():
    from bot import mensagens as m
    cfg = {"instancia": "aprendiz-1h", "mode": "paper", "risk": {"exit_mode": "alvo", "target_r": 2.0}}
    c = m.compra(cfg, "DOT/USDT", "rompimento", 0.8424, 0.8104, 148.38, 0.9064, ["rompimento_20", "volume_explosivo"])
    assert "<b>COMPRA DOT</b>" in c and "Aprendiz 1h" in c and "<code>0,8424</code>" in c and "−3,8%" in c
    assert "Alvo" in c and "Risco 4,75 USDT" in c and "volume 2×" in c
    f = m.fechou(cfg, "DOGE/USDT", "reversao_rsi", 0.0638, 0.066, 8.99, 2.42, "alvo 2.0R", "2026-01-01T00:00:00+00:00")
    assert f.startswith("✅ <b>GANHO DOGE") and "+8,99 USDT" in f and "saiu no alvo" in f
    p = m.fechou({"mode": "live", "testnet": False}, "BTC/USDT", "tendencia", 100, 95, -5, -1.0, "stop", "x")
    assert p.startswith("❌") and "DINHEIRO REAL" in p and "Bot principal" in p
    assert m.num(2135.58) == "2.135,58" and m.num(1.5) == "1,50"
    assert "&lt;" in m.compra(cfg, "<X>/USDT", "rompimento", 1, 0.9, 1, None, [])     # nada vira HTML sem querer


def test_cartao_mostra_trava_em_pct_e_em_r():
    from bot import mensagens as m
    # trava em %: em +5% o stop sobe para +5% -> preço 105
    pct = {"risk": {"exit_mode": "trailing", "trava_gatilho": 0.05, "trava_lucro": 0.05}}
    c = m.compra(pct, "BTC/USDT", "tendencia", 100, 96, 1, None, [])
    assert "em +5% o stop sobe para +5%" in c and "<code>105,00</code>" in c
    # trava em R (risco 4): em +1,5R (=+6%) o stop sobe para +1R (=+4%) -> preço 104; o % do trava_gatilho é ignorado
    em_r = {"risk": {"exit_mode": "trailing", "trava_gatilho": 0.05, "trava_r": 1.5, "trava_r_lucro": 1.0}}
    c = m.compra(em_r, "BTC/USDT", "tendencia", 100, 96, 1, None, [])
    assert "em +1,5R (+6%) o stop sobe para +1R (+4%)" in c and "<code>104,00</code>" in c and "+5%" not in c
    # trava em R sem trava_gatilho também aparece; lateral e trava desligada não mostram nada
    so_r = {"risk": {"exit_mode": "trailing", "trava_r": 2.0}}
    assert "em +2R (+8%) o stop sobe para +2R (+8%)" in m.compra(so_r, "BTC/USDT", "tendencia", 100, 96, 1, None, [])
    assert "Trava" not in m.compra(em_r, "BTC/USDT", "lateral", 100, 96, 1, None, [])
    assert "Trava" not in m.compra({"risk": {"exit_mode": "trailing"}}, "BTC/USDT", "tendencia", 100, 96, 1, None, [])


def test_compra_e_fechamento_mandam_um_cartao_cada(synth, cfg, tmp_path, monkeypatch):
    from bot.demo import resample
    from bot.notify import Telegram
    from bot.strategy import Position
    monkeypatch.chdir(tmp_path)
    cfg["symbols"] = ["UP/USDT"]; cfg["trend_sleeve"]["enabled"] = False
    e = synth(2500, H1, 0.0008, 3)
    br = FakeBroker(e, resample(e, 4)); br.n = 1500
    api = FakeTelegramAPI([])
    tr = Trader(cfg, br, {}, str(tmp_path / "s.json"), tg=Telegram("t", "7", post=api))
    pos = Position("UP/USDT", 1.0, 100.0, 95.0, 5.0, "2026-01-01T00:00:00+00:00", cost=100.1, proceeds=104.9,
                   strategy="rompimento", reasons=["alvo 2.0R"])
    tr.positions["UP/USDT"] = pos
    tr._close("UP/USDT", pos, "alvo 2.0R")
    cartoes = [m for m in api.sent if "GANHO" in m or "PERDA" in m]
    assert len(cartoes) == 1 and "UP" in cartoes[0] and "Rompimento" in cartoes[0]


def test_resultado_por_fase_do_mercado(synth, cfg, tmp_path, monkeypatch):
    from bot import regime
    from bot.demo import resample
    from bot.learn import registrar
    from bot.painel import ranking
    assert [regime.fase(n) for n in (5, 25, 50, 90, None)] == ["queda_forte", "defensivo", "neutro", "alta", None]
    monkeypatch.chdir(tmp_path)
    cfg["symbols"] = ["UP/USDT"]; cfg["trend_sleeve"]["enabled"] = False
    e = synth(2500, H1, 0.0008, 3)
    tr = Trader(cfg, FakeBroker(e, resample(e, 4)), {}, str(tmp_path / "s.json"))
    for r, nota in ((-1.0, 5), (-1.0, 8), (2.0, 75)):
        registrar({"origem": "paper", "simbolo": "UP/USDT", "fechada": "2099-01-01", "pnl": r, "r": r,
                   "features": {"estrategia": "rompimento", "termometro": nota}})
    pf = tr.snapshot()["desempenho"]["por_fase"]
    assert pf["queda_forte"]["ops"] == 2 and pf["rompimento|alta"]["soma_r"] == 2.0
    rk = {x["nome"]: x for x in ranking([{"tf": "4h", "id": "p", "por_fase": pf}], "por_fase")}
    assert rk["rompimento|queda_forte"]["media_r"] == -1.0 and rk["alta"]["acerto"] == 1.0


def test_cofre_pela_media_de_50_dias(cfg):
    import pandas as pd
    from bot.sleeve import daily_trends
    n = 120
    sobe = list(range(100, 100 + n))                       # sobe sempre: acima da média
    cai = list(range(300, 300 - n, -1))                    # cai sempre: abaixo da média
    mk = lambda c: pd.DataFrame({"ts": [i * 86_400_000 for i in range(n)], "open": c, "high": c, "low": c,
                                 "close": c, "volume": [1.0] * n})
    cfg["trend_sleeve"].update({"sinal": "media", "media_dias": 50})
    t = daily_trends({"A": mk(sobe), "B": mk(cai)}, cfg)
    assert t["A"].iloc[10] == "SEM_DADOS" and t["A"].iloc[-1] == "ALTA" and t["B"].iloc[-1] == "BAIXA"
    cfg["trend_sleeve"]["sinal"] = "tendencia"
    assert daily_trends({"A": mk(sobe)}, cfg)["A"].iloc[-1] in ("ALTA", "SEM_DADOS", "LATERAL")


def test_historico_junta_todos_os_bots(monkeypatch, tmp_path):
    import json as _j, urllib.request, urllib.error
    from bot.learn import registrar
    from bot.painel import Painel
    d1, d2 = tmp_path / "a", tmp_path / "b"
    d1.mkdir(); d2.mkdir()
    monkeypatch.chdir(d2)
    registrar({"origem": "paper-aprendiz-4h", "simbolo": "ETH/USDT", "fechada": "2026-11-02", "pnl": 3, "r": 1,
               "features": {"estrategia": "rompimento", "termometro": 70}})
    ap = Painel("127.0.0.1", 0, "aprendiz-4h"); s_ap = _servir(monkeypatch, ap)
    monkeypatch.chdir(d1)
    registrar({"origem": "paper", "simbolo": "BTC/USDT", "fechada": "2026-11-01", "pnl": -1, "r": -1, "features": {}})
    main = Painel("127.0.0.1", 0, "principal", {"aprendiz-4h": "http://127.0.0.1:%d" % s_ap.server_address[1]})
    s_m = _servir(monkeypatch, main)
    base = "http://127.0.0.1:%d" % s_m.server_address[1]
    h = _j.loads(urllib.request.urlopen(base + "/api/historico", timeout=10).read())
    assert [o["simbolo"] for o in h["operacoes"]] == ["ETH/USDT", "BTC/USDT"]       # mais recente primeiro
    assert h["operacoes"][0]["bot"] == "aprendiz-4h" and h["operacoes"][0]["setup"] == "rompimento"
    assert "Histórico de operações".encode() in urllib.request.urlopen(base + "/historico", timeout=5).read()
    mesa = urllib.request.urlopen(base + "/mesa", timeout=5).read()
    assert "Mesa dos Robôs".encode() in mesa and b"/api/sala" in mesa and b"<script src" not in mesa
    assert b'import * as THREE from "three"' in mesa and b"/static/3d/three.module.min.js" in mesa
    js = urllib.request.urlopen(base + "/static/3d/OrbitControls.js", timeout=5)
    assert js.headers["Content-Type"].startswith("application/javascript") and b"OrbitControls" in js.read()
    try:
        urllib.request.urlopen(base + "/static/3d/../painel.py", timeout=5); assert False
    except urllib.error.HTTPError as e:
        assert e.code == 404
    sala = _j.loads(urllib.request.urlopen(base + "/api/sala", timeout=10).read())
    rel = urllib.request.urlopen(base + "/api/relatorio?pedido=teste", timeout=10).read().decode()
    assert "Auditoria da Nina" in rel and "teste" in rel and "aprendiz-4h" in rel
    assert "dias" in _j.loads(urllib.request.urlopen(base + "/api/relatorios", timeout=5).read())
    try:
        urllib.request.urlopen(base + "/api/relatorio?dia=../config", timeout=5); assert False
    except urllib.error.HTTPError as e:
        assert e.code == 404
    assert [b["id"] for b in sala["bots"]] == ["principal", "aprendiz-4h"]
    s_ap.shutdown(); s_m.shutdown()


def test_setup_capitulacao(cfg):
    import pandas as pd
    from bot.exploracao import mascaras
    n = 60
    c = [100.0] * n
    c[50] = 88.0                                         # dia de pânico: -12%
    df = pd.DataFrame({"close": c, "open": c, "rsi": [50.0] * n})
    df.loc[50, "rsi"] = 18.0
    cfg["exploracao"] = {"enabled": True, "setups": ["capitulacao"], "capitulacao_queda": 0.10, "capitulacao_rsi": 25}
    m = mascaras(df, cfg)["capitulacao"]
    assert m[50] and m.sum() == 1
    df.loc[50, "rsi"] = 40.0                             # caiu, mas sem pânico no RSI: não compra
    assert mascaras(df, cfg)["capitulacao"].sum() == 0



def test_filtro_btc_so_nos_setups_listados(cfg):
    import pandas as pd
    from bot.exploracao import mascaras
    n = 60
    c = [100.0] * n
    c[50] = 88.0
    df = pd.DataFrame({"close": c, "open": c, "rsi": [50.0] * n, "btc_trend": ["BAIXA"] * n})
    df.loc[50, "rsi"] = 18.0
    cfg["exploracao"] = {"enabled": True, "setups": ["capitulacao"], "capitulacao_queda": 0.10, "capitulacao_rsi": 25}
    assert mascaras(df, cfg)["capitulacao"].sum() == 1          # sem a lista: não filtra
    cfg["exploracao"]["filtro_btc"] = ["capitulacao"]
    assert mascaras(df, cfg)["capitulacao"].sum() == 0          # BTC em queda: barra
    df["btc_trend"] = "LATERAL"
    assert mascaras(df, cfg)["capitulacao"].sum() == 1          # BTC fora de queda: libera


def test_freio_panico_poupa_a_capitulacao(cfg):
    import pandas as pd
    from bot.data import attach_btc_trend
    from bot.exploracao import mascaras
    n = 80
    h = 3_600_000
    btc = pd.DataFrame({"close_ts": [i * h for i in range(n)], "trend": ["BAIXA"] * n,
                        "close": [100.0] * 60 + [85.0] * 20})          # tombo de 15% na hora 60
    c = [100.0] * n
    c[70] = 88.0
    df = pd.DataFrame({"close_ts": [i * h for i in range(n)], "close": c, "open": c, "rsi": [50.0] * n})
    df.loc[70, "rsi"] = 18.0
    df = attach_btc_trend(df, btc)
    assert abs(df["btc_var24"].iat[70] + 0.15) < 1e-9 and abs(df["btc_var24"].iat[50]) < 1e-9
    cfg["exploracao"] = {"enabled": True, "setups": ["capitulacao"], "capitulacao_queda": 0.10,
                         "capitulacao_rsi": 25, "freio_panico": 0.07}
    assert mascaras(df, cfg)["capitulacao"].sum() == 1               # capitulação não freia
    from bot import exploracao
    freio = exploracao._freio_panico(df, "rompimento", cfg)
    assert not freio[70] and freio[50]                               # os outros setups param no tombo


def test_ranking_forca_poe_quem_mais_subiu_na_frente(cfg):
    import numpy as np
    import pandas as pd
    from bot import ranking
    h = 4 * 3_600_000
    n = 400
    ts = [i * h for i in range(n)]
    sobe = pd.DataFrame({"close_ts": ts, "close": np.linspace(100, 200, n)})
    parada = pd.DataFrame({"close_ts": ts, "close": [100.0] * n})
    assert ranking.nota(sobe, cfg).sum() == 0                     # sem ranking: tudo empatado (ordem da lista)
    cfg["strategy"]["ranking"] = "forca30"
    a, b = ranking.nota(sobe, cfg), ranking.nota(parada, cfg)
    assert a[-1] > b[-1] and np.isneginf(a[0])                    # sem histórico suficiente vai para o fim da fila


def test_checklist_do_plano_na_auditoria():
    import pandas as pd
    from bot.painel import plano_checklist
    from bot.trader import dias_em_alta
    h = 4 * 3_600_000
    df = pd.DataFrame({"close_ts": [i * h for i in range(120)], "trend": ["BAIXA"] * 30 + ["ALTA"] * 90})
    assert dias_em_alta(df) == 15.0                                  # 90 candles de 4h
    df.loc[119, "trend"] = "LATERAL"
    assert dias_em_alta(df) == 0.0
    ops = [{"bot": "principal", "fechada": "2026-12-10T00:00:00+00:00"}] * 20 + [{"bot": "aprendiz-4h", "fechada": "2026-12-10"}]
    txt = "\n".join(plano_checklist({"btc_alta_dias": 15.0}, ops, 0))
    assert txt.count("✅") == 3 and "20 operações" in txt
    txt = "\n".join(plano_checklist({"btc_alta_dias": 3}, ops[:5], 2))
    assert "✅" not in txt and "(precisa 14)" in txt


def test_max_de_treino_so_na_testnet_e_desligado_por_padrao():
    import yaml
    from bot.__main__ import load_config
    c = load_config(str(ROOT / "config_testnet.yaml"))
    assert c["testnet"] is True and c["instancia"] == "max-testnet" and c["telegram"]["comandos"] is False
    assert not c["painel"].get("outros") and c["secretaria"]["enabled"] is False
    assert c["symbols"] == load_config(str(ROOT / "config.yaml"))["symbols"]       # as mesmas regras e moedas do Max
    sv = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["max-testnet"]
    env = " ".join(sv["environment"])
    assert sv["profiles"] == ["testnet"] and "TESTNET_API_KEY" in env and "CONFIRMO_OPERAR_DINHEIRO_REAL=NAO" in env

def test_config_capitulacao_so_paper_e_sem_tendencia():
    from bot.__main__ import load_config
    c = load_config(str(ROOT / "config_aprendiz_capitulacao.yaml"))
    assert c["exploracao"]["enabled"] and c["exploracao"]["setups"] == ["capitulacao"]
    assert c["strategy"]["tendencia"] is False and c["risk"]["max_bars"] == 6 and c["timeframes"]["entry"] == "4h"
    assert c["risk"]["stop_min_atr"] == 4.0 and c["exploracao"]["capitulacao_queda"] == 0.05


def test_taxas_por_operacao(cfg, tmp_path, monkeypatch):
    import json as _j
    from bot.exchange import PaperBroker
    from bot.learn import DIARIO
    from bot.mensagens import fechou
    from bot.strategy import Position
    monkeypatch.chdir(tmp_path)
    class M:
        p = 100.0
        def load_markets(self): pass
        def fetch_ticker(self, s): return {"last": self.p}
        def market(self, s): return {"limits": {"cost": {"min": 5}}}
        def amount_to_precision(self, s, q): return q
    m = M(); b = PaperBroker(cfg, m, {})
    tr = Trader(cfg, b, {}, str(tmp_path / "s.json"))
    filled, avg, cost = b.buy("X/USDT", 1.0)
    pos = Position("X/USDT", filled, avg, 90.0, avg - 90.0, "2026-01-01T00:00:00+00:00", cost=cost, taxas=cost - filled * avg)
    tr.positions["X/USDT"] = pos
    m.p = 110.0
    tr._sell("X/USDT", pos, pos.qty, "alvo 2.0R")
    j = _j.loads(DIARIO.read_text().splitlines()[-1])
    fee = cfg["fees"]["taker"]
    assert abs(j["taxas"] - (avg * fee + 110 * (1 - cfg["fees"]["slippage"]) * fee)) < 1e-6
    assert abs(j["pnl"] + j["taxas"] - (110 * (1 - cfg["fees"]["slippage"]) - avg)) < 1e-6      # bruto - taxas = líquido
    assert "Taxas 0,21 USDT" in fechou(cfg, "X/USDT", "rompimento", 100, 110, 9.6, 1.0, "alvo", "x", 0.21)


def test_desconto_bnb_na_config(tmp_path):
    from bot.__main__ import load_config
    c = load_config(str(ROOT / "config.yaml"))
    assert c["fees"]["pagar_com_bnb"] and c["fees"]["taker"] == 0.00075 and c["fees"]["taxa_sem_bnb"] == 0.001
    a = load_config(str(ROOT / "config_aprendiz.yaml"))                  # herda: aplica uma vez só
    assert a["fees"]["taker"] == 0.00075
    (tmp_path / "base.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "f.yaml").write_text("herda: base.yaml\nfees:\n  pagar_com_bnb: false\n", encoding="utf-8")
    assert load_config(str(tmp_path / "f.yaml"))["fees"]["taker"] == 0.001   # desligado no filho: taxa normal


def test_live_taxa_em_bnb_entra_no_custo(cfg):
    from bot.exchange import LiveBroker
    class EX:
        def load_markets(self): pass
        def fetch_ticker(self, s): return {"last": 600.0 if s == "BNB/USDT" else 100.0}
        def amount_to_precision(self, s, q): return q
        def create_order(self, *a, **k): return {"id": "1"}
        def fetch_order(self, oid, s):
            return {"filled": 1.0, "average": 100.0, "price": 100.0, "cost": 100.0,
                    "fees": [{"currency": "BNB", "cost": 0.000125}]}          # 0,075% de 100 USDT em BNB
    b = LiveBroker(cfg, EX(), EX(), {})
    q, avg, custo = b.buy("X/USDT", 1.0)
    assert q == 1.0 and abs(custo - 100.075) < 1e-9
    px, got = b.sell("X/USDT", 1.0)
    assert abs(got - 99.925) < 1e-9


def test_live_venda_nao_passa_do_saldo_livre(cfg):
    from bot.exchange import LiveBroker
    class EX:
        vendido = None
        def load_markets(self): pass
        def fetch_ticker(self, s): return {"last": 600.0}
        def amount_to_precision(self, s, q): return q
        def fetch_balance(self): return {"free": {"BNB": 0.0995, "USDT": 0}, "total": {}}
        def create_order(self, sym, typ, side, qty, *a, **k):
            EX.vendido = qty; return {"id": "1"}
        def fetch_order(self, oid, s):
            return {"filled": EX.vendido, "average": 600.0, "price": 600.0, "cost": EX.vendido * 600.0, "fees": []}
    b = LiveBroker(cfg, EX(), EX(), {})
    b.sell("BNB/USDT", 0.1)                      # posição de 0,1 BNB, mas as taxas comeram 0,0005
    assert EX.vendido == 0.0995


def test_lucro_diario_e_variacoes(synth, cfg, tmp_path, monkeypatch):
    from bot.demo import resample
    from bot.painel import _variacoes
    monkeypatch.chdir(tmp_path)
    cfg["symbols"] = ["UP/USDT"]; cfg["trend_sleeve"]["enabled"] = False
    e = synth(2500, H1, 0.0008, 3)
    tr = Trader(cfg, FakeBroker(e, resample(e, 4)), {}, str(tmp_path / "s.json"))
    tr.state["equity_hist"] = [[1_700_000_000 + i * 3600, 100.0 + i] for i in range(60)]   # ~2,5 dias de pontos
    snap = tr.snapshot()
    dias = snap["dias"]
    assert len(dias) >= 3 and dias[0][1] == 100.0                 # abertura do 1º dia recuperada do histórico
    v = _variacoes(110.0, [["2026-01-01", 100.0], ["2026-01-02", 105.0], ["2026-01-03", 108.0]])
    assert v["var_hoje"] == 2.0 and v["var_7d"] == 10.0 and abs(v["var_hoje_pct"] - 2 / 108) < 1e-9
    assert _variacoes(100.0, [])["var_hoje"] is None


def test_trava_de_lucro(cfg):
    """Chegou a +5%: o stop sobe para +5%; se voltou abaixo no mesmo candle, vende na trava."""
    import copy
    from bot.strategy import Position, manage_position
    c = copy.deepcopy(cfg); c["risk"].update(exit_mode="trailing", trava_gatilho=0.05, trava_lucro=0.05, trailing_atr=3.0)
    pos = Position("SOL/USDT", 1.0, 100.0, 95.0, 5.0, "2026-11-01T00:00:00", highest=100.0, strategy="tendencia")
    acts = manage_position(pos, {"open": 101, "high": 106, "low": 100, "close": 105.5, "atr": 4.0, "ema_mid": 90.0}, "ALTA", c)
    assert abs(pos.stop - 105.0) < 1e-9 and pos.qty == 1.0 and any(a.reason == "trava de lucro" for a in acts)
    pos2 = Position("SOL/USDT", 1.0, 100.0, 95.0, 5.0, "2026-11-01T00:00:00", highest=100.0, strategy="tendencia")
    acts = manage_position(pos2, {"open": 101, "high": 106, "low": 100, "close": 103, "atr": 4.0, "ema_mid": 90.0}, "ALTA", c)
    assert pos2.qty == 0 and acts[-1].kind == "sell" and abs(acts[-1].price - 105.0) < 1e-9
    lat = Position("SOL/USDT", 1.0, 100.0, 95.0, 5.0, "2026-11-01T00:00:00", highest=100.0, strategy="lateral")
    c["lateral"] = {**(c.get("lateral") or {}), "max_bars": 99}
    manage_position(lat, {"open": 101, "high": 106, "low": 100, "close": 99, "atr": 4.0, "bbm": 120, "ema_mid": 90.0}, "ALTA", c)
    assert lat.stop == 95.0                                  # lateral não usa a trava


def test_revisao_mensal_agenda_dia_1():
    from datetime import datetime, timezone
    from bot.revisao import proxima, variantes
    assert proxima(datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)).strftime("%d/%m/%Y %H:%M") == "01/12/2026 09:10"
    assert proxima(datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)).strftime("%d/%m/%Y %H:%M") == "01/12/2026 09:10"
    assert proxima(datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)).strftime("%d/%m/%Y") == "01/01/2027"
    nomes = [n for n, _ in variantes({"risk": {"trava_gatilho": 0.05}})]
    assert nomes[0].startswith("Regra atual") and len(nomes) == 5 and "Sem lateralização" in nomes


def test_carteira_rotacao_e_rompimento():
    """Rotação escolhe as mais fortes acima da média (e nada com BTC fraco); Donchian compra rompimento e vende na mínima."""
    import numpy as np
    import pandas as pd
    from bot.carteira import alvo_rotacao, sinais_donchian
    idx = pd.date_range("2026-01-01", periods=80, freq="D")
    sobe = lambda k: pd.Series(np.linspace(100, 100 + k, 80), index=idx)
    c = pd.DataFrame({"BTC/USDT": sobe(20), "AAA/USDT": sobe(60), "BBB/USDT": sobe(30), "CCC/USDT": sobe(-30)})
    assert alvo_rotacao(c, 28, 2) == ["AAA/USDT", "BBB/USDT"]
    c2 = c.copy(); c2["BTC/USDT"] = sobe(-20)
    assert alvo_rotacao(c2, 28, 2) == []                                   # BTC abaixo da média: fica em USDT
    h, l = c * 1.01, c * 0.99
    cc = c.copy(); cc.iloc[-1, cc.columns.get_loc("BBB/USDT")] = 200        # BBB rompeu a máxima de 20 dias
    cc.iloc[-1, cc.columns.get_loc("CCC/USDT")] = 10                        # CCC perdeu a mínima de 10 dias
    comprar, vender = sinais_donchian(h, l, cc, 20, 10, {"CCC/USDT"}, 4)
    assert "BBB/USDT" in comprar and vender == ["CCC/USDT"]


def test_atualizar_servidor_envia_todos_os_configs():
    """Todo config usado no docker-compose precisa estar na lista do atualizar_servidor.bat (senão o bot não sobe)."""
    import re
    raiz = Path(__file__).resolve().parents[1]
    compose = (raiz / "docker-compose.yml").read_text(encoding="utf-8")
    usados = set(re.findall(r"/app/(config[\w]*\.yaml)", compose)) | {"config.yaml"}
    for f in list(usados):                                   # e os arquivos que eles herdam
        txt = (raiz / f).read_text(encoding="utf-8")
        usados |= set(re.findall(r"^herda:\s*(\S+)", txt, re.M))
    bat = (raiz / "atualizar_servidor.bat").read_text(encoding="utf-8")
    linha = next(x for x in bat.splitlines() if x.lstrip().startswith("tar -cf"))
    faltando = sorted(f for f in usados if f not in linha.split())
    assert not faltando, f"faltam no atualizar_servidor.bat: {faltando}"


def test_bom_dia_mostra_quem_esta_no_ar():
    import json as _j
    from types import SimpleNamespace
    from bot.trader import Trader
    bots = [{"id": "principal", "online": True, "hoje_ops": 0, "posicoes": 0},
            {"id": "aprendiz-4h", "online": True, "nome": "Bot Aprendiz 4h", "hoje_ops": 3, "posicoes": 1},
            {"id": "aprendiz-rotacao", "online": False}]
    fake = SimpleNamespace(painel=SimpleNamespace(central=lambda: _j.dumps({"bots": bots}).encode()),
                           _refresh_painel=lambda: None, _termo_info=lambda: {"nota": 12, "rotulo": "queda forte"},
                           state={"radar": {"BTC/USDT": {"tendencia": "BAIXA"}}})
    txt = Trader.bom_dia_text(fake)
    assert "2 de 3 bots no ar" in txt and "aprendiz-rotacao" in txt and "Aprendiz 4h 3" in txt and "12/100" in txt


def test_relatorio_da_nina():
    """Relatório de fechamento: mercado, bots, regras em uso, posições, operações de 24 h e avisos do log."""
    from datetime import datetime, timedelta, timezone
    from bot.painel import relatorio_texto
    agora = datetime.now(timezone.utc)
    sala = {"bots": [
        {"id": "principal", "online": True, "carteira": 100.0, "var_hoje": 0.5, "var_7d": -1.2, "ops": 41, "hoje_ops": 1, "acerto": .46, "media_r": -.06,
         "termometro": {"nota": 12, "rotulo": "queda forte", "moedas_em_alta": 1, "moedas": 16}, "precos": {"BTC/USDT": 60458.0}, "var24": {"BTC/USDT": -1.5},
         "btc": "BAIXA", "regras": {"tf": "4h", "trava": 0.05, "lateral": 0.5}, "avisos": ["2026-11-30 10:00:00,000 WARNING BNB para taxas acabando"],
         "posicoes": [{"simbolo": "SOL/USDT", "estrategia": "tendencia", "entrada": 140, "preco": 141, "stop": 135, "resultado_pct": .007, "aberta": "2026-11-30T08:00"}],
         "radar": [{"simbolo": "XRP/USDT", "regras_ok": 5, "regras_total": 11, "falhou": ["mercado_btc"], "sinal_tendencia": False}]},
        {"id": "aprendiz-1h", "online": False}]}
    ops = [{"bot": "aprendiz-4h", "simbolo": "ETH/USDT", "setup": "rompimento", "entrada": 1672.77, "saida": 1700.1, "pnl": 1.2, "r": .6,
            "motivo": "trava de lucro", "fechada": (agora - timedelta(hours=2)).isoformat()},
           {"bot": "principal", "simbolo": "BTC/USDT", "pnl": -1, "r": -1, "fechada": (agora - timedelta(days=3)).isoformat()}]
    txt = relatorio_texto(sala, ops, "verifica a Duda", datetime(2026, 11, 30, 21, 10))
    for trecho in ("Pedido do Vitor", "verifica a Duda", "Termômetro 12/100", "FORA DO AR: aprendiz-1h", "trava=0.05", "SOL/USDT",
                   "1.672,7700 → 1.700,1000", "trava de lucro", "BTC em alta", "BNB para taxas acabando"):
        assert trecho in txt, trecho
    assert "BTC/USDT [" not in txt                      # operação de 3 dias atrás não entra nas últimas 24 h


def test_auditoria_acha_defeitos():
    """A auditoria aponta: bot fora do ar, posição sem stop, trava que não ativou, excesso de posições,
    versões diferentes, stop com gap e setup negativo com confiança estatística."""
    from datetime import datetime, timedelta, timezone
    from bot.painel import auditar
    agora = datetime(2026, 11, 30, 21, 10, tzinfo=timezone.utc)
    pos_ok = {"simbolo": "SOL/USDT", "entrada": 100, "preco": 104, "stop": 98, "trava": 105, "trava_gatilho": 105, "trava_ativa": False, "maxima": 104.5}
    pos_bug = {"simbolo": "ETH/USDT", "entrada": 100, "preco": 103, "stop": 97, "trava": 105, "trava_gatilho": 105, "trava_ativa": False, "maxima": 106}
    sala = {"bots": [
        {"id": "principal", "online": True, "agora": agora.isoformat(), "versao": "abc", "regras": {"max_posicoes": 2, "lateral": 0.5},
         "posicoes": [pos_ok, pos_bug, {"simbolo": "XRP/USDT", "entrada": 1, "preco": 1, "stop": None}], "avisos": []},
        {"id": "aprendiz-4h", "online": True, "agora": (agora - timedelta(hours=1)).isoformat(), "versao": "xyz", "regras": {"setups": ["rompimento"]},
         "posicoes": [{"simbolo": "ADA/USDT", "estrategia": "pullback_livre", "entrada": 1, "preco": 1, "stop": .9}], "avisos": []},
        {"id": "aprendiz-1h", "online": False}]}
    ops = [{"bot": "principal", "setup": "lateral", "r": -1.0 + (i % 3) * .05, "pnl": -1, "taxas": .1, "motivo": "stop (gap)" if i == 0 else "stop",
            "fechada": (agora - timedelta(days=1, minutes=i)).isoformat()} for i in range(35)]
    a = auditar(sala, ops, agora)
    txt = " | ".join(x["txt"] for x in a["achados"])
    for trecho in ("aprendiz-1h fora do ar", "não atualiza há 60 min", "3 posições abertas (máximo 2)", "XRP: posição SEM stop",
                   "ETH: a máxima 106 passou do gatilho", "versões de código diferentes", "'pullback_livre', que está DESLIGADO", "stop(s) executado(s) com gap", "perde com confiança"):
        assert trecho in txt, trecho
    assert "SOL" not in txt                                   # posição certa não vira achado
    assert a["achados"][0]["sev"] == "vermelho" and a["ok"] > 0


def test_motivo_da_saida_pelo_stop():
    """Stop na trava = 'trava de lucro'; acima dela = 'stop móvel (no lucro)'; abaixo = 'stop'."""
    import copy
    from bot.strategy import Position, motivo_stop
    c = {"risk": {"trava_gatilho": 0.05, "trava_lucro": 0.05}}
    mk = lambda stop: Position("SOL/USDT", 1.0, 100.0, stop, 5.0, "2026-12-01", strategy="tendencia")
    assert motivo_stop(mk(105.0), c) == "trava de lucro"
    assert motivo_stop(mk(110.0), c) == "stop móvel (no lucro)"
    assert motivo_stop(mk(97.0), c) == "stop"
    assert motivo_stop(mk(97.0), {"risk": {}}, "stop (gap)") == "stop (gap)"


def test_ops_de_hoje_saem_da_conta_depois_de_24h_sem_operacao_nova(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from datetime import datetime, timedelta, timezone
    from bot import learn, trader
    t0 = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    arq = tmp_path / "diario.jsonl"
    arq.write_text(json.dumps({"origem": "x", "fechada": t0.isoformat(), "pnl": 1.0, "r": 0.5}) + "\n")
    monkeypatch.setattr(learn, "DIARIO", arq)
    bot = SimpleNamespace(origem="x")
    monkeypatch.setattr(trader, "utcnow", lambda: t0 + timedelta(hours=1))
    assert trader.Trader._desempenho(bot)["hoje_ops"] == 1
    monkeypatch.setattr(trader, "utcnow", lambda: t0 + timedelta(hours=30))      # o diário não mudou, mas o dia passou
    d = trader.Trader._desempenho(bot)
    assert d["hoje_ops"] == 0 and d["hoje_pnl"] == 0 and d["ops"] == 1
