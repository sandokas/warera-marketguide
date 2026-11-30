# Optional equipment pricing report

The `--equipment-pricing` flag adds a section to database-backed reports. It defaults off. The section covers helmets, chest armor, gloves, trousers, boots, and weapons. Goods supply the material quotes.

## Equipment tables

Use completed equipment sales in the report's seven-day window. Group full-condition sales by catalog item code and exact stat combination. Show the condition filter and reporting window. Include all six rarities per slot. Preserve the sale count and provide a CSV with the stats and price of each qualifying sale.

| Rarity | Recorded stats | Sales | 7-day median sale | Dismantle value | Random fabrication cost | Gain from dismantling | Vs. random fabrication |
|---|---|---|---|---|---|---|---|

Render the published tables as static PNGs. Split by rarity if needed for legibility, keeping both benchmark amounts and both signed differences visible in each row. Capture the full table without the surrounding heading or whitespace.

## Recipe inputs

| Example trouser code | Rarity | Scraps recovered | Random craft scraps | Random craft steel |
|---|---|---:|---:|---:|
| `pants1` | Common | 6 | 6 | 1 |
| `pants2` | Uncommon | 18 | 18 | 2 |
| `pants3` | Rare | 54 | 54 | 4 |
| `pants4` | Epic | 162 | 162 | 8 |
| `pants5` | Legendary | 486 | 486 | 16 |
| `pants6` | Mythic | 1,460 | 1,460 | 32 |

Recipes apply by rarity across slots. Use the [equipment catalog](../src/warera_quant/assets/official/equipment.json) for armor and the [item catalog](../src/warera_quant/assets/official/items.json) for weapons. The quantities above come from the [WarEra Toolkit](https://warera-toolkit.vercel.app/dismantle_calculator). Craft Random produces one item of the chosen rarity in a random slot.

## Price calculations

- Dismantle value equals scraps recovered times the scraps bid.
- Random fabrication cost equals recipe scraps times the scraps ask plus recipe steel times the steel ask.
- Dismantle gain equals dismantle value minus the seven-day median sale price. A positive gain means dismantling pays more.
- The random fabrication difference equals the seven-day median sale price minus random fabrication cost. Calculate both differences before rounding and label them as gross before fees.

Use the latest stored order-book snapshot at or before the report cutoff for each material. Display the bid or ask used and its observation time. Label older quotes with their age and show the affected benchmark as unavailable if a required quote is missing. For a current report, the normal sync can supply fresh quotes. Database-only report generation uses the stored snapshots. Label top-of-book quotes as reference prices when the recipe or recovery quantity exceeds the available quantity at that price.

## Implementation and verification

1. Wire the flag through `cli.py` and the database-backed report workflow. Read completed sales and material quotes through `market_data.py` and existing `MarketStore` queries.
2. Compute medians and benchmarks in `metrics.py`. Pass prepared rows to the renderer in `report.py`.
3. Verify the toggle produces the additional table and sale-level CSV only when enabled. Check historic cutoffs, missing quotes, and the PNG layout. Reproduce the 30 November sample using the captured quotes. Epic dismantling should be 41.148 coins, random fabrication should be 56.110 coins, and the 26-armor median of 59.394 should produce differences of −18.246 and +3.284 coins.

For a later iteration, add fast and patient asking prices, trends by comparable stat roll, and a current buy ranking if active equipment listings become available.
