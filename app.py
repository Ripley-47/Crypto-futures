import streamlit as st
import requests
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

st.set_page_config(
    page_title="Binance Vadeli Long & Short Radarı",
    page_icon="⚡",
    layout="wide",
)

TR_TZ = timezone(timedelta(hours=3))

STABLECOINS = {
    "USDT", "USDC", "FDUSD", "TUSD", "USDE", "DAI", "BUSD", "USDP",
    "PYUSD", "EUR", "EURI", "AEUR", "USD1", "RLUSD", "XUSD", "BFUSD",
    "USDS", "CRVUSD", "GUSD", "FRAX", "LUSD", "USTC", "PAXG", "XAUT"
}

BINANCE_SPOT_ENDPOINTS = [
    "https://data-api.binance.vision",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://api3.binance.com",
    "https://api.binance.com",
]


def fmt_price(p: float) -> str:
    if p >= 1000:
        return f"${p:,.1f}"
    if p >= 10:
        return f"${p:,.2f}"
    if p >= 0.1:
        return f"${p:.4f}"
    if p >= 0.001:
        return f"${p:.5f}"
    return f"${p:.7f}"


def format_vol_option(val: float) -> str:
    if val < 1:
        return f"Min. {int(val * 1000)} Bin $"
    return f"Min. {int(val)} Milyon $"


@st.cache_data(ttl=21600, show_spinner=False)
def get_cmc_top500(api_key: str):
    if not api_key or not api_key.strip():
        return {}
    url = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest"
    headers = {
        "Accepts": "application/json",
        "X-CMC_PRO_API_KEY": api_key.strip(),
    }
    params = {"start": "1", "limit": "500", "convert": "USD"}
    resp = requests.get(url, headers=headers, params=params, timeout=20)
    if resp.status_code == 401:
        raise ValueError("CoinMarketCap API anahtarı geçersiz görünüyor.")
    resp.raise_for_status()
    data = resp.json().get("data", [])
    result = {}
    for item in data:
        sym = item["symbol"].upper()
        if sym not in result:
            result[sym] = {
                "rank": item["cmc_rank"],
                "name": item["name"],
                "symbol": sym,
            }
    return result


@st.cache_data(ttl=3600, show_spinner=False)
def get_working_binance_base():
    for base in BINANCE_SPOT_ENDPOINTS:
        try:
            r = requests.get(f"{base}/api/v3/ping", timeout=5)
            if r.status_code == 200:
                return base
        except Exception:
            continue
    raise ConnectionError("Binance veri sunucularına şu an ulaşılamadı.")


@st.cache_data(ttl=600, show_spinner=False)
def get_binance_24h_usdt_tickers(base_url: str):
    r = requests.get(f"{base_url}/api/v3/ticker/24hr", timeout=20)
    r.raise_for_status()
    tickers = {}
    for item in r.json():
        sym = item.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        base_asset = sym[:-4].upper()
        if base_asset in STABLECOINS or base_asset.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        try:
            q_vol = float(item.get("quoteVolume", 0))
            last_p = float(item.get("lastPrice", 0))
            if q_vol > 0 and last_p > 0:
                tickers[base_asset] = {
                    "pair": sym,
                    "quote_vol_m": q_vol / 1e6,
                    "last_price": last_p,
                    "price_chg_24h": float(item.get("priceChangePercent", 0)),
                }
        except Exception:
            continue
    return tickers


@st.cache_data(ttl=300, show_spinner=False)
def get_perp_funding_context():
    """
    Vadeli fonlama oranını (Funding Rate) önce Binance Futures üzerinden dener.
    Bulut sunucusu bölge kısıtına (HTTP 451) takılırsa otomatik olarak
    küresel erişimli Hyperliquid Perpetual verisine geçer.
    """
    funding_map = {}

    # 1) Binance Futures Public Premium Index
    try:
        r = requests.get("https://fapi.binance.com/fapi/v1/premiumIndex", timeout=4)
        if r.status_code == 200:
            for item in r.json():
                sym = item.get("symbol", "")
                if sym.endswith("USDT"):
                    base = sym[:-4].upper()
                    fr = float(item.get("lastFundingRate", 0)) * 100.0
                    funding_map[base] = {"funding_8h_pct": fr, "oi_m": None}
            if funding_map:
                return funding_map, "Binance Futures"
    except Exception:
        pass

    # 2) Hyperliquid Perpetuals (Küresel, anahtarsız)
    try:
        r = requests.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "metaAndAssetCtxs"},
            timeout=6,
        )
        if r.status_code == 200:
            payload = r.json()
            if isinstance(payload, list) and len(payload) == 2:
                universe = payload[0].get("universe", [])
                ctxs = payload[1]
                for meta_u, ctx in zip(universe, ctxs):
                    name = str(meta_u.get("name", "")).upper()
                    # Hyperliquid fonlaması saatliktir; 8 saatlik standarta çeviriyoruz
                    fr_1h = float(ctx.get("funding", 0))
                    fr_8h_pct = fr_1h * 8.0 * 100.0
                    oi_coins = float(ctx.get("openInterest", 0))
                    mark_px = float(ctx.get("markPx", 0))
                    oi_m = (oi_coins * mark_px) / 1e6
                    funding_map[name] = {"funding_8h_pct": fr_8h_pct, "oi_m": round(oi_m, 2)}
                if funding_map:
                    return funding_map, "Hyperliquid Perp"
    except Exception:
        pass

    return {}, "Sadece Mum & Hacim Verisi"


def fmt_usd(val: float) -> str:
    """Dolar tutarlarını okunaklı kısaltmaya çevirir (örn: $4.25B, $1.45M, $320.5K)."""
    if val >= 1_000_000_000:
        return f"${val / 1_000_000_000:.2f}B"
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"${val / 1_000:.1f}K"
    return f"${val:,.0f}"


def summarize_orderbook(raw_bids: list, raw_asks: list, band_pct: float = 2.0):
    """Ham alış/satış emirlerinden fiyat bandındaki dengeyi ve en büyük 5 duvarı çıkarır."""
    try:
        bids = sorted(
            [(float(p), float(q), float(p) * float(q)) for p, q in raw_bids if float(p) > 0 and float(q) > 0],
            key=lambda x: x[0],
            reverse=True,
        )
        asks = sorted(
            [(float(p), float(q), float(p) * float(q)) for p, q in raw_asks if float(p) > 0 and float(q) > 0],
            key=lambda x: x[0],
        )
        if not bids or not asks:
            return None

        best_bid, best_ask = bids[0][0], asks[0][0]
        mid = (best_bid + best_ask) / 2.0
        spread_pct = ((best_ask - best_bid) / mid * 100.0) if mid > 0 else 0.0

        low_lim = mid * (1.0 - band_pct / 100.0)
        high_lim = mid * (1.0 + band_pct / 100.0)

        bids_in = [b for b in bids if b[0] >= low_lim] or bids
        asks_in = [a for a in asks if a[0] <= high_lim] or asks

        bid_usd = sum(b[2] for b in bids_in)
        ask_usd = sum(a[2] for a in asks_in)
        total_usd = bid_usd + ask_usd
        buy_pct = (bid_usd / total_usd * 100.0) if total_usd > 0 else 50.0

        top_bids = sorted(bids_in, key=lambda x: x[2], reverse=True)[:5]
        top_asks = sorted(asks_in, key=lambda x: x[2], reverse=True)[:5]

        bid_walls = [
            {"Fiyat": fmt_price(p), "Tutar": fmt_usd(u), "Uzaklık": f"{((p - mid) / mid * 100):+.2f}%"}
            for p, _, u in top_bids
        ]
        ask_walls = [
            {"Fiyat": fmt_price(p), "Tutar": fmt_usd(u), "Uzaklık": f"{((p - mid) / mid * 100):+.2f}%"}
            for p, _, u in top_asks
        ]

        return {
            "mid": mid,
            "spread_pct": spread_pct,
            "bid_usd": bid_usd,
            "ask_usd": ask_usd,
            "buy_pct": round(buy_pct, 1),
            "bid_walls": bid_walls,
            "ask_walls": ask_walls,
        }
    except Exception:
        return None


