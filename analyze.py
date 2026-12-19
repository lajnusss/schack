#!/usr/bin/env python3
"""Hämtar partier från chess.com, analyserar med Stockfish och sparar blunders."""
import datetime as dt
import io
import json
import os
import sys
import urllib.request
from pathlib import Path

import chess
import chess.engine
import chess.pgn


def env(name, default):
    return os.environ.get(name, "").strip() or default


# Inställningar (sätts som variabler i GitHub, se workflow-filen)
USER = env("CHESS_USERNAME", "")
MONTHS_BACK = int(env("MONTHS_BACK", "3"))
TIME_CLASSES = {t.strip() for t in env("TIME_CLASSES", "rapid,blitz").split(",")}
BLUNDER_CP = int(env("BLUNDER_CP", "200"))
MOVETIME = float(env("MOVETIME", "0.2"))  # sekunder per position
MAX_GAMES = int(env("MAX_GAMES", "80"))  # max nya partier per körning
THREADS = int(env("THREADS", "2"))
STOCKFISH = env("STOCKFISH_PATH", "/usr/games/stockfish")

CLAMP = 1000  # utvärderingar begränsas till +-10 bönder
LOST_CP = 500  # redan förlorat före draget -> inte lärorikt
WON_CP = 500  # fortfarande klart vunnet efter draget -> inte lärorikt
SKIP_PLIES = 6  # hoppa över de allra första dragen

PUZZLES = Path("puzzles.json")
ANALYZED = Path("analyzed.json")


def get_json(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": f"chess-trainer/1.0 (username: {USER})"}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def load(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(puzzles, analyzed):
    data = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "puzzles": puzzles,
    }
    PUZZLES.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    ANALYZED.write_text(json.dumps(analyzed))


def fetch_games(seen):
    """Nya partier, nyaste först, som (id, spel, färg)."""
    url = f"https://api.chess.com/pub/player/{USER.lower()}/games/archives"
    archives = get_json(url)["archives"][-MONTHS_BACK:]
    todo = []
    for arch in reversed(archives):
        for g in reversed(get_json(arch).get("games", [])):
            gid = g.get("uuid") or g["url"]
            if gid in seen or not g.get("pgn"):
                continue
            if g.get("rules") != "chess" or g.get("time_class") not in TIME_CLASSES:
                continue
            is_white = g["white"]["username"].lower() == USER.lower()
            is_black = g["black"]["username"].lower() == USER.lower()
            if not (is_white or is_black):
                continue
            todo.append((gid, g, chess.WHITE if is_white else chess.BLACK))
            if len(todo) >= MAX_GAMES:
                return todo
    return todo


def cp(info, color):
    """Utvärdering i centibönder ur färgens perspektiv."""
    score = info["score"].pov(color).score(mate_score=10000)
    return max(-CLAMP, min(CLAMP, score))


def analyze_game(engine, gid, g, color):
    """Returnerar en lista med blunders (pussel) för mina drag i partiet."""
    game = chess.pgn.read_game(io.StringIO(g["pgn"]))
    if game is None:
        return []
    me = g["white"] if color == chess.WHITE else g["black"]
    opp = g["black"] if color == chess.WHITE else g["white"]
    date = dt.datetime.fromtimestamp(g.get("end_time", 0), dt.timezone.utc).strftime("%Y-%m-%d")
    limit = chess.engine.Limit(time=MOVETIME)
    board = game.board()
    found = []

    for ply, move in enumerate(game.mainline_moves()):
        mine = board.turn == color and ply >= SKIP_PLIES
        if mine:
            fen = board.fen()
            infos = engine.analyse(board, limit, multipv=3)
            best = cp(infos[0], color)
            top3 = [
                {"uci": i["pv"][0].uci(), "san": board.san(i["pv"][0]), "cp": cp(i, color)}
                for i in infos
            ]
            played_san = board.san(move)
            played_cp = next((t["cp"] for t in top3 if t["uci"] == move.uci()), None)
        board.push(move)
        if not mine:
            continue
        if played_cp is None:
            if board.is_game_over():
                played_cp = CLAMP if board.is_checkmate() else 0
            else:
                played_cp = cp(engine.analyse(board, limit), color)
        loss = best - played_cp
        if loss >= BLUNDER_CP and best > -LOST_CP and played_cp < WON_CP:
            found.append(
                {
                    "id": f"{gid}-{ply}",
                    "fen": fen,
                    "color": "white" if color == chess.WHITE else "black",
                    "move_number": ply // 2 + 1,
                    "played": {"uci": move.uci(), "san": played_san, "cp": played_cp},
                    "best_cp": best,
                    "loss_cp": loss,
                    "top3": top3,
                    "game": {
                        "url": g["url"],
                        "date": date,
                        "time_class": g.get("time_class"),
                        "opponent": opp["username"],
                        "result": me.get("result"),
                    },
                }
            )
    return found


def main():
    if not USER:
        sys.exit("CHESS_USERNAME saknas (sätt den som variabel i GitHub).")
    puzzles = load(PUZZLES, {}).get("puzzles", [])
    analyzed = load(ANALYZED, [])
    save(puzzles, analyzed)  # säkerställ att filerna finns

    todo = fetch_games(set(analyzed))
    print(f"{len(todo)} nya partier att analysera")
    if not todo:
        return

    engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH)
    engine.configure({"Threads": THREADS, "Hash": 128})
    try:
        for n, (gid, g, color) in enumerate(todo, 1):
            new = analyze_game(engine, gid, g, color)
            known = {p["id"] for p in puzzles}
            puzzles += [p for p in new if p["id"] not in known]
            analyzed.append(gid)
            puzzles.sort(key=lambda p: p["game"]["date"], reverse=True)
            save(puzzles, analyzed)  # spara löpande ifall körningen avbryts
            print(f"[{n}/{len(todo)}] {g['url']}: {len(new)} blunders")
    finally:
        engine.quit()


if __name__ == "__main__":
    main()
