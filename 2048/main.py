"""2048：最高分与本局进度都存在扩展自己的 kv 里。"""

MAX_TILE = 1 << 20
MAX_SCORE = 1_000_000_000


def _nonneg(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n < 0 or n > MAX_SCORE:
        return None
    return n


def _valid_board(board):
    """16 个格子，每格是 0 或 2 的幂；不合法返回 None。"""
    if not isinstance(board, (list, tuple)) or len(board) != 16:
        return None
    out = []
    for x in board:
        if isinstance(x, bool):
            return None
        try:
            n = int(x)
        except (TypeError, ValueError):
            return None
        if n < 0 or n > MAX_TILE or (n and (n & (n - 1))):
            return None
        out.append(n)
    return out


def setup(ctx):
    def best():
        return _nonneg(ctx.kv.get("best", 0)) or 0

    def saved():
        game = ctx.kv.get("game", {})
        return game if isinstance(game, dict) else {}

    def state():
        game = saved()
        board = _valid_board(game.get("board"))
        return {
            "ok": True,
            "best": best(),
            "board": board,
            "score": _nonneg(game.get("score")) or 0,
        }

    def save(board=None, score=0):
        cells = _valid_board(board)
        if cells is None:
            return 400, {"ok": False, "error": "board 必须是 16 个 0 或 2 的幂"}
        points = _nonneg(score)
        if points is None:
            return 400, {"ok": False, "error": "score 必须是非负整数"}

        ctx.kv.set("game", {"board": cells, "score": points})
        top = best()
        if points > top:
            ctx.kv.set("best", points)
            top = points
        return {"ok": True, "best": top}

    def card():
        return {"value": best(), "hint": "最高分", "title": "2048"}

    ctx.route.get("/state", state)
    ctx.route.post("/save", save)
    ctx.route.get("/card", card)
    ctx.log.info("2048 已加载")
