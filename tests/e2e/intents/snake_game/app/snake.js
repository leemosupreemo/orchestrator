(function (root) {
  'use strict';

  const GRID = 10;

  function placeFood(snake, seed) {
    const taken = new Set(snake.map((p) => `${p.x},${p.y}`));
    const open = [];
    for (let y = 0; y < GRID; y++) {
      for (let x = 0; x < GRID; x++) {
        if (!taken.has(`${x},${y}`)) open.push({ x, y });
      }
    }
    if (!open.length) return null;
    return open[Math.abs(seed) % open.length];
  }

  function createGame() {
    const snake = [
      { x: 4, y: 5 },
      { x: 3, y: 5 },
      { x: 2, y: 5 },
    ];
    return {
      grid: GRID,
      snake,
      dir: { x: 1, y: 0 },
      food: { x: 6, y: 5 },
      score: 0,
      over: false,
      ticks: 0,
    };
  }

  function setDirection(game, dx, dy) {
    if (game.over) return game;
    if (game.dir.x + dx === 0 && game.dir.y + dy === 0) return game;
    game.dir = { x: dx, y: dy };
    return game;
  }

  function stepGame(game) {
    if (game.over) return game;
    game.ticks += 1;
    const head = { x: game.snake[0].x + game.dir.x, y: game.snake[0].y + game.dir.y };
    const hitWall = head.x < 0 || head.x >= game.grid || head.y < 0 || head.y >= game.grid;
    const hitSelf = game.snake.some((s) => s.x === head.x && s.y === head.y);
    if (hitWall || hitSelf) {
      game.over = true;
      return game;
    }
    game.snake.unshift(head);
    if (game.food && head.x === game.food.x && head.y === game.food.y) {
      game.score += 1;
      game.food = placeFood(game.snake, game.ticks * 7 + game.score * 13);
    } else {
      game.snake.pop();
    }
    return game;
  }

  root.SnakeGame = { GRID, createGame, setDirection, stepGame };
})(typeof globalThis !== 'undefined' ? globalThis : window);
