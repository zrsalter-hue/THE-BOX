# BOSS calibration check on 65c+ trades (read-only), Dec 16 2026
Data: 733 closed paper trades with a known settlement (Dec 13 13:05 to Dec 16 09:57 MST).
- p_entry is the model's probability for the side bought, in points. edge = p_entry - original ask*100.
- On add-on rows (qty 2 or 3), entry_price is the average after the add-ons. The original ask = (p_entry-edge)/100.
- Two sets: avg entry_price>=0.65 (n=314, matches the earlier 65-75 NO n=112) and original ask>=0.65 (n=220, the set that survives the floor).
- Settlement win = (trades.result or windows.result) == side bought.
Files: load.py, calib.py/.txt/.json, edge.py/.txt/.json, recal.py/.txt, recal_select.py/.txt, nitro.py/.txt, nitro_grid.json, nitro2.py/.txt
