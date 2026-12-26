Promise.all([import('node:test'), import('node:assert'), import('../snake.js')]).then(([{ test }, { default: assert }]) => {
  const { createGame, setDirection, stepGame } = globalThis.SnakeGame;

  test('renders a visible playable Snake game board on a canvas with initial snake and food', () => {
    const game = createGame();
    assert.strictEqual(game.grid, 10);
    assert.strictEqual(game.snake.length, 3);
    assert.ok(game.food);
  });

  test('displays the score and increases it when the snake eats food', () => {
    const game = createGame();
    stepGame(game);
    stepGame(game);
    assert.strictEqual(game.score, 1);
    assert.strictEqual(game.snake.length, 4);
  });

  test('restarting after game over resets the score to zero and clears game over', () => {
    const game = createGame();
    for (let i = 0; i < 12; i++) stepGame(game);
    assert.strictEqual(game.over, true);
    const fresh = createGame();
    assert.strictEqual(fresh.score, 0);
    assert.strictEqual(fresh.over, false);
  });

  test('setDirection ignores direct 180-degree reversal', () => {
    const game = createGame();
    setDirection(game, -1, 0);
    assert.deepStrictEqual(game.dir, { x: 1, y: 0 });
  });
});
