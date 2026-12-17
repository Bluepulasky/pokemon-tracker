/* Modal de la Pokédex: todas las copias que tenés de un Pokémon. Solo lectura,
   sin controles; para editar una copia está el modal de carta. */
import { closeModal, ctx, lockScroll, nextToken } from './modal-core.js';
import { cardArt, el, esc, eur, photoUrl } from './ui.js';

/* La foto propia de la copia si existe, y si no el arte del catálogo. */
export function dexCopyArt(copy) {
  const own = copy.photos?.find((p) => p.is_primary) || copy.photos?.[0] || copy.display_photo;
  return own ? photoUrl(own) : cardArt(copy);
}

/* La copia de mayor precio unitario. Una sin precio pierde contra cualquiera
   que tenga, y entre iguales queda la primera (orden de set). */
export function dexBestCopy(copies) {
  let best = null;
  for (const c of copies || []) {
    if (!best || (c.value?.unit ?? -1) > (best.value?.unit ?? -1)) best = c;
  }
  return best;
}

export const dexNumber = (dex) => `#${String(dex).padStart(3, '0')}`;

const shortId = (id) => String(id || '').split('-').slice(0, 2).join('-').toUpperCase();

function copyHtml(c) {
  const label = (list, key) => list?.find((x) => x.key === key)?.label || key || '';
  const src = dexCopyArt(c);
  const unit = c.value?.unit;
  const detail = [label(ctx.META?.variants, c.variant), c.condition].filter(Boolean).join(' · ');
  return `<div class="dex-copy">
    <div class="art">
      ${src ? `<img src="${esc(src)}" alt="${esc(c.name)}" loading="lazy">` : ''}
      ${c.quantity > 1 ? `<span class="badge qty">×${c.quantity}</span>` : ''}
    </div>
    <div class="label">
      <span class="nm">${esc(c.set_name || c.official_set_id || '')}</span>
      <span class="no">${esc(shortId(c.card_id))}${detail ? ` · ${esc(detail)}` : ''}</span>
      <span class="price">${unit != null ? esc(eur(unit)) : 'sin precio'}</span>
    </div>
  </div>`;
}

export function openDexModal(p) {
  nextToken();                       // invalida una carga en vuelo del modal de carta
  const root = document.getElementById('modal-root');
  const physical = p.copies.reduce((a, c) => a + (c.quantity || 0), 0);
  root.classList.remove('is-mobile');
  root.hidden = false;
  lockScroll(true);
  root.innerHTML = '';
  root.appendChild(el(`
  <div class="modal dex-modal">
    <div class="modal-head">
      <div>
        <h3>${esc(dexNumber(p.dex))} ${esc(p.name)}</h3>
        <div class="meta">${physical === 1 ? '1 copia' : `${physical} copias`}</div>
      </div>
      <button class="close" aria-label="Cerrar">&times;</button>
    </div>
    <div class="dex-copies">${p.copies.map(copyHtml).join('')}</div>
  </div>`));
  root.querySelector('.close').onclick = closeModal;
}
