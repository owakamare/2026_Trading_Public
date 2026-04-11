import json
from pathlib import Path
from collections import defaultdict

def scan_session(file_path):
    tob = {}
    
    # Store arbs
    pcp_arbs = []
    box_arbs_50_1 = []   # 950-1000
    box_arbs_50_2 = []   # 1000-1050
    box_arbs_100 = []    # 950-1050
    
    with open(file_path) as f:
        for line in f:
            r = json.loads(line)
            if r.get('event') != 'top_of_book':
                continue
                
            sym = r['symbol']
            if r.get('best_bid_px') is None or r.get('best_ask_px') is None:
                continue
                
            if sym not in tob:
                tob[sym] = {}
            tob[sym]['bid'] = r['best_bid_px']
            tob[sym]['ask'] = r['best_ask_px']
            tob[sym]['mid'] = r['mid_px']
            
            # --- PUT-CALL PARITY ---
            # S_syn = C - P + K
            for K, C_sym, P_sym in [(950, 'B_C_950', 'B_P_950'),
                                    (1000, 'B_C_1000', 'B_P_1000'),
                                    (1050, 'B_C_1050', 'B_P_1050')]:
                if all(s in tob and 'bid' in tob[s] for s in ['B', C_sym, P_sym]):
                    c_bid = tob[C_sym]['bid']; c_ask = tob[C_sym]['ask']
                    p_bid = tob[P_sym]['bid']; p_ask = tob[P_sym]['ask']
                    s_bid = tob['B']['bid']; s_ask = tob['B']['ask']
                    
                    # S_syn_bid = selling synthetic spot = sell Call at bid, buy Put at ask
                    s_syn_bid = c_bid - p_ask + K
                    # S_syn_ask = buying synthetic spot = buy Call at ask, sell Put at bid
                    s_syn_ask = c_ask - p_bid + K
                    
                    # Arb 1: Buy Actual Spot, Sell Synthetic Spot
                    profit1 = s_syn_bid - s_ask
                    # Arb 2: Sell Actual Spot, Buy Synthetic Spot
                    profit2 = s_bid - s_syn_ask
                    
                    pcp_arbs.append(max(profit1, profit2))
                    
            # --- BOX SPREADS ---
            # Value = (C1 - P1) - (C2 - P2) = K2 - K1
            def box_arb(K1, K2, C1s, P1s, C2s, P2s, theoretical):
                if not all(s in tob and 'bid' in tob[s] for s in [C1s, P1s, C2s, P2s]): return 0
                
                # S_syn = C - P + K
                c1_bid = tob[C1s]['bid']; c1_ask = tob[C1s]['ask']
                p1_bid = tob[P1s]['bid']; p1_ask = tob[P1s]['ask']
                c2_bid = tob[C2s]['bid']; c2_ask = tob[C2s]['ask']
                p2_bid = tob[P2s]['bid']; p2_ask = tob[P2s]['ask']
                
                # Buy Box = Buy C1, Sell P1, Sell C2, Buy P2 
                # (Long syn spot 1, Short syn spot 2)
                cost_to_buy_box = (c1_ask - p1_bid) - (c2_bid - p2_ask)
                # If we buy it for less than theoretical value
                profit_buy = theoretical - cost_to_buy_box
                
                # Sell Box = Sell C1, Buy P1, Buy C2, Sell P2
                revenue_sell_box = (c1_bid - p1_ask) - (c2_ask - p2_bid)
                # If we sell it for more than theoretical value
                profit_sell = revenue_sell_box - theoretical
                
                return max(profit_buy, profit_sell)

            v1 = box_arb(950, 1000, 'B_C_950', 'B_P_950', 'B_C_1000', 'B_P_1000', 50)
            if v1: box_arbs_50_1.append(v1)
            
            v2 = box_arb(1000, 1050, 'B_C_1000', 'B_P_1000', 'B_C_1050', 'B_P_1050', 50)
            if v2: box_arbs_50_2.append(v2)
            
            v3 = box_arb(950, 1050, 'B_C_950', 'B_P_950', 'B_C_1050', 'B_P_1050', 100)
            if v3: box_arbs_100.append(v3)
            
    print(f"Results for {file_path.name}:")
    def r(name, l):
        if not l: return
        pos = [x for x in l if x > 0]
        if pos:
            print(f"  {name:15}: {len(pos)/len(l)*100:5.1f}% profitable, mean_profit={sum(pos)/len(pos):.2f}, max={max(pos):.2f}")
        else:
            print(f"  {name:15}: NO ARBS FOUND")
            
    r("PCP", pcp_arbs)
    r("Box 950-1000", box_arbs_50_1)
    r("Box 1000-1050", box_arbs_50_2)
    r("Box 950-1050", box_arbs_100)
    print("-" * 40)

for p in list(Path('logs/obs-long-12h').glob('session-*/events.jsonl'))[:3]:
    scan_session(p)
