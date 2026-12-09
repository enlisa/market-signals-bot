# Notification examples

Real output of the production formatters (Telegram HTML source; `<b>` and `<code>` are the only tags used). Regenerate with `python tools_examples.py`.

### 1. Crypto MARKET signal
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>📡 🔵 SIGNAL PUBLISHED — ENTRY ACTIVE</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
Entry type: CRYPTO PAPER MARKET ENTRY

📍 Position: ACTIVE — simulated market entry filled at publication

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

↔️ Spread at publication: 0.01000000
💸 Est. cost / risk: 0.12 (spread + assumed fees)
⚖️ Risk/Reward to TP3: 1:4
RSI: 58.4

Quality Score: 84/100
Quality Score is a heuristic count of agreeing conditions, not a probability of profit.

📝 Status: PAPER ONLY
Entry reference: Binance ask (LONG) / bid (SHORT) at publication.
No automatic trading.
```

### 2. Forex PAPER_REFERENCE signal
```html
<b>📊 MARKETSCOPE · 💱 FOREX</b>
━━━━━━━━━━━━━━━━━━
<b>📡 🔵 SIGNAL PUBLISHED — ENTRY ACTIVE</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>EUR/USD</b>
Direction: <b>📈 LONG</b>
Entry type: FOREX PAPER REFERENCE ENTRY

📍 Position: ACTIVE — reference price entry at publication

🎯 Entry: <code>1.08500</code>
🛑 Stop Loss: <code>1.08400</code>
🟢 TP1: <code>1.08700</code>
💚 TP2: <code>1.08800</code>
🏆 TP3: <code>1.08900</code>

↔️ Spread: Not included in paper reference
⚖️ Risk/Reward to TP3: 1:4
RSI: 58.4

Quality Score: 84/100
Quality Score is a heuristic count of agreeing conditions, not a probability of profit.

📝 Status: PAPER ONLY
Entry reference: last closed 1m candle close.
Spread and slippage are not included.
No automatic trading.
```

### 3. LIMIT pending signal
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>⏳ 🔵 SIGNAL PUBLISHED — PENDING ENTRY</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
Entry type: CRYPTO PAPER LIMIT ENTRY

📍 Position: PENDING — not active yet
⏳ The paper position opens only if price trades up to the entry within 15 min of publication. Otherwise the signal expires: no position, no loss.
TP/SL events can only follow an ENTRY ACTIVATED message.

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

↔️ Spread at publication: 0.01000000
💸 Est. cost / risk: 0.12 (spread + assumed fees)
⚖️ Risk/Reward to TP3: 1:4
RSI: 58.4

Quality Score: 84/100
Quality Score is a heuristic count of agreeing conditions, not a probability of profit.

📝 Status: PAPER ONLY
Entry reference: limit level, waits until price reaches it.
No automatic trading.
```

### 4. Entry activation
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>🟢 ✅ ENTRY ACTIVATED</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
Price: <code>60.81000</code>
📍 Position: ACTIVE
ℹ️ The simulated position is now open (paper). TP and SL events can follow from here.
🕒 Event time: 2026-12-09 14:29 UTC (15:29 CET)

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Limit entry: waits for the entry level.
```

### 5a. TP1
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>🎯 🟢 TP1 REACHED</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
Price: <code>61.00616</code>
📍 Position: ACTIVE · result: PARTIAL (final result pending)
ℹ️ Partial milestone. Position still open, final result pending. Not a full win.
🕒 Event time: 2026-12-09 14:29 UTC (15:29 CET)

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Crypto simulated bid/ask entry reference.
```

