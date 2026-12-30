"""Explicit GICS-sector proxy mapping for Layer 4 relative-strength comparisons.

Alpaca's Trading API Asset model exposes tradability and instrument metadata,
not a sector or industry classification. This curated map therefore covers
commonly traded liquid equities; unmapped symbols remain eligible but receive
a neutral sector-relative-strength component until the map is maintained.
"""

SECTOR_ETF_BY_SYMBOL: dict[str, str] = {
    # Communication Services
    "GOOG": "XLC", "GOOGL": "XLC", "META": "XLC", "NFLX": "XLC",
    "DIS": "XLC", "T": "XLC", "VZ": "XLC", "TMUS": "XLC",
    "CHTR": "XLC", "CMCSA": "XLC", "FOXA": "XLC", "FOX": "XLC",
    # Consumer Discretionary
    "AMZN": "XLY", "TSLA": "XLY", "HD": "XLY", "MCD": "XLY",
    "NKE": "XLY", "LOW": "XLY", "BKNG": "XLY", "TJX": "XLY",
    "SBUX": "XLY", "CMG": "XLY", "MAR": "XLY", "ABNB": "XLY",
    "ORLY": "XLY", "F": "XLY", "GM": "XLY",
    # Consumer Staples
    "WMT": "XLP", "COST": "XLP", "PG": "XLP", "KO": "XLP",
    "PEP": "XLP", "PM": "XLP", "MO": "XLP", "CL": "XLP",
    "KHC": "XLP", "KR": "XLP", "MDLZ": "XLP", "STZ": "XLP",
    "HSY": "XLP", "EL": "XLP", "TGT": "XLP",
    # Energy
    "XOM": "XLE", "CVX": "XLE", "COP": "XLE", "SLB": "XLE",
    "EOG": "XLE", "PSX": "XLE", "VLO": "XLE", "OXY": "XLE",
    "MPC": "XLE",
    # Financials
    "JPM": "XLF", "BAC": "XLF", "WFC": "XLF", "C": "XLF",
    "GS": "XLF", "MS": "XLF", "BK": "XLF", "BLK": "XLF",
    "SCHW": "XLF", "AXP": "XLF", "COF": "XLF", "PYPL": "XLF",
    "V": "XLF", "MA": "XLF", "ICE": "XLF", "CME": "XLF",
    "SPGI": "XLF", "MCO": "XLF", "USB": "XLF", "PNC": "XLF",
    "TFC": "XLF", "BRK.B": "XLF",
    # Health Care
    "LLY": "XLV", "JNJ": "XLV", "ABBV": "XLV", "MRK": "XLV",
    "UNH": "XLV", "PFE": "XLV", "ISRG": "XLV", "ABT": "XLV",
    "TMO": "XLV", "DHR": "XLV", "AMGN": "XLV", "GILD": "XLV",
    "REGN": "XLV", "BSX": "XLV", "MDT": "XLV", "CVS": "XLV",
    "CI": "XLV", "ELV": "XLV", "VRTX": "XLV", "MRNA": "XLV",
    # Industrials
    "CAT": "XLI", "GE": "XLI", "RTX": "XLI", "HON": "XLI",
    "UPS": "XLI", "DE": "XLI", "ETN": "XLI", "PH": "XLI",
    "LMT": "XLI", "UNP": "XLI", "WM": "XLI", "MMM": "XLI",
    "CMI": "XLI", "FDX": "XLI", "BA": "XLI", "GD": "XLI",
    "EMR": "XLI",
    # Information Technology
    "AAPL": "XLK", "MSFT": "XLK", "NVDA": "XLK", "AVGO": "XLK",
    "ORCL": "XLK", "CRM": "XLK", "AMD": "XLK", "QCOM": "XLK",
    "TXN": "XLK", "CSCO": "XLK", "IBM": "XLK", "INTU": "XLK",
    "NOW": "XLK", "AMAT": "XLK", "MU": "XLK", "LRCX": "XLK",
    "KLAC": "XLK", "ADI": "XLK", "INTC": "XLK", "ACN": "XLK",
    "PANW": "XLK", "ANET": "XLK", "PLTR": "XLK", "ADBE": "XLK",
    "WDAY": "XLK", "MSI": "XLK", "APH": "XLK",
    # Materials
    "LIN": "XLB", "APD": "XLB", "SHW": "XLB", "ECL": "XLB",
    "FCX": "XLB", "NEM": "XLB", "CTVA": "XLB", "DD": "XLB",
    "PPG": "XLB",
    # Real Estate
    "PLD": "XLRE", "AMT": "XLRE", "EQIX": "XLRE", "SPG": "XLRE",
    "O": "XLRE", "WELL": "XLRE", "VICI": "XLRE", "PSA": "XLRE",
    "DLR": "XLRE", "CBRE": "XLRE",
    # Utilities
    "NEE": "XLU", "SO": "XLU", "DUK": "XLU", "CEG": "XLU",
    "AEP": "XLU", "EXC": "XLU", "XEL": "XLU", "SRE": "XLU",
    "ED": "XLU", "PEG": "XLU",
}