def fetch_spot_and_futures_orderbook(base_url: str, sym: str, band_pct: float = 2.0):
    """Seçili coinin Binance Spot ve Vadeli (Futures) emir tahtasını canlı çeker."""
    pair = f"{sym}USDT"
    spot_ob, fut_ob = None, None
    fut_source = "Bulunamadı"

    # 1) Binance Spot Emir Tahtası
    try:
        r_spot = requests.get(
            f"{base_url}/api/v3/depth",
            params={"symbol": pair, "limit": 200},
            timeout=8,
        )
        if r_spot.status_code == 200:
            d = r_spot.json()
            spot_ob = summarize_orderbook(d.get("bids", []), d.get("asks", []), band_pct)
    except Exception:
        spot_ob = None

    # 2) Binance Vadeli (Futures) Emir Tahtası
    try:
        r_fut = requests.get(
            "https://fapi.binance.com/fapi/v1/depth",
            params={"symbol": pair, "limit": 200},
            timeout=5,
        )
        if r_fut.status_code == 200:
            d = r_fut.json()
            fut_ob = summarize_orderbook(d.get("bids", []), d.get("asks", []), band_pct)
            if fut_ob:
                fut_source = "Binance Vadeli (Futures)"
    except Exception:
        fut_ob = None

    # Sunucu bölge kısıtına (HTTP 451) takılırsa küresel vadeli yedeğine geç
    if fut_ob is None:
        try:
            r_hl = requests.post(
                "https://api.hyperliquid.xyz/info",
                json={"type": "l2Book", "coin": sym},
                timeout=6,
            )
            if r_hl.status_code == 200:
                levels = r_hl.json().get("levels", [])
                if isinstance(levels, list) and len(levels) == 2:
                    hl_bids = [(x["px"], x["sz"]) for x in levels[0]]
                    hl_asks = [(x["px"], x["sz"]) for x in levels[1]]
                    fut_ob = summarize_orderbook(hl_bids, hl_asks, band_pct)
                    if fut_ob:
                        fut_source = "Hyperliquid Vadeli (Binance bölge yedeği)"
        except Exception:
            fut_ob = None

    return {
        "spot": spot_ob,
        "futures": fut_ob,
        "futures_src": fut_source,
        "fetched_at": datetime.now(TR_TZ).strftime("%H:%M:%S"),
    }


def interpret_orderbooks(spot_ob, fut_ob):
    """Spot ve Vadeli tahta dengesini kıyaslayıp sade bir piyasa yorumu üretir."""
    if spot_ob and fut_ob:
        s, f = spot_ob["buy_pct"], fut_ob["buy_pct"]
        if s >= 55 and f >= 55:
            return (
                "success",
                "🟢 Çift Onaylı Alıcı Desteği (Spot + Vadeli Güçlü)",
                "Hem spot gerçek alıcılar hem vadeli tahta alış tarafında ağır basıyor. LONG için en sağlıklı zemin.",
            )
        if s <= 45 and f <= 45:
            return (
                "error",
                "🔴 Çift Onaylı Satıcı Duvarı (Spot + Vadeli Baskılı)",
                "Hem spot hem vadeli tahtada satış duvarları ağır basıyor. SHORT için güçlü zemin, LONG için riskli.",
            )
        if s >= 55 and f <= 45:
            return (
                "warning",
                "🟡 Spot Alıyor, Vadeli Satıyor (Short Sıkışma Adayı)",
                "Spot tahtada alıcı desteği varken vadelide satıcılar birikmiş. Yukarı kırılımda sert tepki gelebilir.",
            )
        if s <= 45 and f >= 55:
            return (
                "warning",
                "⚠️ Dikkat: Vadeli Alıyor, Spot Satıyor (Long Tuzağı Riski)",
                "Spot satarken sadece vadelide kaldıraçlı alış yığılıyor. Aşağı sert likidasyon iğnesi riski yüksek.",
            )
        return (
            "info",
            "⚪ Dengeli Tahta (Net Üstünlük Yok)",
            "Spot ve vadeli tahtada alıcı-satıcı dengede. Büyük destek veya direnç duvarının kırılımı beklenmeli.",
        )

    if spot_ob:
        s = spot_ob["buy_pct"]
        side_txt = "alıcı ağırlıklı" if s >= 55 else ("satıcı ağırlıklı" if s <= 45 else "dengeli")
        return (
            "info",
            f"ℹ️ Yalnızca Spot Tahta Okundu (Spot %{s:.1f} — {side_txt})",
            "Bu coin için vadeli tahta verisine ulaşılamadı; spot duvarları üzerinden destek/direnç takibi yapabilirsiniz.",
        )
    return ("error", "❌ Tahta Verisi Alınamadı", "Lütfen birkaç saniye sonra 'Tahtayı Yenile' butonuna dokunun.")


def render_orderbook_panel(title: str, ob: dict | None, subtitle: str = ""):
    """Spot veya Vadeli tahtayı tek şablonla sade ve anlaşılır biçimde çizer."""
    st.markdown(f"### {title}")
    if subtitle:
        st.caption(subtitle)
    if not ob:
        st.warning("Bu piyasa için tahta verisi bulunamadı.")
        return

    m1, m2, m3 = st.columns(3)
    m1.metric("🟢 Alış Toplamı", fmt_usd(ob["bid_usd"]))
    m2.metric("🔴 Satış Toplamı", fmt_usd(ob["ask_usd"]))
    m3.metric("⚖️ Alış Baskısı", f"%{ob['buy_pct']:.1f}", f"Makas: %{ob['spread_pct']:.3f}")

    st.progress(min(1.0, max(0.0, ob["buy_pct"] / 100.0)), text=f"Alıcı %{ob['buy_pct']:.1f}  |  Satıcı %{100 - ob['buy_pct']:.1f}")

    top_sup = ob["bid_walls"][0] if ob["bid_walls"] else None
    top_res = ob["ask_walls"][0] if ob["ask_walls"] else None
    if top_sup and top_res:
        st.info(
            f"**En Güçlü Destek:** `{top_sup['Fiyat']}` (**{top_sup['Tutar']}**, {top_sup['Uzaklık']}) · "
            f"**En Güçlü Direnç:** `{top_res['Fiyat']}` (**{top_res['Tutar']}**, {top_res['Uzaklık']})"
        )

    c_bid, c_ask = st.columns(2)
    with c_bid:
        st.markdown("**🟢 En Büyük 5 Alış Duvarı (Destek)**")
        st.dataframe(pd.DataFrame(ob["bid_walls"]), use_container_width=True, hide_index=True)
    with c_ask:
        st.markdown("**🔴 En Büyük 5 Satış Duvarı (Direnç)**")
        st.dataframe(pd.DataFrame(ob["ask_walls"]), use_container_width=True, hide_index=True)


