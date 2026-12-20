/* Modal de la Pokédex: todas las copias que tenés de un Pokémon. Solo lectura,
   sin controles; para editar una copia está el modal de carta. */
import { closeModal, ctx, lockScroll, nextToken } from './modal-core.js';
import { cardArt, el, esc, eur, photoUrl } from './ui.js';

/* La foto propia de la copia si existe, y si no el arte del catálogo. */
export function dexCopyArt(copy) {
  const own = copy.photos?.find((p) => p.is_primary) || copy.photos?.[0] || copy.display_photo;
  return own ? photoUrl(own) : cardArt(copy);
}

/* Tipo de carta de un Pokémon, para elegir cuál representa al tile (#116).
   Se prefiere la carta "pelada", luego Dark, luego la de un entrenador o Team
   Rocket ("Brock's…", "Rocket's…"); cualquier otra variante (Light, Shining…)
   queda última, para que solo aparezca si no hay nada mejor. Número más chico
   = más prioridad. */
export function dexTier(name) {
  const n = (name || '').toLowerCase();
  if (/['’´]s\s/.test(n)) return 2; // posesivo de entrenador / Rocket's → Gym
  if (n.startsWith('dark ')) return 1; // Dark Pokémon
  if (n.startsWith('light ') || n.startsWith('shining ')) return 3; // otras variantes
  return 0; // sin modificador
}

/* La copia que representa al Pokémon: primero por tipo (dexTier), y dentro del
   mismo tipo la de mayor precio unitario. Solo se baja de tipo si no hay ninguna
   copia del anterior. Una sin precio pierde contra cualquiera que tenga del mismo
   tipo, y entre iguales queda la primera (orden de set). */
export function dexBestCopy(copies) {
  let best = null;
  let bestTier = Infinity;
  let bestUnit = -1;

  for (const c of copies || []) {
    const tier = dexTier(c.name);
    const unit = c.value?.unit ?? -1;

    if (tier < bestTier || (tier === bestTier && unit > bestUnit)) {
      best = c;
      bestTier = tier;
      bestUnit = unit;
    }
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
