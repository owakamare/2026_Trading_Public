import os, glob
from collections import defaultdict
import statistics

logs = sorted([d for d in glob.glob('logs/rates-news-micro-live-*') if '20260405-191428' not in d])[-6:]
print(f"Scanning {len(logs)} logs: {[os.path.basename(l) for l in logs]}")

bursts = []
current_burst = None

for d in logs:
    log_path = os.path.join(d, 'strategy.log')
    if not os.path.exists(log_path): continue
    
    with open(log_path, 'r') as f:
        for line in f:
            if 'new_signal ' in line:
                parts = line.split(' INFO ')
                if len(parts) < 2: continue
                ts_str_time = parts[0][-12:]
                try:
                    h, m, s_ms = ts_str_time.split(':')
                    s, ms = s_ms.split(',')
                    t_sec = int(h)*3600 + int(m)*60 + int(s) + int(ms)/1000.0
                except:
                    continue
                
                if current_burst and (t_sec - current_burst['start_time']) > 15:
                    bursts.append(current_burst)
                    current_burst = None

                source = "unknown"
                strength = 0.0
                for frag in line.split():
                    if frag.startswith('source='): source = frag.split('=')[1]
                    elif frag.startswith('strength='): strength = float(frag.split('=')[1])

                if current_burst is None:
                    current_burst = {
                        'log': os.path.basename(d),
                        'start_time': t_sec,
                        'source': source,
                        'strength': strength,
                        'trades': 0,
                        'pnl_ticks': 0.0,
                        'exits': defaultdict(int),
                        'hold_sum': 0.0
                    }
                else:
                    if strength > current_burst['strength']:
                        current_burst['strength'] = strength

            elif 'trade_closed ' in line and current_burst:
                parts = line.split(' INFO ')
                if len(parts) < 2: continue
                ts_str_time = parts[0][-12:]
                try:
                    h, m, s_ms = ts_str_time.split(':')
                    s, ms = s_ms.split(',')
                    t_sec = int(h)*3600 + int(m)*60 + int(s) + int(ms)/1000.0
                except:
                    continue
                
                if abs(t_sec - current_burst['start_time']) > 20: 
                    bursts.append(current_burst)
                    current_burst = None
                    continue

                for frag in line.split():
                    if frag.startswith('realized_ticks='):
                        current_burst['pnl_ticks'] += float(frag.split('=')[1])
                        current_burst['trades'] += 1
                    elif frag.startswith('reason='):
                        current_burst['exits'][frag.split('=')[1]] += 1
                    elif frag.startswith('hold=') and frag.split('=')[1] != 'None':
                        try:
                            current_burst['hold_sum'] += float(frag.split('=')[1])
                        except: pass

        if current_burst:
            bursts.append(current_burst)
            current_burst = None

valid_bursts = [b for b in bursts if b['trades'] > 0]
for b in valid_bursts:
    b['avg_hold'] = b['hold_sum'] / b['trades']

print(f"\nFound {len(valid_bursts)} trading bursts.")
if not valid_bursts: exit(0)

valid_bursts.sort(key=lambda x: x['pnl_ticks'], reverse=True)

top_percent = max(1, int(len(valid_bursts) * 0.2))
bottom_half = max(1, int(len(valid_bursts) * 0.5))

top_bursts = valid_bursts[:top_percent]
bottom_bursts = valid_bursts[-bottom_half:]

def print_bucket_stats(name, bucket):
    if not bucket: return
    pnl = [b['pnl_ticks'] for b in bucket]
    strength = [b['strength'] for b in bucket]
    trades = [b['trades'] for b in bucket]
    holds = [b['avg_hold'] for b in bucket]
    
    print(f"\n--- {name} ({len(bucket)} bursts) ---")
    if pnl:
        print(f"PNL/Burst: Avg = {statistics.mean(pnl):.1f} | Min = {min(pnl):.1f} | Max = {max(pnl):.1f}")
        print(f"Signal Strength: Avg = {statistics.mean(strength):.2f}")
        print(f"Trades/Burst: Avg = {statistics.mean(trades):.1f}")
        print(f"Avg Hold Time: Avg = {statistics.mean(holds):.2f}s")
    
    total_exits = sum([b['trades'] for b in bucket])
    agg_exits = defaultdict(int)
    for b in bucket:
        for k, v in b['exits'].items():
            agg_exits[k] += v
            
    print("Exit Reasons:")
    for k, v in sorted(agg_exits.items(), key=lambda x: x[1], reverse=True):
        print(f"  {k}: {v/total_exits:.1%} ({v})")

print_bucket_stats("Top 20% Performers", top_bursts)
print_bucket_stats("Bottom 50% Performers", bottom_bursts)
