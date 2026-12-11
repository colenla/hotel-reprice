# 渠道规则（泛型）

不含任何门店真实 listing / 房价。实现见 `engine/lib/channels.py`、`channel_writer.py`、`constants.py`。

## 写入映射

| 渠道 | `channel_type`（默认） | 写入值 |
|---|---|---|
| 美团酒店 | `meituan_hotel` | 卖价 `P` |
| 携程 | `ctrip` | 卖价 `P` |
| 抖音 | `tiktok` | `round(P/2)` |
| 自有微店 | （不经 Hostex prices） | `priceFen = round(P/2)*100` |
| 住客云 | `zhukeyun` | **停用，不写** |

可用环境变量覆盖全价/半价集合：`HOSTEX_CHANNELS_FULL_P`、`HOSTEX_CHANNELS_HALF`。

## 读回

- 美团 / 抖音：对所写卖价（或半价）核对。  
- 携程：日历常见约 `0.88×P` **净价展示**，不是第二卖价；核验接受卖价或净价带。  
- Hostex「合同应得」≠ 挂牌 `P`，禁止直接比较后改价。

## 超团 / 团购

部分美团团购 listing 的日历可能 403 或价格不可经 `POST /listings/prices` 修改。  
将这些 id 放入 `config/chaotuan_listings.json`（示例为占位符）。读回不变时先排除超团，再考虑重试。

## 其它

- 最小写入步长默认 `|Δ|≥20`。  
- 不写库存、不写限制。  
- 官方写价 API 仅 Hostex v3。
