/* Thin API client. Every response goes through the same error envelope. */

const TOKEN = localStorage.getItem('app_token') || '';

async function req(method, path, body, isForm = false) {
  const opts = { method, headers: {} };
  if (TOKEN) opts.headers['X-App-Token'] = TOKEN;
  if (body !== undefined) {
    if (isForm) opts.body = body;
    else { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  }
  const res = await fetch(path, opts);
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) throw new Error(data?.error?.message || `HTTP ${res.status}`);
  return data;
}

const qs = (o) => Object.entries(o)
  .filter(([, v]) => v !== '' && v != null)
  .map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join('&');

export const api = {
  meta:        ()             => req('GET', '/api/meta'),
  dashboard:   ()             => req('GET', '/api/dashboard'),
  history:     ()             => req('GET', '/api/stats/history'),
  sets:        ()             => req('GET', '/api/sets'),
  set:         (id)           => req('GET', `/api/sets/${id}`),
  missing:     (id, sort)     => req('GET', `/api/sets/${id}/missing?sort=${sort || 'number'}`),
  rebuildSet:  (id)           => req('POST', `/api/sets/${id}/rebuild`),
  card:        (id)           => req('GET', `/api/cards/${id}`),
  search:      (q)            => req('GET', `/api/search?q=${encodeURIComponent(q)}`),
  collection:  (f)            => req('GET', `/api/collection?${qs(f || {})}`),
  pokedex:     ()             => req('GET', '/api/pokedex'),
  rateCard:    (cardId, rating) => req('PUT', `/api/cards/${cardId}/rating`, { rating }),
  setTarget:   (cardId, target) => req('PUT', `/api/cards/${cardId}/target`, { target }),
  setNote:     (cardId, note)   => req('PUT', `/api/cards/${cardId}/target`, { note }),
  // reprints=1 for a Cartas tile that collapsed reprints into one card (#78).
  byCard:      (cardId, opts)  => req('GET', `/api/collection/by-card/${cardId}${
                                   opts && opts.reprints ? '?reprints=1' : ''}`),
  addItem:     (b)            => req('POST', '/api/collection', b),
  updateItem:  (id, b)        => req('PUT', `/api/collection/${id}`, b),
  deleteItem:  (id)           => req('DELETE', `/api/collection/${id}`),
  uploadPhoto: (id, file)     => { const fd = new FormData(); fd.append('photo', file);
                                   return req('POST', `/api/collection/${id}/photos`, fd, true); },
  deletePhoto: (id)           => req('DELETE', `/api/collection/photos/${id}`),
  setPrimary:  (id)           => req('PUT', `/api/collection/photos/${id}`, { is_primary: true }),
  setCover:    (id, on = true) => req('PUT', `/api/collection/photos/${id}`, { is_cover: on }),
  refreshPrices: ()           => req('POST', '/api/prices/refresh', {}),
  refreshAsync: ()            => req('POST', '/api/prices/refresh-async', {}),
  syncCatalog:  ()            => req('POST', '/api/maintenance/sync-catalog', {}),
  jobStatus:    ()            => req('GET', '/api/maintenance/status'),
  modifiers:    ()            => req('GET', '/api/prices/modifiers'),
  setModifier:  (kind, key, multiplier) =>
                                 req('PUT', `/api/prices/modifiers/${kind}/${key}`, { multiplier }),
  getSetMode:   (setId)        => req('GET', `/api/sets/${setId}/mode`),
  setSetMode:   (setId, mode)  => req('PUT', `/api/sets/${setId}/mode`, { mode }),
  setCardInSet:  (setId, cardId, action) =>
                                 req('PUT', `/api/sets/${setId}/card/${cardId}`, { action }),
  bulkCollect:  (setId, selector) =>
                                 req('PUT', `/api/sets/${setId}/collect`, { selector }),
  setHidden:    (setId, hidden) => req('PUT', `/api/sets/${setId}/hidden`, { hidden }),
  setLoose:     (setId, enabled) => req('PUT', `/api/sets/${setId}/loose`, { enabled }),
  hiddenSets:   ()            => req('GET', '/api/maintenance/hidden-sets'),
  health:       ()            => req('GET', '/api/maintenance/health'),
  episodes:     (q)           => req('GET', '/api/maintenance/episodes'
                                   + (q ? `?q=${encodeURIComponent(q)}` : '')),
  importEpisode:(id)          => req('POST', `/api/maintenance/episodes/${id}/import`, {}),
  versions:     (cardId)      => req('GET', `/api/prices/versions?card_id=${encodeURIComponent(cardId)}`),
  quotes:       (cardId, variant) =>
                                 req('GET', `/api/prices/${cardId}/quotes` + (variant ? `?variant=${encodeURIComponent(variant)}` : '')),
  importTargets: (file) => {
    const body = new FormData();
    body.append('file', file);
    return fetch('/api/maintenance/targets/import', { method: 'POST', body })
      .then(async (r) => {
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
        return data;
      });
  },
  exportTargetsUrl: (setId) =>
    '/api/maintenance/targets/export' + (setId ? `?set_id=${encodeURIComponent(setId)}` : ''),
  applyCardMeta: (overwrite) =>
                                 req('POST', `/api/maintenance/card-meta/apply${overwrite ? '?overwrite=1' : ''}`, {}),
  importCardMeta: (file, overwrite) => {
    const body = new FormData();
    body.append('file', file);
    return fetch(`/api/maintenance/card-meta/import${overwrite ? '?overwrite=1' : ''}`,
      { method: 'POST', body })
      .then(async (r) => {
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error((data.error && data.error.message) || `HTTP ${r.status}`);
        return data;
      });
  },
  cardMetaExportUrl: () => '/api/maintenance/card-meta/export',
  setManualPrice: (cardId, variant, price) =>
                                 req('PUT', `/api/prices/manual/${cardId}/${variant}`, { price }),
};
