import json, glob

files = sorted(glob.glob('logs/obs-long-12h/session-*/events.jsonl'))
outcomes = []
tick_resolutions = set()

for f in files:
    res_tick = None
    winner = None
    prices = {'R_CUT': 0, 'R_HIKE': 0, 'R_HOLD': 0}
    snapshot = None
    
    with open(f) as fp:
        for line in fp:
            if not line.strip(): continue
            ev = json.loads(line)
            
            if ev.get('event') == 'top_of_book' and ev.get('symbol') in prices:
                prices[ev['symbol']] = ev.get('best_bid_px', 0) or ev.get('mid_px', 0)
            
            if ev.get('event') == 'news' and 'news_release' in ev:
                t = ev['news_release'].get('tick')
                if t is not None and t >= 3750 and snapshot is None:
                    snapshot = {k: v or 0 for k, v in prices.items()}
            
            if ev.get('event') == 'market_resolved':
                res_tick = ev.get('tick')
                winner = ev.get('winning_symbol')
                
    if res_tick is not None:
        tick_resolutions.add(res_tick)
    if winner and snapshot:
        implied_winner = max(snapshot, key=snapshot.get)
        outcomes.append({
            'sess': f.split('/')[-2][:12],
            'prices': snapshot,
            'implied': implied_winner,
            'actual': winner
        })

print("RESOLUTION TICKS ACROSS ALL SESSIONS:")
print(f"Unique resolution ticks found: {tick_resolutions}")

print("\nPREDICTION AT TICK 3750 (T-60s):")
correct = 0
for o in outcomes:
    match = o['implied'] == o['actual']
    if match: correct += 1
    prices_str = ", ".join([f"{k}: {v}" for k, v in o['prices'].items()])
    print(f"Session {o['sess']} | {prices_str} | Implied: {o['implied']} | Actual: {o['actual']} | Match: {match}")

print(f"\nTotal Accuracy: {correct}/{len(outcomes)} ({(correct/len(outcomes))*100}% no wrong implied outcomes)")
