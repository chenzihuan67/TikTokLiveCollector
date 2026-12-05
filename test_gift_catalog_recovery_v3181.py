"""Offline regression for gift catalog recovery after BetterTok JA HTTP 410.

No live web calls. Simulates a TikTok response and loss of network, verifies
fallback persistence, source integrity, and unknown-not-zero semantics.
"""
from __future__ import annotations
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
import gift_catalog


def check():
    fake = {
        "gifts": [
            {"id": i, "name": ("バラ" if i == 5655 else f"Gift {i}"),
             "diamond_count": 1 if i % 5 else 100,
             "image": {"url_list": [f"https://example.invalid/images/{i}.png"]}}
            for i in range(5000, 5122)
        ] + [{"id": 5655, "name": "Rose", "diamond_count": 1,
               "image": {"url_list": ["https://example.invalid/rose.png"]}}]
    }
    parsed = gift_catalog._normalize_tiktok_gifts(fake)
    assert len(parsed) == 123
    assert parsed['5655']['coins'] == 1
    assert parsed['5655']['image'].endswith('rose.png')
    missing = gift_catalog._normalize_tiktok_gifts({"gifts": [
        {"id": 19870, "name": "Unknown Price Gift", "image": {"url_list": []}}
    ]})
    assert missing['19870']['coins'] is None
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / 'config').mkdir()
        preexisting = {"details_by_gift_id": {"5655": {"gift_id": "5655", "name_ja": "バラ", "source":"manual", "verified": True}}}
        (root / 'config' / 'gift_catalog_ja_cache.json').write_text(json.dumps(preexisting,ensure_ascii=False),'utf8')
        g = gift_catalog.GiftCatalogSync(root)
        with patch.object(gift_catalog, '_fetch_tiktok_gifts_index', return_value=parsed):
            g._update_worker('manual')
        st = g.status()
        assert st['state'] in {'ok','warn'}, st
        assert st['hint_count'] == 123
        assert g.tiktok_rows()['5655']['coins'] == 1
        assert g.names_by_id()['5655'] == 'バラ'
        saved = json.loads(g.hints_path.read_text('utf8'))
        assert saved['_gift_count'] == 123
        # Reopen from disk, then simulate upstream HTTP failure.
        g2 = gift_catalog.GiftCatalogSync(root)
        with patch.object(gift_catalog, '_fetch_tiktok_gifts_index', side_effect=RuntimeError('network down')):
            g2._update_worker('manual')
        st2=g2.status()
        assert st2['state'] == 'warn', st2
        assert g2.tiktok_rows()['5655']['coins'] == 1
        assert g2.names_by_id()['5655'] == 'バラ'
        assert json.loads(g.hints_path.read_text('utf8')) == saved
        # Read-only page polling should never rewrite the metadata file.
        before=g2.meta_path.stat().st_mtime_ns
        for _ in range(50):
            assert len(g2.tiktok_rows()) == 123
        assert before == g2.meta_path.stat().st_mtime_ns
        # A partial upstream response must not replace the saved complete result.
        with patch.object(gift_catalog, '_fetch_tiktok_gifts_index', return_value=missing):
            g2._update_worker('manual')
        assert len(g2.tiktok_rows()) == 123
        assert g2.status()['state'] == 'warn'
        assert json.loads(g2.hints_path.read_text('utf8')) == saved
    return {"passed":True, "gift_count":len(parsed),"checks":["source fields","prices and images", "JA alias preservation", "offline cache", "no UI write", "partial-response rejection"]}


if __name__ == '__main__':
    print(json.dumps(check(),ensure_ascii=False,indent=2))
