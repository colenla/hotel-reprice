# Hostex 挂牌核对（只读）

## When
用户说「核一下挂牌」「微店是不是半价」「美团和微店对一下」「某天/某房型渠道价」等。

## Discover local config
读 `legacy/fast-ops/config.json`（或 example）。`listing_map` / `room_types` / `token_path` / `price_audit_tol` / `default_audit_days` 来自本地配置。不写死店名以外的密钥。

## Hard rules
- **微店 zhukeyun = round(美团 × 0.5)**
- 门闩：**Hostex `POST /listings/calendar` 读回**；不以 OTA 前台滞后为准
- 只读：不写价、不同步半价实写、不发信、不动会员
- 时区标签 Asia/Shanghai（`as_of`）

## Method

```bash
# 默认：今天起 config.default_audit_days（常见 14）天
python3 legacy/fast-ops/price_audit.py

# 指定区间
python3 legacy/fast-ops/price_audit.py --start YYYY-MM-DD --end YYYY-MM-DD

# 或 --days N；附带携程旁证列
python3 legacy/fast-ops/price_audit.py --start YYYY-MM-DD --days 4 --with-ctrip
```

内部复用 `hostex_pricing_lib.find_zhukeyun_half_mismatches` + 日历读回。容差默认 1 元（`price_audit_tol`）。

输出：
- stdout：`n_ok` / `n_mismatch` / `mismatches_preview` / `brief_zh`
- `fast-ops/out/price_audit_<start>_<end>.json`（含全部 rows）
- 退出码：有偏差时为 1（仍是成功完成核对）

## Reply shape
报告区间、对齐数、偏差数；列出偏差房型/日期/美团/微店/期望半价。无偏差则明确「半价对齐」。

## Fail-stop
- calendar `error_code!=200` 或 token 缺失 → 停止
- 发现偏差：**只报告**，不擅自调用 `sync_zhukeyun_half` 实写；若用户要修，转到受控跑价/写价门闩并要本轮明确批准

## Verify
- 脚本能完成区间扫描并写出 out JSON
- 抽 1 格：手算 `round(meituan*0.5)` 与 JSON `mt_x05` 一致
- 不修改 `automation/last_*` 或任何 prices API
