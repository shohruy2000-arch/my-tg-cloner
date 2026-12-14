import { useState } from 'react';

export type SupplierReport = {
  scanned: number;
  pairs: {
    reason: string; currency: string; rate: 'retail' | 'opt' | 'drop'; delta: number;
    offers: { title: string; channel: string; post?: number; code: string; amount: number; rates: Partial<Record<"retail" | "opt" | "drop", number>> }[];
  }[];
};

const labels = { retail: 'Штучная или базовая цена', opt: 'Опт', drop: 'Дроп' };
const panel = { padding: 16, borderRadius: 16, background: '#ffffff08', border: '1px solid #ffffff18' };
const fmt = new Intl.NumberFormat('ru-RU');

export function SupplierOffers({ report, refresh }: {report?: SupplierReport; refresh: () => void}) {
  const [query, setQuery] = useState('');
  const pairs = report?.pairs.filter(({ offers }) => offers.some(x =>
    [x.title, x.channel, x.code].join(' ').toLowerCase().includes(query.toLowerCase().trim())));
  return <section style={{ display: 'grid', gap: 14, color: '#f6f6f6', fontSize: 14, overflowWrap: 'anywhere' }}>
    <div style={panel}>
      <button style={{ float: 'right', color: '#f4a623', cursor: 'pointer' }} onClick={refresh}>Обновить</button>
      <strong>Сравнение поставщиков</strong>
      <p style={{ margin: '10px 0', color: '#c5c7ce' }}>
        Проверяем до 300 последних активных артикулов, созданных вашим аккаунтом после обновления.
        Показываем до 50 пар. Проверьте ткань, размеры, наличие и условия выкупа у поставщиков.
        Разница указана за штуку без логистики. Замена поставщика вручную.
      </p>
      {report ? <div>Проверено · {report.scanned}　Похожих пар · {report.pairs.length}</div> :
        <p>Проверяем предложения…</p>}
    </div>
    {!!report?.pairs.length && <input aria-label="Поиск предложений" style={{...panel, minWidth: 0, color: '#fff'}}
      placeholder="Товар, артикул или канал" value={query} onChange={e => setQuery(e.target.value)}/>}
    {pairs?.length === 0 && <p>Совпадений пока нет.</p>}
    {pairs?.map(({ offers, delta, currency, rate, reason }) =>
      <article key={offers.map(o => o.code).join(':')} style={panel}>
        <strong style={{ color: '#49d9a8' }}>Разница · {fmt.format(delta)} {currency}</strong>
        <div style={{ color: '#c5c7ce', margin: '6px 0 12px' }}>{reason} · {labels[rate]}</div>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(min(210px,100%),1fr))', gap: 10 }}>
          {offers.map(o => <div key={o.code} style={panel}>
            <strong>{fmt.format(o.amount)} {currency}</strong>
            {Object.entries(o.rates).map(([k, price]) => k !== rate && price !== undefined ?
              <div key={k}>{labels[k as keyof typeof labels]} · {fmt.format(price)} {currency}</div> : null)}
            <div style={{margin: '6px 0'}}>{o.title}</div>
            <small>{o.code}</small><br/>
            {o.post && /^[a-z0-9_]+$/i.test(o.channel) ?
              <a style={{ color: '#80cbfa' }} target="_blank" rel="noreferrer" href={'https://t.me/'+o.channel+'/'+o.post}>
                @{o.channel} ↗</a> : <span>{o.channel}</span>}
          </div>)}
        </div>
      </article>)}
  </section>;
}