# Industry and economic proxies, not claims about legal GICS membership.
# Keep single-factor instruments in one shortlist group, never group operating
# companies with an ETF merely because their revenues are correlated.
PROXIES = {
    "SOXX": "AMAT AMD ASML AVGO CRDO INTC KLAC LRCX MRVL MU NVDA QCOM TXN ADI "
            "MTSI LSCC ARM ASX MKSI ENTG ALAB CBRS DRAM TSM ON NXPI TER MPWR SWKS",
    "XLK": "FLEX CLS CIEN AAOI NET DDOG NTSK CRWD DELL IONQ FROG COHR NBIS FN "
           "CRWV OKTA ANT SNOW MDB ZS FTNT WDAY TEAM DOCU",
    "XLY": "FIVE CHWY",
    "XLP": "CELH",
    "XLI": "MTZ BE",
    "XLB": "MP",
    "XLC": "ASTS",
    "XLF": "HOOD CRCL COIN",
}
for proxy, members in PROXIES.items():
    SECTOR_ETF_BY_SYMBOL.update(dict.fromkeys(members.split(), proxy))

# Spot funds and crypto-sensitive businesses lack a comparable GICS stock
# benchmark. Use the other liquid spot fund for the fund itself.
SPOT_BTC = frozenset({"IBIT", "FBTC", "ARKB", "BITB", "GBTC"})
SECTOR_ETF_BY_SYMBOL.update(dict.fromkeys(SPOT_BTC | {"MSTR", "HUT", "MARA", "RIOT"}, "IBIT"))
SECTOR_ETF_BY_SYMBOL["IBIT"] = "FBTC"
SECTOR_ETF_BY_SYMBOL.update(dict.fromkeys(("BMNR", "ETHA", "FETH"), "ETHA"))
SECTOR_ETF_BY_SYMBOL["ETHA"] = "FETH"
SECTOR_ETF_BY_SYMBOL["APLD"] = "XLK"


def exposure_group(symbol: str) -> str:
    if symbol in SPOT_BTC or symbol in {"MSTR", "HUT", "MARA", "RIOT", "COIN"}:
        return "BTC"
    if symbol in {"CIEN", "COHR", "AAOI", "FN"}:
        return "optical"
    return SECTOR_ETF_BY_SYMBOL.get(symbol, symbol)


def sector_benchmarks_for_symbols(symbols: list[str]) -> tuple[str, ...]:
    """Return only the sector ETF proxies needed by the current candidate pool."""
    return tuple(
        sorted(
            {
                SECTOR_ETF_BY_SYMBOL[symbol.upper()]
                for symbol in symbols
                if symbol.upper() in SECTOR_ETF_BY_SYMBOL
            }
        )
    )
