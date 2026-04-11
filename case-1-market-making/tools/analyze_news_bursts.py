import os, glob, re
from datetime import datetime
from collections import defaultdict
import statistics

def parse_time(ts_str):
    return datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S,%f")

logs = sorted([d for d in glob.glob('logs/rates-news-micro-live-*') if '20260405-191428' not in d])[-10:]
print(f"Scanning {len(logs)} logs: {[os.path.basename(l) for l in logs]}")

bursts = []
current_burst = None

for d in logs:
    log_path = os.path.join(d, 'strategy.log')
    if not os.path.exists(log_path): continue
    
    with open(log_path, 'r') as f:
        for line in f:
            m_time = re.match(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})', line)
            if not m_time: continue
            try:
                t = parse_time(m_time.group(1))
            except Exception:
                continue
            
            if 'new_signal' in line:
                if current_burst and (t - current_burst['start_time']).total_seconds() > 10:
                    bursts.append(current_burst)
                    current_burst = None
                
                if current_burst is None:
                    current_burst = {
                        'log': os.path.basename(d),
                        'start_time': t,
                        'source': None,
                        'strength': 0.0,
                        'trades': 0,
                        'pnl_ticks': 0.0,
                        'exits': defaultdict(int),
                        'hold_sum': 0.0,
                        'move_sum': 0.0
                    }
                
                m_src = re.search(r'source=(\S+)', line)
                m_str = re.search(r'strength=([\d\.]+)', line)
                if m_src and not current_burst['source']: 
                    current_burst['source'] = m_src.group(1)
                if m_str: 
                    s = float(m_str.group(1))
                    if s > current_burst['strength']: # take max strength
                        current_burst['strength'] = s
            
            elif 'trade_closed' in line and current_burst:
                if (t - current_burst['start_time']).total_seconds() > 20:
                    bursts.append(current_burst)
                    current_burst = None
                    continue
                
                m_pnl = re.search(r'realized_ticks=([\-\d.]+)', line)
                m_reason = re.search(r'reason=(\w+)', line)
                m_hold = re.search(r'hold=([\d.]+)', line)
                m_move = re.search(r'move=([\-\d.]+)', line)
                
                if m_pnl:
                    current_burst['pnl_ticks'] += float(m_pnl.group(1))
                    current_burst['trades'] += 1
                if m_reason:
                    current_burst['exits'][m_reason.group(1)] += 1
                if m_hold:
                    current_burst['hold_sum'] += float(m_hold.group(1))
                if m_move:
                    current_burst['move_sum'] += float(m_move.group(1))

        if current_burst:
            bursts.append(current_burst)
            current_burst = None

# Filter to bursts with trades
valid_bursts = [b for b in bursts if b['trades'] > 0]
for b in valid_bursts:
    b['avg_hold'] = b['hold_sum'] / b['trades']
    b['avg_move'] = b['move_sum'] / b['trades']

print(f"\nFound {len(valid_bursts)} trading bursts.")

if not valid_bursts:
    exit(0)

# Sort by PNL to analyze high vs low
valid_bursts.sort(key=lambda x: x['pnl_ticks'], reverse=True)

top_percent = int(len(valid_bursts) * 0.2)
bottom_half = int(len(valid_bursts) * 0.5)

top_bursts = valid_bursts[:top_percent]
bottom_bursts = valid_bursts[-bottom_half:]

def print_bucket_stats(name, bucket):
    if not bucket: return
    pnl = [b['pnl_ticks'] for b in bucket]
    strength = [b['strength'] for b in bucket]
    trades = [b['trades'] for b in bucket]
    holds = [b['avg_hold'] for b in bucket]
    
    print(f"\n--- {name} ({len(bucket)} bursts) ---")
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

print("\n--- Example High Performers ---")
for b in top_bursts[:3]:
    print(f"{b['start_time']} | {b['source']} | str={b['strength']:.2f} | trades={b['trades']} | pnl={b['pnl_ticks']:.1f} | {dict(b['exits'])}")

print("\n--- Example Stagnant/Loss Performers ---")
from random import sample
for b in sample(bottom_bursts, min(3, len(bottom_bursts))):
    print(f"{b['start_time']} | {b['source']} | str={b['strength']:.2f} | trades={b['trades']} | pnl={b['pnl_ticks']:.1f} | {dict(b['exits'])}")