### 5b. TP2
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>🥈 💚 TP2 REACHED</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
Price: <code>61.10424</code>
📍 Position: ACTIVE · result: PARTIAL (final result pending)
ℹ️ Partial milestone. Position still open, final result pending. Not a full win.
🕒 Event time: 2026-12-09 14:29 UTC (15:29 CET)

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Crypto simulated bid/ask entry reference.
```

### 5c. TP3 (confirmed closure)
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>🏆 🚀 TP3 REACHED — FULL WIN</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
Price: <code>61.20232</code>
📍 Position: CLOSED · result: FINAL
ℹ️ All targets reached. Position closed.
💰 PROFIT: +3.00R (paper, thirds scale-out model, before costs)
🕒 Event time: 2026-12-09 14:29 UTC (15:29 CET)

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Crypto simulated bid/ask entry reference.
```

### 6. Stop loss
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>🛑 🔴 STOP LOSS — LOSS</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
Price: <code>60.71192</code>
📍 Position: CLOSED · result: FINAL
ℹ️ The position was active and the stop is confirmed.
💰 RESULT: -1.00R (paper, thirds scale-out model, before costs)
🕒 Event time: 2026-12-09 14:29 UTC (15:29 CET)

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Crypto simulated bid/ask entry reference.
```

### 7. Break-even
```html
<b>📊 MARKETSCOPE · 💱 FOREX</b>
━━━━━━━━━━━━━━━━━━
<b>🤝 🟡 BREAK EVEN</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>EUR/USD</b>
Direction: <b>📈 LONG</b>
Price: <code>1.08400</code>
📍 Position: CLOSED · result: FINAL
ℹ️ Stopped after TP1; the result is flat (0.00R). Not a loss, not a win.
💰 RESULT: +0.00R (paper, thirds scale-out model, before costs)
🕒 Event time: 2026-12-09 14:29 UTC (15:29 CET)

🎯 Entry: <code>1.08500</code>
🛑 Stop Loss: <code>1.08400</code>
🟢 TP1: <code>1.08700</code>
💚 TP2: <code>1.08800</code>
🏆 TP3: <code>1.08900</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Forex reference-price simulation. Spread/slippage excluded.
```

### 8. Expired entry
```html
<b>📊 MARKETSCOPE · 🪙 CRYPTO</b>
━━━━━━━━━━━━━━━━━━
<b>⏰ ⚪ ENTRY NOT FILLED — EXPIRED</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>SOLUSDT</b>
Direction: <b>📈 LONG</b>
📍 Position: NOT OPENED
ℹ️ The entry level was not reached before the deadline. No position was opened, so this is not a loss.
🕒 Event time: 2026-12-09 14:29 UTC (15:29 CET)

🎯 Entry: <code>60.81000</code>
🛑 Stop Loss: <code>60.71192</code>
🟢 TP1: <code>61.00616</code>
💚 TP2: <code>61.10424</code>
🏆 TP3: <code>61.20232</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Limit entry: waits for the entry level.
```

### 9. Delayed alert
```html
<b>📊 MARKETSCOPE · 💱 FOREX</b>
━━━━━━━━━━━━━━━━━━
<b>⚠️ ⏰ DELAYED ALERT</b>
<b>🎯 🟢 TP1 REACHED</b>
━━━━━━━━━━━━━━━━━━

Symbol: <b>EUR/USD</b>
Direction: <b>📈 LONG</b>
Price: <code>1.08700</code>
📍 Position: ACTIVE · result: PARTIAL (final result pending)
ℹ️ Partial milestone. Position still open, final result pending. Not a full win.

⚠️ This event happened earlier. It is NOT a live update; price may have moved since.
🕒 Event time: 2026-12-09 13:20 UTC (14:20 CET)
📨 Notified: 2026-12-09 14:30 UTC (15:30 CET) (≈1 h 10 min later)

🎯 Entry: <code>1.08500</code>
🛑 Stop Loss: <code>1.08400</code>
🟢 TP1: <code>1.08700</code>
💚 TP2: <code>1.08800</code>
🏆 TP3: <code>1.08900</code>

Quality Score: 84/100

📝 Paper tracking only. No automatic trading.
Forex reference-price simulation. Spread/slippage excluded.
```

