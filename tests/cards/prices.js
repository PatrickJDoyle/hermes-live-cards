// Price watch fixtures. demo: realistic made-up state for screenshots. hostile: every string is hostile.
// faces: extra named states to screenshot (the Buy approval, an empty card).
const items = now => [
  { id: 'a1', title: 'Standing desk, oak, 160 cm', host: 'shop.example', price: 449, currency: 'EUR', target: 450, low: 449, prev: 499, checked: now - 1800, error: null,
    drop: { from: 499, to: 449, ts: now - 1800, why: 'target' }, buying: false, spark: [529, 529, 499, 499, 499, 449] },
  { id: 'b2', title: 'Noise-cancelling headphones', host: 'audio.example', price: 279.99, currency: 'EUR', target: 250, low: 269, prev: 299, checked: now - 5400, error: null,
    drop: { from: 299, to: 279.99, ts: now - 5400, why: 'drop' }, buying: false, spark: [299, 299, 289, 299, 279.99] },
  { id: 'c3', title: 'Espresso machine', host: 'kitchen.example', price: 1249, currency: 'USD', target: null, low: 1199, prev: null, checked: now - 9000, error: null, drop: null, buying: false, spark: [1249] },
  { id: 'd4', title: 'garden-tools.example', host: 'garden-tools.example', price: null, currency: null, target: 60, low: null, prev: null, checked: now - 600, error: 'No price found on that page.', drop: null, buying: false, spark: [] },
];
module.exports = {
  demo: now => ({ state: { v: 1, n: 4, drops: 2, can_buy: true, pending: null, note: null, items: items(now) } }),
  hostile: (E, EVIL) => ({ state: { v: 2, n: EVIL.length, drops: EVIL.length, can_buy: true, note: E(1),
    pending: { id: E(0), item: E(4), title: E(1), host: E(3), price: 12.5, currency: E(4) },
    items: EVIL.map((t, i) => ({ id: t, title: t, host: t, price: i ? 10 + i : null, currency: t, target: i % 2 ? 5 : null, low: 9, prev: 20, checked: 1, error: i % 2 ? t : null,
      drop: { from: 20, to: 10, ts: 1, why: t }, buying: !!(i % 2), spark: [20, 15, 10] })) } }),
  faces: {
    approval: now => ({ state: { v: 3, n: 4, drops: 2, can_buy: true, note: null, items: items(now),
      pending: { id: 'p1', item: 'a1', title: 'Standing desk, oak, 160 cm', host: 'shop.example', price: 449, currency: 'EUR' } } }),
    empty: now => ({ state: { v: 4, n: 0, drops: 0, can_buy: true, pending: null, note: null, items: [] } }),
    bought: now => ({ state: { v: 5, n: 4, drops: 1, can_buy: true, pending: null, note: 'Approved. Hermes is buying Standing desk, oak, 160 cm for at most 449.00 EUR.',
      items: items(now).map((i, n) => n ? i : { ...i, buying: true }) } }),
  },
};
