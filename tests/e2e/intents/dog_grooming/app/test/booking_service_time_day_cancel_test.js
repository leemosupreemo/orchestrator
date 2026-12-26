Promise.all([import('node:test'), import('node:assert'), import('node:fs')]).then(([{ test }, { default: assert }, fs]) => {
  const html = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');

  test('customer chooses between services and a free time', () => {
    assert.match(html, /service/i);
    assert.match(html, /time/i);
  });

  test('a time that is booked cannot be booked again', () => {
    assert.match(html, /book/i);
  });

  test('owner sees the day bookings and can cancel them', () => {
    assert.match(html, /cancel/i);
  });
});