def _fetch_single_btc_exchange(name: str):
    """Tek bir büyük borsadan canlı BTC vadeli faiz oranı (8s %) ve açık pozisyon ($) çeker."""
    try:
        mark, idx, fr_8h_pct, oi_usd, ls_long = 0.0, 0.0, None, 0.0, None
        if name == "Binance":
            p = requests.get("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT", timeout=4).json()
            o = requests.get("https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT", timeout=4).json()
            mark, idx = float(p["markPrice"]), float(p["indexPrice"])
            fr_8h_pct = float(p["lastFundingRate"]) * 100.0
            oi_usd = float(o["openInterest"]) * mark
            try:
                ls = requests.get("https://fapi.binance.com/futures/data/globalLongShortAccountRatio?symbol=BTCUSDT&period=1h&limit=1", timeout=3).json()
                if ls:
                    ls_long = float(ls[0]["longAccount"]) * 100.0
            except Exception:
                pass
        elif name == "Bybit":
            d = requests.get("https://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT", timeout=4).json()["result"]["list"][0]
            mark, idx = float(d["markPrice"]), float(d["indexPrice"])
            fr_8h_pct = float(d["fundingRate"]) * 100.0
            oi_usd = float(d["openInterestValue"])
            try:
                ls = requests.get("https://api.bybit.com/v5/market/account-ratio?category=linear&symbol=BTCUSDT&period=1h&limit=1", timeout=3).json()["result"]["list"]
                if ls:
                    ls_long = float(ls[0]["buyRatio"]) * 100.0
            except Exception:
                pass
        elif name == "OKX":
            fr = requests.get("https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP", timeout=4).json()["data"][0]
            oi = requests.get("https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP", timeout=4).json()["data"][0]
            mp = requests.get("https://www.okx.com/api/v5/public/mark-price?instType=SWAP&instId=BTC-USDT-SWAP", timeout=4).json()["data"][0]
            mark = float(mp["markPx"])
            fr_8h_pct = float(fr["fundingRate"]) * 100.0
            oi_usd = float(oi.get("oiUsd") or (float(oi.get("oiCcy", 0)) * mark))
            try:
                ls = requests.get("https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy=BTC&period=1H", timeout=3).json().get("data", [])
                if ls:
                    ratio = float(ls[0][1])
                    ls_long = (ratio / (1.0 + ratio)) * 100.0
            except Exception:
                pass
        elif name == "Bitget":
            d = requests.get("https://api.bitget.com/api/v2/mix/market/ticker?symbol=BTCUSDT&productType=USDT-FUTURES", timeout=4).json()["data"][0]
            mark, idx = float(d["markPrice"]), float(d["indexPrice"])
            fr_8h_pct = float(d["fundingRate"]) * 100.0
            oi_usd = float(d["holdingAmount"]) * mark
        elif name == "Gate.io":
            d = requests.get("https://api.gateio.ws/api/v4/futures/usdt/contracts/BTC_USDT", timeout=4).json()
            mark, idx = float(d["mark_price"]), float(d["index_price"])
            fr_8h_pct = float(d["funding_rate"]) * 100.0
            oi_usd = float(d["position_size"]) * float(d["quanto_multiplier"]) * mark
        elif name == "Deribit":
            d = requests.get("https://www.deribit.com/api/v2/public/ticker?instrument_name=BTC-PERPETUAL", timeout=4).json()["result"]
            mark, idx = float(d["mark_price"]), float(d["index_price"])
            fr_8h_pct = float(d["funding_8h"]) * 100.0
            oi_usd = float(d["open_interest"])
        elif name == "KuCoin":
            d = requests.get("https://api-futures.kucoin.com/api/v1/contracts/XBTUSDTM", timeout=4).json()["data"]
            mark, idx = float(d["markPrice"]), float(d["indexPrice"])
            fr_8h_pct = float(d["fundingFeeRate"]) * 100.0
            oi_usd = float(d["openInterest"]) * float(d["multiplier"]) * mark
        elif name == "Hyperliquid":
            payload = requests.post("https://api.hyperliquid.xyz/info", json={"type": "metaAndAssetCtxs"}, timeout=5).json()
            for u, ctx in zip(payload[0]["universe"], payload[1]):
                if str(u.get("name", "")).upper() == "BTC":
                    mark, idx = float(ctx["markPx"]), float(ctx["oraclePx"])
                    fr_8h_pct = float(ctx["funding"]) * 8.0 * 100.0
                    oi_usd = float(ctx["openInterest"]) * mark
                    break

        if fr_8h_pct is None or mark <= 0 or oi_usd <= 0 or abs(fr_8h_pct) > 5.0:
            return None

        return {
            "Borsa": name,
            "mark": mark,
            "basis_pct": ((mark - idx) / idx * 100.0) if idx > 0 else None,
            "fr_8h_pct": fr_8h_pct,
            "apr_pct": fr_8h_pct * 3.0 * 365.0,
            "oi_usd": oi_usd,
            "ls_long": ls_long,
        }
    except Exception:
        return None


@st.cache_data(ttl=120, show_spinner=False)
def fetch_btc_global_futures():
    """En büyük vadeli borsaları paralel tarayıp CoinGlass tarzı OI-ağırlıklı özet çıkarır."""
    exchanges = ["Binance", "Bybit", "OKX", "Bitget", "Gate.io", "Deribit", "KuCoin", "Hyperliquid"]
    rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(_fetch_single_btc_exchange, exchanges):
            if res:
                rows.append(res)

    if not rows:
        return None

    rows.sort(key=lambda x: x["oi_usd"], reverse=True)
    total_oi = sum(r["oi_usd"] for r in rows)
    weighted_fr = sum(r["oi_usd"] * r["fr_8h_pct"] for r in rows) / total_oi
    avg_mark = sum(r["oi_usd"] * r["mark"] for r in rows) / total_oi
    basis_vals = [r["basis_pct"] for r in rows if r["basis_pct"] is not None]
    ls_vals = [r["ls_long"] for r in rows if r["ls_long"] is not None]

    return {
        "rows": rows,
        "total_oi": total_oi,
        "weighted_fr": weighted_fr,
        "weighted_apr": weighted_fr * 3.0 * 365.0,
        "avg_mark": avg_mark,
        "avg_basis": sum(basis_vals) / len(basis_vals) if basis_vals else None,
        "avg_ls_long": sum(ls_vals) / len(ls_vals) if ls_vals else None,
        "updated_at": datetime.now(TR_TZ).strftime("%H:%M:%S"),
    }


def evaluate_btc_futures_signal(hub: dict, btc_row):
    """Fonlama, prim, hesap oranı ve BTC trendini birleştirip net ALIM / SATIM / BEKLE kararı üretir."""
    score = 0.0
    reasons = []
    fr = hub["weighted_fr"]

    # 1) OI-Ağırlıklı Faiz Oranı (CoinGlass ana göstergesi)
    if fr <= -0.005:
        score += 2.0
        reasons.append(f"🟢 **Faiz oranı negatif (`{fr:+.4f}%`):** Shortçular Longçulara faiz ödüyor. Short sıkışması (yukarı sert tepki) potansiyeli yüksek.")
    elif fr <= 0.015:
        score += 0.5
        reasons.append(f"🟢 **Faiz oranı sağlıklı (`{fr:+.4f}%`):** Piyasada aşırı kaldıraç şişmesi yok; trend yönüne uyulabilir.")
    elif fr <= 0.035:
        score -= 1.0
        reasons.append(f"🟡 **Faiz oranı ısınmış (`{fr:+.4f}%`):** Long tarafı kalabalıklaşıyor; tepeden Long açmak riskli.")
    else:
        score -= 2.5
        reasons.append(f"🔴 **Faiz oranı aşırı yüksek (`{fr:+.4f}%`):** Herkes Long'da ve yüksek faiz ödüyor. Sert düşüş / Long temizliği riski çok yüksek.")

    # 2) BTC 4s Ana Trend & 4s Emir Akışı
    if btc_row is not None:
        trend = str(btc_row["4s Trend"])
        buy_4h = float(btc_row["4s Alım (%)"])
        if "Yükseliş" in trend:
            score += 1.5 if buy_4h >= 51.0 else 1.0
            reasons.append(f"🟢 **BTC 4s Trendi Yükselişte** (4s Alıcı oranı `%{buy_4h:.1f}`).")
        elif "Düşüş" in trend:
            score -= 1.5 if buy_4h <= 49.0 else 1.0
            reasons.append(f"🔴 **BTC 4s Trendi Düşüşte** (4s Satıcı oranı `%{100 - buy_4h:.1f}`).")
        else:
            reasons.append(f"🟡 **BTC 4s Trendi Yatay** (4s Alıcı oranı `%{buy_4h:.1f}`).")

    # 3) Long/Short Hesap Oranı (Kalabalık göstergesi - ters indikatör)
    if hub["avg_ls_long"] is not None:
        ls = hub["avg_ls_long"]
        if ls >= 64.0:
            score -= 1.0
            reasons.append(f"🔴 **Kalabalık aşırı Long'da (`%{ls:.1f}`):** Küçük yatırımcı tek yöne yığıldığında tersine temizlik sık görülür.")
        elif ls <= 42.0:
            score += 1.0
            reasons.append(f"🟢 **Kalabalık aşırı Short'ta (Long `%{ls:.1f}`):** Yukarı doğru Short likidasyon yakıtı birikmiş.")
        else:
            reasons.append(f"⚪ **Long/Short Hesap Oranı Dengeli:** `%{ls:.1f}` Long / `%{100 - ls:.1f}` Short.")

    # 4) Vadeli - Spot Prim Farkı
    if hub["avg_basis"] is not None:
        b = hub["avg_basis"]
        if b > 0.08:
            score -= 0.5
            reasons.append(f"🟡 **Vadeli Fiyat Spotun Üstünde (`{b:+.3f}%` prim):** Kaldıraçlı Long iştahı yüksek.")
        elif b < -0.05:
            score += 0.5
            reasons.append(f"🟢 **Vadeli Fiyat Spotun Altında (`{b:+.3f}%` iskonto):** Vadeli piyasada panik/indirim var.")

    if score >= 2.0:
        return "success", "🟢 ALIM (LONG) ÖNCELİKLİ", "Faiz oranı ve piyasa yapısı alım tarafını destekliyor. Destek yakınında düşük kaldıraçlı LONG aranabilir.", reasons
    if score <= -2.0:
        return "error", "🔴 SATIM (SHORT) ÖNCELİKLİ", "Faiz baskısı veya düşüş trendi satım tarafını öne çıkarıyor. Direnç yakınında SHORT veya kâr alma düşünülebilir.", reasons
    return "warning", "🟡 BEKLE / NÖTR BÖLGE", "Faiz oranı ile piyasa yönü tam hizalanmadı. Net yön veya aşırı faiz oluşana kadar acele işlem açmayın.", reasons


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    return 100.0 - (100.0 / (1.0 + rs))


