import { useEffect, useState } from 'react';
import { SlidersHorizontal, Trash2 } from 'lucide-react';
import { apiService } from '../services/apiService';
import './StoreCardBuilder.css';

type Tier = { minimum: number; percent: number };
export type Card = {
  signature: string; hashtag: boolean; bold: boolean;
  partners: boolean; round90: boolean; tiers: Tier[];
};
const blank: Card = { signature: '', hashtag: false, bold: false, partners: true, round90: false, tiers: [] };
const key = 'ghostpost.card.v2';
export function loadCard(): Card {
  try {
    const saved = JSON.parse(localStorage.getItem(key) || 'null');
    if (saved && Array.isArray(saved.tiers) && saved.tiers.every((t: Tier) => t && typeof t === 'object'))
      return { ...blank, ...saved };
  } catch { /* private browsing */ }
  return blank;
}

export function validCard(card: Card) {
  return card.tiers.every(({ minimum, percent }, i) =>
    Number.isInteger(minimum) && minimum >= 0 && minimum <= 10000000 &&
    Number.isFinite(percent) && percent >= 0 && percent <= 1000 &&
    (!i || minimum > card.tiers[i - 1].minimum));
}
type Props = {
  card: Card; change: (card: Card) => void;
  pricing: { price_mode: string; currency: string; retail_markup: number; single_markup: number;
    wholesale_markup: number; drop_markup: number };
};
const toggles = [
  ['bold', 'Жирный заголовок'], ['hashtag', 'Хештег категории'],
  ['partners', 'Цены для партнёров в посте'], ['round90', 'Округлять розницу вверх до окончания 90'],
] as const;

export function StoreCardBuilder({ card, change, pricing }: Props) {
  const [source, setSource] = useState('Вязаный костюм с пайетками\nСвитер и брюки\nЕдиный размер 42–48\nОпт — 3400\nШтучно — 3800 ₽');
  const [preview, setPreview] = useState<{text?: string; base?: number; error?: string}>({});
  const [storageError, setStorageError] = useState(false);
  const payload = JSON.stringify({ ...pricing, card, source });
  const valid = validCard(card);
  useEffect(() => {
    if (!valid) return;
    try { localStorage.setItem(key, JSON.stringify(card)); setStorageError(false); }
    catch { setStorageError(true); }
  }, [card, valid]);
  useEffect(() => {
    const abort = new AbortController();
    setPreview({});
    if (!source.trim() || !valid) return;
    const timer = setTimeout(async () => {
      try {
        const response = await apiService.storePreview(payload, abort.signal);
        if (!abort.signal.aborted) setPreview(response);
      } catch {
        if (!abort.signal.aborted) setPreview({ error: 'Предпросмотр недоступен. Проверьте подключение и версию сервера.' });
      }
    }, 420);
    return () => { abort.abort(); clearTimeout(timer); };
  }, [payload, valid, source]);
  const last = card.tiers[card.tiers.length - 1];
  const single = pricing.price_mode === 'single';
  const edit = (index: number, patch: Partial<Tier>) =>
    change({ ...card, tiers: card.tiers.map((t, i) => i === index ? { ...t, ...patch } : t) });
  return <section className="store-builder">
    <h3><SlidersHorizontal size={18}/> Конструктор публикации</h3>
    <div className="sb-columns">
      <div>
        <div className="sb-row"><b>Подпись магазина</b>
          <button type="button" onClick={() => change({ ...card, bold: true, hashtag: true, signature: 'Velora — Стиль на каждый день' })}>Стиль Velora</button>
        </div>
        <input aria-label="Подпись магазина" maxLength={80} value={card.signature} placeholder="Без подписи"
          onChange={e => change({ ...card, signature: e.target.value })}/>
        {toggles.map(([field, label]) => field === 'partners' && single ? null :
          <label key={field}><input type="checkbox" checked={card[field]}
            onChange={e => change({ ...card, [field]: e.target.checked })}/>{label}</label>)}
        <div className="sb-row"><b>Пороги розничной наценки</b>
          <button type="button" disabled={card.tiers.length >= 12 || !valid}
            onClick={() => change({ ...card, tiers: [...card.tiers, { minimum: (last?.minimum ?? 0) + 1000,
              percent: single ? pricing.single_markup : pricing.retail_markup }] })}>+ Порог</button>
        </div>
        <p>До первого порога действует ползунок. Далее применяется процент последнего достигнутого порога.</p>
        {card.tiers.map((t, i) => <div key={i} className="sb-row">
          от <input type="number" aria-label="Порог закупки" min="0" max="10000000" value={Number.isFinite(t.minimum) ? t.minimum : ''}
            onChange={e => edit(i, { minimum: e.target.valueAsNumber })}/>{pricing.currency}
          <input type="number" aria-label="Процент наценки" min="0" max="1000" step="any" value={Number.isFinite(t.percent) ? t.percent : ''}
            onChange={e => edit(i, { percent: e.target.valueAsNumber })}/>%
          <button type="button" aria-label="Удалить порог" onClick={() => change({ ...card, tiers: card.tiers.filter((_, n) => n !== i) })}><Trash2 size={15}/></button>
        </div>)}
        {!valid && <p role="alert">Укажите возрастающие целые пороги от 0 до 10 млн и наценки от 0 до 1000%.</p>}
        <p>{storageError ? 'Браузер заблокировал сохранение.' : 'Настройки сохраняются в этом браузере для следующего запуска.'}</p>
      </div>
      <div>
        <b>Текст поставщика для проверки</b>
        <textarea aria-label="Пример поставщика" rows={5} maxLength={4096} value={source} onChange={e => setSource(e.target.value)}/>
        <p>Пример без AI, фото и отправки. Артикул и ссылка бота появятся при публикации, если настроены.</p>
        <div className="sb-chat" aria-live="polite">
          {preview.text ? <div className="sb-message">
            {preview.text.split('\n').map((line, i) => <div key={i}>
              {i === 0 && card.bold ? <strong>{line.replace(/^\*\*|\*\*$/g, '')}</strong> :
                line.startsWith('#') ? <span>{line}</span> : line || '\u00a0'}
            </div>)}
          </div> : <span>{!valid ? 'Проверьте пороги' : preview.error || (source.trim() ? 'Расчёт…' : 'Введите описание с ценой')}</span>}
        </div>
        {preview.base != null && <p>База расчёта · {preview.base} {pricing.currency}</p>}
      </div>
    </div>
  </section>;
}
