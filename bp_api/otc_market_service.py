"""OTC market helpers shared across transports."""
from datetime import date
from fastapi import HTTPException
from . import db, repositories_otc as rotc
from .quant.otc.calendar import gen_ko_observation_dates, roll_dates


def observation_dates(payload):
    if payload.maturity_date <= payload.start_date or (payload.maturity_date-payload.start_date).days > 366*30 or payload.freq_months < 1:
        raise HTTPException(400, "观察日范围或频率无效")
    with db.get_conn() as conn:
        cal = rotc.load_calendar_view(conn, payload.start_date, payload.maturity_date)
    # 与定价引擎同口径：起始日/到期日非交易日按 following 递延到交易日后再生成观察日与 BUS252 计数。
    eff_start = cal.roll(payload.start_date, "following") or payload.start_date
    eff_maturity = cal.roll(payload.maturity_date, "following") or payload.maturity_date
    if payload.dates:
        rolled = roll_dates(payload.dates, cal)
    else:
        dates = gen_ko_observation_dates(
            eff_start, eff_maturity, cal,
            freq_months=payload.freq_months, lock_term_months=payload.lock_term_months,
        )
        rolled = [{"requested": d.isoformat(), "effective": d.isoformat(), "rolled": False} for d in dates]
    for item in rolled:
        eff = item.get("effective")
        try:
            item["trading_days"] = cal.business_offset(eff_start, date.fromisoformat(eff)) if eff else None
        except (TypeError, ValueError):
            item["trading_days"] = None
    return {
        "dates": rolled,
        "bus252": {
            "start_date": payload.start_date.isoformat(),
            "effective_start_date": eff_start.isoformat(),
            "maturity_date": payload.maturity_date.isoformat(),
            "effective_maturity_date": eff_maturity.isoformat(),
            "trading_days_total": cal.business_offset(eff_start, eff_maturity),
            "day_basis": 252,
        },
    }