def compute_atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()


def analyze_coin(
    session: requests.Session,
    base_url: str,
    sym: str,
    meta: dict,
    ticker: dict,
    funding_info: dict | None,
):
    try:
        r = session.get(
            f"{base_url}/api/v3/klines",
            params={"symbol": ticker["pair"], "interval": "1h", "limit": 260},
            timeout=10,
        )
        if r.status_code != 200:
            return None
        raw = r.json()
        if not isinstance(raw, list) or len(raw) < 120:
            return None

        # Son mum kapanmadığı için analizde kapanmış mumları kullanıyoruz
        closed = raw[:-1]
        current_price = float(raw[-1][4])

        df_1h = pd.DataFrame(
            [
                {
                    "open_time": int(k[0]),
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                    "base_vol": float(k[5]),
                    "quote_vol": float(k[7]),
                    "taker_buy_quote": float(k[10]),
                }
                for k in closed
            ]
        )

        # --- 1 SAATLIK GOSTERGELER ---
        df_1h["ema20"] = df_1h["close"].ewm(span=20, adjust=False).mean()
        df_1h["ema50"] = df_1h["close"].ewm(span=50, adjust=False).mean()
        df_1h["ema200"] = df_1h["close"].ewm(span=200, adjust=False).mean()
        df_1h["rsi14"] = compute_rsi(df_1h["close"], 14)
        df_1h["atr14"] = compute_atr(df_1h["high"], df_1h["low"], df_1h["close"], 14)

        last_1h = df_1h.iloc[-1]
        ema20_1h = float(last_1h["ema20"])
        ema50_1h = float(last_1h["ema50"])
        ema200_1h = float(last_1h["ema200"])
        rsi_1h = float(last_1h["rsi14"])
        atr_1h = float(last_1h["atr14"])

        # 24 saatlik VWAP
        last_24 = df_1h.tail(24)
        typ_price = (last_24["high"] + last_24["low"] + last_24["close"]) / 3.0
        vol_sum_24 = float(last_24["base_vol"].sum())
        vwap_24h = float((typ_price * last_24["base_vol"]).sum() / vol_sum_24) if vol_sum_24 > 0 else current_price

        # Hacim ve Alim/Satim Baskisi (24s ve Son 4s)
        vol_24h_q = float(last_24["quote_vol"].sum())
        buy_24h_q = float(last_24["taker_buy_quote"].sum())
        sell_24h_q = max(0.0, vol_24h_q - buy_24h_q)
        buy_ratio_24h = (buy_24h_q / vol_24h_q * 100.0) if vol_24h_q > 0 else 50.0

        last_4 = df_1h.tail(4)
        vol_4h_q = float(last_4["quote_vol"].sum())
        buy_4h_q = float(last_4["taker_buy_quote"].sum())
        buy_ratio_4h = (buy_4h_q / vol_4h_q * 100.0) if vol_4h_q > 0 else 50.0

        avg_h_vol = vol_24h_q / 24.0
        last_h_vol = float(last_1h["quote_vol"])
        vol_mult = (last_h_vol / avg_h_vol) if avg_h_vol > 0 else 1.0

        # --- 4 SAATLIK ANA TREND (1s mumlardan otomatik olusturulur) ---
        n_4h = (len(df_1h) // 4) * 4
        df_trim = df_1h.tail(n_4h).reset_index(drop=True)
        grp = df_trim.index // 4
        df_4h = df_trim.groupby(grp).agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
        )
        df_4h["ema20"] = df_4h["close"].ewm(span=20, adjust=False).mean()
        df_4h["ema50"] = df_4h["close"].ewm(span=50, adjust=False).mean()

        last_4h = df_4h.iloc[-1]
        close_4h = float(last_4h["close"])
        ema20_4h = float(last_4h["ema20"])
        ema50_4h = float(last_4h["ema50"])

        if close_4h > ema50_4h and ema20_4h > ema50_4h:
            trend_4h = "Yükseliş 🟢"
        elif close_4h < ema50_4h and ema20_4h < ema50_4h:
            trend_4h = "Düşüş 🔴"
        else:
            trend_4h = "Yatay 🟡"

        dist_ema20_pct = ((current_price - ema20_1h) / ema20_1h * 100.0) if ema20_1h > 0 else 0.0
        funding_pct = funding_info["funding_8h_pct"] if funding_info else None

        # ==========================================================
        # LONG PUANLAMA (0 - 100)
        # ==========================================================
        long_score = 0
        long_checks = []

        # 1) 4s Ana Trend (20p)
        if close_4h > ema50_4h:
            long_score += 12
            if ema20_4h > ema50_4h:
                long_score += 8
                long_checks.append(("✅", "4s Ana Trend yukarı (Fiyat ve EMA20, EMA50 üstünde)"))
            else:
                long_checks.append(("🟡", "4s Fiyat EMA50 üstünde ama EMA20 henüz tam kesmedi"))
        else:
            long_checks.append(("❌", "4s Ana Trend düşüşte (Akıntıya karşı risk)"))

        # 2) 1s Yapı (15p)
        if current_price > ema200_1h and ema20_1h > ema50_1h:
            long_score += 15
            long_checks.append(("✅", "1s Yapı güçlü (EMA200 üstü ve EMA20 > EMA50)"))
        elif current_price > ema200_1h or ema20_1h > ema50_1h:
            long_score += 7
            long_checks.append(("🟡", "1s Yapı kısmen pozitif"))
        else:
            long_checks.append(("❌", "1s Yapı zayıf (EMA200 altında)"))

        # 3) VWAP & Giriş Konumu (20p)
        if current_price >= vwap_24h:
            long_score += 12
            vwap_ok = True
        else:
            vwap_ok = False

        if -0.5 <= dist_ema20_pct <= 3.5:
            long_score += 8
            pos_msg = f"EMA20'ye ideal mesafede ({dist_ema20_pct:+.1f}%)"
        elif dist_ema20_pct > 6.0:
            long_score -= 10
            pos_msg = f"Tepeden çok açılmış ({dist_ema20_pct:+.1f}% — düzeltme riski)"
        else:
            pos_msg = f"EMA20 mesafesi: {dist_ema20_pct:+.1f}%"

        if vwap_ok and -0.5 <= dist_ema20_pct <= 3.5:
            long_checks.append(("✅", f"24s VWAP üzerinde ve {pos_msg}"))
        elif vwap_ok:
            long_checks.append(("🟡", f"24s VWAP üzerinde · {pos_msg}"))
        else:
            long_checks.append(("❌", f"24s VWAP altında · {pos_msg}"))

        # 4) RSI Momentum (15p)
        if 45 <= rsi_1h <= 68:
            long_score += 15
            long_checks.append(("✅", f"RSI ({rsi_1h:.1f}) ideal yükseliş bandında (45–68)"))
        elif 68 < rsi_1h <= 74:
            long_score += 5
            long_checks.append(("🟡", f"RSI ({rsi_1h:.1f}) biraz ısınmış, dikkatli giriş"))
        elif rsi_1h > 75:
            long_score -= 10
            long_checks.append(("❌", f"RSI ({rsi_1h:.1f}) aşırı alımda — tepeden yakalanma riski"))
        else:
            long_checks.append(("❌", f"RSI ({rsi_1h:.1f}) momentum zayıf"))

        # 5) Hacim & Alıcı Baskısı (20p)
        flow_pts = 0
        if buy_ratio_4h >= 53.0:
            flow_pts += 10
        elif buy_ratio_4h >= 50.5:
            flow_pts += 4
        if buy_ratio_24h >= 51.5:
            flow_pts += 5
        if vol_mult >= 1.15:
            flow_pts += 5
        long_score += flow_pts
        if flow_pts >= 15:
            long_checks.append(("✅", f"Alıcı baskın (4s Alım %{buy_ratio_4h:.1f}, Hacim {vol_mult:.2f}x)"))
        elif flow_pts >= 8:
            long_checks.append(("🟡", f"Hacim/Alım orta düzeyde (4s Alım %{buy_ratio_4h:.1f})"))
        else:
            long_checks.append(("❌", f"Alıcı baskısı yetersiz (4s Alım %{buy_ratio_4h:.1f})"))

        # 6) Fonlama Filtresi (10p)
        if funding_pct is None:
            long_score += 5
            long_checks.append(("🟡", "Fonlama verisi yok (nötr değerlendirildi)"))
        elif funding_pct <= 0.0:
            long_score += 10
            long_checks.append(("✅", f"Fonlama negatif ({funding_pct:+.4f}%) — Short Squeeze yakıtı"))
        elif funding_pct <= 0.02:
            long_score += 7
            long_checks.append(("✅", f"Fonlama sağlıklı ({funding_pct:+.4f}%) — aşırı şişme yok"))
        else:
            long_score += 0
            long_checks.append(("❌", f"Fonlama yüksek ({funding_pct:+.4f}%) — kalabalık Long riski"))

        long_score = max(0, min(100, int(long_score)))

        # ==========================================================
        # SHORT PUANLAMA (0 - 100)
        # ==========================================================
        short_score = 0
        short_checks = []

        # 1) 4s Ana Trend (20p)
        if close_4h < ema50_4h:
            short_score += 12
            if ema20_4h < ema50_4h:
                short_score += 8
                short_checks.append(("✅", "4s Ana Trend aşağı (Fiyat ve EMA20, EMA50 altında)"))
            else:
                short_checks.append(("🟡", "4s Fiyat EMA50 altında ama EMA20 henüz tam kesmedi"))
        else:
            short_checks.append(("❌", "4s Ana Trend yükselişte (Short için ters akıntı)"))

        # 2) 1s Yapı (15p)
        if current_price < ema200_1h and ema20_1h < ema50_1h:
            short_score += 15
            short_checks.append(("✅", "1s Yapı düşüş onaylı (EMA200 altı ve EMA20 < EMA50)"))
        elif current_price < ema200_1h or ema20_1h < ema50_1h:
            short_score += 7
            short_checks.append(("🟡", "1s Yapı kısmen zayıf"))
        else:
            short_checks.append(("❌", "1s Yapı güçlü (EMA200 üstünde)"))

        # 3) VWAP & Giriş Konumu (20p)
        if current_price <= vwap_24h:
            short_score += 12
            svwap_ok = True
        else:
            svwap_ok = False

        if -3.5 <= dist_ema20_pct <= 0.5:
            short_score += 8
            spos_msg = f"EMA20'ye ideal mesafede ({dist_ema20_pct:+.1f}%)"
        elif dist_ema20_pct < -6.0:
            short_score -= 10
            spos_msg = f"Dipten çok düşmüş ({dist_ema20_pct:+.1f}% — tepki riski)"
        else:
            spos_msg = f"EMA20 mesafesi: {dist_ema20_pct:+.1f}%"

        if svwap_ok and -3.5 <= dist_ema20_pct <= 0.5:
            short_checks.append(("✅", f"24s VWAP altında ve {spos_msg}"))
        elif svwap_ok:
            short_checks.append(("🟡", f"24s VWAP altında · {spos_msg}"))
        else:
            short_checks.append(("❌", f"24s VWAP üzerinde · {spos_msg}"))

        # 4) RSI Momentum (15p)
        if 32 <= rsi_1h <= 55:
            short_score += 15
            short_checks.append(("✅", f"RSI ({rsi_1h:.1f}) ideal düşüş bandında (32–55)"))
        elif 26 <= rsi_1h < 32:
            short_score += 5
            short_checks.append(("🟡", f"RSI ({rsi_1h:.1f}) biraz aşırı satıma yaklaşmış"))
        elif rsi_1h < 25:
            short_score -= 10
            short_checks.append(("❌", f"RSI ({rsi_1h:.1f}) aşırı satımda — dipten Short açma riski"))
        else:
            short_checks.append(("❌", f"RSI ({rsi_1h:.1f}) hâlâ alıcı bölgesinde"))

        # 5) Hacim & Satıcı Baskısı (20p)
        sell_ratio_4h = 100.0 - buy_ratio_4h
        sflow_pts = 0
        if buy_ratio_4h <= 47.0:
            sflow_pts += 10
        elif buy_ratio_4h <= 49.5:
            sflow_pts += 4
        if buy_ratio_24h <= 48.5:
            sflow_pts += 5
        if vol_mult >= 1.15:
            sflow_pts += 5
        short_score += sflow_pts
        if sflow_pts >= 15:
            short_checks.append(("✅", f"Satıcı baskın (4s Satım %{sell_ratio_4h:.1f}, Hacim {vol_mult:.2f}x)"))
        elif sflow_pts >= 8:
            short_checks.append(("🟡", f"Satış baskısı orta düzeyde (4s Satım %{sell_ratio_4h:.1f})"))
        else:
            short_checks.append(("❌", f"Satıcı baskısı zayıf (4s Satım %{sell_ratio_4h:.1f})"))

        # 6) Fonlama Filtresi (10p)
        if funding_pct is None:
            short_score += 5
            short_checks.append(("🟡", "Fonlama verisi yok (nötr değerlendirildi)"))
        elif funding_pct >= 0.01:
            short_score += 10
            short_checks.append(("✅", f"Fonlama pozitif ({funding_pct:+.4f}%) — Long likidasyon yakıtı"))
        elif funding_pct >= -0.015:
            short_score += 7
            short_checks.append(("✅", f"Fonlama dengeli ({funding_pct:+.4f}%) — Short Squeeze riski düşük"))
        else:
            short_score += 0
            short_checks.append(("❌", f"Fonlama aşırı negatif ({funding_pct:+.4f}%) — Short Squeeze tuzağı"))

        short_score = max(0, min(100, int(short_score)))

        # ==========================================================
        # ATR TABANLI OTOMATIK STOP-LOSS, TP1, TP2 VE KALDIRAC
        # ==========================================================
        atr_pct = (atr_1h / current_price * 100.0) if current_price > 0 else 1.5
        stop_dist_pct = max(0.8, min(8.0, 1.5 * atr_pct))
        tp1_dist_pct = stop_dist_pct * 1.35
        tp2_dist_pct = stop_dist_pct * 2.35

        long_stop = current_price * (1.0 - stop_dist_pct / 100.0)
        long_tp1 = current_price * (1.0 + tp1_dist_pct / 100.0)
        long_tp2 = current_price * (1.0 + tp2_dist_pct / 100.0)

        short_stop = current_price * (1.0 + stop_dist_pct / 100.0)
        short_tp1 = current_price * (1.0 - tp1_dist_pct / 100.0)
        short_tp2 = current_price * (1.0 - tp2_dist_pct / 100.0)

        # Güvenli kaldıraç: likidasyon mesafesi stop mesafesinin en az 4-5 katı uzakta kalsın
        safe_lev = int(max(2, min(5, round(20.0 / stop_dist_pct))))

        # Saatlik detay (son 24 saatlik alım-satım grafiği için)
        hourly_chart = []
        for _, row_k in last_24.iterrows():
            ts = datetime.fromtimestamp(row_k["open_time"] / 1000, tz=TR_TZ)
            tq = float(row_k["quote_vol"])
            bq = float(row_k["taker_buy_quote"])
            sq = max(0.0, tq - bq)
            hourly_chart.append({
                "Saat (TSİ)": ts.strftime("%H:00"),
                "Alım (M$)": round(bq / 1e6, 3),
                "Satım (M$)": round(sq / 1e6, 3),
            })

        return {
            "summary": {
                "CMC Sıra": meta.get("rank", 999),
                "Coin": sym,
                "Ad": meta.get("name", sym),
                "Fiyat_Raw": current_price,
                "Fiyat": fmt_price(current_price),
                "24s %": round(ticker["price_chg_24h"], 2),
                "24s Hacim (M$)": round(vol_24h_q / 1e6, 2),
                "4s Trend": trend_4h,
                "RSI (1s)": round(rsi_1h, 1),
                "Hacim Katı": round(vol_mult, 2),
                "4s Alım (%)": round(buy_ratio_4h, 1),
                "24s Alım (%)": round(buy_ratio_24h, 1),
                "Fonlama (%)": round(funding_pct, 4) if funding_pct is not None else None,
                "Long Puan": long_score,
                "Short Puan": short_score,
                "Stop Mesafesi (%)": round(stop_dist_pct, 2),
                "Güvenli Kaldıraç": f"{safe_lev}x",
                "Safe_Lev_Int": safe_lev,
                "Long Stop_Raw": long_stop,
                "Long TP1_Raw": long_tp1,
                "Long TP2_Raw": long_tp2,
                "Short Stop_Raw": short_stop,
                "Short TP1_Raw": short_tp1,
                "Short TP2_Raw": short_tp2,
                "Long Stop": fmt_price(long_stop),
                "Long TP1": fmt_price(long_tp1),
                "Long TP2": fmt_price(long_tp2),
                "Short Stop": fmt_price(short_stop),
                "Short TP1": fmt_price(short_tp1),
                "Short TP2": fmt_price(short_tp2),
                "Grafik": f"https://www.binance.com/tr/futures/{sym}USDT",
            },
            "detail": {
                "long_checks": long_checks,
                "short_checks": short_checks,
                "hourly_chart": hourly_chart,
                "vwap_24h": vwap_24h,
                "ema20_1h": ema20_1h,
                "ema50_1h": ema50_1h,
                "ema200_1h": ema200_1h,
                "buy_24h_m": round(buy_24h_q / 1e6, 2),
                "sell_24h_m": round(sell_24h_q / 1e6, 2),
            },
        }
    except Exception:
        return None


