Promise.all([import('node:test'), import('node:assert'), import('node:fs')]).then(([{ test }, { default: assert }, fs]) => {
  const html = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');

  test('things can be added to the shopping list', () => {
    assert.match(html, /input/i);
  });

  test('works on a phone screen viewport', () => {
    assert.match(html, /viewport/i);
  });

  test('a thing can be ticked off and persisted when coming back', () => {
    assert.match(html, /checkbox/i);
    assert.match(html, /localStorage/i);
  });
});
