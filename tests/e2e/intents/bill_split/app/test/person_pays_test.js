Promise.all([import('node:test'), import('node:assert'), import('../split.js')]).then(([{ test }, { default: assert }]) => {
  const { each } = globalThis;
  test('an empty bill costs nobody anything', () => assert.strictEqual(each('', '20', '3'), each('0', '20', '3')));
  test('one person pays the whole bill', () => assert.match(each('10', '0', '1'), /^10/));
});