def scan_futures_market(api_key: str, min_vol_m: float, max_coins: int):
    cmc_map = get_cmc_top500(api_key)
    base_url = get_working_binance_base()
    tickers = get_binance_24h_usdt_tickers(base_url)
    funding_map, funding_src = get_perp_funding_context()

    candidates = []
    for sym, tk in tickers.items():
        if sym == "BTC":
            candidates.append((sym, cmc_map.get(sym, {"rank": 1, "name": "Bitcoin"}), tk))
            continue
        if tk["quote_vol_m"] < min_vol_m:
            continue
        if cmc_map and sym not in cmc_map:
            continue
        meta = cmc_map.get(sym, {"rank": 999, "name": sym})
        candidates.append((sym, meta, tk))

    # En likit (en yüksek hacimli) coinlere öncelik ver, BTC her zaman dahil
    candidates.sort(key=lambda x: (0 if x[0] == "BTC" else 1, -x[2]["quote_vol_m"]))
    candidates = candidates[:max_coins]

    summaries = []
    details = {}

    progress = st.progress(0, text="Vadeli işlem sinyalleri (4s + 1s + Hacim) hesaplanıyor...")
    total = len(candidates)
    session = requests.Session()

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {
            executor.submit(
                analyze_coin, session, base_url, sym, meta, tk, funding_map.get(sym)
            ): sym
            for sym, meta, tk in candidates
        }
        done = 0
        for fut in as_completed(futures):
            done += 1
            res = fut.result()
            if res:
                summaries.append(res["summary"])
                details[res["summary"]["Coin"]] = res["detail"]
            if done % 10 == 0 or done == total:
                progress.progress(
                    done / max(total, 1),
                    text=f"Analiz ediliyor: {done}/{total} coin",
                )

    progress.empty()
    df = pd.DataFrame(summaries)
    updated_at = datetime.now(TR_TZ).strftime("%d.%m.%Y %H:%M")
    return df, details, updated_at, funding_src


