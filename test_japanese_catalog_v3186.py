"""Offline Japanese source verification; never contacts fanatomy.jp or TikTok."""
import json, tempfile
from pathlib import Path
from unittest.mock import patch
import gift_catalog as g

HTML='''<html><body><main>
<a href="/gifts/rose"><div><span>🌹</span><h3>バラ</h3><p>Rose</p><p>1 コイン</p><small>約1円</small></div></a>
<a href="/gifts/rosa"><div>🌹<strong>ローザ</strong><span>Rosa</span><span>10 コイン</span></div></a>
<a href="/gifts/forever-rosa"><div>🌹<strong>永遠のローザ</strong><span>Forever Rosa</span><span>399 コイン</span></div></a>
<a href="/gifts/finger-heart"><b>🫰指ハート</b><small>Finger Heart</small><span>5 コイン</span></a>
<a href="/gifts/love-you-so-much">🥰大好き Love you so much 1 コイン約1円</a>
<a href="/gifts/incorrect"><b>誤訳</b><span>Rose</span><span>1 コイン</span></a>
<a href="/gifts/same-name"><b>別物</b><span>Same Name</span><span>5 コイン</span></a>
<a href="/gifts/same-name"><b>別物</b><span>Same Name</span><span>5 コイン</span></a>
<a href="/gifts/no-match"><h3>謎</h3><p>Unknown</p><p>2 コイン</p></a>
<a href="/gifts/rose"><h3>バラ</h3><span>Rose</span><p>1 コイン</p></a>
<a href="/gifts/new-jp"><h3>知らない</h3><span>New JP</span><p>6 コイン</p></a>
</main></body></html>'''

def test_parser():
    hints={'5655':{'en':'Rose','coins':1},'5656':{'en':'Rosa','coins':10},'5657':{'en':'Forever Rosa','coins':399},'5658':{'en':'Finger Heart','coins':5},'5659':{'en':'Love you so much','coins':1},'5660':{'en':'Same Name','coins':5},'5661':{'en':'Same Name','coins':5}}
    aliases,stats=g._resolve_fanatomy_aliases(HTML,hints)
    assert stats['tiles'] == 11, stats
    assert stats['ambiguous']>=1
    assert aliases['5655']['name_ja']=='バラ', aliases
    assert aliases['5656']['name_ja']=='ローザ', aliases
    assert aliases['5657']['name_ja']=='永遠のローザ', aliases
    assert aliases['5658']['name_ja']=='指ハート', aliases
    assert aliases['5659']['name_ja']=='大好き', aliases
    assert len(aliases)==5,aliases
    assert g._source_rank({'name_ja':'バラ','source':'fanatomy-ja'})<g._source_rank({'name_ja':'rose-locked','source':'manual'})
    return aliases

def test_jp_locale():
    base={'2':{'en':'Rose','coins':1},'3':{'en':'Different','coins':5},'4':{'en':'Same','coins':1}}
    jp={'2':{'en':'バラ','coins':1},'3':{'en':'別のギフト','coins':99},'4':{'en':'Same','coins':1},'5':{'en':'新ギフト','coins':1}}
    result=g._resolve_tiktok_locale_aliases(jp,base)
    assert set(result)=={'2'},result
    assert result['2']['name_ja']=='バラ' and result['2']['verified']

def test_offline_seed():
    base={'5655':{'en':'Rose','coins':1},'10':{'en':'Forever Rosa','coins':399}}
    matched=g._load_community_seed_aliases(Path('.'),base)
    assert matched.get('5655',{}).get('name_ja')=='バラ',matched
    assert all(row['source']=='community-seed' for row in matched.values())

def test_worker():
    with tempfile.TemporaryDirectory() as td:
        p=Path(td);(p/'config').mkdir()
        old={'details_by_gift_id':{'5655':{'gift_id':'5655','name_ja':'手动バラ','source':'manual','verified':True}}}
        (p/'config'/'gift_catalog_ja_cache.json').write_text(json.dumps(old,ensure_ascii=False),encoding='utf8')
        idx={str(n):{'en':f'Gift {n}','coins':1,'image':''} for n in range(10000,10080)}
        idx.update({'5655':{'en':'Rose','coins':1},'5656':{'en':'Rosa','coins':10},'5657':{'en':'Forever Rosa','coins':399},'5658':{'en':'Finger Heart','coins':5},'5659':{'en':'Love you so much','coins':1}})
        obj=g.GiftCatalogSync(p)
        with patch.object(g,'_fetch_tiktok_gifts_index',return_value=idx),patch.object(g,'_fetch_tiktok_ja_names',return_value=idx),patch.object(g,'_fetch_html',return_value=HTML):
            obj._update_worker('manual')
        assert obj.status()['state']=='ok',obj.status()
        assert obj.names_by_id()['5655']=='手动バラ',obj.names_by_id()
        assert obj.names_by_id()['5656']=='ローザ'
        assert obj.status()['ja_new_names']>=4
        cache=(p/'config'/'gift_catalog_ja_cache.json').read_bytes()
        old_index=(p/'config'/'gift_catalog_tiktok_index.json').read_bytes()
        obj2=g.GiftCatalogSync(p)
        with patch.object(g,'_fetch_tiktok_gifts_index',side_effect=RuntimeError('offline')),patch.object(g,'_fetch_tiktok_ja_names',side_effect=RuntimeError('JP offline')),patch.object(g,'_fetch_html',side_effect=RuntimeError('japan offline')):
            obj2._update_worker('manual')
        assert obj2.status()['state']=='warn'
        assert obj2.names_by_id()['5656']=='ローザ'
        assert (p/'config'/'gift_catalog_ja_cache.json').read_bytes()==cache
        assert (p/'config'/'gift_catalog_tiktok_index.json').read_bytes()==old_index
    return True

if __name__=='__main__':
    print('Parsed:',{k:v['name_ja'] for k,v in test_parser().items()})
    print('JP locale:',test_jp_locale())
    print('Offline seed:',test_offline_seed())
    print('Worker:',test_worker())
