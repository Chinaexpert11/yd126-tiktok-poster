import json
d = json.load(open(r'D:\yd126-social-poster\data\comment_ledger.json'))
pairs = [('tiktok', '7695976759032007956'), ('tiktok', '7695981499182533909'),
         ('tiktok', '7695985599706058004'), ('youtube', 'mfa4zt2Agz4'),
         ('youtube', 'GhQY0iHySK8'), ('youtube', 'hSrY9rAl4GM')]
for pf, pid in pairs:
    v = d.get(pf + ':' + pid)
    if not v:
        print(f"{pf}:{pid} -> MISSING")
        continue
    print(f"{pf}:{pid} -> ok={v.get('ok')} pinned={v.get('pinned')} uid={v.get('uid')} note={(v.get('note') or '')[:60]}")
print('ledger total:', len(d))