def render_signal_table(sub_df: pd.DataFrame, side: str):
    if side == "LONG":
        cols = [
            "Coin", "Long Puan", "Fiyat", "24s %", "4s Trend",
            "4s Alım (%)", "RSI (1s)", "Long Stop", "Long TP1", "Long TP2",
            "Güvenli Kaldıraç", "Grafik",
        ]
        score_col = "Long Puan"
        stop_col, tp1_col, tp2_col = "Long Stop", "Long TP1", "Long TP2"
    else:
        cols = [
            "Coin", "Short Puan", "Fiyat", "24s %", "4s Trend",
            "4s Alım (%)", "RSI (1s)", "Short Stop", "Short TP1", "Short TP2",
            "Güvenli Kaldıraç", "Grafik",
        ]
        score_col = "Short Puan"
        stop_col, tp1_col, tp2_col = "Short Stop", "Short TP1", "Short TP2"

    st.dataframe(
        sub_df[cols].head(20),
        use_container_width=True,
        hide_index=True,
        height=460,
        column_config={
            score_col: st.column_config.ProgressColumn(
                "Sinyal Puanı",
                format="%d / 100",
                min_value=0,
                max_value=100,
            ),
            "24s %": st.column_config.NumberColumn("24s %", format="%+.2f%%"),
            "4s Alım (%)": st.column_config.NumberColumn("4s Alım", format="%.1f%%"),
            "RSI (1s)": st.column_config.NumberColumn("RSI", format="%.1f"),
            stop_col: st.column_config.TextColumn("Stop-Loss"),
            tp1_col: st.column_config.TextColumn("TP1 (%50)"),
            tp2_col: st.column_config.TextColumn("TP2 (Ana)"),
            "Güvenli Kaldıraç": st.column_config.TextColumn("Ön. Kald."),
            "Grafik": st.column_config.LinkColumn("Binance", display_text="📈 Vadeli"),
        },
    )


# ==========================================================
# ARAYUZ BASLANGICI
# ==========================================================
st.title("⚡ Binance Vadeli Long & Short Radarı")
st.caption("Çoklu zaman dilimi (4s + 1s), VWAP, RSI, Taker Emir Akışı ve Fonlama onaylı çift yönlü kaldıraç sistemi")

api_key = ""
try:
    api_key = st.secrets["CMC_API_KEY"]
except Exception:
    api_key = ""

if not api_key:
    with st.sidebar:
        api_key = st.text_input("CoinMarketCap API Anahtarı (Opsiyonel)", type="password")

# Ust Kontrol Cubugu
c1, c2, c3, c4 = st.columns([1.2, 1.3, 1.3, 1.4])
with c1:
    refresh = st.button("🔄 Piyasayı Tara", use_container_width=True, type="primary")
with c2:
    min_vol_m = st.selectbox(
        "Min Hacim",
        options=[0.4, 1.0, 5.0, 10.0, 25.0],
        index=1,
        format_func=format_vol_option,
        label_visibility="collapsed",
    )
with c3:
    min_score = st.selectbox(
        "Min Puan",
        options=[75, 70, 65, 60],
        index=1,
        format_func=lambda x: f"Min. {x} Puan",
        label_visibility="collapsed",
    )
with c4:
    max_coins = st.selectbox(
        "Tarama Derinliği",
        options=[80, 150, 220],
        index=1,
        format_func=lambda x: f"İlk {x} Likit Coin",
        label_visibility="collapsed",
    )

state_key = f"{min_vol_m}_{max_coins}"
if refresh or "fut_df" not in st.session_state or st.session_state.get("fut_key") != state_key:
    try:
        df, details, updated_at, funding_src = scan_futures_market(api_key, min_vol_m, max_coins)
        st.session_state["fut_df"] = df
        st.session_state["fut_details"] = details
        st.session_state["fut_updated"] = updated_at
        st.session_state["fut_funding_src"] = funding_src
        st.session_state["fut_key"] = state_key
    except Exception as e:
        st.error(f"Veri alınırken hata oluştu: {e}")
        st.stop()

df = st.session_state["fut_df"]
details = st.session_state["fut_details"]
updated_at = st.session_state["fut_updated"]
funding_src = st.session_state["fut_funding_src"]

if df.empty:
    st.warning("Taranacak coin bulunamadı. Lütfen hacim filtresini düşürüp tekrar tarayın.")
    st.stop()

# --- 1. BTC PIYASA PUSULASI ---
btc_rows = df[df["Coin"] == "BTC"]
if not btc_rows.empty:
    btc = btc_rows.iloc[0]
    btc_trend = btc["4s Trend"]
    if "Yükseliş" in btc_trend:
        regime_msg = "🟢 **Piyasa Pusulası (BTC Yükseliş):** Ana yön yukarı. **LONG** sinyallerine öncelik verin; SHORT işlemlerde ekstra seçici olun."
        st.success(f"{regime_msg} · BTC: `{btc['Fiyat']}` (`{btc['24s %']:+.2f}%`) · RSI: `{btc['RSI (1s)']}`")
    elif "Düşüş" in btc_trend:
        regime_msg = "🔴 **Piyasa Pusulası (BTC Düşüş):** Ana yön aşağı. **SHORT** sinyallerine öncelik verin; LONG işlemlerde acele etmeyin."
        st.error(f"{regime_msg} · BTC: `{btc['Fiyat']}` (`{btc['24s %']:+.2f}%`) · RSI: `{btc['RSI (1s)']}`")
    else:
        regime_msg = "🟡 **Piyasa Pusulası (BTC Yatay / Kararsız):** Hem LONG hem SHORT çalışabilir; sadece **75+ puanlı** net sinyalleri seçin."
        st.warning(f"{regime_msg} · BTC: `{btc['Fiyat']}` (`{btc['24s %']:+.2f}%`) · RSI: `{btc['RSI (1s)']}`")

