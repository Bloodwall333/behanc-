"""Native group games: tic-tac-toe and knowledge quiz."""
import json
import random
import re
import secrets
import time
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from .service import escaped

def winner(board):
    for a,b,c in ((0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)):
        if board[a] and board[a] == board[b] == board[c]:
            return board[a]
    return "draw" if all(board) else None

def move(data, user_id, name, cell):
    if data.get("done") or not 0 <= cell <= 8 or data["board"][cell]:
        raise ValueError("That position is unavailable.")
    symbol = data["turn"]
    assigned = data["players"].get(symbol)
    other = data["players"].get("O" if symbol == "X" else "X")
    if assigned and assigned["id"] != user_id:
        raise ValueError("This move belongs to the other player.")
    if not assigned:
        if other and other["id"] == user_id:
            raise ValueError("Another player must join this match.")
        data["players"][symbol] = {"id": user_id, "name": name[:60]}
    data["board"][cell] = symbol
    result = winner(data["board"])
    if result:
        data["done"] = result
    else:
        data["turn"] = "O" if symbol == "X" else "X"
    return result

class Games:
    def __init__(self, service):
        self.s = service

    async def available(self, chat_id):
        cfg = await self.s.db.group(chat_id)
        if not cfg or not cfg["active"] or not cfg["games_enabled"]:
            raise ValueError("Games are disabled for this group.")

    def render(self, game_id, data):
        lines = ["<b>TIC-TAC-TOE</b>"]
        for symbol in ("X", "O"):
            player = data["players"].get(symbol)
            lines.append(f"{symbol}: {escaped(player['name']) if player else 'Open seat'}")
        if data.get("done"):
            lines.append("Result: Draw" if data["done"] == "draw" else f"Winner: {escaped(data['players'][data['done']]['name'])}")
            return "\n".join(lines), InlineKeyboardMarkup([])
        lines.append(f"Turn: {data['turn']} | Expires after 15 minutes")
        cells = [[InlineKeyboardButton(data["board"][r*3+c] or "-", callback_data=f"g:{game_id}:{r*3+c}") for c in range(3)] for r in range(3)]
        return "\n".join(lines), InlineKeyboardMarkup(cells)

    async def start(self, update, kind):
        chat, user = update.effective_chat, update.effective_user
        if not user or chat.type not in ("group", "supergroup"):
            raise ValueError("Start games inside a group.")
        await self.available(chat.id)
        if not self.s.gate.allow(("newgame", chat.id), 1, 20):
            raise ValueError("Wait 20 seconds before starting another game.")
        active = await self.s.db.query("SELECT id FROM games WHERE chat_id=? AND expires_at>?", (chat.id, time.time()))
        if len(active) >= 5:
            raise ValueError("Five games are already active in this group.")
        game_id = secrets.token_hex(5)
        data = {"type": "ttt", "board": [""]*9, "turn": "X", "players": {}}
        text, markup = self.render(game_id, data)
        message = await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=markup)
        await self.s.db.execute("INSERT INTO games VALUES(?,?,?,?,?)", (game_id, chat.id, message.message_id, json.dumps(data), time.time()+900))

    async def callback(self, update, context):
        query = update.callback_query
        if not query or not query.message:
            return
        match = re.fullmatch(r"g:([a-f0-9]{10}):([0-8])", query.data or "")
        if not match:
            return await query.answer("Invalid game action.", show_alert=True)
        game_id, cell = match[1], int(match[2])
        async with self.s.locks[("game", game_id)]:
            row = await self.s.db.query("SELECT * FROM games WHERE id=?", (game_id,), one=True)
            if not row or row["chat_id"] != query.message.chat.id or row["message_id"] != query.message.message_id:
                return await query.answer("This game is unavailable.", show_alert=True)
            await self.available(row["chat_id"])
            if row["expires_at"] <= time.time():
                await query.answer("This game has expired.", show_alert=True)
                await query.edit_message_reply_markup(reply_markup=None)
                return
            data = json.loads(row["data"])
            if data.get("type") != "ttt":
                return await query.answer("This older game is unavailable. Start a new /quiz.", show_alert=True)
            if data.get("done"):
                return await query.answer("This game has ended.", show_alert=True)
            user = query.from_user
            response = "Move accepted."
            move(data, user.id, user.full_name, cell)
            await self.s.db.execute("UPDATE games SET data=?,expires_at=? WHERE id=?", (json.dumps(data), time.time()+30 if data.get("done") else row["expires_at"], game_id))
            await query.answer(response, show_alert=False)
            text, markup = self.render(game_id, data)
            try:
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            except BadRequest as exc:
                if "not modified" not in str(exc).lower():
                    raise
