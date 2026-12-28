-- dev_02: 补齐 macro_rates 来源政策（8 行）
-- 说明：上游 ddl/102_mcp_source_onboarding.sql 假设 bp_next 已预置此 8 行而未写入；
-- Docker/NAS 自建库（如 balanced_portfolio）缺少这些记录会导致 /macro 页面与相关接口全部不可用。
-- 幂等：按 (dataset, source) upsert，保留已有 reviewed_at。

BEGIN;

INSERT INTO public.bp_source_policy (dataset, source, allow_web, allow_mcp, reviewed_at, notes) VALUES
    ('macro_rates', 'treasury', true, true, now(), '美国财政部名义国债收益率曲线（home.treasury.gov）'),
    ('macro_rates', 'real', true, true, now(), '美国财政部 TIPS 实际收益率曲线（home.treasury.gov）'),
    ('macro_rates', 'cn', true, true, now(), '中债国债收益率曲线（yield.chinabond.com.cn）'),
    ('macro_rates', 'cn2', true, true, now(), '中债商业银行/信用债收益率曲线（yield.chinabond.com.cn）'),
    ('macro_rates', 'gz', true, true, now(), '美联储 GZ 信用利差与超额债券溢价（federalreserve.gov）'),
    ('macro_rates', 'sofr', true, true, now(), '纽约联储 SOFR 担保隔夜融资利率（markets.newyorkfed.org）'),
    ('macro_rates', 'liquidity', true, true, now(), 'FRED 美联储流动性序列 WALCL/WDTGAL/WRBWFRBL（fred.stlouisfed.org）'),
    ('macro_rates', 'derived', true, true, now(), 'ads.macro_history 同日原始观测推导的利差与盈亏平衡通胀序列')
ON CONFLICT (dataset, source) DO UPDATE SET
    allow_web = EXCLUDED.allow_web,
    allow_mcp = EXCLUDED.allow_mcp,
    reviewed_at = COALESCE(public.bp_source_policy.reviewed_at, EXCLUDED.reviewed_at),
    notes = EXCLUDED.notes;

COMMIT;
