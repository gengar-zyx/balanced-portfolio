-- 83: 允许 bp_stock_master.market 写入港股（HK），解除 ddl/55 仅限 A 股（SH/SZ/BJ）的约束。
BEGIN;

ALTER TABLE bp_stock_master
    DROP CONSTRAINT IF EXISTS ck_stock_market;

ALTER TABLE bp_stock_master
    ADD CONSTRAINT ck_stock_market CHECK (market IN ('SH', 'SZ', 'BJ', 'HK'));

COMMIT;