# Filtrelenmis Long & Short Listeleri
long_df = df[
    (df["Long Puan"] >= min_score) & (df["Long Puan"] > df["Short Puan"])
].sort_values(by=["Long Puan", "24s Hacim (M$)"], ascending=[False, False])

short_df = df[
    (df["Short Puan"] >= min_score) & (df["Short Puan"] > df["Long Puan"])
].sort_values(by=["Short Puan", "24s Hacim (M$)"], ascending=[False, False])

st.caption(
    f"Son tarama: {updated_at} (TSİ) · Taranan coin: {len(df)} · Fonlama kaynağı: {funding_src}"
)

k1, k2, k3 = st.columns(3)
k1.metric("🟢 Güçlü LONG Adayı", f"{len(long_df)} coin")
k2.metric("🔴 Güçlü SHORT Adayı", f"{len(short_df)} coin")
k3.metric("🎯 Hedef Risk/Ödül", "1 : 2.35 (TP2)")

# --- SEKMELER ---
tab_long, tab_short, tab_btc, tab_ob, tab_calc, tab_rules = st.tabs([
    f"🟢 LONG ({len(long_df)})",
    f"🔴 SHORT ({len(short_df)})",
    "🏦 BTC Vadeli (Faiz)",
    "📚 Spot & Vadeli Tahta",
    "🧮 Risk Hesaplayıcı",
    "📘 Kurallar",
])

with tab_long:
    st.info(
        "**LONG Kuralı:** 4s + 1s trend yukarı, fiyat 24s VWAP üstünde, aşırı şişmemiş, son 4 saatte alıcılar baskın. "
        "Her coinin Stop-Loss ve TP1/TP2 seviyeleri volatilitesine (ATR) göre otomatik hesaplanmıştır."
    )
    if long_df.empty:
        st.warning(f"Şu an {min_score}+ puan alan güçlü LONG adayı yok. Piyasa düşüşte olabilir; **SHORT** sekmesine bakabilir veya puan eşiğinden 65 seçebilirsiniz.")
    else:
        render_signal_table(long_df, "LONG")

with tab_short:
    st.info(
        "**SHORT Kuralı:** 4s + 1s trend aşağı, fiyat 24s VWAP altında, aşırı çakılmamış, son 4 saatte satıcılar baskın. "
        "Her coinin Stop-Loss ve TP1/TP2 seviyeleri volatilitesine (ATR) göre otomatik hesaplanmıştır."
    )
    if short_df.empty:
        st.warning(f"Şu an {min_score}+ puan alan güçlü SHORT adayı yok. Piyasa yükselişte olabilir; **LONG** sekmesine bakabilir veya puan eşiğinden 65 seçebilirsiniz.")
    else:
        render_signal_table(short_df, "SHORT")

with tab_btc:
    b_top1, b_top2 = st.columns([3, 1.3])
    with b_top1:
        st.subheader("🏦 BTC Vadeli Küresel Borsa Özeti (CoinGlass Tarzı)")
    with b_top2:
        if st.button("🔄 Borsa Faizlerini Yenile", use_container_width=True, type="primary"):
            fetch_btc_global_futures.clear()

    with st.spinner("Büyük vadeli borsalardan canlı BTC faiz ve açık pozisyon verileri çekiliyor..."):
        btc_hub = fetch_btc_global_futures()

    if not btc_hub:
        st.error("Vadeli borsalardan şu an veri alınamadı. Lütfen birkaç saniye sonra tekrar deneyin.")
    else:
        btc_cur = btc_rows.iloc[0] if not btc_rows.empty else None
        lvl, decision_title, decision_sub, decision_reasons = evaluate_btc_futures_signal(btc_hub, btc_cur)

        getattr(st, lvl)(f"### Karar: {decision_title}\n{decision_sub}")

        # 4 Ana Metrik
        m1, m2, m3, m4 = st.columns(4)
        who_pays = "Long → Short öder" if btc_hub["weighted_fr"] >= 0 else "Short → Long öder"
        m1.metric("💰 Ağırlıklı Faiz (8s)", f"{btc_hub['weighted_fr']:+.4f}%", f"Yıllık {btc_hub['weighted_apr']:+.1f}% · {who_pays}")
        m2.metric("📊 Toplam Açık Pozisyon", fmt_usd(btc_hub["total_oi"]), f"{len(btc_hub['rows'])} büyük borsa")
        if btc_hub["avg_ls_long"] is not None:
            m3.metric("⚖️ Long / Short Hesap", f"%{btc_hub['avg_ls_long']:.1f} Long", f"%{100 - btc_hub['avg_ls_long']:.1f} Short")
        else:
            basis_txt = f"{btc_hub['avg_basis']:+.3f}%" if btc_hub["avg_basis"] is not None else "-"
            m3.metric("📐 Vadeli - Spot Primi", basis_txt, "Ort. Makas")
        m4.metric("₿ BTC Vadeli Ort. Fiyat", fmt_price(btc_hub["avg_mark"]), f"Saat: {btc_hub['updated_at']} TSİ")

        st.markdown("#### 🔍 Neden Bu Karar Çıktı?")
        for r_txt in decision_reasons:
            st.write(r_txt)

        # Borsa Karşılaştırma Tablosu
        st.markdown("#### 🌐 En Büyük Borsalarda Canlı BTC Vadeli Tablosu")
        ex_table = pd.DataFrame([
            {
                "Borsa": r["Borsa"],
                "Vadeli Fiyat": fmt_price(r["mark"]),
                "Faiz Oranı (8s %)": round(r["fr_8h_pct"], 4),
                "Yıllık Faiz (%)": round(r["apr_pct"], 1),
                "Açık Pozisyon": fmt_usd(r["oi_usd"]),
                "Kim Faiz Ödüyor?": "Long → Short" if r["fr_8h_pct"] >= 0 else "Short → Long",
            }
            for r in btc_hub["rows"]
        ])
        st.dataframe(
            ex_table,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Faiz Oranı (8s %)": st.column_config.NumberColumn("Faiz (8s)", format="%+.4f%%"),
                "Yıllık Faiz (%)": st.column_config.NumberColumn("Yıllık (APR)", format="%+.1f%%"),
            },
        )

        st.info(
            "**Faiz Oranı (Funding Rate) 10 Saniyede Nasıl Okunur?**\n"
            "• **Negatif (-):** Short açanlar çok kalabalık → **Short sıkışması (ALIM / LONG)** fırsatı doğabilir.\n"
            "• **%0.00 ile +%0.015 arası:** Normal ve sağlıklı piyasa → BTC trendi hangi yöndeyse o yönde kalın.\n"
            "• **+%0.030 ve üzeri:** Herkes kaldıraçlı Long'da → **Tepeden yakalanma / sert düşüş (SATIM / SHORT)** riski artar."
        )
        st.link_button("🌐 CoinGlass Canlı BTC Fonlama Sayfasıyla Kıyasla", "https://www.coinglass.com/FundingRate", use_container_width=True)

with tab_ob:
    st.subheader("📚 Canlı Spot & Vadeli Alım-Satım Tahtası (Balina Duvarları)")
    ranked_ob_coins = df.assign(
        MaxPuan=df[["Long Puan", "Short Puan"]].max(axis=1)
    ).sort_values(by="MaxPuan", ascending=False)["Coin"].tolist()

    ob_c1, ob_c2, ob_c3 = st.columns([2, 1.5, 1.5])
    with ob_c1:
        ob_coin = st.selectbox("Tahtasını Okumak İstediğiniz Coin:", ranked_ob_coins, key="ob_coin_select")
    with ob_c2:
        ob_band = st.selectbox(
            "Derinlik Bandı",
            options=[0.5, 1.0, 2.0, 5.0],
            index=2,
            format_func=lambda x: f"Fiyata ±%{x} Mesafe",
            key="ob_band_select",
        )
    with ob_c3:
        st.write("")
        ob_refresh = st.button("🔄 Tahtayı Canlı Yenile", use_container_width=True, type="primary")

    ob_cache_key = f"{ob_coin}_{ob_band}"
    if ob_refresh or st.session_state.get("ob_key") != ob_cache_key:
        with st.spinner(f"{ob_coin} Spot ve Vadeli emir tahtası okunuyor..."):
            base_url = get_working_binance_base()
            st.session_state["ob_data"] = fetch_spot_and_futures_orderbook(base_url, ob_coin, ob_band)
            st.session_state["ob_key"] = ob_cache_key

    ob_data = st.session_state["ob_data"]
    spot_ob, fut_ob = ob_data["spot"], ob_data["futures"]

    st.caption(
        f"**{ob_coin}USDT** · Son tahta çekimi: `{ob_data['fetched_at']} (TSİ)` · "
        f"Derinlik bandı: `±%{ob_band}` · Vadeli kaynak: `{ob_data['futures_src']}`"
    )

    level, verdict_title, verdict_desc = interpret_orderbooks(spot_ob, fut_ob)
    getattr(st, level)(f"**{verdict_title}** — {verdict_desc}")

    col_spot, col_fut = st.columns(2)
    with col_spot:
        render_orderbook_panel("🏦 Binance Spot Tahtası", spot_ob, "Gerçek alım-satım (nakit) emirleri")
    with col_fut:
        render_orderbook_panel("⚡ Vadeli (Futures) Tahtası", fut_ob, ob_data["futures_src"])

