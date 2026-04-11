import sys, json, re
from pathlib import Path
from collections import defaultdict

LOGS = Path('logs')
rd = sorted([d for d in LOGS.iterdir() if d.is_dir() and d.name.startswith('rates-news-micro-live-')])[-5:]

for d in rd:
    lp = d / 'strategy.log'
    if not lp.exists(): continue
    
    source_pnl = defaultdict(float)
    source_counts = defaultdict(int)
    
    # Map of exit_order_id -> entry_source
    order_sources = {}
    
    with open(lp) as f:
        for line in f:
            if '| submit ' in line and 'purpose=exit' in line:
                m_oid = re.search(r'order_id=([\w\d]+)', line)
                m_meta = re.search(r'metadata=(\{.*\})$', line)
                if m_oid and m_meta:
                    oid = m_oid.group(1)
                    meta_str = m_meta.group(1)
                    m_source = re.search(r"'entry_source': '([^']+)'", meta_str)
                    if m_source:
                        source = m_source.group(1)
                        if 'cpi' in source: source = 'CPI'
                        elif 'fedspeak' in source: source = 'FedSpeak'
                        order_sources[oid] = source
                        
            elif '| trade_closed ' in line:
                m_oid = re.search(r'order_id=([\w\d]+)', line)
                m_pnl = re.search(r'realized_ticks=([\-\d.]+)', line)
                if m_oid and m_pnl:
                    oid = m_oid.group(1)
                    pnl = float(m_pnl.group(1))
                    source = order_sources.get(oid, 'Unknown')
                    source_pnl[source] += pnl
                    source_counts[source] += 1
                    
    print(f'\nRun: {d.name}')
    for source in sorted(source_pnl.keys()):
        print(f'  {source:12s}: trades={source_counts[source]:4d}, PNL={source_pnl[source]:8.1f}')
