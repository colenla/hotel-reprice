# Hostex 销量快照（只读）

## When
用户问「今天/本月卖得怎么样」「入住率」「到手」「未来空房」「够不够月 7 万」等卖房经营快照。

## Discover local config
1. 优先读 `legacy/fast-ops/config.json`；没有则用同目录 `config.example.json`。
2. 店专属项（容量、月目标、token 路径、room_types、listing_map）只在本地配置；本技能不写死收件人或凭据内容。
3. Token：配置里的 `token_path`（常见 `config/secrets/hostex-access-token`）。需要时用 vault 技能核对路径是否存在，**永不输出 token**。

## Hard rules（不可改口）
- 时区：**Asia/Shanghai**
- 月目标（默认 70000）**只算实际卖房到手**；**储值不算**
- 到手 net = `rates.rate.amount − rates.commission.amount`；多晚均摊到间夜
- 取消不计售出；分母默认全开房间数（配置 `capacity_rooms`，本店 24）
- **只读**：不改价、不改库存/订单、不发邮件、不 flush/webhook、不动会员券

## Method
运行（工作目录任意）：

```bash
# 推荐：实时拉单（分页 GET /reservations，官方 curl 封装风格）
python3 legacy/fast-ops/sales_snapshot.py --save-cache

# 或用已有订单缓存/诊断文件回归
python3 legacy/fast-ops/sales_snapshot.py \
  --from-file /workspace/sales-diagnosis-20261106/reservations_fresh.json \
  --as-of YYYY-MM-DD --no-live
```

默认输入：
- `--as-of` = 上海今天
- 窗口：today / past7·14·28 完整夜 / 本月完整夜+含今日 / future（默认 14 日）
- 月外推：完整夜日均×当月天数；另给含今日估

输出：
- stdout JSON 摘要 + `brief_zh`
- `fast-ops/out/sales_snapshot_<date>.json` 与 `.md`
- 口径与来源时间写在 JSON `as_of` / `source` / `method`

## Reply shape（中文短结论）
覆盖：今日间夜/Occ/到手；本月累计与相对目标外推；近 7 完整夜；未来已订与空房估。注明「储值不计」。

## Fail-stop
- token 缺失、API `error_code!=200`、订单页连续失败 → 停止，报告错误；可用 `--from-file` 降级并标明数据陈旧。
- 勿把 OTA 门闩或储值流水混进「卖房到手」。

## Verify
- 对 `/workspace/sales-diagnosis-20261106/reservations_fresh.json` + `--as-of 2026-11-06`：past7 net=9904.75 RN=68；today 1606.1/11；future14 500/4；外推含今日≈40230（已回归）。
- 实时跑后检查 `out/sales_snapshot_*.json` 的 `as_of` 为上海时间。