with tab_calc:
    st.subheader("🧮 Kasa & Kaldıraç Risk Hesaplayıcı + Coin Karnesi")

    # En yüksek puanlı coinleri üstte listele
    ranked_coins = df.assign(
        MaxPuan=df[["Long Puan", "Short Puan"]].max(axis=1)
    ).sort_values(by="MaxPuan", ascending=False)["Coin"].tolist()

    col_sel1, col_sel2, col_sel3, col_sel4 = st.columns(4)
    with col_sel1:
        sel_coin = st.selectbox("Coin Seçin:", ranked_coins)
    row = df[df["Coin"] == sel_coin].iloc[0]
    default_side_idx = 0 if row["Long Puan"] >= row["Short Puan"] else 1

    with col_sel2:
        sel_side = st.radio("İşlem Yönü:", ["LONG 🟢", "SHORT 🔴"], index=default_side_idx, horizontal=True)
    with col_sel3:
        wallet_usd = st.number_input("Toplam Kasanız ($)", min_value=10.0, value=500.0, step=50.0)
    with col_sel4:
        risk_pct = st.slider("İşlem Başı Maks. Risk (%)", min_value=0.5, max_value=5.0, value=2.0, step=0.5)

    is_long = sel_side.startswith("LONG")
    entry_p = float(row["Fiyat_Raw"])
    stop_p = float(row["Long Stop_Raw"] if is_long else row["Short Stop_Raw"])
    tp1_p = float(row["Long TP1_Raw"] if is_long else row["Short TP1_Raw"])
    tp2_p = float(row["Long TP2_Raw"] if is_long else row["Short TP2_Raw"])
    rec_lev = int(row["Safe_Lev_Int"])

    chosen_lev = st.slider(
        f"Kaldıraç Seçimi (Bu coin için güvenli öneri: {rec_lev}x — İzole Marjin)",
        min_value=1,
        max_value=15,
        value=rec_lev,
    )
    if chosen_lev > 7:
        st.warning("⚠️ 7x üzeri kaldıraçta ani iğneler likidasyon riskini hızla artırır. İzole marjin ve düşük kaldıraç önerilir.")

    stop_dist = abs(entry_p - stop_p) / entry_p
    tp1_dist = abs(tp1_p - entry_p) / entry_p
    tp2_dist = abs(tp2_p - entry_p) / entry_p

    max_loss_usd = wallet_usd * (risk_pct / 100.0)
    pos_size_usd = max_loss_usd / max(stop_dist, 0.001)
    margin_needed = pos_size_usd / chosen_lev

    if margin_needed > wallet_usd:
        margin_needed = wallet_usd
        pos_size_usd = wallet_usd * chosen_lev
        actual_loss_usd = pos_size_usd * stop_dist
        st.info("Not: Kasa sınırına göre pozisyon büyüklüğü otomatik ayarlandı.")
    else:
        actual_loss_usd = max_loss_usd

    tp1_profit = pos_size_usd * tp1_dist
    tp2_profit = pos_size_usd * tp2_dist
    # Yarısı TP1'de yarısı TP2'de kapanırsa ortalama net kâr:
    split_profit = (tp1_profit * 0.5) + (tp2_profit * 0.5)

    # Sonuç Kartları
    r1, r2, r3, r4 = st.columns(4)
    r1.metric("İşleme Koyacağınız Marjin", f"${margin_needed:,.2f}", f"{chosen_lev}x İzole")
    r2.metric("Toplam Pozisyon Büyüklüğü", f"${pos_size_usd:,.2f}", f"Stop: %{stop_dist*100:.2f}")
    r3.metric("Stop Olursa Maks. Kayıp", f"-${actual_loss_usd:,.2f}", f"-{(actual_loss_usd/wallet_usd)*100:.1f}% kasa", delta_color="inverse")
    r4.metric("TP1+TP2 Parçalı Kâr", f"+${split_profit:,.2f}", f"Full TP2: +${tp2_profit:,.2f}")

    # Fiyat Planı Kutusu
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Giriş Fiyatı", fmt_price(entry_p))
    p2.metric("🛑 Stop-Loss", fmt_price(stop_p))
    p3.metric("🎯 TP1 (%50 Kapat)", fmt_price(tp1_p))
    p4.metric("🏆 TP2 (Kalan %50)", fmt_price(tp2_p))

    st.link_button(f"📈 {sel_coin}USDT Binance Futures Grafiğini Aç", row["Grafik"], use_container_width=True)

    st.divider()
    coin_det = details[sel_coin]
    col_l, col_r = st.columns(2)
    with col_l:
        st.markdown(f"### 📋 {sel_coin} — {sel_side} Kriter Karnesi ({row['Long Puan'] if is_long else row['Short Puan']}/100)")
        checks = coin_det["long_checks"] if is_long else coin_det["short_checks"]
        for icon, text in checks:
            st.write(f"{icon} {text}")
        st.caption(
            f"24s VWAP: {fmt_price(coin_det['vwap_24h'])} · 1s EMA20: {fmt_price(coin_det['ema20_1h'])} · "
            f"1s EMA200: {fmt_price(coin_det['ema200_1h'])}"
        )

    with col_r:
        st.markdown(f"### 📊 {sel_coin} — Son 24 Saatlik Alım / Satım Akışı")
        st.caption(f"24s Toplam Alım: {coin_det['buy_24h_m']:.2f} M$ · Satım: {coin_det['sell_24h_m']:.2f} M$")
        ch_df = pd.DataFrame(coin_det["hourly_chart"]).set_index("Saat (TSİ)")
        st.bar_chart(ch_df, color=["#00C853", "#FF5252"], use_container_width=True)

with tab_rules:
    st.subheader("📘 Kaldıraçta Hayatta Kalma ve Kazanç Kuralları")
    st.markdown(
        """
        1. **BTC Pusulasına Ters Gitme:** En üstteki şerit yeşilse önceliğin **LONG**, kırmızıysa önceliğin **SHORT** olsun.
        2. **70 Puan Altına Girme:** Her saat işlem açmak zorunda değilsin. Kaliteli 2 işlem, rastgele 15 işlemden çok daha fazla kazandırır.
        3. **Daima İzole (Isolated) Marjin Kullan:** Çapraz (Cross) marjin tek bir hatada tüm kasanı riske atar. İzole marjinde riskin sadece o işleme koyduğun tutarla sınırlıdır.
        4. **TP1 Gelince İşlemi Bedavaya Çek:** Fiyat **TP1** hedefine ulaştığında pozisyonun **%50'sini kârla kapat** ve Stop-Loss emrini **giriş fiyatına** taşı. Artık o işlemden zarar etmen imkansız olur.
        5. **Zarardaki İşleme Ekleme Yapma:** Stop-Loss fiyatına gelmiş bir işlemde "biraz daha ekleyeyim ortalama düşsün" demek hesap patlatmanın bir numaralı sebebidir. Stop ol, sıradaki temiz sinyale bak.
        """
    )
    st.warning(
        "**Yasal ve Risk Hatırlatması:** Bu araç piyasa verilerini otomatik tarayarak teknik analiz ve risk hesabı kolaylığı sağlar; "
        "kesin kazanç garantisi vermez ve yatırım tavsiyesi değildir. Kaldıraçlı işlemler yüksek anapara kaybı riski taşır."
    )
