/* Shared UID avatar, not an additional user database or an external image request. */
(() => {
  'use strict';
  const style = document.createElement('style');
  style.textContent = `.tlc-avatar-thumb{display:inline-flex;align-items:center;justify-content:center;flex:none;
    width:30px;height:30px;border-radius:50%;overflow:hidden;vertical-align:middle;margin-right:8px;
    background:#263444;border:1px solid #586a7a;color:#b4c9d7;font-size:13px}
  .tlc-avatar-thumb img,.avatar[data-avatar-uid] img{width:100%;height:100%;object-fit:cover;display:block}
  .avatar[data-avatar-uid]{display:flex;align-items:center;justify-content:center;overflow:hidden}
  [data-avatar-uid]{overflow-wrap:anywhere}`;
  document.head.appendChild(style);
  const known = new Map();
  let pending = false;
  const uidOk = uid => /^\d{1,80}$/.test(String(uid || ''));
  function subjects() {
    const seen = new Set(), result = [];
    for (const el of document.querySelectorAll('[data-avatar-uid]')) {
      const uid = el.dataset.avatarUid;
      if (uidOk(uid) && !seen.has(uid)) {seen.add(uid);result.push(uid);}
      if (result.length >= 120) break;
    }
    return result;
  }
  function paint(el, entry) {
    const version = entry?.ready ? String(entry.version) : '';
    const isHero = el.classList.contains('avatar');
    if (el.dataset.avatarVersion === version && (version || el.dataset.avatarInitialized)) return;
    el.dataset.avatarVersion = version;
    el.dataset.avatarInitialized = '1';
    if (isHero) {
      el.replaceChildren();
      if (!version) {el.textContent = '◉';return;}
      const img = document.createElement('img');img.alt = '';img.decoding = 'async';
      img.src = entry.image;img.onerror = () => {img.replaceWith(document.createTextNode('◉'));};
      el.appendChild(img);return;
    }
    let thumb = el.querySelector(':scope > .tlc-avatar-thumb');
    if (!thumb) {
      thumb = document.createElement('span');thumb.className = 'tlc-avatar-thumb';
      el.prepend(thumb);
    }
    thumb.replaceChildren();
    if (version) {
      const img = document.createElement('img');img.alt = '';img.decoding = 'async';
      img.src = entry.image;img.onerror = () => {thumb.textContent = '●';};thumb.appendChild(img);
    } else thumb.textContent = '●';
  }
  async function refresh() {
    if (pending || document.hidden) return;
    const uids = subjects();if (!uids.length) return;
    pending = true;
    try {
      const qs = new URLSearchParams();uids.forEach(uid => qs.append('uid', uid));
      const response = await fetch('/api/avatars?' + qs.toString(), {cache:'no-store'});
      if (!response.ok) return;
      const data = await response.json();
      for (const [uid,item] of Object.entries(data.profiles || {})) known.set(uid,item);
      for (const el of document.querySelectorAll('[data-avatar-uid]')) {
        const u = el.dataset.avatarUid;
        if (known.has(u)) paint(el,known.get(u));
      }
    } catch (_) { /* UI decoration must never interrupt an event list. */ }
    finally {pending = false;}
  }
  let next = null;
  const observer = new MutationObserver(() => {
    if (next !== null) return;
    next = setTimeout(() => {next=null;refresh();},350);
  });
  observer.observe(document.body,{subtree:true,childList:true});
  window.setInterval(refresh,4000);
  refresh();
})();
